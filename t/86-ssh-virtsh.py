# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

# ruff: file-ignore[unused-method-argument, undocumented-public-class, undocumented-public-method, undocumented-public-function, undocumented-public-init, no-self-use, private-member-access]
import pytest
from os_autoinst.backend.base import Backend
from os_autoinst.console.ssh_virtsh import (
    DEFAULT_PROMPT_PATTERN,
    DEFAULT_SERIAL_DEVICE,
    DEFAULT_SERIAL_PORT,
    DEFAULT_SSH_PORT,
    DomainXml,
    SshVirtsh,
    SshVirtshError,
    SshVirtshSUT,
)


class FakeBackend:
    def __init__(self):
        self.ssh_cmds = []
        self.ssh_calls = []
        self.serial_grab_started = []
        self.serial_grab_stopped = []
        self.stopped_svirt = 0
        self.run_ssh_cmd_result = (0, "output_stdout", "output_stderr")

    def run_ssh_cmd(self, cmd, **kwargs):
        self.ssh_cmds.append((cmd, kwargs))
        return self.run_ssh_cmd_result

    def run_ssh(self, cmd, creds, **kwargs):
        self.ssh_calls.append((cmd, creds, kwargs))
        return (None, None)

    def start_serial_grab(self, name):
        self.serial_grab_started.append(name)

    def stop_serial_grab(self, name):
        self.serial_grab_stopped.append(name)

    def do_stop_vm_svirt(self):
        self.stopped_svirt += 1

    def open_serial_console_via_ssh(self, domain, **kwargs):
        mock_ssh = MockSshConn()
        mock_chan = MockSshChan()
        return (mock_ssh, mock_chan)


class MockSshConn:
    def __init__(self):
        self.disconnected = False

    def disconnect(self):
        self.disconnected = True


class MockSshChan:
    def blocking(self):
        return False

    def read(self, size):
        return None

    def write(self, data):
        return len(data)


def test_domain_xml():
    xml = DomainXml("SUT-1", {"memory": 2048, "vcpu": 2, "vmm_family": "kvm", "vmm_type": "hvm", "arch": "x86_64"})
    xml.add_pty(1)
    xml.add_vnc("secret")
    xml.add_disk("/img.qcow2", "vda")
    xml.add_interface("52:54:00:12:34:56")
    content = xml.to_string()
    assert "openQA-SUT" not in content
    assert "<name>SUT-1</name>" in content
    assert "<memory unit='MiB'>2048</memory>" in content
    assert "<vcpu>2</vcpu>" in content
    assert "port='1'" in content
    assert "passwd='secret'" in content
    assert "source file='/img.qcow2'" in content
    assert "52:54:00:12:34:56" in content

    # Test without password and without mac
    xml_simple = DomainXml("SUT-2")
    xml_simple.add_vnc()
    xml_simple.add_interface()
    content_simple = xml_simple.to_string()
    assert "passwd=" not in content_simple
    assert "<mac" not in content_simple


def test_ssh_virtsh_init_and_credentials():
    assert issubclass(Backend, object)
    assert DEFAULT_SSH_PORT == 22
    assert DEFAULT_SERIAL_PORT == 1
    assert DEFAULT_SERIAL_DEVICE == "console"
    assert DEFAULT_PROMPT_PATTERN

    # Missing hostname
    with pytest.raises(SshVirtshError, match="we need a hostname to ssh to"):
        SshVirtsh("svirt", {})

    # Default init
    virtsh = SshVirtsh("svirt", {"hostname": "vm-host", "password": "pass"})
    assert virtsh.instance == 1
    assert virtsh.name == "openQA-SUT-1"
    assert virtsh.vmm_family == "kvm"
    assert virtsh.vmm_type == "hvm"
    assert virtsh.ssh_port({}) == 22
    assert virtsh.ssh_port({"port": 2222}) == 2222
    assert virtsh.get_ssh_credentials() == {"hostname": "vm-host", "username": "root", "password": "pass"}

    with pytest.raises(SshVirtshError, match="Unknown ssh credentials domain invalid"):
        virtsh.get_ssh_credentials("invalid")

    # VMware credentials
    with pytest.raises(SshVirtshError, match="Need variable VMWARE_HOST"):
        SshVirtsh(
            "svirt",
            {"hostname": "vm-host"},
            variables={"VIRSH_VMM_FAMILY": "vmware"},
        )

    with pytest.raises(SshVirtshError, match="Need variable VMWARE_PASSWORD"):
        SshVirtsh(
            "svirt",
            {"hostname": "vm-host"},
            variables={"VIRSH_VMM_FAMILY": "vmware", "VMWARE_HOST": "esx-host"},
        )

    vmware_virtsh = SshVirtsh(
        "svirt",
        {"hostname": "vm-host"},
        variables={"VIRSH_VMM_FAMILY": "vmware", "VMWARE_HOST": "esx-host", "VMWARE_PASSWORD": "pw"},
    )
    assert vmware_virtsh.get_ssh_credentials("sshVMwareServer") == {
        "hostname": "esx-host",
        "username": "root",
        "password": "pw",
    }


def test_ssh_virtsh_modes_and_fifos(tmp_path):
    virtsh = SshVirtsh(
        "svirt",
        {"hostname": "vm-host", "mode": "SSH"},
        variables={"VIRSH_CONSOLE_MODE": "virsh"},
    )
    assert virtsh.console_mode == "ssh"
    assert virtsh.disable_vnc_stalls() == 0
    assert virtsh.vnc_stalls_disabled is True

    # Default mode from variables
    virtsh2 = SshVirtsh(
        "svirt",
        {"hostname": "vm-host"},
        variables={"VIRSH_CONSOLE_MODE": "network"},
    )
    assert virtsh2.console_mode == "network"

    # Fifos
    fifo_in, fifo_out = virtsh.create_fifos(tmp_path)
    assert fifo_in.exists()
    assert fifo_out.exists()
    virtsh.cleanup_fifos()
    assert not fifo_in.exists()
    assert not fifo_out.exists()
    # Cleanup twice is safe
    virtsh.cleanup_fifos()


def test_ssh_virtsh_detect_prompt():
    virtsh = SshVirtsh("svirt", {"hostname": "vm-host"})

    class MockScreen:
        def read_until(self, pattern, timeout):
            return {"matched": 1, "pattern": pattern, "timeout": timeout}

    res = virtsh.detect_prompt(MockScreen())
    assert res["matched"] == 1

    # Screen without read_until
    res_no_method = virtsh.detect_prompt(object())
    assert res_no_method == {"matched": 0, "string": ""}


def test_ssh_virtsh_xml_helpers():
    virtsh = SshVirtsh("svirt", {"hostname": "vm-host"})
    virtsh.add_pty({"port": 2})
    virtsh.add_vnc({"password": "pw"})
    virtsh.add_disk({"file": "/disk.raw", "dev": "vdb"})
    virtsh.add_interface({"mac": "00:11:22:33:44:55"})
    xml_str = virtsh.domain_xml_string()
    assert "port='2'" in xml_str
    assert "passwd='pw'" in xml_str
    assert "file='/disk.raw'" in xml_str
    assert "00:11:22:33:44:55" in xml_str


def test_ssh_virtsh_commands_and_vm_lifecycle():
    backend = FakeBackend()
    virtsh = SshVirtsh("svirt", {"hostname": "vm-host"}, backend=backend)

    # run_cmd
    assert virtsh.run_cmd("hostname") == (0, "output_stdout", "output_stderr")
    assert backend.ssh_cmds[-1][0] == "hostname"

    # run_cmd without backend and with backend without run_ssh_cmd
    virtsh_no_backend = SshVirtsh("svirt", {"hostname": "vm-host"})
    assert virtsh_no_backend.run_cmd("test") == 0
    virtsh_dummy_backend = SshVirtsh("svirt", {"hostname": "vm-host"}, backend=object())
    assert virtsh_dummy_backend.run_cmd("test") == 0

    # get_cmd_output with short return
    backend.run_ssh_cmd_result = "short_result"
    assert virtsh.get_cmd_output("cmd", {"wantarray": True}) == ["short_result", ""]
    assert virtsh.get_cmd_output("cmd") == "short_result"
    backend.run_ssh_cmd_result = (0, "output_stdout", "output_stderr")

    # get_cmd_output
    out = virtsh.get_cmd_output("virsh list")
    assert out == "output_stdout"
    out_arr = virtsh.get_cmd_output("virsh list", {"wantarray": True})
    assert out_arr == ["output_stdout", "output_stderr"]
    assert virtsh_no_backend.get_cmd_output("virsh list", {"wantarray": True}) == ["", ""]
    assert not virtsh_no_backend.get_cmd_output("virsh list")

    # attach_to_running with empty name, string, and stop_vm=True/False
    virtsh.attach_to_running("")
    virtsh.attach_to_running("guest-vm")
    assert virtsh.name == "guest-vm"
    assert backend.serial_grab_started[-1] == "guest-vm"
    assert virtsh.variables.get("SVIRT_KEEP_VM_RUNNING") == 1

    virtsh.attach_to_running({"name": "guest-vm2", "stop_vm": True})
    assert virtsh.name == "guest-vm2"

    virtsh_no_backend.attach_to_running({"name": "guest-vm3"})

    # stop_vm
    virtsh.stop_vm()
    assert backend.stopped_svirt == 1
    virtsh_no_backend.stop_vm()

    # define_and_start
    virtsh.define_and_start(pre_cleanup=True)
    assert backend.stopped_svirt == 2
    assert backend.ssh_calls[0][0].startswith("cat > /var/lib/libvirt/images/")
    assert backend.serial_grab_started[-1] == "guest-vm2"

    virtsh.define_and_start(pre_cleanup=False)
    virtsh_no_backend.define_and_start(pre_cleanup=False)

    # start_serial_grab, stop_serial_grab
    virtsh.start_serial_grab()
    virtsh.stop_serial_grab()
    assert backend.serial_grab_stopped[-1] == "guest-vm2"
    virtsh_no_backend.start_serial_grab()
    virtsh_no_backend.stop_serial_grab()


def test_ssh_virtsh_retrying_timeouts():
    backend = FakeBackend()
    virtsh = SshVirtsh(
        "svirt",
        {"hostname": "vm-host"},
        backend=backend,
        variables={"SVIRT_ASSET_DOWNLOAD_ATTEMPTS": 3},
    )

    # Immediate success
    assert virtsh.run_cmd_retrying_on_timeouts("cmd1") == (0, "output_stdout", "output_stderr")

    # Retry on LIBSSH2_ERROR_TIMEOUT and succeed
    attempts = [0]

    def flake_cmd(cmd, **kwargs):
        attempts[0] += 1
        if attempts[0] == 1:
            raise RuntimeError("LIBSSH2_ERROR_TIMEOUT occurred")
        return (0, "success", "")

    backend.run_ssh_cmd = flake_cmd
    res = virtsh.run_cmd_retrying_on_timeouts("flaky")
    assert res == (0, "success", "")
    assert attempts[0] == 2

    # Exhaust retries on timeout
    def always_timeout(cmd, **kwargs):
        raise RuntimeError("LIBSSH2_ERROR_TIMEOUT")

    backend.run_ssh_cmd = always_timeout
    with pytest.raises(RuntimeError, match="LIBSSH2_ERROR_TIMEOUT"):
        virtsh.run_cmd_retrying_on_timeouts("timeout_fail")

    # Other error does not retry
    attempts_other = [0]

    def fatal_error(cmd, **kwargs):
        attempts_other[0] += 1
        raise ValueError("Non-timeout failure")

    backend.run_ssh_cmd = fatal_error
    with pytest.raises(ValueError, match="Non-timeout failure"):
        virtsh.run_cmd_retrying_on_timeouts("fail_fast")
    assert attempts_other[0] == 1


def test_ssh_virtsh_sut():
    backend = FakeBackend()
    sut = SshVirtshSUT("root-sut-serial", {}, backend=backend)
    assert sut.is_serial_terminal() is True
    assert sut.screen() is None
    assert sut.libvirt_domain == "openQA-SUT-1"
    assert sut.serial_port_no == 1
    assert sut.pty_dev == "console"

    # Activate
    sut.activate()
    assert sut.screen() is not None
    assert sut._ssh is not None

    # Disable
    sut.disable()
    assert sut.screen() is None
    assert sut._ssh is None
    # Disable twice is safe
    sut.disable()

    # Disable with _ssh having no disconnect method
    sut._ssh = object()
    sut.disable()
    assert sut._ssh is None

    # open_serial_console_via_ssh delegation
    ssh, chan = sut.open_serial_console_via_ssh("custom-domain", devname="devX", port=999)
    assert ssh is not None
    assert chan is not None

    # Errors without backend
    sut_no_backend = SshVirtshSUT("root-sut-serial", {})
    with pytest.raises(SshVirtshError, match="Backend does not support open_serial_console_via_ssh"):
        sut_no_backend.activate()

    with pytest.raises(SshVirtshError, match="No backend available to open serial console via ssh"):
        sut_no_backend.open_serial_console_via_ssh()
