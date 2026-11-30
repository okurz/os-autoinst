# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

# ruff: file-ignore[unused-method-argument, undocumented-public-class, undocumented-public-method, undocumented-public-function, undocumented-public-init, no-self-use, private-member-access]
import pytest
from os_autoinst.backend.errors import BackendError
from os_autoinst.backend.svirt import (
    SERIAL_CONSOLE_DEFAULT_DEVICE,
    SERIAL_CONSOLE_DEFAULT_PORT,
    SERIAL_TERMINAL_DEFAULT_DEVICE,
    SERIAL_TERMINAL_DEFAULT_PORT,
    SERIAL_USER_TERMINAL_DEFAULT_DEVICE,
    SERIAL_USER_TERMINAL_DEFAULT_PORT,
    MockSshChannel,
    MockSshSession,
    SvirtBackend,
)
from os_autoinst.console.registry import ConsoleRegistry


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

    # Missing WORKER_HOSTNAME
    with pytest.raises(BackendError, match="Need variable WORKER_HOSTNAME"):
        SvirtBackend({})

    backend = SvirtBackend(make_vars())
    assert backend.variables["QEMURAM"] == 1024
    assert backend.variables["QEMUCPUS"] == 1
    assert backend.vmm_family == "kvm"
    assert not backend.is_hyperv
    assert not backend.is_vmware
    assert backend.vmname == "openQA-SUT-1"
    assert backend.virsh() == "virsh"
    assert backend.get_cmdline() == "virsh dominfo openQA-SUT-1"

    # VMWARE_REMOTE_VMM
    backend_vmware = SvirtBackend(make_vars(VMWARE_REMOTE_VMM="-c esx://host", VIRSH_VMM_FAMILY="vmware"))
    assert backend_vmware.virsh() == "virsh -c esx://host"
    assert backend_vmware.is_vmware


def test_svirt_backend_credentials():
    backend = SvirtBackend(make_vars())
    creds = backend.get_ssh_credentials()
    assert creds == {"hostname": "test-host", "username": "root", "password": "secret-password"}

    with pytest.raises(BackendError, match="Missing ssh credentials domain 'unknown'"):
        backend.get_ssh_credentials("unknown")

    # Missing VIRSH_HOSTNAME
    b_no_host = SvirtBackend({"WORKER_HOSTNAME": "localhost"})
    with pytest.raises(BackendError, match="Need variable VIRSH_HOSTNAME"):
        b_no_host.get_ssh_credentials()

    # Missing VIRSH_PASSWORD
    b_no_pass = SvirtBackend({"WORKER_HOSTNAME": "localhost", "VIRSH_HOSTNAME": "h"})
    with pytest.raises(BackendError, match="Need variable VIRSH_PASSWORD"):
        b_no_pass.get_ssh_credentials()

    # Hyper-V credentials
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


def test_svirt_backend_start_vm(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    backend = SvirtBackend(make_vars(RAIDLEVEL=1))
    reg = ConsoleRegistry({})
    backend.console_registry = reg
    res = backend.do_start_vm()
    assert res == {}
    assert backend.variables["NUMDISKS"] == 4
    assert "svirt" in reg.names()

    # Normal NUMDISKS
    backend2 = SvirtBackend(make_vars(NUMDISKS=2))
    backend2.console_registry = ConsoleRegistry({})
    backend2.do_start_vm()
    assert backend2.variables["NUMDISKS"] == 2

    # Missing VIRSH_HOSTNAME during do_start_vm
    b_err = SvirtBackend({"WORKER_HOSTNAME": "localhost"})
    b_err.console_registry = ConsoleRegistry({})
    with pytest.raises(BackendError, match="Need variables VIRSH_HOSTNAME"):
        b_err.do_start_vm()


def test_svirt_backend_stop_vm(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    backend = SvirtBackend(make_vars())
    cmds = []
    backend.run_ssh_cmd = lambda cmd, **_kwargs: cmds.append(cmd) or 0

    # Clean undefine where domain is successfully gone
    cmds.clear()
    dominfo_calls = [0]

    def mock_clean_stop(cmd, **_kwargs):
        cmds.append(cmd)
        if "dominfo" in cmd:
            dominfo_calls[0] += 1
            return 0 if dominfo_calls[0] == 1 else 1
        return 0

    backend.run_ssh_cmd = mock_clean_stop
    backend.do_stop_vm_svirt()
    assert any("destroy openQA-SUT-1" in c for c in cmds)

    # Domain still exists (triggering warn)
    cmds.clear()
    backend.run_ssh_cmd = lambda _cmd, **_kwargs: 0
    backend.do_stop_vm_svirt()

    # Non-existent domain (dominfo returns 1)
    cmds.clear()
    backend.run_ssh_cmd = lambda cmd, **_kwargs: cmds.append(cmd) or 1
    backend.do_stop_vm_svirt()
    assert len(cmds) == 1

    # Hyper-V stop
    cmds.clear()
    backend.run_ssh_cmd = lambda cmd, **_kwargs: cmds.append(cmd) or 0
    backend.do_stop_vm_hyperv()
    assert any("Stop-VM -Force" in c for c in cmds)

    # do_stop_vm without keep running (normal svirt stop)
    cmds.clear()
    assert backend.do_stop_vm() == {}
    assert any("destroy openQA-SUT-1" in c for c in cmds)

    # do_stop_vm without keep running (normal hyperv stop)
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
    assert any("Stop-VM" in c for c in cmds)

    # do_stop_vm with keep running
    backend.variables["SVIRT_KEEP_VM_RUNNING"] = 1
    cmds.clear()
    assert backend.do_stop_vm() == {}
    assert not cmds

    # do_stop_vm with hyperv and log cleanup
    b_hyp = SvirtBackend(
        make_vars(
            VIRSH_VMM_FAMILY="hyperv",
            VIRSH_GUEST="guest",
            VIRSH_GUEST_PASSWORD="gp",
            VIRSH_VM_NO_DESTROY=1,
        )
    )
    b_hyp.need_delete_log = True
    b_hyp.run_ssh_cmd = lambda cmd, **_kwargs: cmds.append(cmd) or 0
    b_hyp.do_stop_vm()
    assert any("rm -v" in c for c in cmds)


def test_svirt_backend_is_shutdown_and_can_handle():
    backend = SvirtBackend(make_vars())
    backend.run_ssh_cmd = lambda _cmd, **_kwargs: "shut off"
    assert backend.is_shutdown() == "shut off"

    # Hyper-V is_shutdown
    b_hyp = SvirtBackend(make_vars(VIRSH_VMM_FAMILY="hyperv"))
    b_hyp.run_ssh_cmd = lambda _cmd, **_kwargs: "state Off"
    assert b_hyp.is_shutdown() == "state Off"

    # can_handle
    assert backend.can_handle({"function": "snapshots"}) == {"ret": 1}
    assert backend.can_handle({"function": "other"}) is None

    b_xen = SvirtBackend(make_vars(VIRSH_VMM_FAMILY="xen"))
    assert b_xen.can_handle({"function": "snapshots"}) is None


def test_svirt_backend_snapshots():
    backend = SvirtBackend(make_vars())
    cmds = []
    backend.run_ssh_cmd = lambda cmd, **_kwargs: cmds.append(cmd) or 0

    backend.save_snapshot({"name": "snap1"})
    assert any("snapshot-create-as openQA-SUT-1 snap1" in c for c in cmds)

    assert not backend.load_snapshot({"name": "snap1"})

    # VMware fixup on load_snapshot
    b_vmware = SvirtBackend(make_vars(VIRSH_VMM_FAMILY="vmware"))
    b_vmware.run_ssh_cmd = lambda _cmd, **_kwargs: 0
    assert b_vmware.load_snapshot({"name": "snap1"}) == "vmware_fixup"

    # Snapshot errors
    backend.run_ssh_cmd = lambda _cmd, **_kwargs: 1
    with pytest.raises(BackendError, match="svirt: save_snapshot failed"):
        backend.save_snapshot({"name": "snap1"})

    with pytest.raises(BackendError, match="svirt: load_snapshot failed"):
        backend.load_snapshot({"name": "snap1"})

    # Hyper-V snapshot save and load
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
    assert any("Checkpoint-VM" in c for c in cmds)

    assert not b_hyp.load_snapshot({"name": "snapH"})
    assert pgrep_calls[0] == 2

    # Hyper-V xfreerdp timeout error
    b_hyp.run_ssh_cmd = lambda _cmd, **_kwargs: 1
    with pytest.raises(BackendError, match="xfreerdp did not start"):
        b_hyp.load_snapshot({"name": "snapH"})


def test_svirt_backend_serial_console_and_logs(tmp_path):
    backend = SvirtBackend(make_vars())
    log_file = backend.serial_terminal_log_file()
    assert "serial_terminal.txt.Token123" in log_file

    # Missing JOBTOKEN
    b_no_tok = SvirtBackend({"WORKER_HOSTNAME": "localhost"})
    with pytest.raises(BackendError, match="Need variable JOBTOKEN"):
        b_no_tok.serial_terminal_log_file()

    with pytest.raises(BackendError, match="Need variable JOBTOKEN"):
        b_no_tok.open_serial_console_via_ssh("SUT")

    # die with and without need_delete_log
    backend.need_delete_log = True
    with pytest.raises(BackendError, match="Fatal error"):
        backend.die("Fatal error")

    backend.need_delete_log = False
    with pytest.raises(BackendError, match="Plain error"):
        backend.die("Plain error")

    # open_serial_console_via_ssh success
    def mock_run_ssh_cmd(cmd, **kwargs):
        if "test -e" in cmd:
            return 0
        if "grep -q" in cmd:
            return 1
        return [0, "stdout", "stderr"] if kwargs.get("wantarray") else 0

    backend.run_ssh_cmd = mock_run_ssh_cmd
    ssh, chan = backend.open_serial_console_via_ssh("SUT-1", devname="console", port=1)
    assert ssh is not None
    assert chan is not None

    # open_serial_console_via_ssh hyperv and vmware command generation
    b_hyp = SvirtBackend(make_vars(VIRSH_VMM_FAMILY="hyperv", HYPERV_SERVER="hyp-srv"))
    b_hyp.run_ssh_cmd = mock_run_ssh_cmd
    ssh_h, _ = b_hyp.open_serial_console_via_ssh("SUT-H", port=222)
    assert ssh_h is not None

    b_vmw = SvirtBackend(make_vars(VIRSH_VMM_FAMILY="vmware", VMWARE_HOST="vmw-host"))
    b_vmw.run_ssh_cmd = mock_run_ssh_cmd
    ssh_v, _ = b_vmw.open_serial_console_via_ssh("SUT-V", port=333)
    assert ssh_v is not None

    # log file not created
    backend.run_ssh_cmd = lambda _cmd, **_kwargs: 1
    with pytest.raises(BackendError, match="Command 'script' did not create logfile"):
        backend.open_serial_console_via_ssh("SUT-fail")

    # marker found in log (premature exit)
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

    # hyperv and vmware serial grab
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

    b_vmw = SvirtBackend(
        make_vars(
            VIRSH_VMM_FAMILY="vmware",
            VMWARE_HOST="vs",
            VMWARE_SERIAL_PORT="22",
        )
    )
    assert b_vmw.start_serial_grab("guest-v") is True

    # serial grab failure warning
    b_fail = SvirtBackend(make_vars())
    mock_chan = MockSshChannel()
    mock_chan.exec = lambda _cmd: False
    mock_conn = MockSshSession({})
    b_fail.start_ssh_serial = lambda **_kwargs: (mock_conn, mock_chan)
    assert b_fail.start_serial_grab() is True

    # wait still screen
    assert backend.get_wait_still_screen_on_here_doc_input() == 0
    assert b_hyp.get_wait_still_screen_on_here_doc_input() == 1
    assert b_vmw.get_wait_still_screen_on_here_doc_input() == 1

    # do_extract_assets
    target_dir = tmp_path / "assets"
    res = backend.do_extract_assets({"name": "test.qcow2", "dir": str(target_dir)})
    assert res == {"exported": str(target_dir / "test.qcow2")}
    assert (target_dir / "test.qcow2").exists()


def test_mock_ssh_primitives(tmp_path):
    session = MockSshSession({})
    session.blocking(1)
    session.disconnect()
    assert session.disconnected is True
    dest = tmp_path / "download.txt"
    session.scp_get("src", str(dest))
    assert dest.read_text(encoding="utf-8") == "mock content"
    assert session.error() == (0, "SUCCESS", "ok")

    channel = MockSshChannel(blocking=True)
    assert channel.blocking() is True
    assert channel.exec("cmd") is True
    assert channel.read(10) is None
    assert channel.write("abc") == 3

    # backend vmname from console
    class FakeConsole:
        name = "custom-vm-name"

    reg = ConsoleRegistry({"svirt": {"class": "Dummy", "args": {}}})
    b = SvirtBackend(make_vars(), registry=reg)
    b.console_registry.console = lambda _n: FakeConsole()
    assert b.vmname == "custom-vm-name"
