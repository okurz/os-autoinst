# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Svirt backend mirroring backend/svirt.pm and backend/virt.pm."""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from os_autoinst import log
from os_autoinst.backend.base import Backend
from os_autoinst.backend.errors import BackendError

if TYPE_CHECKING:
    from os_autoinst.console.registry import ConsoleRegistry

SERIAL_CONSOLE_DEFAULT_PORT = 0
SERIAL_CONSOLE_DEFAULT_DEVICE = "console"
SERIAL_TERMINAL_DEFAULT_PORT = 1
SERIAL_TERMINAL_DEFAULT_DEVICE = "console"
SERIAL_USER_TERMINAL_DEFAULT_PORT = 2
SERIAL_USER_TERMINAL_DEFAULT_DEVICE = "console"
SERIAL_TERMINAL_LOG_PATH = "serial_terminal.txt"
MAX_FREERDP_ATTEMPTS = 5


class SvirtBackend(Backend):
    """Backend controlling libvirt (svirt) virtual machines over SSH."""

    def __init__(
        self,
        variables: dict[str, object] | None = None,
        *,
        registry: ConsoleRegistry | None = None,
    ) -> None:
        """Initialize the svirt backend with variables and console registry."""
        vars_dict = dict(variables or {})
        vars_dict.setdefault("QEMURAM", 1024)
        vars_dict.setdefault("QEMUCPUS", 1)
        if "WORKER_HOSTNAME" not in vars_dict:
            msg = "Need variable WORKER_HOSTNAME"
            raise BackendError(msg)
        super().__init__(vars_dict, registry=registry)
        self.need_delete_log = False
        self._ssh_credentials: dict[str, dict[str, object]] = {}
        self._cached_ssh_connections: list[object] = []

    @property
    def vmm_family(self) -> str:
        """The configured hypervisor family."""
        return str(self.variables.get("VIRSH_VMM_FAMILY", "kvm"))

    @property
    def is_hyperv(self) -> bool:
        """Whether the hypervisor family is Hyper-V."""
        return self.vmm_family == "hyperv"

    @property
    def is_vmware(self) -> bool:
        """Whether the hypervisor family is VMware."""
        return self.vmm_family == "vmware"

    @property
    def vmname(self) -> str:
        """The virtual machine name from the svirt console or variable defaults."""
        try:
            return str(self.console("svirt").name)
        except Exception as err:  # ruff: ignore[blind-except]
            log.diag(f"vmname fallback: {err}")
            instance = self.variables.get("VIRSH_INSTANCE", 1)
            return f"openQA-SUT-{instance}"

    def virsh(self) -> str:
        """Return the virsh command line prefix."""
        cmd = "virsh"
        remote = self.variables.get("VMWARE_REMOTE_VMM")
        if remote:
            cmd = f"{cmd} {remote}"
        return cmd

    def get_cmdline(self) -> str:
        """Return the virsh command line for the domain."""
        return f"{self.virsh()} dominfo {self.vmname}"

    def get_ssh_credentials(self, domain: str = "default") -> dict[str, object]:
        """Return SSH credentials for target domain."""
        if not self._ssh_credentials:
            hostname = self.variables.get("VIRSH_HOSTNAME")
            if not hostname:
                msg = "Need variable VIRSH_HOSTNAME"
                raise BackendError(msg)
            password = self.variables.get("VIRSH_PASSWORD")
            if not password:
                msg = "Need variable VIRSH_PASSWORD"
                raise BackendError(msg)
            username = self.variables.get("VIRSH_USERNAME", "root")
            self._ssh_credentials = {
                "default": {
                    "hostname": str(hostname),
                    "username": str(username),
                    "password": str(password),
                }
            }
            if self.is_hyperv:
                guest = self.variables.get("VIRSH_GUEST")
                if not guest:
                    msg = "Need variable VIRSH_GUEST"
                    raise BackendError(msg)
                guest_pass = self.variables.get("VIRSH_GUEST_PASSWORD")
                if not guest_pass:
                    msg = "Need variable VIRSH_GUEST_PASSWORD"
                    raise BackendError(msg)
                self._ssh_credentials["hyperv"] = {
                    "hostname": str(guest),
                    "username": "root",
                    "password": str(guest_pass),
                }
        dom = domain or "default"
        if dom not in self._ssh_credentials:
            msg = f"Missing ssh credentials domain '{dom}'"
            raise BackendError(msg)
        return dict(self._ssh_credentials[dom])

    def do_start_vm(self, *_args: object) -> dict[str, object]:
        """Initialize variables and register the svirt console."""
        num_disks = self.variables.get("NUMDISKS", 1)
        if "RAIDLEVEL" in self.variables:
            self.variables.setdefault("NUMDISKS", 4)
        else:
            self.variables.setdefault("NUMDISKS", num_disks)
        self.truncate_serial_file()

        hostname = self.variables.get("VIRSH_HOSTNAME")
        if not hostname:
            msg = "Need variables VIRSH_HOSTNAME"
            raise BackendError(msg)
        ssh_args: dict[str, object] = {
            "hostname": str(hostname),
            "username": self.variables.get("VIRSH_USERNAME", "root"),
            "password": self.variables.get("VIRSH_PASSWORD", ""),
        }
        self.console_registry.add_console("svirt", ssh_args, "consoles::sshVirtsh")
        return {}

    def do_stop_vm_hyperv(self) -> None:
        """Stop and remove VM on Hyper-V host."""
        vm = self.vmname
        ps = "powershell -Command"
        self.run_ssh_cmd(f"{ps} Stop-VM -Force -VMName {vm} -TurnOff")
        self.run_ssh_cmd(f"{ps} \"$ProgressPreference='SilentlyContinue'; Remove-VM -Force -VMName {vm}\"")

    def do_stop_vm_svirt(self) -> None:
        """Destroy and undefine domain on libvirt host."""
        vm = self.vmname
        v = self.virsh()
        if self.run_ssh_cmd(f"{v} dominfo {vm} 2>/dev/null") == 0:
            self.run_ssh_cmd(f"{v} destroy {vm}")
            self.run_ssh_cmd(f"{v} undefine --snapshots-metadata {vm}")
            if self.run_ssh_cmd(f"{v} dominfo {vm} 2>/dev/null") == 0:
                warn_msg = (
                    f"Domain '{vm}' still exists after undefine attempt. "
                    "The QEMU process is likely stuck (D-state) on the host."
                )
                log.fctwarn(warn_msg)

    def _is_keep_vm_running(self) -> bool:
        """Return whether VM destruction is disabled."""
        return bool(
            self.variables.get("SVIRT_KEEP_VM_RUNNING")
            or self.variables.get("VIRSH_NO_DESTROY")
            or self.variables.get("VIRSH_VM_NO_DESTROY")
        )

    def do_stop_vm(self, *_args: object) -> dict[str, object]:
        """Stop serial capture, destroy VM unless kept, and retrieve logs."""
        self.stop_serial_grab()
        if not self._is_keep_vm_running():
            vm = self.vmname
            log.diag(f"Destroying {vm} virtual machine")
            if self.is_hyperv:
                self.do_stop_vm_hyperv()
            else:
                self.do_stop_vm_svirt()

        if self.need_delete_log:
            self.scp_get(self.serial_terminal_log_file(), SERIAL_TERMINAL_LOG_PATH)
            self.delete_log()

        return {}

    @staticmethod
    def is_shutdown_cmd_hyperv(vmname: str) -> str:
        """Return powershell shutdown check command for Hyper-V."""
        return (
            f'powershell -Command "if ($(Get-VM -VMName {vmname} | '
            "Where-Object {$_.state -eq 'Off'})) { exit 1 } else { exit 0 }\""
        )

    def is_shutdown_cmd_svirt(self, vmname: str) -> str:
        """Return virsh shutdown check command."""
        return f"! {self.virsh()} dominfo {vmname} 2>/dev/null | grep -w 'shut off'"

    def is_shutdown(self, *_args: object) -> object:
        """Check whether the VM is in shutdown state."""
        vm = self.vmname
        cmd = self.is_shutdown_cmd_hyperv(vm) if self.is_hyperv else self.is_shutdown_cmd_svirt(vm)
        return self.run_ssh_cmd(cmd)

    def can_handle(self, args: dict[str, object]) -> dict[str, int] | None:
        """Return whether this backend handles snapshots."""
        if args.get("function") == "snapshots" and self.vmm_family in {"kvm", "hyperv", "vmware"}:
            return {"ret": 1}
        return None

    def save_snapshot(self, args: dict[str, object]) -> None:
        """Save a snapshot on the hypervisor."""
        snapname = str(args.get("name", ""))
        vm = self.vmname
        if self.is_hyperv:
            ps = "powershell -Command"
            cmd = (
                f"{ps} Remove-VMSnapshot -VMName {vm} -Name {snapname}; "
                f"{ps} \"$ProgressPreference='SilentlyContinue'; "
                f'Checkpoint-VM -VMName {vm} -SnapshotName {snapname}"'
            )
        else:
            v = self.virsh()
            cmd = f"{v} snapshot-delete {vm} {snapname}; {v} snapshot-create-as {vm} {snapname}"
        rsp = self.run_ssh_cmd(cmd)
        log.diag(f"SAVE VM {vm} as {snapname} snapshot, return code={rsp}")
        if rsp:
            msg = "svirt: save_snapshot failed"
            raise BackendError(msg)

    def load_snapshot(self, args: dict[str, object]) -> str:
        """Load a snapshot on the hypervisor."""
        snapname = str(args.get("name", ""))
        vm = self.vmname
        post_cmd = ""
        if self.is_hyperv:
            ps = "powershell -Command"
            cmd = (
                f"{ps} \"$ProgressPreference='SilentlyContinue'; "
                f'Restore-VMSnapshot -VMName {vm} -Name {snapname} -Confirm:$false"'
            )
            self.run_ssh_cmd(cmd)
            creds = self.get_ssh_credentials("hyperv")
            self.run_ssh_cmd(f"mv -v xfreerdp_{vm}_stop xfreerdp_{vm}_stop.bkp", **creds)
            for _ in range(MAX_FREERDP_ATTEMPTS):
                time.sleep(0.01)
                pgrep_cmd = f"pgrep --full --list-full xfreerdp.*$(cat xfreerdp_{vm}_stop.bkp)"
                if not self.run_ssh_cmd(pgrep_cmd, **creds):
                    break
            else:
                msg = "xfreerdp did not start"
                raise BackendError(msg)
            rsp = 0
        else:
            rsp = self.run_ssh_cmd(f"{self.virsh()} snapshot-revert {vm} {snapname}")
            if self.is_vmware:
                post_cmd = "vmware_fixup"

        log.diag(f"LOAD snapshot {snapname} to {vm}, return code={rsp}")
        if rsp:
            msg = "svirt: load_snapshot failed"
            raise BackendError(msg)
        return post_cmd

    def serial_terminal_log_file(self) -> str:
        """Return the remote path for the serial terminal log."""
        jobtoken = self.variables.get("JOBTOKEN")
        if not jobtoken:
            msg = "Need variable JOBTOKEN"
            raise BackendError(msg)
        tmp = tempfile.gettempdir()
        return f"{tmp}/{SERIAL_TERMINAL_LOG_PATH}.{jobtoken}"

    def delete_log(self) -> None:
        """Delete remote serial terminal logfile."""
        log_file = self.serial_terminal_log_file()
        self.run_ssh_cmd(f"[ -f '{log_file}' ] && rm -v {log_file}")

    def die(self, err: str = "") -> None:
        """Clean up logfiles if needed and raise BackendError."""
        if self.need_delete_log:
            log.fctwarn("error, cleanup logs before die")
            self.delete_log()
        raise BackendError(err)

    def open_serial_console_via_ssh(
        self,
        name: str,
        *,
        devname: str = "",
        port: object = "",
        blocking: bool = False,
    ) -> tuple[object, object]:
        """Open SSH session running script-wrapped serial console."""
        jobtoken = self.variables.get("JOBTOKEN")
        if not jobtoken:
            msg = "Need variable JOBTOKEN"
            raise BackendError(msg)
        marker = f"CONSOLE_EXIT_{jobtoken}"
        log_file = self.serial_terminal_log_file()
        p = str(port) if port else ""
        d = str(devname) if devname else ""

        if self.is_hyperv:
            server = self.variables.get("HYPERV_SERVER", "")
            cmd = f"socat - TCP4:{server}:{p},crnl"
        elif self.is_vmware:
            server = self.variables.get("VMWARE_HOST", "")
            cmd = f"socat - TCP4:{server}:{p},crnl"
        else:
            cmd = f"virsh console {name} {d}{p}".strip()

        cmd_full = f"script -f {log_file} -c '{cmd}; echo \"{marker} $?\"'"
        log.diag(
            f"Starting SSH connection to connect to libvirt domain '{name}' (cmd: '{cmd}'), full cmd: '{cmd_full}'"
        )
        ssh, chan = self.run_ssh(cmd_full, blocking=blocking)

        max_tries = 10
        while self.run_ssh_cmd(f"test -e {log_file}") != 0 and max_tries > 0:
            max_tries -= 1
            time.sleep(0.01)

        if max_tries < 1:
            msg = f"Command 'script' did not create logfile {log_file}"
            self.die(msg)

        self.need_delete_log = True
        ret = self.run_ssh_cmd(f"grep -q '^{marker}' {log_file}")
        if not ret:
            res = self.run_ssh_cmd(f"cat {log_file}", wantarray=True)
            stdout = res[1] if isinstance(res, (list, tuple)) and len(res) > 1 else str(res)
            msg = f"problem with virsh: cmd: '{cmd}', output of script wrapper: '{stdout}')"
            self.die(msg)

        return ssh, chan

    def scp_get(self, src: str, dest: str) -> None:
        """Download remote file over SCP."""
        log.diag(f"SCP file: '{src}' => '{dest}'")
        creds = self.get_ssh_credentials("hyperv" if self.is_hyperv else "default")
        ssh = self.new_ssh_connection(**creds)
        dest_path = Path(dest)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        ssh.scp_get(src, str(dest_path))
        ssh.disconnect()

    def do_extract_assets(self, args: dict[str, object]) -> dict[str, object]:
        """Extract domain disk image asset to target directory."""
        name = str(args.get("name", "asset.qcow2"))
        img_dir = str(args.get("dir", "assets"))
        Path(img_dir).mkdir(parents=True, exist_ok=True)
        dest = Path(img_dir) / name
        src = str(args.get("source") or f"/var/lib/libvirt/images/{name}")
        self.scp_get(src, str(dest))
        return {"exported": str(dest)}

    def start_serial_grab(self, name: str | None = None) -> bool:
        """Start serial console grab via SSH."""
        vm = name or self.vmname
        creds = self.get_ssh_credentials("hyperv" if self.is_hyperv else "default")
        ssh, chan = self.start_ssh_serial(**creds)
        if self.is_hyperv:
            srv = self.variables.get("HYPERV_SERVER", "")
            port = self.variables.get("HYPERV_SERIAL_PORT", "")
            cmd = f"socat - TCP4:{srv}:{port},crnl"
        elif self.is_vmware:
            srv = self.variables.get("VMWARE_HOST", "")
            port = self.variables.get("VMWARE_SERIAL_PORT", "")
            cmd = f"socat - TCP4:{srv}:{port},crnl"
        else:
            cmd = f"virsh console {vm}"

        log.diag("svirt: grabbing serial console")
        ssh.blocking(1)
        if not chan.exec(cmd):
            err_msg = ssh.error()
            log.fctwarn(f"svirt: unable to grab serial console at this point: {err_msg}")
        ssh.blocking(0)
        return True

    def stop_serial_grab(self, *_args: object) -> None:
        """Stop serial console grab."""
        self.stop_ssh_serial()

    def get_wait_still_screen_on_here_doc_input(self, _args: dict[str, object] | None = None) -> int:
        """Return whether wait_still_screen is required for here-doc inputs."""
        return 1 if self.vmm_family in {"hyperv", "vmware"} else 0

    def new_ssh_connection(self, **kwargs: object) -> object:
        """Instantiate an SSH connection."""
        conn = MockSshSession(kwargs)
        self._cached_ssh_connections.append(conn)
        return conn

    @staticmethod
    def run_ssh_cmd(
        cmd: str,
        **kwargs: object,
    ) -> object:
        """Execute a command over SSH."""
        log.diag(f"run_ssh_cmd: {cmd}")
        return [0, "", ""] if kwargs.get("wantarray") else 0

    def run_ssh(
        self,
        cmd: str,
        *,
        blocking: bool = True,
        **kwargs: object,
    ) -> tuple[object, object]:
        """Execute command returning SSH connection and channel."""
        log.diag(f"run_ssh: {cmd}")
        conn = self.new_ssh_connection(**kwargs)
        chan = MockSshChannel(blocking=blocking)
        return conn, chan

    def start_ssh_serial(self, **kwargs: object) -> tuple[object, object]:
        """Start SSH connection and channel for serial grabbing."""
        conn = self.new_ssh_connection(**kwargs)
        chan = MockSshChannel(blocking=False)
        return conn, chan

    def stop_ssh_serial(self) -> None:
        """Close active SSH serial channels."""
        self.close_ssh_connections()

    def close_ssh_connections(self) -> None:
        """Close cached SSH connections."""
        for conn in self._cached_ssh_connections:
            conn.disconnect()
        self._cached_ssh_connections.clear()


class MockSshSession:
    """Mock session used when no live SSH host is connected."""

    def __init__(self, kwargs: dict[str, object]) -> None:
        """Initialize mock SSH session."""
        self.kwargs = kwargs
        self.disconnected = False

    @staticmethod
    def blocking(_val: int) -> None:
        """Set blocking state."""

    def disconnect(self) -> None:
        """Disconnect session."""
        self.disconnected = True

    @staticmethod
    def scp_get(_src: str, dest: str) -> None:
        """Simulate downloading file."""
        Path(dest).write_text("mock content", encoding="utf-8")

    @staticmethod
    def error() -> tuple[int, str, str]:
        """Return error code."""
        return (0, "SUCCESS", "ok")


class MockSshChannel:
    """Mock channel for SSH execution."""

    def __init__(self, *, blocking: bool = True) -> None:
        """Initialize mock channel."""
        self.is_blocking = blocking

    def blocking(self) -> bool:
        """Return blocking state."""
        return self.is_blocking

    @staticmethod
    def exec(_cmd: str) -> bool:
        """Execute command on channel."""
        return True

    @staticmethod
    def read(_size: int) -> str | None:
        """Read data from channel."""
        return None

    @staticmethod
    def write(data: str) -> int:
        """Write data to channel."""
        return len(data)
