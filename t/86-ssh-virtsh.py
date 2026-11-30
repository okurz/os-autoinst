# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

# ruff: file-ignore[unused-method-argument, undocumented-public-class, undocumented-public-method, undocumented-public-function, undocumented-public-init, no-self-use, private-member-access]
import pytest
from os_autoinst.backend.errors import BackendError
from os_autoinst.console.ssh_virtsh import (
    DEFAULT_SERIAL_DEVICE,
    DEFAULT_SERIAL_PORT,
    DEFAULT_SSH_PORT,
    DomainXml,
    SshVirtsh,
    SshVirtshError,
    SshVirtshSUT,
)


class FakeChannel:
    def __init__(self, write_result=None):
        self.written = []
        self.write_result = write_result
        self.eof_sent = False
        self.closed = False

    def write(self, data):
        self.written.append(data)
        return len(data) if self.write_result is None else self.write_result

    def send_eof(self):
        self.eof_sent = True

    def close(self):
        self.closed = True


class FakeSsh:
    def __init__(self):
        self.die_errors = []

    def die_with_error(self, msg=""):
        self.die_errors.append(msg)
        raise SshVirtshError(msg or "ssh command failed")


class FakeBackend:
    def __init__(self):
        self.ssh_cmds = []
        self.ssh_calls = []
        self.serial_grab_started = []
        self.serial_grab_stopped = []
        self.stopped_svirt = 0
        self.ssh_closed = 0
        self.run_ssh_cmd_result = (0, "output_stdout", "output_stderr")
        self.ssh = FakeSsh()
        self.serial_console_requests = []
        self.channel = FakeChannel()

    def run_ssh_cmd(self, cmd, **kwargs):
        self.ssh_cmds.append((cmd, kwargs))
        return self.run_ssh_cmd_result

    def run_ssh(self, cmd, *, blocking=True, **kwargs):
        self.ssh_calls.append((cmd, kwargs))
        return (self.ssh, self.channel)

    def start_serial_grab(self, name):
        self.serial_grab_started.append(name)

    def stop_serial_grab(self, name):
        self.serial_grab_stopped.append(name)

    def do_stop_vm_svirt(self):
        self.stopped_svirt += 1

    def close_ssh_connections(self):
        self.ssh_closed += 1

    def open_serial_console_via_ssh(self, domain, **kwargs):
        self.serial_console_requests.append((domain, kwargs))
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
    xml = DomainXml(
        "openQA-SUT-1",
        {
            "memory": 1024,
            "vcpu": 1,
            "vmm_family": "kvm",
            "vmm_type": "hvm",
            "description": "openQA WebUI: no-webui-set (1): 0-no-scenario",
        },
    )
    xml.add_pty(0)
    xml.add_pty(1)
    xml.add_pty(2)
    content = xml.to_string()
    assert "<domain type='kvm'>" in content
    assert "<name>openQA-SUT-1</name>" in content
    assert "<description>openQA WebUI: no-webui-set (1): 0-no-scenario</description>" in content
    assert "<memory unit='MiB'>1024</memory>" in content
    assert "<vcpu>1</vcpu>" in content
    assert "<os><type>hvm</type></os>" in content
    assert "<features><acpi/><apic/><pae/></features>" in content
    assert "<on_reboot>destroy</on_reboot>" in content
    assert "<emulator" not in content
    assert "port='2'" in content

    xml.add_vnc("secret")
    xml.add_disk("/img.qcow2", "vda")
    xml.add_interface("52:54:00:12:34:56")
    content = xml.to_string()
    assert "passwd='secret'" in content
    assert "source file='/img.qcow2'" in content
    assert "52:54:00:12:34:56" in content

    xml_simple = DomainXml("SUT-2", {"memory": 2048, "vcpu": 2})
    xml_simple.add_vnc()
    xml_simple.add_interface()
    content_simple = xml_simple.to_string()
    assert "passwd=" not in content_simple
    assert "<mac" not in content_simple


def test_domain_xml_variants():
    s390x = DomainXml("SUT", {"memory": 1024, "vcpu": 1, "arch": "s390x"}).to_string()
    assert "<features><apic/><pae/></features>" in s390x
    assert "<acpi/>" not in s390x

    xen = DomainXml("SUT", {"memory": 1024, "vcpu": 1, "vmm_family": "xen", "vmm_type": "linux"}).to_string()
    assert "<kernel>/usr/lib/grub2/x86_64-xen/grub.xen</kernel>" in xen
    assert "<on_reboot>destroy</on_reboot>" in xen

    vmware = DomainXml(
        "SUT",
        {"memory": 1024, "vcpu": 1, "vmm_family": "vmware", "arch": "x86_64", "uefi": True, "firmware": "efi"},
    ).to_string()
    assert "<os firmware='efi'><type arch='x86_64'>hvm</type></os>" in vmware
    assert "<on_reboot>" not in vmware


def test_domain_xml_requires_memory_and_cpus():
    with pytest.raises(SshVirtshError, match="Need variable QEMURAM"):
        DomainXml("SUT", {"vcpu": 1})
    with pytest.raises(SshVirtshError, match="Need variable QEMUCPUS"):
        DomainXml("SUT", {"memory": 1024})


def test_ssh_virtsh_init_and_credentials():
    assert issubclass(SshVirtshError, BackendError)
    assert DEFAULT_SSH_PORT == 22
    assert DEFAULT_SERIAL_PORT == 1
    assert DEFAULT_SERIAL_DEVICE == "console"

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


def test_ssh_virtsh_uefi_loader():
    backend = FakeBackend()

    def firmware_present(cmd, **kwargs):
        backend.ssh_cmds.append((cmd, kwargs))
        return 0 if cmd == "test -e /usr/share/qemu/ovmf-x86_64-ms-code.bin" else 1

    backend.run_ssh_cmd = firmware_present
    variables = {"QEMURAM": 1024, "QEMUCPUS": 1, "UEFI": 1, "ARCH": "x86_64"}
    virtsh = SshVirtsh("svirt", {"hostname": "vm-host"}, backend=backend, variables=dict(variables))
    xml = virtsh.domain_xml_string()
    assert "<loader>/usr/share/qemu/ovmf-x86_64-ms-code.bin</loader>" in xml
    assert [cmd for cmd, _kwargs in backend.ssh_cmds] == [
        "test -e /usr/share/qemu/ovmf-x86_64-ms-4m-code.bin",
        "test -e /usr/share/qemu/ovmf-x86_64-ms-code.bin",
    ]

    def no_secure_boot_present(cmd, **kwargs):
        backend.ssh_cmds.append((cmd, kwargs))
        return 0 if cmd == "test -e /usr/share/qemu/ovmf-x86_64-4m-code.bin" else 1

    backend.ssh_cmds.clear()
    backend.run_ssh_cmd = no_secure_boot_present
    no_secure_boot = SshVirtsh(
        "svirt",
        {"hostname": "vm-host"},
        backend=backend,
        variables={**variables, "UEFI_SECURE_BOOT": 0},
    )
    assert "<loader>/usr/share/qemu/ovmf-x86_64-4m-code.bin</loader>" in no_secure_boot.domain_xml_string()
    assert [cmd for cmd, _kwargs in backend.ssh_cmds] == ["test -e /usr/share/qemu/ovmf-x86_64-4m-code.bin"]
    assert virtsh.ovmf_locations()[0] == "/usr/share/qemu/ovmf-x86_64-ms-4m-code.bin"

    vmware_credentials = {"VMWARE_HOST": "esx-host", "VMWARE_PASSWORD": "vmware-password"}
    for extra in (
        {"ARCH": "s390x"},
        {"VIRSH_VMM_FAMILY": "hyperv"},
        {"VIRSH_VMM_FAMILY": "vmware", **vmware_credentials},
        {"UEFI": 0},
    ):
        backend.ssh_cmds.clear()
        skipped = SshVirtsh(
            "svirt",
            {"hostname": "vm-host"},
            backend=backend,
            variables={**variables, **extra},
        )
        assert "<loader>" not in skipped.domain_xml_string()
        assert not backend.ssh_cmds

    def firmware_missing(cmd, **kwargs):
        backend.ssh_cmds.append((cmd, kwargs))
        return 1

    backend.run_ssh_cmd = firmware_missing
    missing = SshVirtsh(
        "svirt",
        {"hostname": "vm-host"},
        backend=backend,
        variables={**variables, "VIRSH_HOSTNAME": "uefi-host"},
    )
    with pytest.raises(SshVirtshError, match="No UEFI firmware can be found on hypervisor 'uefi-host'"):
        missing.domain_xml_string()


def test_ssh_virtsh_refuses_unported_vmware_provisioning():
    backend = FakeBackend()
    virtsh = SshVirtsh(
        "svirt",
        {"hostname": "vm-host"},
        backend=backend,
        variables={
            "QEMURAM": 1024,
            "QEMUCPUS": 1,
            "VIRSH_VMM_FAMILY": "vmware",
            "VMWARE_HOST": "esx-host",
            "VMWARE_PASSWORD": "vmware-password",
        },
    )

    with pytest.raises(SshVirtshError, match="VMware provisioning is not ported to the Python console"):
        virtsh.define_and_start()

    assert not backend.ssh_calls
    assert not backend.ssh_cmds


def test_ssh_virtsh_xml_helpers():
    virtsh = SshVirtsh("svirt", {"hostname": "vm-host"}, variables={"QEMURAM": 1024, "QEMUCPUS": 1})
    virtsh.add_pty({"port": 2})
    virtsh.add_vnc({"password": "pw"})
    virtsh.add_disk({"file": "/disk.raw", "dev": "vdb"})
    virtsh.add_interface({"mac": "00:11:22:33:44:55"})
    xml_str = virtsh.domain_xml_string()
    assert "port='2'" in xml_str
    assert "passwd='pw'" in xml_str
    assert "file='/disk.raw'" in xml_str
    assert "00:11:22:33:44:55" in xml_str

    described = SshVirtsh(
        "svirt",
        {"hostname": "vm-host"},
        variables={
            "QEMURAM": 2048,
            "QEMUCPUS": 2,
            "OPENQA_HOSTNAME": "webui.example",
            "NAME": "opensuse-Tumbleweed",
        },
    )
    described_xml = described.domain_xml_string()
    assert "<description>openQA WebUI: webui.example (1): opensuse-Tumbleweed</description>" in described_xml
    assert "<memory unit='MiB'>2048</memory>" in described_xml
    assert "<vcpu>2</vcpu>" in described_xml

    with pytest.raises(SshVirtshError, match="Need variable QEMURAM"):
        SshVirtsh("svirt", {"hostname": "vm-host"}).domain_xml_string()
    with pytest.raises(SshVirtshError, match="Need variable QEMUCPUS"):
        SshVirtsh("svirt", {"hostname": "vm-host"}, variables={"QEMURAM": 1024}).domain_xml_string()


def test_ssh_virtsh_run_cmd_and_get_cmd_output():
    backend = FakeBackend()
    virtsh = SshVirtsh("svirt", {"hostname": "vm-host"}, backend=backend, variables={"QEMURAM": 1024, "QEMUCPUS": 1})
    credentials = {"hostname": "vm-host", "username": "root", "password": ""}

    assert virtsh.run_cmd('echo "BLAFAFU"') == (0, "output_stdout", "output_stderr")
    assert backend.ssh_cmds[-1] == ('echo "BLAFAFU"', credentials)

    backend.run_ssh_cmd_result = (0, "BLAFAFU", "")
    assert virtsh.run_cmd('echo -n "BLAFAFU"', wantarray=True) == (0, "BLAFAFU", "")
    assert backend.ssh_cmds[-1][1] == {**credentials, "wantarray": True}

    backend.run_ssh_cmd_result = 0
    assert virtsh.run_cmd('echo "BLAFAFU"', keep_open=False) == 0
    assert backend.ssh_cmds[-1][1] == {**credentials, "keep_open": False}

    backend.run_ssh_cmd_result = (None, "BLAFAFU", None)
    assert virtsh.get_cmd_output('echo -n "BLAFAFU"') == "BLAFAFU"
    assert backend.ssh_cmds[-1][1] == {**credentials, "timeout": None, "wantarray": True}

    backend.run_ssh_cmd_result = (None, "STDOUT", "STDERR")
    assert virtsh.get_cmd_output("cmd", {"wantarray": True}) == ["STDOUT", "STDERR"]
    assert virtsh.get_cmd_output("cmd", {"timeout": 5}) == "STDOUT"
    assert backend.ssh_cmds[-1][1] == {**credentials, "timeout": 5, "wantarray": True}

    vmware = SshVirtsh(
        "svirt",
        {"hostname": "vm-host"},
        backend=backend,
        variables={
            "QEMURAM": 1024,
            "QEMUCPUS": 1,
            "VIRSH_VMM_FAMILY": "vmware",
            "VMWARE_HOST": "esx-host",
            "VMWARE_PASSWORD": "vmware-password",
        },
    )
    assert vmware.get_cmd_output("cmd", {"domain": "sshVMwareServer"}) == "STDOUT"
    assert backend.ssh_cmds[-1][1]["hostname"] == "esx-host"
    assert backend.ssh_cmds[-1][1]["password"] == "vmware-password"

    backend.run_ssh_cmd_result = "malformed"
    with pytest.raises(SshVirtshError, match="Unexpected run_ssh_cmd result for 'cmd': 'malformed'"):
        virtsh.get_cmd_output("cmd")


def test_ssh_virtsh_operations_require_a_backend():
    xml_vars = {"QEMURAM": 1024, "QEMUCPUS": 1}
    virtsh = SshVirtsh("svirt", {"hostname": "vm-host"}, variables=dict(xml_vars))
    dummy = SshVirtsh("svirt", {"hostname": "vm-host"}, backend=object(), variables=dict(xml_vars))

    for operation in (
        lambda: virtsh.run_cmd("test"),
        lambda: virtsh.get_cmd_output("test"),
        virtsh.stop_vm,
        virtsh.start_serial_grab,
        virtsh.stop_serial_grab,
        lambda: virtsh.attach_to_running("guest"),
        virtsh.define_and_start,
    ):
        with pytest.raises(SshVirtshError, match="No backend available to run svirt console operations"):
            operation()

    with pytest.raises(SshVirtshError, match="Backend does not support run_ssh_cmd"):
        dummy.run_cmd("test")
    with pytest.raises(SshVirtshError, match="Backend does not support run_ssh_cmd"):
        dummy.get_cmd_output("test")
    with pytest.raises(SshVirtshError, match="Backend does not support do_stop_vm_svirt"):
        dummy.stop_vm()
    with pytest.raises(SshVirtshError, match="Backend does not support start_serial_grab"):
        dummy.start_serial_grab()
    with pytest.raises(SshVirtshError, match="Backend does not support stop_serial_grab"):
        dummy.stop_serial_grab()


def test_ssh_virtsh_attach_to_running():
    backend = FakeBackend()
    virtsh = SshVirtsh("svirt", {"hostname": "vm-host"}, backend=backend, variables={"QEMURAM": 1024, "QEMUCPUS": 1})

    virtsh.attach_to_running("")
    virtsh.attach_to_running("guest-vm")
    assert virtsh.name == "guest-vm"
    assert backend.serial_grab_started[-1] == "guest-vm"
    assert virtsh.variables["SVIRT_KEEP_VM_RUNNING"] == 1

    virtsh.variables["SVIRT_KEEP_VM_RUNNING"] = 0
    virtsh.attach_to_running({"name": "guest-vm2", "stop_vm": True})
    assert virtsh.name == "guest-vm2"
    assert virtsh.variables["SVIRT_KEEP_VM_RUNNING"] == 0

    virtsh.stop_vm()
    assert backend.stopped_svirt == 1
    virtsh.start_serial_grab()
    virtsh.stop_serial_grab()
    assert backend.serial_grab_started[-1] == "guest-vm2"
    assert backend.serial_grab_stopped[-1] == "guest-vm2"


def test_ssh_virtsh_define_and_start(capsys):
    backend = FakeBackend()

    def run_ssh_cmd(cmd, **kwargs):
        backend.ssh_cmds.append((cmd, kwargs))
        if " define " in cmd:
            return (0, "", "")
        if " start " in cmd:
            return 0
        if " dumpxml " in cmd:
            return (0, "<domain type='kvm' id='7'><name>openQA-SUT-1</name></domain>", "")
        msg = f"unexpected command {cmd}"
        raise AssertionError(msg)

    backend.run_ssh_cmd = run_ssh_cmd
    virtsh = SshVirtsh("svirt", {"hostname": "vm-host"}, backend=backend, variables={"QEMURAM": 1024, "QEMUCPUS": 1})
    virtsh.add_vnc({"password": "vnc-secret"})

    virtsh.define_and_start()

    logged = capsys.readouterr().err
    assert "vnc-secret" not in logged
    assert "passwd='[masked]'" in logged
    assert "passwd='vnc-secret'" in backend.channel.written[0]
    assert virtsh._masked_xml("<graphics passwd='vnc-secret'/>") == "<graphics passwd='[masked]'/>"

    xml_file = "/var/lib/libvirt/images/openQA-SUT-1.xml"
    assert backend.stopped_svirt == 1
    assert backend.ssh_calls[0] == (
        f"cat > {xml_file}",
        {"keep_open": True, "hostname": "vm-host", "username": "root", "password": ""},
    )
    assert backend.channel.written[0].startswith("<domain type='kvm'>")
    assert "<name>openQA-SUT-1</name>" in backend.channel.written[0]
    assert backend.channel.eof_sent is True
    assert backend.channel.closed is True
    assert [cmd for cmd, _kwargs in backend.ssh_cmds] == [
        f"virsh define {xml_file}",
        "virsh start openQA-SUT-1 2> >(tee /tmp/os-autoinst-openQA-SUT-1-stderr.log >&2)",
        "virsh dumpxml openQA-SUT-1",
    ]
    assert backend.ssh_cmds[0][1]["wantarray"] is True
    assert virtsh.variables["VIRSH_VM_ID"] == "7"
    assert backend.serial_grab_started[-1] == "openQA-SUT-1"

    backend.stopped_svirt = 0
    virtsh.define_and_start(pre_cleanup=False)
    assert backend.stopped_svirt == 0

    backend.channel.write_result = 0
    with pytest.raises(SshVirtshError, match="ssh command failed"):
        virtsh.define_and_start()

    remote = SshVirtsh(
        "svirt",
        {"hostname": "vm-host"},
        backend=backend,
        variables={"QEMURAM": 1024, "QEMUCPUS": 1, "VMWARE_REMOTE_VMM": "-c esx://esx-host"},
    )
    assert remote.virsh() == "virsh -c esx://esx-host"


def test_ssh_virtsh_define_and_start_failures():
    backend = FakeBackend()
    virtsh = SshVirtsh("svirt", {"hostname": "vm-host"}, backend=backend, variables={"QEMURAM": 1024, "QEMUCPUS": 1})

    for result, expected in (
        ((1, "", "some define error\n"), "virsh define failed: some define error"),
        ((2, "", None), "virsh define failed: exit code 2"),
    ):
        backend.run_ssh_cmd_result = result
        with pytest.raises(SshVirtshError, match=expected):
            virtsh.define_and_start()

    backend.run_ssh_cmd_result = (1, "", "bad config passwd='define-secret'")
    with pytest.raises(SshVirtshError) as define_error:
        virtsh.define_and_start()
    assert "passwd='[masked]'" in str(define_error.value)
    assert "define-secret" not in str(define_error.value)

    def start_fails(cmd, **kwargs):
        backend.ssh_cmds.append((cmd, kwargs))
        if " define " in cmd:
            return (0, "", "")
        if " start " in cmd:
            return 1
        return (0, "<domain type='kvm'><graphics passwd='dump-secret'/></domain>", "")

    backend.run_ssh_cmd = start_fails
    with pytest.raises(SshVirtshError, match=r"virsh start failed: 1\n\nvirsh domain XML:") as start_error:
        virtsh.define_and_start()
    assert "passwd='[masked]'" in str(start_error.value)
    assert "dump-secret" not in str(start_error.value)

    def no_domain_id(cmd, **kwargs):
        backend.ssh_cmds.append((cmd, kwargs))
        if " define " in cmd:
            return (0, "", "")
        if " start " in cmd:
            return 0
        return (0, "<domain type='kvm'><graphics passwd='dump-secret'/></domain>", "")

    backend.run_ssh_cmd = no_domain_id
    virtsh.variables["VMWARE_VNC_OVER_WS"] = 1
    with pytest.raises(SshVirtshError, match="virsh domain XML does not specify VM ID") as vm_id_error:
        virtsh.define_and_start(pre_cleanup=False)
    assert "passwd='[masked]'" in str(vm_id_error.value)
    assert "dump-secret" not in str(vm_id_error.value)

    virtsh.variables.pop("VMWARE_VNC_OVER_WS")
    virtsh.define_and_start(pre_cleanup=False)
    assert not virtsh.variables["VIRSH_VM_ID"]
    assert not virtsh._domain_id("no xml here")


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
    assert backend.ssh_closed == 1

    # Exhaust retries on timeout
    def always_timeout(cmd, **kwargs):
        raise RuntimeError("LIBSSH2_ERROR_TIMEOUT")

    backend.run_ssh_cmd = always_timeout
    with pytest.raises(RuntimeError, match="LIBSSH2_ERROR_TIMEOUT"):
        virtsh.run_cmd_retrying_on_timeouts("timeout_fail")
    assert backend.ssh_closed == 3

    # Other error does not retry
    attempts_other = [0]

    def fatal_error(cmd, **kwargs):
        attempts_other[0] += 1
        raise ValueError("Non-timeout failure")

    backend.run_ssh_cmd = fatal_error
    with pytest.raises(ValueError, match="Non-timeout failure"):
        virtsh.run_cmd_retrying_on_timeouts("fail_fast")
    assert attempts_other[0] == 1
    assert backend.ssh_closed == 3


def test_ssh_virtsh_sut(capsys):
    backend = FakeBackend()
    sut = SshVirtshSUT("root-sut-serial", {}, backend=backend)
    assert sut.is_serial_terminal() is True
    assert sut.screen() is None
    assert sut.libvirt_domain == "openQA-SUT-1"
    assert sut.serial_port_no == 1
    assert sut.pty_dev == "console"

    sut.activate()
    assert "Activate console on libvirt_domain:openQA-SUT-1 devname:console port:1" in capsys.readouterr().err
    assert backend.serial_console_requests[-1] == (
        "openQA-SUT-1",
        {"devname": "console", "port": 1, "blocking": False},
    )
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
