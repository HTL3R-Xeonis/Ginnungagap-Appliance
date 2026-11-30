"""
Publishes the GNS3 master VM as the lab's `gns3-vm` template (an .ova in the template store), with DHCP instead of its static IP.

    ESXI_PASSWORD=... python gns3_master_export.py --host 10.20.20.83 --vm 188-GNS3-Master-VM --out /data/gns3-master \\
        [--store-dir /mnt/esxi_templates --publish]

The master VM keeps a static address so it can be reached and updated. A standalone ESXi cannot clone a VM, so the script
 1. checks that the master holds no GNS3 project (they would end up in every deployed VM),
 2. shuts the master down, copies its VMX and disks into a work copy next to it, and starts the master again,
 3. boots the copy once with the NIC disconnected and `guestinfo.ginn.network = dhcp`: the unit `ginn-clone-network` (installed
    in the master by `gns3-master-clone-dhcp.sh`) then rewrites the copy's network configuration to DHCP and reports
    `guestinfo.ginn.network.done`,
 4. shuts the copy down, exports it (export_ova.py), describes it (describe_template.py) and deletes the copy,
 5. with --publish: puts the .ova into <store>/GNS3 (temporary name, hash check, rename; the previous version moves to
    <store>/GNS3/archive, the newest --keep versions stay there).
Without --publish the .ova and its .yml stay in --out and the store is not touched.

The password is only read from ESXI_PASSWORD. Everything that needs no ESXi is a plain function so it can be tested without one.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import appliance_common as common
import describe_template as describe
import export_ova as exporter
import yaml

NETWORK_KEY = "guestinfo.ginn.network"
DONE_KEY = NETWORK_KEY + ".done"
DEFAULT_TEMPLATE_NAME = "gns3-vm"  # what the apps look the template up by
EXPORT_NAME = "GNS3_VM_Master"
STORE_FOLDER = "GNS3"
ARCHIVE_FOLDER = "archive"
DISABLED_SUFFIX = ".yml.disabled"
CLONE_INFIX = "-export-"
SHUTDOWN_TIMEOUT = 300.0
TOOLS_TIMEOUT = 120.0
CONVERT_TIMEOUT = 300.0
COPY_CHUNK = 8 * 1024 * 1024
SPACE_MARGIN = 2 << 30


class ExportAborted(RuntimeError):
    """A precondition failed or a step did not finish; the master is left (or put back) the way it was."""


# ---------- plain helpers ----------


def log(message: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {message}", flush=True)


def clone_name(master: str, when: datetime) -> str:
    """Name of the work copy; the infix is what the cleanup relies on to never touch anything else."""
    return f"{master}{CLONE_INFIX}{when:%Y%m%d-%H%M%S}"


def split_datastore_path(path: str) -> tuple[str, str, str]:
    """'[ds] folder/name.vmx' -> ('ds', 'folder', 'name.vmx'). :raises ValueError: it is not such a path."""
    match = re.fullmatch(r"\[([^\]]+)\] ([^/]+)/([^/]+)", path)
    if not match:
        raise ValueError(f"not a path of a file in a VM folder: {path!r}")
    return match.group(1), match.group(2), match.group(3)


def copy_plan(
    vmx_path: str, disk_paths: Sequence[str], new_folder: str
) -> tuple[str, list[tuple[str, str]]]:
    """
    Where the work copy's files go: (new folder path, [(source, destination)] for the VMX and every disk). All of them must
    sit in the master's own folder - a disk somewhere else would be shared with the copy, and the copy writes to its disks.
    :raises ValueError: a disk is outside the master's folder or on another datastore
    """
    datastore, folder, vmx_file = split_datastore_path(vmx_path)
    pairs = [(vmx_path, f"[{datastore}] {new_folder}/{vmx_file}")]
    for disk in disk_paths:
        disk_store, disk_folder, disk_file = split_datastore_path(disk)
        if (disk_store, disk_folder) != (datastore, folder):
            raise ValueError(
                f"the disk {disk} is not in the folder of the VM ({vmx_path}); the copy would share it"
            )
        pairs.append((disk, f"[{datastore}] {new_folder}/{disk_file}"))
    return f"[{datastore}] {new_folder}", pairs


def parse_projects(status: int, body: bytes) -> list[str]:
    """The names of the projects the GNS3 server holds. :raises ExportAborted: the answer is not a project list."""
    if status in (401, 403):
        raise ExportAborted(
            "the GNS3 server wants a login for /v2/projects, so the 'no project' check cannot run "
            "(--skip-project-check after looking at the VM yourself)"
        )
    if status != 200:
        raise ExportAborted(f"GET /v2/projects answered HTTP {status}")
    try:
        projects = json.loads(body)
        return [str(item.get("name", item.get("project_id", "?"))) for item in projects]
    except (ValueError, AttributeError, TypeError) as exc:
        raise ExportAborted("GET /v2/projects did not return a project list") from exc


def fetch_projects(base_url: str, timeout: float = 15.0) -> list[str]:
    """Asks the master's GNS3 server for its projects."""
    try:
        with urllib.request.urlopen(
            f"{base_url.rstrip('/')}/v2/projects", timeout=timeout
        ) as response:
            return parse_projects(response.status, response.read())
    except urllib.error.HTTPError as exc:
        return parse_projects(exc.code, b"")
    except (urllib.error.URLError, OSError) as exc:
        raise ExportAborted(
            f"the GNS3 server at {base_url} cannot be reached: {exc}"
        ) from exc


def wait_until(
    check: Callable[[], bool],
    timeout: float,
    what: str,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Polls `check` until it is true. :raises ExportAborted: it is not within the timeout."""
    deadline = clock() + timeout
    while not check():
        if clock() >= deadline:
            raise ExportAborted(f"timed out after {timeout:.0f} s waiting for {what}")
        sleep(interval)


# ---------- the template description ----------


def entry_in_text(text: str, name: str) -> dict[str, Any] | None:
    """The entry for template `name` in the text of a description file; None if there is none or the text is not valid."""
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return None
    for entry in data.get("templates", []) if isinstance(data, dict) else []:
        if isinstance(entry, dict) and entry.get("name") == name:
            return entry
    return None


def entry_in(path: Path, name: str) -> dict[str, Any] | None:
    """The entry for template `name` in the description file `path`; None if there is none or the file is not readable."""
    try:
        return entry_in_text(path.read_text(encoding="utf-8"), name)
    except OSError:
        return None


def new_template_entry(
    previous: dict[str, Any] | None,
    sha256: str,
    file_name: str,
    size_bytes: int,
    *,
    name: str,
    cpu: int,
    memory_gb: int,
) -> dict[str, Any]:
    """
    The description of the new version: everything the previous entry says (os, users, note, ...) stays, only the id, the file and
    the size change. Without a previous entry the values of a GNS3 VM are used.
    """
    if previous:
        entry = dict(previous)
        entry.update(
            id=sha256.upper(), file=file_name, size=describe.size_text(size_bytes)
        )
        return entry
    entry = describe.build_template(
        sha256,
        file_name,
        size_bytes,
        name=name,
        category="GNS3",
        tags=["gns3", "linux", "server"],
        os_family="Linux",
        os_version="Ubuntu 26.04 LTS",
        cpu=cpu,
        memory_gb=memory_gb,
        disk_gb=100,
        users=["gns3"],
        hostname="gns3vm",
        domain=None,
        note="GNS3 server, DHCP; exported from the master VM.",
    )
    entry["disk"] = "100GB + 1TB data disk (thin)"
    return entry


# ---------- the store ----------
#
# The template share is either a folder on this machine (LocalStore) or a folder on another one that is reached over SSH
# (SshStore: plain POSIX tools there - mkdir, ls, cat, sha256sum, mv, rm - no Python needed). Paths are relative to the
# store's root, e.g. "GNS3/GNS3_VM_Master.yml".


class LocalStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def mkdir(self, rel: str) -> None:
        (self.root / rel).mkdir(parents=True, exist_ok=True)

    def listing(self, rel: str) -> list[tuple[str, float]]:
        """The visible files in a folder with their modification time; nothing for a folder that does not exist."""
        folder = self.root / rel
        if not folder.is_dir():
            return []
        return [
            (path.name, path.stat().st_mtime)
            for path in sorted(folder.iterdir())
            if path.is_file() and not path.name.startswith(".")
        ]

    def read_text(self, rel: str) -> str:
        return (self.root / rel).read_text(encoding="utf-8")

    def put(self, rel: str, source: Path) -> None:
        with source.open("rb") as src, (self.root / rel).open("wb") as dst:
            shutil.copyfileobj(src, dst, COPY_CHUNK)

    def put_text(self, rel: str, text: str) -> None:
        (self.root / rel).write_text(text, encoding="utf-8")

    def sha256(self, rel: str) -> str:
        return common.sha256_of(self.root / rel)

    def rename(self, source: str, target: str) -> None:
        os.replace(self.root / source, self.root / target)

    def remove(self, rel: str) -> None:
        (self.root / rel).unlink(missing_ok=True)


Transport = Callable[[str, Path | None], tuple[int, bytes]]


def ssh_transport(
    target: str, key: str | None = None, jump: str | None = None
) -> Transport:
    """Runs a shell command on `target` (user@host) over SSH, optionally feeding a file to its standard input."""

    def run(command: str, stdin: Path | None = None) -> tuple[int, bytes]:
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20"]
        if key:
            argv += ["-i", key, "-o", "IdentitiesOnly=yes"]
        if jump:
            argv += ["-J", jump]
        argv += [target, command]
        with stdin.open("rb") if stdin else open(os.devnull, "rb") as handle:
            done = subprocess.run(argv, stdin=handle, capture_output=True, check=False)
        return done.returncode, done.stdout

    return run


class SshStore:
    def __init__(self, root: str, transport: Transport) -> None:
        self.root = root.rstrip("/")
        self.transport = transport

    def _path(self, rel: str) -> str:
        return shlex.quote(f"{self.root}/{rel}")

    def _run(self, command: str, stdin: Path | None = None) -> bytes:
        code, out = self.transport(command, stdin)
        if code != 0:
            raise ExportAborted(
                f"the store command failed (exit {code}): {command[:80]}"
            )
        return out

    def mkdir(self, rel: str) -> None:
        self._run(f"mkdir -p {self._path(rel)}")

    def listing(self, rel: str) -> list[tuple[str, float]]:
        folder = self._path(rel)
        out = self._run(
            f"cd {folder} 2>/dev/null || exit 0; "
            'for f in *; do [ -f "$f" ] && printf "%s\\t%s\\n" "$(stat -c %Y "$f")" "$f"; done; true'
        )
        files = []
        for line in out.decode("utf-8").splitlines():
            mtime, _, name = line.partition("\t")
            if name:
                files.append((name, float(mtime)))
        return sorted(files)

    def read_text(self, rel: str) -> str:
        return self._run(f"cat {self._path(rel)}").decode("utf-8")

    def put(self, rel: str, source: Path) -> None:
        self._run(f"cat > {self._path(rel)}", source)

    def put_text(self, rel: str, text: str) -> None:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            self.put(rel, Path(handle.name))

    def sha256(self, rel: str) -> str:
        return self._run(f"sha256sum {self._path(rel)}").decode().split()[0]

    def rename(self, source: str, target: str) -> None:
        self._run(f"mv -f {self._path(source)} {self._path(target)}")

    def remove(self, rel: str) -> None:
        self._run(f"rm -f {self._path(rel)}")


def read_live_template(store: Any, name: str) -> tuple[str, dict[str, Any]] | None:
    """The .yml directly in the store's GNS3 folder that describes template `name`: (file name, entry); None if there is none."""
    for file, _ in store.listing(STORE_FOLDER):
        if file.endswith(".yml"):
            entry = entry_in_text(store.read_text(f"{STORE_FOLDER}/{file}"), name)
            if entry is not None:
                return file, entry
    return None


def copy_verified(
    store: Any, source: Path, rel: str, expected_sha256: str, label: str
) -> None:
    """Puts source into the store under a temporary name, checks the hash there, then renames it into place."""
    folder, _, file = rel.rpartition("/")
    part = f"{folder}/.{file}.part"
    try:
        store.put(part, source)
        if store.sha256(part) != expected_sha256.lower():
            raise ExportAborted(
                f"the copy {label} in the store does not match the source (SHA-256)"
            )
        store.rename(part, rel)
    finally:
        with contextlib.suppress(ExportAborted):
            store.remove(part)


def archive_current(store: Any, name: str, keep_file: str) -> list[str]:
    """
    Moves the live version of template `name` (its .ova and .yml) into GNS3/archive, except an .ova that is the new one. The
    .yml gets the ending .yml.disabled: the collector reads every .yml below the share, an archived description would list the
    old version a second time.
    """
    found = read_live_template(store, name)
    if found is None:
        return []
    yml, entry = found
    archive = f"{STORE_FOLDER}/{ARCHIVE_FOLDER}"
    store.mkdir(archive)
    moved = []
    old_file = str(entry.get("file", ""))
    present = {file for file, _ in store.listing(STORE_FOLDER)}
    if old_file and old_file != keep_file and old_file in present:
        store.rename(f"{STORE_FOLDER}/{old_file}", f"{archive}/{old_file}")
        moved.append(old_file)
    stem = Path(old_file).stem if old_file else Path(yml).stem
    store.rename(f"{STORE_FOLDER}/{yml}", f"{archive}/{stem}{DISABLED_SUFFIX}")
    moved.append(yml)
    return moved


def prune_archive(store: Any, keep: int) -> list[str]:
    """
    Deletes the oldest archived versions this script made (GNS3_VM_Master_*.ova and their description), keeping the newest
    `keep`. Files it did not make (the first GNS3 VM, anything else) are never touched.
    """
    archive = f"{STORE_FOLDER}/{ARCHIVE_FOLDER}"
    ours = sorted(
        (
            (mtime, file)
            for file, mtime in store.listing(archive)
            if file.startswith(f"{EXPORT_NAME}_") and file.endswith(".ova")
        ),
        reverse=True,
    )
    removed = []
    for _, file in ours[keep:]:
        store.remove(f"{archive}/{file}")
        store.remove(f"{archive}/{Path(file).stem}{DISABLED_SUFFIX}")
        removed.append(file)
    return removed


def publish(
    ova: Path,
    yml_text: str,
    entry: dict[str, Any],
    store: Any,
    name: str,
    keep: int,
) -> list[str]:
    """
    Puts the new version into the store's GNS3 folder: the .ova under a temporary name first (checked, then renamed), then the
    old version into the archive, the description last (it is what makes the template appear). Returns what was moved/removed.
    """
    store.mkdir(STORE_FOLDER)
    file = str(entry["file"])
    copy_verified(store, ova, f"{STORE_FOLDER}/{file}", str(entry["id"]), file)
    notes = [f"archived {item}" for item in archive_current(store, name, file)]
    description = f"{STORE_FOLDER}/{EXPORT_NAME}.yml"
    part = f"{STORE_FOLDER}/.{EXPORT_NAME}.yml.part"
    store.put_text(part, yml_text)
    store.rename(part, description)
    notes += [f"removed {item}" for item in prune_archive(store, keep)]
    return notes


# ---------- ESXi ----------


def datacenter_of(instance: Any) -> Any:
    return instance.RetrieveContent().rootFolder.childEntity[0]


def disk_paths(vm: Any) -> list[str]:
    from pyVmomi import vim

    return [
        dev.backing.fileName
        for dev in vm.config.hardware.device
        if isinstance(dev, vim.vm.device.VirtualDisk)
    ]


def shutdown_guest(vm: Any) -> None:
    """Asks the guest to shut down and waits until it is off; never powers a VM off the hard way."""
    try:
        wait_until(
            lambda: str(vm.guest.toolsRunningStatus) == "guestToolsRunning",
            TOOLS_TIMEOUT,
            f"the VMware Tools of {vm.name}",
        )
    except ExportAborted as exc:
        raise ExportAborted(f"{exc}; {vm.name} cannot be shut down cleanly") from exc
    vm.ShutdownGuest()
    wait_until(
        lambda: str(vm.runtime.powerState) == "poweredOff",
        SHUTDOWN_TIMEOUT,
        f"{vm.name} to shut down",
    )


def power_on(vm: Any) -> None:
    common.wait_for_task(vm.PowerOnVM_Task())


def copy_master(instance: Any, master: Any, name: str) -> Any:
    """Copies VMX and disks of the powered-off master into a new folder and registers the copy (powered off). Returns it."""
    from pyVmomi import vim

    content = instance.RetrieveContent()
    datacenter = datacenter_of(instance)
    folder, pairs = copy_plan(master.config.files.vmPathName, disk_paths(master), name)
    content.fileManager.MakeDirectory(name=folder, datacenter=datacenter)
    try:
        for source, target in pairs:
            log(f"copying {source.split('] ', 1)[1]}")
            if target.endswith(".vmdk"):
                spec = vim.VirtualDiskManager.VirtualDiskSpec(
                    diskType="thin", adapterType="lsiLogic"
                )
                task = content.virtualDiskManager.CopyVirtualDisk_Task(
                    sourceName=source,
                    sourceDatacenter=datacenter,
                    destName=target,
                    destDatacenter=datacenter,
                    destSpec=spec,
                )
            else:
                task = content.fileManager.CopyDatastoreFile_Task(
                    sourceName=source,
                    sourceDatacenter=datacenter,
                    destinationName=target,
                    destinationDatacenter=datacenter,
                )
            common.wait_for_task(task)
        task = datacenter.vmFolder.RegisterVM_Task(
            path=pairs[0][1],
            name=name,
            asTemplate=False,
            pool=master.resourcePool,
        )
        common.wait_for_task(task)
        copy = common.find_vm(instance, name)
        if copy is None:
            raise ExportAborted("the copy was registered but cannot be found")
        wrong = [path for path in disk_paths(copy) if f"] {name}/" not in path]
        if wrong:
            raise ExportAborted(
                f"the copy would use disks outside its own folder: {wrong}"
            )
        return copy
    except BaseException:
        registered = common.find_vm(instance, name)
        if (
            registered is not None
        ):  # registered but not usable: Destroy removes its files too
            with contextlib.suppress(Exception):
                common.wait_for_task(registered.Destroy_Task())
        else:
            remove_folder(content, datacenter, folder)
        raise


def remove_folder(content: Any, datacenter: Any, folder: str) -> None:
    """Deletes a datastore folder; used only for the folder of a copy that did not get registered."""
    try:
        common.wait_for_task(
            content.fileManager.DeleteDatastoreFile_Task(
                name=folder, datacenter=datacenter
            )
        )
    except Exception as exc:  # noqa: BLE001 - cleanup must not hide the real error
        log(f"note: could not remove {folder}: {exc}")


def set_extra(vm: Any, options: dict[str, str]) -> None:
    from pyVmomi import vim

    spec = vim.vm.ConfigSpec(
        extraConfig=[vim.option.OptionValue(key=k, value=v) for k, v in options.items()]
    )
    common.wait_for_task(vm.ReconfigVM_Task(spec))


def set_nic_connected(vm: Any, connected: bool) -> None:
    from pyVmomi import vim

    changes = []
    for dev in vm.config.hardware.device:
        if isinstance(dev, vim.vm.device.VirtualEthernetCard):
            dev.connectable.startConnected = connected
            dev.connectable.connected = connected
            changes.append(
                vim.vm.device.VirtualDeviceSpec(operation="edit", device=dev)
            )
    common.wait_for_task(vm.ReconfigVM_Task(vim.vm.ConfigSpec(deviceChange=changes)))


def extra_value(vm: Any, key: str) -> str | None:
    for item in vm.config.extraConfig or []:
        if item.key == key:
            return item.value
    return None


def answer_copy_question(vm: Any) -> None:
    """ESXi asks 'moved or copied' at the first power-on of a copied VM; the answer is always 'copied'."""
    question = vm.runtime.question
    if question is None:
        return
    for choice in question.choice.choiceInfo:
        if "copied" in (choice.label or "").lower():
            vm.AnswerVM(question.id, choice.key)
            return


def convert_copy(copy: Any) -> None:
    """Boots the copy once (NIC disconnected) so the unit in it switches the network configuration to DHCP, then shuts it down."""
    set_extra(copy, {NETWORK_KEY: "dhcp", DONE_KEY: "", "uuid.action": "create"})
    set_nic_connected(copy, False)
    power_on(copy)
    try:

        def converted() -> bool:
            answer_copy_question(copy)
            return extra_value(copy, DONE_KEY) not in (None, "")

        wait_until(converted, CONVERT_TIMEOUT, "the copy to report the DHCP switch")
        result = extra_value(copy, DONE_KEY)
        if result != "ok":
            raise ExportAborted(
                f"the unit in the copy reported {result!r} instead of 'ok'"
            )
        log("the copy switched its network configuration to DHCP")
        shutdown_guest(copy)
    except BaseException:
        if str(copy.runtime.powerState) == "poweredOn":
            common.wait_for_task(copy.PowerOffVM_Task())  # the copy is disposable
        raise
    set_extra(copy, {NETWORK_KEY: "", DONE_KEY: ""})
    set_nic_connected(copy, True)


def destroy_copy(instance: Any, name: str, master: str) -> None:
    """Deletes the work copy - only if its name says it is one of ours."""
    if CLONE_INFIX not in name or name == master:
        raise ExportAborted(f"refusing to delete {name}: not a work copy")
    copy = common.find_vm(instance, name)
    if copy is None:
        return
    if str(copy.runtime.powerState) != "poweredOff":
        common.wait_for_task(copy.PowerOffVM_Task())
    common.wait_for_task(copy.Destroy_Task())


def leftover_copies(instance: Any, master: str) -> list[str]:
    from pyVmomi import vim

    content = instance.RetrieveContent()
    view = content.viewManager.CreateContainerView(
        content.rootFolder, [vim.VirtualMachine], True
    )
    try:
        return sorted(
            vm.name for vm in view.view if vm.name.startswith(master + CLONE_INFIX)
        )
    finally:
        view.Destroy()


# ---------- the run ----------


def make_store(args: argparse.Namespace) -> Any | None:
    """The store the options name: a folder on this machine, a folder reached over SSH, or none."""
    if args.store_ssh:
        if not args.store_dir:
            raise ExportAborted(
                "--store-ssh needs --store-dir (the path on that machine)"
            )
        return SshStore(
            args.store_dir,
            ssh_transport(
                args.store_ssh, args.ssh_key, getattr(args, "ssh_jump", None)
            ),
        )
    return LocalStore(Path(args.store_dir)) if args.store_dir else None


def publish_existing(args: argparse.Namespace) -> int:
    """Publishes the result of an earlier run (the .ova and GNS3_VM_Master.yml in --publish-from); needs no ESXi."""
    store = make_store(args)
    if store is None:
        raise ExportAborted(
            "--publish-from needs --store-dir (and --store-ssh for a remote one)"
        )
    folder = Path(args.publish_from)
    yml = folder / f"{EXPORT_NAME}.yml"
    entry = entry_in(yml, args.template_name)
    if entry is None:
        raise ExportAborted(f"{yml} has no entry for {args.template_name!r}")
    ova = folder / str(entry["file"])
    if not ova.is_file():
        raise ExportAborted(f"{ova} is missing")
    log(f"checking {ova.name}")
    if common.sha256_of(ova) != str(entry["id"]).lower():
        raise ExportAborted(f"{ova.name} does not match the id in its description")
    for note in publish(
        ova,
        yml.read_text(encoding="utf-8"),
        entry,
        store,
        args.template_name,
        args.keep,
    ):
        log(note)
    log(f"published as template {args.template_name!r}")
    return 0


def run(args: argparse.Namespace) -> int:
    common.password_from_env()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    store = make_store(args)
    if args.publish and store is None:
        raise ExportAborted("--publish needs --store-dir or --store-ssh")

    instance = common.connect(args.host, args.user, args.port)
    master = common.find_vm(instance, args.vm)
    if master is None:
        raise ExportAborted(f"no VM named {args.vm} on {args.host}")
    left = leftover_copies(instance, args.vm)
    if left:
        raise ExportAborted(
            f"work copies of an earlier run are still there: {left} (look at them, delete them, run again)"
        )
    was_on = str(master.runtime.powerState) == "poweredOn"

    if was_on and not args.skip_project_check:
        base = args.gns3_url or f"http://{master.guest.ipAddress}"
        projects = fetch_projects(base)
        if projects:
            raise ExportAborted(
                f"the master holds GNS3 projects {projects}; delete them first, they would end up in every deployed VM"
            )
        log("the master holds no GNS3 project")

    name = clone_name(args.vm, datetime.now())
    exporter.check_free_space(
        out, exporter.estimate_needed(int(master.summary.storage.committed))
    )
    log(f"shutting {args.vm} down" if was_on else f"{args.vm} is already off")
    copy = None
    try:
        try:
            if was_on:
                shutdown_guest(master)
            copy = copy_master(instance, master, name)
        finally:
            if was_on and str(master.runtime.powerState) == "poweredOff":
                power_on(master)
                log(f"{args.vm} is started again")
        convert_copy(copy)
        ova = exporter.export_vm(
            instance, copy, args.host, out, EXPORT_NAME, args.network_name
        )
    finally:
        if copy is not None and not args.keep_copy:
            destroy_copy(instance, name, args.vm)
            log("the work copy is deleted")

    sha256 = common.sha256_of(ova)
    final = ova.with_name(describe.store_file_name(ova.stem, sha256))
    ova.rename(final)
    previous = None
    if args.template_from:
        previous = entry_in(Path(args.template_from), args.template_name)
    elif store is not None:
        found = read_live_template(store, args.template_name)
        previous = found[1] if found else None
    entry = new_template_entry(
        previous,
        sha256,
        final.name,
        final.stat().st_size,
        name=args.template_name,
        cpu=int(master.config.hardware.numCPU),
        memory_gb=int(master.config.hardware.memoryMB) // 1024,
    )
    yml_text = describe.render_yaml(entry)
    (out / f"{EXPORT_NAME}.yml").write_text(yml_text, encoding="utf-8")
    log(f"wrote {final} ({final.stat().st_size} bytes) and {EXPORT_NAME}.yml")
    if args.publish:
        for note in publish(
            final, yml_text, entry, store, args.template_name, args.keep
        ):
            log(note)
        log(f"published as template {args.template_name!r}")
    else:
        log("not published (no --publish); the store is untouched")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export the GNS3 master VM as a DHCP template. The password is read from ESXI_PASSWORD only."
    )
    parser.add_argument("--host", help="ESXi host (address)")
    parser.add_argument("--port", type=int, default=443)
    parser.add_argument("--user", default="root")
    parser.add_argument("--vm", default="188-GNS3-Master-VM")
    parser.add_argument("--out", help="work folder for the .ova and .yml")
    parser.add_argument("--network-name", default="Network")
    parser.add_argument("--gns3-url", help="default: http://<the master's address>")
    parser.add_argument("--skip-project-check", action="store_true")
    parser.add_argument("--template-name", default=DEFAULT_TEMPLATE_NAME)
    parser.add_argument(
        "--template-from",
        help="a .yml whose entry for the template name is carried over (default: the live one in --store-dir)",
    )
    parser.add_argument(
        "--store-dir",
        help="the template store: a folder (on --store-ssh's machine if that is given)",
    )
    parser.add_argument(
        "--store-ssh", help="user@host of the machine that has the share mounted"
    )
    parser.add_argument("--ssh-key", help="private key for --store-ssh")
    parser.add_argument("--ssh-jump", help="jump host for --store-ssh (ssh -J)")
    parser.add_argument(
        "--publish-from",
        metavar="DIR",
        help="publish the result of an earlier run in DIR (no ESXi needed) and stop",
    )
    parser.add_argument("--publish", action="store_true", help="put it into the store")
    parser.add_argument("--keep", type=int, default=3, help="archived versions to keep")
    parser.add_argument(
        "--keep-copy", action="store_true", help="do not delete the work copy"
    )
    args = parser.parse_args(argv)
    if not args.publish_from and not (args.host and args.out):
        parser.error("--host and --out are needed (unless --publish-from is given)")
    try:
        if args.publish_from:
            return publish_existing(args)
        return run(args)
    except (ExportAborted, RuntimeError, OSError, ValueError) as exc:
        print(f"aborted: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
