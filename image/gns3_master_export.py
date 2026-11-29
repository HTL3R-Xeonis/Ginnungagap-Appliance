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
import shutil
import sys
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


def entry_in(path: Path, name: str) -> dict[str, Any] | None:
    """The entry for template `name` in the description file `path`; None if there is none or the file is not readable."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return None
    for entry in data.get("templates", []) if isinstance(data, dict) else []:
        if isinstance(entry, dict) and entry.get("name") == name:
            return entry
    return None


def read_live_template(folder: Path, name: str) -> tuple[Path, dict[str, Any]] | None:
    """The .yml directly in `folder` that describes template `name`, with its entry; None if there is none."""
    for path in sorted(folder.glob("*.yml")):
        entry = entry_in(path, name)
        if entry is not None:
            return path, entry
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


def copy_verified(source: Path, target: Path, expected_sha256: str) -> None:
    """Copies source to a temporary name next to target, checks the hash, then renames it into place."""
    part = target.with_name(f".{target.name}.part")
    try:
        with source.open("rb") as src, part.open("wb") as dst:
            shutil.copyfileobj(src, dst, COPY_CHUNK)
        if common.sha256_of(part) != expected_sha256.lower():
            raise ExportAborted(
                f"the copy {target.name} does not match the source (SHA-256)"
            )
        os.replace(part, target)
    finally:
        part.unlink(missing_ok=True)


def archive_current(folder: Path, name: str) -> list[str]:
    """
    Moves the live version of template `name` (its .ova and .yml) into folder/archive. The .yml gets the ending .yml.disabled: the
    collector reads every .yml below the share, an archived description would list the old version a second time.
    """
    found = read_live_template(folder, name)
    if found is None:
        return []
    yml, entry = found
    archive = folder / ARCHIVE_FOLDER
    archive.mkdir(exist_ok=True)
    moved = []
    ova = folder / str(entry.get("file", ""))
    if ova.is_file():
        os.replace(ova, archive / ova.name)
        moved.append(ova.name)
    os.replace(
        yml, archive / (Path(str(entry.get("file", yml.stem))).stem + DISABLED_SUFFIX)
    )
    moved.append(yml.name)
    return moved


def prune_archive(folder: Path, keep: int) -> list[str]:
    """
    Deletes the oldest archived versions this script made (GNS3_VM_Master_*.ova and their description), keeping the newest
    `keep`. Files it did not make (the first GNS3 VM, anything else) are never touched.
    """
    archive = folder / ARCHIVE_FOLDER
    if not archive.is_dir():
        return []
    ours = sorted(
        archive.glob(f"{EXPORT_NAME}_*.ova"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    removed = []
    for old in ours[keep:]:
        old.unlink()
        (archive / (old.stem + DISABLED_SUFFIX)).unlink(missing_ok=True)
        removed.append(old.name)
    return removed


def publish(
    ova: Path,
    yml_text: str,
    entry: dict[str, Any],
    store_dir: Path,
    name: str,
    keep: int,
) -> list[str]:
    """
    Puts the new version into store_dir/GNS3: the .ova under a temporary name first (checked, then renamed), then the old
    version into the archive, the description last (it is what makes the template appear). Returns what was moved/removed.
    """
    folder = store_dir / STORE_FOLDER
    folder.mkdir(exist_ok=True)
    final_ova = folder / str(entry["file"])
    copy_verified(ova, final_ova, str(entry["id"]))
    notes = [f"archived {item}" for item in archive_current(folder, name)]
    description = folder / f"{EXPORT_NAME}.yml"
    temporary = folder / f".{description.name}.part"
    temporary.write_text(yml_text, encoding="utf-8")
    os.replace(temporary, description)
    notes += [f"removed {item}" for item in prune_archive(folder, keep)]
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


def run(args: argparse.Namespace) -> int:
    common.password_from_env()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    store = Path(args.store_dir) if args.store_dir else None
    if args.publish and store is None:
        raise ExportAborted("--publish needs --store-dir")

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
        found = read_live_template(store / STORE_FOLDER, args.template_name)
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
    parser.add_argument("--host", required=True, help="ESXi host (address)")
    parser.add_argument("--port", type=int, default=443)
    parser.add_argument("--user", default="root")
    parser.add_argument("--vm", default="188-GNS3-Master-VM")
    parser.add_argument(
        "--out", required=True, help="work folder for the .ova and .yml"
    )
    parser.add_argument("--network-name", default="Network")
    parser.add_argument("--gns3-url", help="default: http://<the master's address>")
    parser.add_argument("--skip-project-check", action="store_true")
    parser.add_argument("--template-name", default=DEFAULT_TEMPLATE_NAME)
    parser.add_argument(
        "--template-from",
        help="a .yml whose entry for the template name is carried over (default: the live one in --store-dir)",
    )
    parser.add_argument("--store-dir", help="the template store (the share's mount)")
    parser.add_argument("--publish", action="store_true", help="put it into the store")
    parser.add_argument("--keep", type=int, default=3, help="archived versions to keep")
    parser.add_argument(
        "--keep-copy", action="store_true", help="do not delete the work copy"
    )
    args = parser.parse_args(argv)
    try:
        return run(args)
    except (ExportAborted, RuntimeError, OSError, ValueError) as exc:
        print(f"aborted: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
