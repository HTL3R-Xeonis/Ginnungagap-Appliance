"""The GNS3 master export (image/gns3_master_export.py) and its boot unit, tested without an ESXi or a VM."""

import os
import re
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
import yaml

pytest.importorskip("pyVmomi")

IMAGE = Path(__file__).resolve().parent.parent / "image"
if str(IMAGE) not in sys.path:
    sys.path.insert(0, str(IMAGE))

import gns3_master_export as gm

INSTALLER = IMAGE / "gns3-master-clone-dhcp.sh"
SHA_OLD = "A" * 64
SHA_NEW = "B" * 64


# ---------- plain functions ----------


def test_the_work_copy_name_marks_it_as_a_copy():
    name = gm.clone_name("188-GNS3-Master-VM", datetime(2026, 11, 29, 3, 4, 5))
    assert name == "188-GNS3-Master-VM-export-20261129-030405"
    assert gm.CLONE_INFIX in name


def test_a_datastore_path_is_split():
    assert gm.split_datastore_path("[vm_datastore] vm/vm.vmx") == (
        "vm_datastore",
        "vm",
        "vm.vmx",
    )
    with pytest.raises(ValueError):
        gm.split_datastore_path("vm/vm.vmx")


def test_the_copy_plan_puts_every_file_in_the_new_folder():
    folder, pairs = gm.copy_plan(
        "[ds] master/master.vmx",
        ["[ds] master/master.vmdk", "[ds] master/master_1.vmdk"],
        "master-export-1",
    )
    assert folder == "[ds] master-export-1"
    assert pairs == [
        ("[ds] master/master.vmx", "[ds] master-export-1/master.vmx"),
        ("[ds] master/master.vmdk", "[ds] master-export-1/master.vmdk"),
        ("[ds] master/master_1.vmdk", "[ds] master-export-1/master_1.vmdk"),
    ]


@pytest.mark.parametrize(
    "disk", ["[other] master/master.vmdk", "[ds] elsewhere/master.vmdk"]
)
def test_a_disk_outside_the_masters_folder_stops_the_copy(disk):
    """The copy writes to its disks; a shared one would change the master's disk."""
    with pytest.raises(ValueError, match="would share it"):
        gm.copy_plan("[ds] master/master.vmx", [disk], "master-export-1")


def test_projects_are_read_and_a_login_wall_stops_the_check():
    assert gm.parse_projects(200, b'[{"name": "Lab 1"}, {"project_id": "x"}]') == [
        "Lab 1",
        "x",
    ]
    assert gm.parse_projects(200, b"[]") == []
    for status in (401, 403):
        with pytest.raises(gm.ExportAborted, match="skip-project-check"):
            gm.parse_projects(status, b"")
    with pytest.raises(gm.ExportAborted):
        gm.parse_projects(500, b"")
    with pytest.raises(gm.ExportAborted):
        gm.parse_projects(200, b"not json")


def test_wait_until_times_out_instead_of_waiting_forever():
    now = [0.0]

    def clock():
        return now[0]

    def sleep(seconds):
        now[0] += seconds

    gm.wait_until(lambda: now[0] >= 6, 30, "x", interval=3, sleep=sleep, clock=clock)
    with pytest.raises(gm.ExportAborted, match="timed out"):
        gm.wait_until(lambda: False, 10, "the thing", sleep=sleep, clock=clock)


# ---------- the description ----------

PREVIOUS = {
    "id": SHA_OLD,
    "name": "gns3-vm",
    "file": f"GNS3_VM_26.04_{SHA_OLD}.ova",
    "size": "3,61GB",
    "category": "GNS3",
    "tags": ["gns3", "linux", "server"],
    "os": {"family": "Linux", "version": "Ubuntu 26.04.1 LTS"},
    "cpu": 1,
    "memory": "2GB",
    "disk": "100GB + 1TB data disk (thin)",
    "users": ["gns3"],
    "hostname": "gns3vm",
    "domain": None,
}


def test_a_new_version_keeps_everything_but_id_file_and_size():
    entry = gm.new_template_entry(
        PREVIOUS,
        SHA_NEW.lower(),
        f"GNS3_VM_Master_{SHA_NEW}.ova",
        5 * 2**30,
        name="gns3-vm",
        cpu=1,
        memory_gb=2,
    )
    assert entry["id"] == SHA_NEW
    assert entry["file"] == f"GNS3_VM_Master_{SHA_NEW}.ova"
    assert entry["size"] == "5,00GB"
    assert {k: v for k, v in entry.items() if k not in ("id", "file", "size")} == {
        k: v for k, v in PREVIOUS.items() if k not in ("id", "file", "size")
    }
    assert PREVIOUS["id"] == SHA_OLD  # the old entry is not changed


def test_without_a_previous_entry_the_description_still_has_every_required_key():
    entry = gm.new_template_entry(
        None, SHA_NEW, "x.ova", 2**30, name="gns3-vm", cpu=1, memory_gb=2
    )
    for key in (
        "id",
        "name",
        "file",
        "category",
        "os",
        "cpu",
        "memory",
        "disk",
        "hostname",
    ):
        assert key in entry
    assert "password" not in yaml.dump(entry).lower().replace("passwords", "")


# ---------- the store ----------


def make_store(tmp_path: Path) -> Path:
    folder = tmp_path / "store" / gm.STORE_FOLDER
    folder.mkdir(parents=True)
    old = folder / PREVIOUS["file"]
    old.write_bytes(b"old image")
    (folder / "GNS3_VM_26.04.yml").write_text(
        yaml.dump({"version": 1, "templates": [PREVIOUS]}), encoding="utf-8"
    )
    return tmp_path / "store"


def local_transport(command: str, stdin: Path | None):
    """Stands in for SSH: runs the very same shell command on this machine."""
    with stdin.open("rb") if stdin else open(os.devnull, "rb") as handle:
        done = subprocess.run(
            ["sh", "-c", command], stdin=handle, capture_output=True, check=False
        )
    return done.returncode, done.stdout


@pytest.fixture(params=["local", "ssh"])
def store_of(request):
    """The same tests run against both kinds of store (the SSH one executes its shell commands locally)."""

    def build(root: Path):
        if request.param == "local":
            return gm.LocalStore(root)
        return gm.SshStore(str(root), local_transport)

    return build


def new_version(tmp_path: Path, payload: bytes, label: str):
    import hashlib

    sha = hashlib.sha256(payload).hexdigest().upper()
    ova = tmp_path / "work" / f"GNS3_VM_Master_{sha}.ova"
    ova.parent.mkdir(exist_ok=True)
    ova.write_bytes(payload)
    entry = gm.new_template_entry(
        PREVIOUS,
        sha,
        ova.name,
        len(payload),
        name="gns3-vm",
        cpu=1,
        memory_gb=2,
    )
    entry["note"] = label
    return ova, yaml.dump({"version": 1, "templates": [entry]}), entry


def listed_templates(store: Path) -> list[str]:
    """What the collector would list: every .yml below the store (it walks the folders), by template name."""
    names = []
    for path in store.rglob("*.yml"):
        names += [t["name"] for t in yaml.safe_load(path.read_text())["templates"]]
    return names


def test_publishing_replaces_the_live_version_and_archives_the_old_one(
    tmp_path, store_of
):
    root = make_store(tmp_path)
    store = store_of(root)
    ova, text, entry = new_version(tmp_path, b"new image", "v1")
    gm.publish(ova, text, entry, store, "gns3-vm", keep=3)
    folder = root / gm.STORE_FOLDER
    assert (folder / ova.name).read_bytes() == b"new image"
    assert listed_templates(root) == ["gns3-vm"]  # one entry, not two
    assert (folder / "archive" / PREVIOUS["file"]).read_bytes() == b"old image"
    assert (folder / "archive" / f"GNS3_VM_26.04_{SHA_OLD}.yml.disabled").is_file()
    assert not list(folder.glob(".*.part"))
    live = yaml.safe_load((folder / "GNS3_VM_Master.yml").read_text())
    assert live["templates"][0]["file"] == ova.name
    found = gm.read_live_template(store, "gns3-vm")
    assert found is not None and found[1]["file"] == ova.name


def test_publishing_the_same_version_again_keeps_its_image(tmp_path, store_of):
    root = make_store(tmp_path)
    store = store_of(root)
    ova, text, entry = new_version(tmp_path, b"new image", "v1")
    gm.publish(ova, text, entry, store, "gns3-vm", keep=3)
    gm.publish(ova, text, entry, store, "gns3-vm", keep=3)
    folder = root / gm.STORE_FOLDER
    assert (folder / ova.name).read_bytes() == b"new image"
    assert listed_templates(root) == ["gns3-vm"]


def test_the_archive_keeps_the_newest_versions_and_never_touches_foreign_files(
    tmp_path, store_of
):
    root = make_store(tmp_path)
    store = store_of(root)
    for index in range(5):
        ova, text, entry = new_version(tmp_path, f"image {index}".encode(), f"v{index}")
        gm.publish(ova, text, entry, store, "gns3-vm", keep=2)
        for item in (root / gm.STORE_FOLDER).rglob("*"):
            if item.is_file():
                os.utime(item, (1000 + index, 1000 + index))
    archive = root / gm.STORE_FOLDER / gm.ARCHIVE_FOLDER
    ours = sorted(archive.glob("GNS3_VM_Master_*.ova"))
    assert len(ours) == 2
    assert (archive / PREVIOUS["file"]).is_file()  # the first GNS3 VM stays
    assert len(list(archive.glob("GNS3_VM_Master_*.yml.disabled"))) == 2
    assert listed_templates(root) == ["gns3-vm"]


def test_a_copy_that_does_not_match_leaves_the_store_as_it_was(
    tmp_path, store_of, monkeypatch
):
    root = make_store(tmp_path)
    store = store_of(root)
    ova, text, entry = new_version(tmp_path, b"new image", "v1")
    monkeypatch.setitem(entry, "id", "C" * 64)
    with pytest.raises(gm.ExportAborted, match="does not match"):
        gm.publish(ova, text, entry, store, "gns3-vm", keep=3)
    folder = root / gm.STORE_FOLDER
    assert sorted(p.name for p in folder.iterdir()) == sorted(
        [PREVIOUS["file"], "GNS3_VM_26.04.yml"]
    )


def test_the_ssh_store_quotes_paths_and_reports_a_failing_command(tmp_path):
    store = gm.SshStore(str(tmp_path / "a store; touch pwned"), local_transport)
    store.mkdir("GNS3")
    store.put_text("GNS3/x y.txt", "hello")
    assert store.read_text("GNS3/x y.txt") == "hello"
    assert store.listing("GNS3")[0][0] == "x y.txt"
    assert store.listing("nothing-here") == []
    assert not (tmp_path / "pwned").exists()
    with pytest.raises(gm.ExportAborted, match="store command failed"):
        store.read_text("GNS3/missing")


def test_a_result_can_be_published_later_without_an_esxi(tmp_path):
    root = make_store(tmp_path)
    ova, text, _ = new_version(tmp_path, b"new image", "v1")
    (ova.parent / "GNS3_VM_Master.yml").write_text(text, encoding="utf-8")
    args = gm.argparse.Namespace(
        publish_from=str(ova.parent),
        store_dir=str(root),
        store_ssh=None,
        ssh_key=None,
        template_name="gns3-vm",
        keep=3,
    )
    assert gm.publish_existing(args) == 0
    assert listed_templates(root) == ["gns3-vm"]
    ova.write_bytes(b"changed afterwards")
    with pytest.raises(gm.ExportAborted, match="does not match"):
        gm.publish_existing(args)


# ---------- the boot unit ----------


def unit_script(tmp_path: Path) -> Path:
    """The unit's script, cut out of the installer."""
    text = INSTALLER.read_text(encoding="utf-8")
    body = re.search(r"<<'SCRIPT'\n(.*?)\nSCRIPT\n", text, re.DOTALL).group(1)
    path = tmp_path / "ginn-clone-network"
    path.write_text(body + "\n", encoding="utf-8")
    return path


def run_unit(tmp_path: Path, key_value: str | None, netplan_ok: bool = True):
    """Runs the unit with a fake vmware-rpctool (keys in a folder) and a fake netplan; returns the result and the paths."""
    bin_dir = tmp_path / "bin"
    keys = tmp_path / "keys"
    netplan = tmp_path / "netplan"
    kept = tmp_path / "kept"
    for folder in (bin_dir, keys, netplan):
        folder.mkdir(exist_ok=True)
    rpc = bin_dir / "vmware-rpctool"
    rpc.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        '  info-get\\ *) f="$KEYS/${1#info-get }"; [ -f "$f" ] && cat "$f" || exit 1 ;;\n'
        '  info-set\\ *) rest="${1#info-set }"; key="${rest%% *}"; value="${rest#* }"; printf %s "$value" > "$KEYS/$key" ;;\n'
        "esac\n"
    )
    (bin_dir / "netplan").write_text(f"#!/bin/sh\nexit {0 if netplan_ok else 1}\n")
    for tool in (rpc, bin_dir / "netplan"):
        tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
    if key_value is not None:
        (keys / "guestinfo.ginn.network").write_text(key_value)
    (netplan / "50-cloud-init.yaml").write_text("static: 10.20.20.188\n")
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "KEYS": str(keys),
        "GINN_NETPLAN_DIR": str(netplan),
        "GINN_KEEP_DIR": str(kept),
    }
    result = subprocess.run(
        ["sh", str(unit_script(tmp_path))],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    return result, keys, netplan, kept


def test_the_unit_leaves_the_master_alone(tmp_path):
    result, keys, netplan, _ = run_unit(tmp_path, None)
    assert result.returncode == 0
    assert [p.name for p in netplan.iterdir()] == ["50-cloud-init.yaml"]
    assert not (keys / "guestinfo.ginn.network.done").exists()


def test_the_unit_ignores_any_other_value(tmp_path):
    result, _, netplan, _ = run_unit(tmp_path, "static")
    assert result.returncode == 0
    assert [p.name for p in netplan.iterdir()] == ["50-cloud-init.yaml"]


def test_the_unit_switches_a_marked_copy_to_dhcp_and_reports_it(tmp_path):
    result, keys, netplan, kept = run_unit(tmp_path, "dhcp")
    assert result.returncode == 0, result.stderr
    assert [p.name for p in netplan.iterdir()] == ["99-ginn-dhcp.yaml"]
    assert (kept / "50-cloud-init.yaml").read_text() == "static: 10.20.20.188\n"
    config = yaml.safe_load((netplan / "99-ginn-dhcp.yaml").read_text())
    nic = config["network"]["ethernets"]["ginn-nic"]
    assert nic["dhcp4"] is True and "addresses" not in nic
    assert (keys / "guestinfo.ginn.network.done").read_text() == "ok"
    assert stat.S_IMODE((netplan / "99-ginn-dhcp.yaml").stat().st_mode) == 0o600


def test_the_unit_runs_a_second_time_without_harm(tmp_path):
    run_unit(tmp_path, "dhcp")
    (tmp_path / "netplan" / "extra.yaml").write_text("x: 1\n")
    result, keys, _, _ = run_unit(tmp_path, "dhcp")
    assert result.returncode == 0
    assert (keys / "guestinfo.ginn.network.done").read_text() == "ok"


def test_the_unit_reports_a_failure_instead_of_saying_ok(tmp_path):
    result, keys, _, _ = run_unit(tmp_path, "dhcp", netplan_ok=False)
    assert result.returncode == 1
    assert (keys / "guestinfo.ginn.network.done").read_text().startswith("error: ")


def test_the_installer_is_valid_shell_and_changes_nothing_without_root():
    assert subprocess.run(["sh", "-n", str(INSTALLER)], check=False).returncode == 0
    if os.geteuid() != 0:
        result = subprocess.run(
            ["sh", str(INSTALLER)], capture_output=True, text=True, check=False
        )
        assert result.returncode == 1 and "as root" in result.stderr


def test_the_nightly_script_is_valid_shell_and_refuses_to_run_without_a_store(tmp_path):
    nightly = IMAGE / "gns3-master-nightly.sh"
    assert subprocess.run(["sh", "-n", str(nightly)], check=False).returncode == 0
    password = tmp_path / "pw"
    password.write_text("not-a-real-password\n")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GNS3_MASTER_DIR": str(tmp_path / "work"),
        "ESXI_PASSWORD_FILE": str(password),
    }
    result = subprocess.run(
        ["sh", str(nightly)], capture_output=True, text=True, env=env, check=False
    )
    assert result.returncode != 0 and "STORE_SSH" in result.stderr
    assert "not-a-real-password" not in result.stdout + result.stderr
