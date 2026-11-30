# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Svirt backend mirroring backend/svirt.pm and backend/virt.pm."""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, override

import paramiko

from os_autoinst import log
from os_autoinst.backend.base import Backend
from os_autoinst.backend.errors import BackendError

if TYPE_CHECKING:
    from os_autoinst.console.registry import ConsoleRegistry

DEFAULT_SSH_PORT = 22
MASKED_ARG_VALUE = "SECRET"
SSH_CONNECT_RETRY = 5
SSH_CONNECT_RETRY_INTERVAL = 10
SSH_COMMAND_TIMEOUT_S = 300
SSH_READ_BUFFER_SIZE = 4096
SERIAL_CONSOLE_DEFAULT_PORT = 0
SERIAL_CONSOLE_DEFAULT_DEVICE = "console"
SERIAL_TERMINAL_DEFAULT_PORT = 1
SERIAL_TERMINAL_DEFAULT_DEVICE = "console"
SERIAL_USER_TERMINAL_DEFAULT_PORT = 2
SERIAL_USER_TERMINAL_DEFAULT_DEVICE = "console"
SERIAL_TERMINAL_LOG_PATH = "serial_terminal.txt"
MAX_FREERDP_ATTEMPTS = 5
FREERDP_START_WAIT_S = 10


class SvirtBackend(Backend):
    """Backend controlling libvirt (svirt) virtual machines over SSH."""

    def __init__(
        self,
        variables: dict[str, object] | None = None,
        *,
        registry: ConsoleRegistry | None = None,
    ) -> None:
        """Initialize the svirt backend with variables and console registry."""
        vars_dict = variables if variables is not None else {}
        if "WORKER_HOSTNAME" not in vars_dict:
            msg = "Need variable WORKER_HOSTNAME"
            raise BackendError(msg)
        super().__init__(vars_dict, registry=registry)
        self.need_delete_log = False
        self._ssh_credentials: dict[str, dict[str, object]] = {}
        self._cached_ssh_connections: dict[str, SshSession] = {}
        self._serial_ssh: SshSession | None = None
        self._serial_channel: SshChannel | None = None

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
        return bool(self.variables.get("SVIRT_KEEP_VM_RUNNING"))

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
                time.sleep(FREERDP_START_WAIT_S)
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
            cmd = f"virsh console {name} {d}{p}"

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
        if not ssh.scp_get(src, str(dest_path)):
            msg = "SCP failed"
            raise BackendError(msg)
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

    def start_serial_grab(self, name: str | None = None) -> bool | None:
        """Start serial console grab via SSH, returning None when the grab fails."""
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
            _code, _name, text = ssh.error()
            log.fctwarn(f"svirt: unable to grab serial console at this point: {text or 'unknown SSH error'}")
            ssh.blocking(0)
            return None
        ssh.blocking(0)
        return True

    def stop_serial_grab(self, *_args: object) -> None:
        """Stop serial console grab."""
        self.stop_ssh_serial()

    def get_wait_still_screen_on_here_doc_input(self, _args: dict[str, object] | None = None) -> int:
        """Return whether wait_still_screen is required for here-doc inputs."""
        return 1 if self.vmm_family in {"hyperv", "vmware"} else 0

    @staticmethod
    def hide_password(args: dict[str, object]) -> dict[str, object]:
        """Return connection arguments with the password masked."""
        hidden = dict(args)
        if hidden.get("password"):
            hidden["password"] = MASKED_ARG_VALUE
        return hidden

    def new_ssh_connection(self, **kwargs: object) -> SshSession:
        """Return a cached or freshly established SSH connection."""
        log.diag(f"new_ssh_connection: {self.hide_password(kwargs)}")
        args = dict(self.get_ssh_credentials())
        args.update({key: value for key, value in kwargs.items() if value is not None})
        args.setdefault("username", "root")
        args.setdefault("port", DEFAULT_SSH_PORT)
        keep_open = bool(args.pop("keep_open", False))
        key = ",".join(f"{name}={args[name]}" for name in ("hostname", "username", "port"))
        if keep_open:
            cached = self._cached_ssh_connections.get(key)
            if cached is not None:
                probe = cached.channel()
                if probe is not None:
                    probe.close()
                    log.diag(f"Using existing SSH connection (key:{key})")
                    return cached
                log.diag(f"Closing broken SSH connection (key:{key})")
                cached.disconnect()
                del self._cached_ssh_connections[key]
        session = SshSession(
            str(args["hostname"]),
            username=str(args["username"]),
            password=None if args.get("password") is None else str(args["password"]),
            port=int(str(args["port"])),
            use_ssh_agent=bool(args.get("use_ssh_agent")),
        )
        if keep_open:
            self._cached_ssh_connections[key] = session
        return session

    def run_ssh_cmd(
        self,
        cmd: str,
        *,
        wantarray: bool = False,
        keep_open: bool = True,
        timeout: float | None = None,
        **kwargs: object,
    ) -> object:
        """Execute cmd over SSH and return its exit code or code, stdout and stderr."""
        log.diag(f"run_ssh_cmd: {cmd} {self.hide_password(kwargs)}")
        ssh, chan = self.run_ssh(cmd, keep_open=keep_open, **kwargs)
        chan.send_eof()
        chan.set_timeout(timeout if timeout is not None else SSH_COMMAND_TIMEOUT_S)
        stdout, stderr = self._read_ssh_output(cmd, chan)
        ret = chan.exit_status()
        if stdout:
            log.diag(f"[run_ssh_cmd({cmd})] stdout:\n{stdout}")
        if stderr:
            log.diag(f"[run_ssh_cmd({cmd})] stderr:\n{stderr}")
        log.diag(f"[run_ssh_cmd({cmd})] exit-code: {ret}")
        chan.close()
        if not keep_open:
            ssh.disconnect()
        return (ret, stdout, stderr) if wantarray else ret

    @staticmethod
    def _read_ssh_output(cmd: str, chan: SshChannel) -> tuple[str, str]:
        """Read stdout and stderr of a running command until the channel ends."""
        stdout = ""
        stderr = ""
        while not chan.eof():
            pending = chan.read2()
            if pending is not None:
                stdout += pending[0]
                stderr += pending[1]
                continue
            chunk = chan.read(SSH_READ_BUFFER_SIZE)
            if chunk is None:
                chan.close()
                msg = f"Time out waiting for data (LIBSSH2_ERROR_TIMEOUT) on '{cmd}'"
                raise SshConnectionError(msg)
            stdout += chunk
        return stdout, stderr

    def run_ssh(
        self,
        cmd: str,
        *,
        blocking: bool = True,
        **kwargs: object,
    ) -> tuple[SshSession, SshChannel]:
        """Execute cmd over SSH and return the connection and its channel."""
        log.diag(f"run_ssh: {cmd} {self.hide_password(kwargs)}")
        ssh = self.new_ssh_connection(**kwargs)
        chan = ssh.channel()
        if chan is None:
            msg = f'Unable to create SSH channel for executing "{cmd}"'
            ssh.die_with_error(msg)
        if not chan.exec(cmd):
            msg = f'Unable to execute "{cmd}"'
            ssh.die_with_error(msg)
        ssh.blocking(blocking)
        return ssh, chan

    def start_ssh_serial(self, **kwargs: object) -> tuple[SshSession, SshChannel]:
        """Open a non-blocking SSH channel for grabbing the serial console."""
        self.stop_ssh_serial()
        ssh = self.new_ssh_connection(**kwargs)
        chan = ssh.channel()
        if chan is None:
            ssh.die_with_error("Unable to establish SSH channel for serial console")
        chan.request_pty()
        ssh.blocking(0)
        self._serial_ssh = ssh
        self._serial_channel = chan
        return ssh, chan

    def stop_ssh_serial(self) -> None:
        """Close the active SSH serial connection."""
        ssh = self._serial_ssh
        if ssh is None:
            return
        log.diag("Closing SSH serial connection")
        ssh.disconnect()
        self._serial_channel = None
        self._serial_ssh = None

    def close_ssh_connections(self) -> None:
        """Close and forget every kept-open SSH connection."""
        for key, conn in self._cached_ssh_connections.items():
            log.diag(f"SSH disconnect {key}")
            conn.disconnect()
        self._cached_ssh_connections.clear()


class SshConnectionError(BackendError):
    """Raised when an SSH connection or channel cannot be used."""


class _AcceptUnknownHostKeys(paramiko.MissingHostKeyPolicy):
    """Accept unknown host keys, matching Net::SSH2's behaviour without known-hosts state."""

    @override
    def missing_host_key(self, _client: object, _hostname: str, _key: object) -> None:
        """Accept the host key instead of raising."""


class SshChannel:
    """SSH channel exposing the Net::SSH2 operations the ported code uses."""

    def __init__(self, channel: paramiko.Channel, owner: SshSession | None = None) -> None:
        """Wrap one open paramiko channel, optionally owned by a session."""
        self._channel = channel
        self._owner = owner

    def blocking(self) -> bool:
        """Return whether reads block."""
        return self._channel.gettimeout() is None

    def set_timeout(self, timeout: float | None) -> None:
        """Set the read timeout in seconds, None for blocking reads."""
        self._channel.settimeout(timeout)

    def request_pty(self) -> None:
        """Request a pseudo terminal for the next command."""
        self._channel.get_pty()

    def exec(self, cmd: str) -> bool:
        """Start cmd, returning whether the request was accepted."""
        try:
            self._channel.exec_command(cmd)
        except (OSError, paramiko.SSHException):
            return False
        return True

    def write(self, data: str) -> int:
        """Send data and return the number of bytes accepted."""
        return self._channel.send(data.encode("utf-8"))

    def read(self, size: int) -> str | None:
        """Read up to size bytes, returning None on timeout or a dead channel."""
        try:
            data = self._channel.recv(size)
        except TimeoutError:
            return None
        except (EOFError, OSError):
            self.forget()
            return None
        return data.decode("utf-8", errors="replace")

    def read2(self) -> tuple[str, str] | None:
        """Return pending stdout and stderr, or None when nothing is pending."""
        stdout = ""
        stderr = ""
        while self._channel.recv_ready():
            stdout += self._channel.recv(SSH_READ_BUFFER_SIZE).decode("utf-8", errors="replace")
        while self._channel.recv_stderr_ready():
            stderr += self._channel.recv_stderr(SSH_READ_BUFFER_SIZE).decode("utf-8", errors="replace")
        if stdout or stderr:
            return stdout, stderr
        return None

    def eof(self) -> bool:
        """Return whether the remote side closed the channel."""
        return self._channel.eof

    def exit_status(self) -> int:
        """Wait for and return the command exit status."""
        return self._channel.recv_exit_status()

    def send_eof(self) -> None:
        """Close the write direction of the channel."""
        self._channel.shutdown_write()

    def forget(self) -> None:
        """Drop this channel from its owning session."""
        if self._owner is not None:
            self._owner.forget_channel(self)

    def close(self) -> None:
        """Close the channel and drop it from its owning session."""
        self._channel.close()
        self.forget()


class SshSession:
    """SSH connection to a hypervisor host with the Net::SSH2 surface in use."""

    def __init__(
        self,
        hostname: str,
        *,
        username: str = "root",
        password: str | None = None,
        port: int = DEFAULT_SSH_PORT,
        use_ssh_agent: bool = False,
    ) -> None:
        """Connect with a password or the ssh agent, retrying like the Perl backend."""
        self._client = self._connect(hostname, username, password, port, use_ssh_agent=use_ssh_agent)
        self._channels: list[SshChannel] = []
        self._blocking = True
        self._error: tuple[int, str, str] = (0, "", "")

    @staticmethod
    def _connect(
        hostname: str,
        username: str,
        password: str | None,
        port: int,
        *,
        use_ssh_agent: bool = False,
    ) -> paramiko.SSHClient:
        """Connect and authenticate, retrying while the guest may still be booting."""
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(_AcceptUnknownHostKeys())
        pretty = f"{username}@{hostname}:{port}"
        for remaining in range(SSH_CONNECT_RETRY, 0, -1):
            try:
                client.connect(
                    hostname,
                    port=port,
                    username=username,
                    password=password,
                    timeout=SSH_COMMAND_TIMEOUT_S,
                    allow_agent=use_ssh_agent,
                    look_for_keys=use_ssh_agent,
                )
            except (OSError, paramiko.SSHException) as err:
                log.diag(
                    f"Could not connect to {pretty}: {err}. "
                    f"Retrying up to {remaining - 1} more times after sleeping {SSH_CONNECT_RETRY_INTERVAL}s"
                )
                time.sleep(SSH_CONNECT_RETRY_INTERVAL)
                continue
            log.diag(f"SSH connection to {pretty} established")
            return client
        msg = f"Error connecting to <{pretty}>"
        raise SshConnectionError(msg)

    def channel(self) -> SshChannel | None:
        """Open a new channel, or return None when the transport is gone."""
        transport = self._client.get_transport()
        if transport is None:
            self._error = (-1, "SSH", "no transport")
            return None
        channel = SshChannel(transport.open_session(), owner=self)
        channel.set_timeout(None if self._blocking else 0.0)
        self._channels.append(channel)
        return channel

    def forget_channel(self, channel: SshChannel) -> None:
        """Forget a closed channel so the session does not retain it."""
        if channel in self._channels:
            self._channels.remove(channel)

    def blocking(self, val: int) -> None:
        """Switch every channel between blocking and non-blocking reads."""
        self._blocking = bool(val)
        for channel in self._channels:
            channel.set_timeout(None if self._blocking else 0.0)

    def error(self) -> tuple[int, str, str]:
        """Return the last error code, name and message like Net::SSH2."""
        return self._error

    def die_with_error(self, msg: str = "") -> None:
        """Raise an SSH error with the last error detail appended."""
        code, _name, text = self._error
        detail = f"{code} {text}".strip() if code or text else ""
        error_msg = f"{msg}{detail}"
        raise SshConnectionError(error_msg)

    def disconnect(self) -> None:
        """Close the connection."""
        self._client.close()

    def scp_get(self, src: str, dest: str) -> bool:
        """Download src to dest over SFTP, returning whether it succeeded."""
        try:
            sftp = self._client.open_sftp()
        except (OSError, paramiko.SSHException) as err:
            self._error = (-1, "SCP", str(err))
            return False
        try:
            with sftp.open(src, "rb") as remote:
                Path(dest).write_bytes(remote.read())
        except (OSError, paramiko.SSHException) as err:
            self._error = (-1, "SCP", str(err))
            return False
        finally:
            sftp.close()
        return True
