# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

# ruff: file-ignore[unused-method-argument, undocumented-public-class, undocumented-public-method, undocumented-public-function, undocumented-public-init, no-self-use, private-member-access]
import types
from typing import ClassVar

import paramiko
import pytest
from os_autoinst.backend import svirt as svirt_module
from os_autoinst.backend.errors import BackendError
from os_autoinst.backend.svirt import (
    SERIAL_CONSOLE_DEFAULT_DEVICE,
    SERIAL_CONSOLE_DEFAULT_PORT,
    SERIAL_TERMINAL_DEFAULT_DEVICE,
    SERIAL_TERMINAL_DEFAULT_PORT,
    SERIAL_USER_TERMINAL_DEFAULT_DEVICE,
    SERIAL_USER_TERMINAL_DEFAULT_PORT,
    SshChannel,
    SshConnectionError,
    SshSession,
    SvirtBackend,
)
from os_autoinst.console.registry import ConsoleRegistry
from os_autoinst.console.ssh_virtsh import SshVirtsh


class FakeParamikoChannel:
    def __init__(
        self, *, stdout=None, stderr=None, exit_status=0, exec_error=None, read_timeout=False, read_error=None
    ):
        self.stdout = list(stdout or [])
        self.stderr = list(stderr or [])
        self.exit_status = exit_status
        self.exec_error = exec_error
        self.read_timeout = read_timeout
        self.read_error = read_error
        self.timeout = None
        self.command = ""
        self.sent = b""
        self.pty_requested = False
        self.write_closed = False
        self.closed = False
        self.eof = False

    def gettimeout(self):
        return self.timeout

    def settimeout(self, timeout):
        self.timeout = timeout

    def get_pty(self):
        self.pty_requested = True

    def exec_command(self, command):
        self.command = command
        if self.exec_error is not None:
            raise self.exec_error

    def send(self, data):
        self.sent += data
        return len(data)

    def recv(self, size):
        if self.stdout:
            return self.stdout.pop(0)
        if self.read_error is not None:
            raise self.read_error
        if self.read_timeout:
            raise TimeoutError
        self.eof = True
        return b""

    def recv_ready(self):
        return bool(self.stdout)

    def recv_stderr(self, size):
        return self.stderr.pop(0)

    def recv_stderr_ready(self):
        return bool(self.stderr)

    def recv_exit_status(self):
        return self.exit_status

    def shutdown_write(self):
        self.write_closed = True

    def close(self):
        self.closed = True


class FakeTransport:
    def __init__(self):
        self.channel = FakeParamikoChannel()

    def open_session(self):
        return self.channel


class FakeSftpFile:
    def __init__(self, data):
        self.data = data

    def read(self):
        return self.data

    def __enter__(self):
        """Return the open file."""
        return self

    def __exit__(self, *_exc):
        """Close the file."""
        return


class FakeSftp:
    def __init__(self, *, data=b"", open_error=None):
        self.data = data
        self.open_error = open_error
        self.opened = []
        self.closed = False

    def open(self, path, mode):
        self.opened.append((path, mode))
        if self.open_error is not None:
            raise self.open_error
        return FakeSftpFile(self.data)

    def close(self):
        self.closed = True


class FakeSSHClient:
    failures: ClassVar[list[Exception]] = []
    last = None

    def __init__(self, *, transport=..., sftp_error=None):
        self.policy = None
        self.connection = None
        self.closed = False
        self.transport = FakeTransport() if transport is ... else transport
        self.sftp = FakeSftp(data=b"asset-from-hypervisor")
        self.sftp_error = sftp_error
        FakeSSHClient.last = self

    def set_missing_host_key_policy(self, policy):
        self.policy = policy

    def connect(self, hostname, **kwargs):
        if FakeSSHClient.failures:
            raise FakeSSHClient.failures.pop(0)
        self.connection = (hostname, kwargs)

    def get_transport(self):
        return self.transport

    def open_sftp(self):
        if self.sftp_error is not None:
            raise self.sftp_error
        return self.sftp

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def fake_paramiko(monkeypatch):
    FakeSSHClient.failures = []
    FakeSSHClient.last = None
    monkeypatch.setattr(svirt_module.paramiko, "SSHClient", FakeSSHClient)
    monkeypatch.setattr(svirt_module, "SSH_CONNECT_RETRY_INTERVAL", 0)
    return FakeSSHClient


def make_vars(**extra):
    base = {
        "WORKER_HOSTNAME": "localhost",
        "VIRSH_HOSTNAME": "test-host",
        "VIRSH_USERNAME": "root",
        "VIRSH_PASSWORD": "secret-password",
        "JOBTOKEN": "Token123",
    }
    base.update(extra)
    return base


def test_svirt_backend_constants_and_init():
    assert SERIAL_CONSOLE_DEFAULT_PORT == 0
    assert SERIAL_CONSOLE_DEFAULT_DEVICE == "console"
    assert SERIAL_TERMINAL_DEFAULT_PORT == 1
    assert SERIAL_TERMINAL_DEFAULT_DEVICE == "console"
    assert SERIAL_USER_TERMINAL_DEFAULT_PORT == 2
    assert SERIAL_USER_TERMINAL_DEFAULT_DEVICE == "console"

    with pytest.raises(BackendError, match="Need variable WORKER_HOSTNAME"):
        SvirtBackend({})

    backend = SvirtBackend(make_vars())
    assert "QEMURAM" not in backend.variables
    assert "QEMUCPUS" not in backend.variables
    assert backend.vmm_family == "kvm"
    assert not backend.is_hyperv
    assert not backend.is_vmware
    assert backend.vmname == "openQA-SUT-1"
    assert backend.virsh() == "virsh"
    assert backend.get_cmdline() == "virsh dominfo openQA-SUT-1"

    backend_vmware = SvirtBackend(make_vars(VMWARE_REMOTE_VMM="-c esx://host", VIRSH_VMM_FAMILY="vmware"))
    assert backend_vmware.virsh() == "virsh -c esx://host"
    assert backend_vmware.is_vmware


def test_svirt_backend_credentials():
    backend = SvirtBackend(make_vars())
    creds = backend.get_ssh_credentials()
    assert creds == {"hostname": "test-host", "username": "root", "password": "secret-password"}

    with pytest.raises(BackendError, match="Missing ssh credentials domain 'unknown'"):
        backend.get_ssh_credentials("unknown")

    b_no_host = SvirtBackend({"WORKER_HOSTNAME": "localhost"})
    with pytest.raises(BackendError, match="Need variable VIRSH_HOSTNAME"):
        b_no_host.get_ssh_credentials()

    b_no_pass = SvirtBackend({"WORKER_HOSTNAME": "localhost", "VIRSH_HOSTNAME": "h"})
    with pytest.raises(BackendError, match="Need variable VIRSH_PASSWORD"):
        b_no_pass.get_ssh_credentials()

    b_hyp_no_guest = SvirtBackend(make_vars(VIRSH_VMM_FAMILY="hyperv"))
    with pytest.raises(BackendError, match="Need variable VIRSH_GUEST"):
        b_hyp_no_guest.get_ssh_credentials()

    b_hyp_no_gpass = SvirtBackend(make_vars(VIRSH_VMM_FAMILY="hyperv", VIRSH_GUEST="guest-host"))
    with pytest.raises(BackendError, match="Need variable VIRSH_GUEST_PASSWORD"):
        b_hyp_no_gpass.get_ssh_credentials()

    b_hyp = SvirtBackend(make_vars(VIRSH_VMM_FAMILY="hyperv", VIRSH_GUEST="guest-host", VIRSH_GUEST_PASSWORD="gpass"))
    assert b_hyp.get_ssh_credentials("hyperv") == {
        "hostname": "guest-host",
        "username": "root",
        "password": "gpass",
    }


def test_hide_password_keeps_connection_arguments_readable():
    hidden = SvirtBackend.hide_password({"hostname": "h", "password": "secret-password"})
    assert hidden == {"hostname": "h", "password": "SECRET"}
    assert SvirtBackend.hide_password({"hostname": "h"}) == {"hostname": "h"}


def test_ssh_session_connects_and_reports_errors(capsys):
    session = SshSession("test-host", username="root", password="secret-password", port=2200)
    client = FakeSSHClient.last
    assert client.connection == (
        "test-host",
        {
            "port": 2200,
            "username": "root",
            "password": "secret-password",
            "timeout": svirt_module.SSH_COMMAND_TIMEOUT_S,
            "allow_agent": False,
            "look_for_keys": False,
        },
    )
    assert "SSH connection to root@test-host:2200 established" in capsys.readouterr().err
    assert isinstance(client.policy, svirt_module._AcceptUnknownHostKeys)
    assert client.policy.missing_host_key(None, "test-host", None) is None
    assert session.error() == (0, "", "")

    session.blocking(0)
    channel = session.channel()
    assert isinstance(channel, SshChannel)
    assert channel.blocking() is False
    session.blocking(1)
    assert channel.blocking() is True

    session.disconnect()
    assert client.closed is True


def test_ssh_session_agent_auth_and_retries(capsys):
    SshSession("agent-host", use_ssh_agent=True)
    assert FakeSSHClient.last.connection[1]["allow_agent"] is True
    assert FakeSSHClient.last.connection[1]["look_for_keys"] is True

    FakeSSHClient.failures = [paramiko.SSHException("guest not up")]
    SshSession("retry-host")
    assert "Retrying up to 4 more times" in capsys.readouterr().err
    assert FakeSSHClient.last.connection[0] == "retry-host"

    FakeSSHClient.failures = [paramiko.SSHException("down")] * svirt_module.SSH_CONNECT_RETRY
    with pytest.raises(SshConnectionError, match=r"Error connecting to <root@dead-host:22>"):
        SshSession("dead-host")


def test_ssh_session_channel_without_transport_and_die_with_error():
    session = SshSession("test-host")
    client = FakeSSHClient.last
    client.transport = None
    assert session.channel() is None
    assert session.error() == (-1, "SSH", "no transport")

    with pytest.raises(SshConnectionError, match="unable to use SSH channel"):
        session.die_with_error("unable to use SSH channel")
    with pytest.raises(SshConnectionError, match=r"unable to use SSH channel-1 no transport"):
        session.die_with_error("unable to use SSH channel")


def test_ssh_session_scp_get(tmp_path):
    session = SshSession("test-host", password="pw")
    destination = tmp_path / "asset.qcow2"
    assert session.scp_get("/var/lib/libvirt/images/asset.qcow2", str(destination)) is True
    assert destination.read_bytes() == b"asset-from-hypervisor"
    assert FakeSSHClient.last.sftp.opened == [("/var/lib/libvirt/images/asset.qcow2", "rb")]
    assert FakeSSHClient.last.sftp.closed is True

    failing = SshSession("test-host", password="pw")
    client = FakeSSHClient.last
    client.sftp = FakeSftp(open_error=OSError("no such file"))
    assert failing.scp_get("missing", str(destination)) is False
    assert failing.error() == (-1, "SCP", "no such file")
    assert client.sftp.closed is True

    unreachable = SshSession("test-host", password="pw")
    FakeSSHClient.last.sftp_error = paramiko.SSHException("channel closed")
    assert unreachable.scp_get("missing", str(destination)) is False
    assert unreachable.error() == (-1, "SCP", "channel closed")


def test_ssh_channel_operations():
    inner = FakeParamikoChannel(stdout=[b"out"], stderr=[b"err"], exit_status=7)
    channel = SshChannel(inner)

    assert channel.blocking() is True
    assert channel.exec("virsh list") is True
    assert inner.command == "virsh list"

    channel.request_pty()
    assert inner.pty_requested is True
    assert channel.write("xml data") == len("xml data")
    assert inner.sent == b"xml data"
    assert channel.read2() == ("out", "err")
    assert channel.read2() is None
    assert not channel.read(16)
    assert inner.eof is True
    assert channel.eof() is True
    assert channel.exit_status() == 7

    channel.send_eof()
    assert inner.write_closed is True
    channel.close()
    assert inner.closed is True

    timed_out = SshChannel(FakeParamikoChannel(read_timeout=True))
    assert timed_out.read(16) is None

    rejected = SshChannel(FakeParamikoChannel(exec_error=paramiko.SSHException("refused")))
    assert rejected.exec("false") is False

    session = SshSession("test-host", password="pw")
    FakeSSHClient.last.transport.channel = FakeParamikoChannel()
    tracked = session.channel()
    assert session._channels == [tracked]
    tracked.close()
    assert not session._channels
    tracked.forget()
    assert not session._channels

    FakeSSHClient.last.transport.channel = FakeParamikoChannel(read_error=OSError("connection reset"))
    broken = session.channel()
    assert session._channels == [broken]
    assert broken.read(16) is None
    assert not session._channels


def _session_with_channel(backend, channel):
    session = SshSession("test-host", password="pw")
    FakeSSHClient.last.transport.channel = channel
    backend.new_ssh_connection = lambda **_kwargs: session
    return session


def test_ssh_session_command_output_and_returncodes(capsys):
    backend = SvirtBackend(make_vars())
    channel = FakeParamikoChannel(stdout=[b"BLAFAFU"], stderr=[b"warning"], exit_status=0)
    session = _session_with_channel(backend, channel)

    assert backend.run_ssh_cmd('echo -n "BLAFAFU"') == 0
    assert channel.command == 'echo -n "BLAFAFU"'
    assert channel.write_closed is True
    assert channel.closed is True
    assert not session._channels
    assert channel.timeout == svirt_module.SSH_COMMAND_TIMEOUT_S
    assert FakeSSHClient.last.closed is False
    captured = capsys.readouterr().err
    assert '[run_ssh_cmd(echo -n "BLAFAFU")] exit-code: 0' in captured

    channel = FakeParamikoChannel(stdout=[b"STDOUT"], stderr=[b"STDERR"], exit_status=3)
    _session_with_channel(backend, channel)
    assert backend.run_ssh_cmd("virsh define x", wantarray=True) == (3, "STDOUT", "STDERR")

    channel = FakeParamikoChannel(read_timeout=True)
    session = _session_with_channel(backend, channel)
    with pytest.raises(SshConnectionError, match="LIBSSH2_ERROR_TIMEOUT"):
        backend.run_ssh_cmd("sleep forever")
    assert channel.closed is True
    assert not session._channels

    channel = FakeParamikoChannel(stdout=[b"out"], exit_status=0)
    _session_with_channel(backend, channel)
    assert backend.run_ssh_cmd("true", keep_open=False) == 0
    assert FakeSSHClient.last.closed is True


def test_ssh_command_that_cannot_start():
    backend = SvirtBackend(make_vars())
    _session_with_channel(backend, FakeParamikoChannel())
    FakeSSHClient.last.transport = None
    with pytest.raises(SshConnectionError, match='Unable to create SSH channel for executing "true"'):
        backend.run_ssh("true")

    channel = FakeParamikoChannel(exec_error=paramiko.SSHException("refused"))
    _session_with_channel(backend, channel)
    with pytest.raises(SshConnectionError, match='Unable to execute "true"'):
        backend.run_ssh("true")


def test_ssh_connection_cache_reuses_open_connection(capsys):
    backend = SvirtBackend(make_vars())
    first = backend.new_ssh_connection(keep_open=True)
    second = backend.new_ssh_connection(keep_open=True)
    assert first is second
    assert FakeSSHClient.last.transport.channel.closed is True
    assert not first._channels
    assert "Using existing SSH connection" in capsys.readouterr().err

    FakeSSHClient.last.transport = None
    third = backend.new_ssh_connection(keep_open=True)
    assert third is not first
    assert "Closing broken SSH connection" in capsys.readouterr().err

    backend.close_ssh_connections()
    assert not backend._cached_ssh_connections


def test_start_and_stop_ssh_serial(capsys):
    backend = SvirtBackend(make_vars())
    failing_channel = FakeParamikoChannel(exec_error=paramiko.SSHException("cannot exec"))
    failing_session = SshSession("test-host", password="pw")
    FakeSSHClient.last.transport.channel = failing_channel
    backend.new_ssh_connection = lambda **_kwargs: failing_session

    ssh, chan = backend.start_ssh_serial()
    assert ssh is failing_session
    assert failing_channel.pty_requested is True
    assert chan.blocking() is False
    assert backend.start_serial_grab() is None
    assert "unable to grab serial console at this point: unknown SSH error" in capsys.readouterr().err

    backend.stop_ssh_serial()
    assert backend._serial_ssh is None
    assert backend._serial_channel is None

    working_channel = FakeParamikoChannel()
    working_session = SshSession("test-host", password="pw")
    FakeSSHClient.last.transport.channel = working_channel
    backend.new_ssh_connection = lambda **_kwargs: working_session
    assert backend.start_serial_grab("guest") is True
    assert working_channel.command == "virsh console guest"


def test_start_ssh_serial_without_channel():
    backend = SvirtBackend(make_vars())
    session = SshSession("test-host", password="pw")
    FakeSSHClient.last.transport = None
    backend.new_ssh_connection = lambda **_kwargs: session
    with pytest.raises(SshConnectionError, match="Unable to establish SSH channel for serial console"):
        backend.start_ssh_serial()
    assert backend._serial_ssh is None


def test_svirt_backend_start_vm(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    backend = SvirtBackend(make_vars(RAIDLEVEL=1))
    reg = ConsoleRegistry({})
    backend.console_registry = reg
    assert backend.do_start_vm() == {}
    assert backend.variables["NUMDISKS"] == 4
    assert "svirt" in reg.names()

    backend2 = SvirtBackend(make_vars(NUMDISKS=2))
    backend2.console_registry = ConsoleRegistry({})
    backend2.do_start_vm()
    assert backend2.variables["NUMDISKS"] == 2

    b_err = SvirtBackend({"WORKER_HOSTNAME": "localhost"})
    b_err.console_registry = ConsoleRegistry({})
    with pytest.raises(BackendError, match="Need variables VIRSH_HOSTNAME"):
        b_err.do_start_vm()


def test_svirt_backend_stop_vm(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    backend = SvirtBackend(make_vars())
    cmds = []

    dominfo_calls = [0]

    def mock_clean_stop(cmd, **_kwargs):
        cmds.append(cmd)
        if "dominfo" in cmd:
            dominfo_calls[0] += 1
            return 0 if dominfo_calls[0] == 1 else 1
        return 0

    backend.run_ssh_cmd = mock_clean_stop
    backend.do_stop_vm_svirt()
    assert any("destroy openQA-SUT-1" in cmd for cmd in cmds)

    cmds.clear()
    backend.run_ssh_cmd = lambda _cmd, **_kwargs: 0
    backend.do_stop_vm_svirt()

    cmds.clear()
    backend.run_ssh_cmd = lambda cmd, **_kwargs: cmds.append(cmd) or 1
    backend.do_stop_vm_svirt()
    assert len(cmds) == 1

    cmds.clear()
    backend.run_ssh_cmd = lambda cmd, **_kwargs: cmds.append(cmd) or 0
    backend.do_stop_vm_hyperv()
    assert any("Stop-VM -Force" in cmd for cmd in cmds)

    cmds.clear()
    assert backend.do_stop_vm() == {}
    assert any("destroy openQA-SUT-1" in cmd for cmd in cmds)

    b_hyp_normal = SvirtBackend(
        make_vars(
            VIRSH_VMM_FAMILY="hyperv",
            VIRSH_GUEST="guest",
            VIRSH_GUEST_PASSWORD="gp",
        )
    )
    cmds.clear()
    b_hyp_normal.run_ssh_cmd = lambda cmd, **_kwargs: cmds.append(cmd) or 0
    assert b_hyp_normal.do_stop_vm() == {}
    assert any("Stop-VM" in cmd for cmd in cmds)

    backend.variables["SVIRT_KEEP_VM_RUNNING"] = 1
    cmds.clear()
    assert backend.do_stop_vm() == {}
    assert not cmds

    b_hyp = SvirtBackend(
        make_vars(
            VIRSH_VMM_FAMILY="hyperv",
            VIRSH_GUEST="guest",
            VIRSH_GUEST_PASSWORD="gp",
            SVIRT_KEEP_VM_RUNNING=1,
        )
    )
    b_hyp.need_delete_log = True
    b_hyp.run_ssh_cmd = lambda cmd, **_kwargs: cmds.append(cmd) or 0
    b_hyp.scp_get = lambda src, dest: cmds.append(f"scp {src} {dest}")
    b_hyp.do_stop_vm()
    assert any(cmd.startswith("scp ") for cmd in cmds)
    assert any("rm -v" in cmd for cmd in cmds)


def test_svirt_backend_ignores_invented_no_destroy_variables(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    backend = SvirtBackend(make_vars(VIRSH_NO_DESTROY=1, VIRSH_VM_NO_DESTROY=1))
    commands = []
    backend.run_ssh_cmd = lambda cmd, **_kwargs: commands.append(cmd) or 0

    backend.do_stop_vm()

    assert any("destroy openQA-SUT-1" in cmd for cmd in commands)


def test_svirt_backend_is_shutdown_and_can_handle():
    backend = SvirtBackend(make_vars())
    backend.run_ssh_cmd = lambda _cmd, **_kwargs: "shut off"
    assert backend.is_shutdown() == "shut off"

    b_hyp = SvirtBackend(make_vars(VIRSH_VMM_FAMILY="hyperv"))
    b_hyp.run_ssh_cmd = lambda _cmd, **_kwargs: "state Off"
    assert b_hyp.is_shutdown() == "state Off"

    assert backend.can_handle({"function": "snapshots"}) == {"ret": 1}
    assert backend.can_handle({"function": "other"}) is None

    b_xen = SvirtBackend(make_vars(VIRSH_VMM_FAMILY="xen"))
    assert b_xen.can_handle({"function": "snapshots"}) is None


def test_svirt_backend_snapshots(monkeypatch):
    sleeps = []
    monkeypatch.setattr(svirt_module, "time", types.SimpleNamespace(sleep=sleeps.append))
    backend = SvirtBackend(make_vars())
    cmds = []
    backend.run_ssh_cmd = lambda cmd, **_kwargs: cmds.append(cmd) or 0

    backend.save_snapshot({"name": "snap1"})
    assert any("snapshot-create-as openQA-SUT-1 snap1" in cmd for cmd in cmds)

    assert not backend.load_snapshot({"name": "snap1"})

    b_vmware = SvirtBackend(make_vars(VIRSH_VMM_FAMILY="vmware"))
    b_vmware.run_ssh_cmd = lambda _cmd, **_kwargs: 0
    assert b_vmware.load_snapshot({"name": "snap1"}) == "vmware_fixup"

    backend.run_ssh_cmd = lambda _cmd, **_kwargs: 1
    with pytest.raises(BackendError, match="svirt: save_snapshot failed"):
        backend.save_snapshot({"name": "snap1"})

    with pytest.raises(BackendError, match="svirt: load_snapshot failed"):
        backend.load_snapshot({"name": "snap1"})

    b_hyp = SvirtBackend(make_vars(VIRSH_VMM_FAMILY="hyperv", VIRSH_GUEST="g", VIRSH_GUEST_PASSWORD="p"))
    cmds.clear()
    pgrep_calls = [0]

    def mock_hyp_load(cmd, **_kwargs):
        cmds.append(cmd)
        if "pgrep" in cmd:
            pgrep_calls[0] += 1
            return 1 if pgrep_calls[0] == 1 else 0
        return 0

    b_hyp.run_ssh_cmd = mock_hyp_load
    b_hyp.save_snapshot({"name": "snapH"})
    assert any("Checkpoint-VM" in cmd for cmd in cmds)

    sleeps.clear()
    assert not b_hyp.load_snapshot({"name": "snapH"})
    assert pgrep_calls[0] == 2
    assert sleeps == [svirt_module.FREERDP_START_WAIT_S] * 2

    b_hyp.run_ssh_cmd = lambda _cmd, **_kwargs: 1
    sleeps.clear()
    with pytest.raises(BackendError, match="xfreerdp did not start"):
        b_hyp.load_snapshot({"name": "snapH"})
    assert sleeps == [svirt_module.FREERDP_START_WAIT_S] * svirt_module.MAX_FREERDP_ATTEMPTS


def test_svirt_backend_serial_console_and_logs(tmp_path):
    backend = SvirtBackend(make_vars())
    log_file = backend.serial_terminal_log_file()
    assert "serial_terminal.txt.Token123" in log_file

    b_no_tok = SvirtBackend({"WORKER_HOSTNAME": "localhost"})
    with pytest.raises(BackendError, match="Need variable JOBTOKEN"):
        b_no_tok.serial_terminal_log_file()

    with pytest.raises(BackendError, match="Need variable JOBTOKEN"):
        b_no_tok.open_serial_console_via_ssh("SUT")

    backend.need_delete_log = True
    with pytest.raises(BackendError, match="Fatal error"):
        backend.die("Fatal error")

    backend.need_delete_log = False
    with pytest.raises(BackendError, match="Plain error"):
        backend.die("Plain error")

    ssh = SshSession("test-host", password="pw")
    channel = FakeParamikoChannel()
    FakeSSHClient.last.transport.channel = channel
    commands = []

    def fake_run_ssh(cmd, **_kwargs):
        commands.append(cmd)
        return ssh, SshChannel(channel)

    backend.run_ssh = fake_run_ssh

    def mock_run_ssh_cmd(cmd, **kwargs):
        if "test -e" in cmd:
            return 0
        if "grep -q" in cmd:
            return 1
        return [0, "stdout", "stderr"] if kwargs.get("wantarray") else 0

    backend.run_ssh_cmd = mock_run_ssh_cmd
    got_ssh, got_chan = backend.open_serial_console_via_ssh("SUT-1", devname="console", port=1)
    assert got_ssh is ssh
    assert got_chan is not None
    assert "virsh console SUT-1 console1" in commands[-1]
    assert "script -f /tmp/serial_terminal.txt.Token123 -c" in commands[-1]

    backend.open_serial_console_via_ssh("NAME")
    assert "virsh console NAME ; echo" in commands[-1]
    backend.open_serial_console_via_ssh("NAME", devname="DEV")
    assert "virsh console NAME DEV; echo" in commands[-1]
    backend.open_serial_console_via_ssh("NAME", devname="DEV", port=666)
    assert "virsh console NAME DEV666; echo" in commands[-1]
    backend.open_serial_console_via_ssh("NAME", port=666)
    assert "virsh console NAME 666; echo" in commands[-1]

    b_hyp = SvirtBackend(make_vars(VIRSH_VMM_FAMILY="hyperv", HYPERV_SERVER="hyp-srv"))
    b_hyp.run_ssh = fake_run_ssh
    b_hyp.run_ssh_cmd = mock_run_ssh_cmd
    b_hyp.open_serial_console_via_ssh("SUT-H", port=222)
    assert "socat - TCP4:hyp-srv:222,crnl;" in commands[-1]

    b_vmw = SvirtBackend(make_vars(VIRSH_VMM_FAMILY="vmware", VMWARE_HOST="vmw-host"))
    b_vmw.run_ssh = fake_run_ssh
    b_vmw.run_ssh_cmd = mock_run_ssh_cmd
    b_vmw.open_serial_console_via_ssh("SUT-V", port=333)
    assert "socat - TCP4:vmw-host:333,crnl;" in commands[-1]


def test_svirt_backend_serial_console_errors():
    backend = SvirtBackend(make_vars())
    ssh = SshSession("test-host", password="pw")
    backend.run_ssh = lambda _cmd, **_kwargs: (ssh, SshChannel(FakeParamikoChannel()))
    backend.run_ssh_cmd = lambda _cmd, **_kwargs: 1
    with pytest.raises(BackendError, match="Command 'script' did not create logfile"):
        backend.open_serial_console_via_ssh("SUT-fail")

    def mock_marker_fail(cmd, **kwargs):
        if "test -e" in cmd or "grep -q" in cmd:
            return 0
        return [0, "Script wrapper failed", ""] if kwargs.get("wantarray") else 0

    backend.run_ssh_cmd = mock_marker_fail
    with pytest.raises(BackendError, match="problem with virsh"):
        backend.open_serial_console_via_ssh("SUT-marker-fail")


def test_svirt_backend_serial_grab_and_assets(tmp_path):
    backend = SvirtBackend(make_vars())
    assert backend.start_serial_grab() is True
    backend.stop_serial_grab()

    b_hyp = SvirtBackend(
        make_vars(
            VIRSH_VMM_FAMILY="hyperv",
            VIRSH_GUEST="g",
            VIRSH_GUEST_PASSWORD="p",
            HYPERV_SERVER="hs",
            HYPERV_SERIAL_PORT="11",
        )
    )
    assert b_hyp.start_serial_grab("guest-h") is True
    assert FakeSSHClient.last.transport.channel.command == "socat - TCP4:hs:11,crnl"

    b_vmw = SvirtBackend(
        make_vars(
            VIRSH_VMM_FAMILY="vmware",
            VMWARE_HOST="vs",
            VMWARE_SERIAL_PORT="22",
        )
    )
    assert b_vmw.start_serial_grab("guest-v") is True
    assert FakeSSHClient.last.transport.channel.command == "socat - TCP4:vs:22,crnl"

    assert backend.get_wait_still_screen_on_here_doc_input() == 0
    assert b_hyp.get_wait_still_screen_on_here_doc_input() == 1
    assert b_vmw.get_wait_still_screen_on_here_doc_input() == 1

    target_dir = tmp_path / "assets"
    result = backend.do_extract_assets({"name": "test.qcow2", "dir": str(target_dir)})
    assert result == {"exported": str(target_dir / "test.qcow2")}
    assert (target_dir / "test.qcow2").read_bytes() == b"asset-from-hypervisor"


def test_svirt_backend_scp_get_reports_failure(tmp_path):
    backend = SvirtBackend(make_vars())
    session = SshSession("test-host", password="pw")
    FakeSSHClient.last.sftp_error = paramiko.SSHException("channel closed")
    backend.new_ssh_connection = lambda **_kwargs: session
    with pytest.raises(BackendError, match="SCP failed"):
        backend.scp_get("/var/lib/libvirt/images/asset.qcow2", str(tmp_path / "asset.qcow2"))


def test_console_variables_shared_with_backend():
    variables = make_vars()
    backend = SvirtBackend(variables)
    assert backend.variables is variables
    backend.start_serial_grab = lambda *_args: True
    console = SshVirtsh("svirt", {"hostname": "test-host"}, backend=backend, variables=variables)

    console.attach_to_running({"name": "guest"})

    assert variables["SVIRT_KEEP_VM_RUNNING"] == 1
    assert backend._is_keep_vm_running() is True
    commands = []
    backend.run_ssh_cmd = lambda cmd, **_kwargs: commands.append(cmd) or 0
    backend.do_stop_vm()
    assert not commands


def test_svirt_backend_vmname_from_console():
    class FakeConsole:
        name = "custom-vm-name"

    registry = ConsoleRegistry({"svirt": {"class": "Dummy", "args": {}}})
    backend = SvirtBackend(make_vars(), registry=registry)
    backend.console_registry.console = lambda _name: FakeConsole()
    assert backend.vmname == "custom-vm-name"
