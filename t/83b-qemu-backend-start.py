# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

# ruff: file-ignore[unused-method-argument, unused-lambda-argument, undocumented-public-class, undocumented-public-method, undocumented-public-function, undocumented-public-init, no-self-use, private-member-access, float-equality-comparison, shared-clock-mock, builtin-lambda-argument-shadowing, unnecessary-lambda]
import json
import os
import shutil
import socket
import subprocess  # ruff: ignore[suspicious-subprocess-import]
from pathlib import Path

import pytest
from os_autoinst.backend import qemu as qemu_module
from os_autoinst.backend.base import Backend
from os_autoinst.backend.qemu import (
    QemuBackend,
    assert_port_availability,
    check_firmware,
    check_laptop,
    find_qemu_binary,
    find_qemu_img,
)
from os_autoinst.console.base import Console
from os_autoinst.console.registry import ConsoleRegistry
from os_autoinst.qemu.builder import QemuBuilder

# Runs the real `backend::qemu->start_qemu` with the same variable fixture and mocks the
# process, QMP, storage and console side effects, then prints the Perl builder's command
# line NUL-separated for a token-exact comparison.
PERL_QEMU_ORACLE = r"""
use strict;
use warnings;
use backend::qemu;
use bmwqemu;
use distribution;
use Test::MockModule;
use Test::MockObject;
use Mojo::JSON qw(decode_json);

my ($vars_file, $workdir) = @ARGV;
open my $fh, '<', $vars_file or die "open $vars_file: $!";
my $json = do { local $/; <$fh> };
close $fh;
%bmwqemu::vars = %{decode_json($json)};
chdir $workdir or die "chdir $workdir: $!";
bmwqemu::init_logger();

my $proc = Test::MockModule->new('OpenQA::Qemu::Proc');
$proc->redefine(exec_qemu => sub { undef });
$proc->redefine(connect_qmp => sub { undef });
$proc->redefine(init_blockdev_images => sub { $_[0] });
$proc->redefine(configure_controllers => sub { $_[0] });
$proc->redefine(configure_blockdevs => sub { $_[0] });
$proc->redefine(configure_pflash => sub { $_[0] });
my $jsonrpc = Test::MockModule->new('myjsonrpc');
$jsonrpc->redefine(read_json => sub { undef });
my $backend_mock = Test::MockModule->new('backend::qemu', no_auto => 1);
$backend_mock->redefine(handle_qmp_command => sub { undef });
$backend_mock->mock(select_console => undef);
my $distri = Test::MockModule->new('distribution');
$distri->redefine(add_console => sub {
        my $console = Test::MockObject->new();
        $console->set_true('backend');
        return $console;
});
$testapi::distri = distribution->new;

my $backend = backend::qemu->new();
($backend->{"select_$_"} = Test::MockObject->new)->set_true('add') for qw(read write);
$backend->start_qemu() or die 'start_qemu failed';
print join("\0", $backend->{proc}->gen_cmdline);
"""


class DummyConsole(Console):
    def activate(self):
        return None

    def screen(self):
        return None


def option_values(argv: list[str], flag: str) -> list[str]:
    return [argv[index + 1] for index, token in enumerate(argv[:-1]) if token == flag]


class FakeQmp:
    def __init__(self):
        self.calls = []

    def qmp_cmd(self, command: str, arguments=None, *, fatal=False, send_fd=None):
        self.calls.append((command, arguments, fatal, send_fd))
        if "fail" in command:
            msg = "simulated qmp error"
            raise RuntimeError(msg)
        return {"return": {"status": "running"}}

    def negotiate_capabilities(self):
        self.calls.append(("qmp_capabilities", None, False))
        return {"return": {}}


@pytest.fixture
def warnings(monkeypatch):
    collected = []
    monkeypatch.setattr(qemu_module.log, "fctwarn", lambda text, *rest: collected.append((text, *rest)))
    return collected


@pytest.fixture
def diagnostics(monkeypatch):
    collected = []
    monkeypatch.setattr(qemu_module.log, "diag", collected.append)
    return collected


def test_backend_new_delegates_to_qemu():
    generic = Backend({})
    assert type(generic) is Backend

    qemu_instance = Backend({"BACKEND": "qemu"})
    assert isinstance(qemu_instance, QemuBackend)

    class CustomBackend(Backend):
        pass

    custom = CustomBackend({"BACKEND": "qemu"})
    assert type(custom) is CustomBackend


def test_find_qemu_helpers(monkeypatch, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    qemu_img = bin_dir / "qemu-img"
    qemu_img.write_text("dummy")
    qemu_img.chmod(0o755)
    qemu_system = bin_dir / "qemu-system-x86_64"
    qemu_system.write_text("dummy")
    qemu_system.chmod(0o755)

    assert find_qemu_img([str(tmp_path / "empty"), str(bin_dir)]) == str(qemu_img)
    assert find_qemu_img([str(tmp_path / "empty")]) is None

    assert find_qemu_binary({}, environ={"QEMU": "/custom/qemu"}) == "/custom/qemu"
    assert find_qemu_binary({"QEMU": "x86_64"}, environ={}, directories=[str(bin_dir)]) == str(qemu_system)
    assert find_qemu_binary({"WORKER_CLASS": "qemu_x86_64,other"}, environ={}, directories=[str(bin_dir)]) == str(
        qemu_system
    )
    assert find_qemu_binary({}, environ={}, directories=[str(bin_dir)]) == str(qemu_system)
    assert find_qemu_binary({}, environ={}, directories=[str(tmp_path / "empty")]) is None


def test_check_firmware_and_bios(tmp_path, monkeypatch):
    ovmf = tmp_path / "ovmf-x86_64-ms-4m-code.bin"
    ovmf.write_text("ovmf")
    monkeypatch.setattr(qemu_module, "find_ovmf", lambda: str(ovmf))

    uefi_vars = {"UEFI": 1, "ARCH": "x86_64"}
    check_firmware(uefi_vars)
    assert uefi_vars["UEFI_PFLASH_CODE"] == str(ovmf)
    assert uefi_vars["UEFI_PFLASH_VARS"] == str(tmp_path / "ovmf-x86_64-ms-4m-vars.bin")

    monkeypatch.setattr(qemu_module, "find_ovmf", lambda: None)
    with pytest.raises(RuntimeError, match="No UEFI firmware can be found"):
        check_firmware({"UEFI": 1, "ARCH": "x86_64"}, seabios_locations=[])

    check_firmware({"UEFI": 1, "ARCH": "aarch64"})

    seabios_dir = tmp_path / "seabios"
    seabios_dir.mkdir()
    bios_bin = seabios_dir / "bios-256k.bin"
    bios_bin.write_text("seabios")
    bios_vars = {"BIOS": "bios-256k.bin"}
    check_firmware(bios_vars, seabios_locations=[str(seabios_dir)])
    assert bios_vars["BIOS"] == str(bios_bin)

    with pytest.raises(RuntimeError, match="not found in any of"):
        check_firmware({"BIOS": "missing.bin"}, seabios_locations=[str(tmp_path / "empty")])

    kernel_bin = tmp_path / "vmlinuz"
    kernel_bin.write_text("kernel")
    kernel_vars = {"KERNEL": str(kernel_bin)}
    check_firmware(kernel_vars)
    assert kernel_vars["KERNEL"] == str(kernel_bin.resolve())

    with pytest.raises(RuntimeError, match="missing, check KERNEL"):
        check_firmware({"KERNEL": str(tmp_path / "nonexistent")})


def test_check_laptop(tmp_path):
    check_laptop({})
    with pytest.raises(ValueError, match="invalid characters in LAPTOP"):
        check_laptop({"LAPTOP": "foo/bar"})
    with pytest.raises(ValueError, match="invalid characters in LAPTOP"):
        check_laptop({"LAPTOP": "../foo"})

    with pytest.raises(RuntimeError, match="no dmi data for"):
        check_laptop({"LAPTOP": "1"}, topdir=tmp_path)

    dmi_dir = tmp_path / "dmidata" / "hp_elitebook_820g1"
    dmi_dir.mkdir(parents=True)
    check_laptop({"LAPTOP": "1"}, topdir=tmp_path)


def test_assert_port_availability(monkeypatch):
    def fake_connect_success(self, address):
        return None

    def fake_connect_fail(self, address):
        raise OSError("Connection refused")

    monkeypatch.setattr(socket.socket, "connect", fake_connect_fail)
    assert assert_port_availability(12345, "test-service") == 0

    monkeypatch.setattr(socket.socket, "connect", fake_connect_success)
    with pytest.raises(RuntimeError, match="is already in use"):
        assert_port_availability(12345, "test-service")


def test_qemu_backend_qmp_and_dbus_methods(monkeypatch):
    backend = QemuBackend()
    backend.qmpsocket = FakeQmp()
    res = backend.handle_qmp_command({"execute": "status"})
    assert res == {"return": {"status": "running"}}
    res2 = backend.execute_qmp_command({"query": {"execute": "status"}})
    assert res2 == {"return": {"status": "running"}}

    backend.variables["QEMU_ONLY_EXEC"] = 1
    assert backend.handle_qmp_command({"execute": "status"}) is None
    del backend.variables["QEMU_ONLY_EXEC"]

    backend.qmpsocket = None
    with pytest.raises(RuntimeError, match="QMP socket not connected"):
        backend.handle_qmp_command({"execute": "status"})

    backend.expected_shutdown = True
    assert backend.handle_qmp_command({"execute": "query-status"}) == {"return": {"status": "shutdown"}}
    with pytest.raises(RuntimeError, match="QMP socket not connected"):
        backend.handle_qmp_command({"execute": "quit"})

    backend.qmpsocket = FakeQmp()
    assert backend.handle_qmp_command({"execute": "fail query-status"}) == {"return": {"status": "shutdown"}}
    with pytest.raises(RuntimeError, match="simulated qmp error"):
        backend.handle_qmp_command({"execute": "fail"})

    backend.expected_shutdown = False
    with pytest.raises(RuntimeError, match="simulated qmp error"):
        backend.handle_qmp_command({"execute": "fail"})

    monkeypatch.setattr(backend, "_dbus_do_call", lambda fn, *args: (0, "ok result"))
    status, msg = backend._dbus_call("set_vlan", "tap0", 42)
    assert status == 0
    assert msg == "ok result"

    monkeypatch.setattr(backend, "_dbus_do_call", lambda fn, *args: (1, "dbus failure"))
    with pytest.raises(RuntimeError, match="dbus failure"):
        backend._dbus_call("set_vlan", "tap0", 42)

    backend.variables["QEMU_NON_FATAL_DBUS_CALL"] = 1
    status, msg = backend._dbus_call("set_vlan", "tap0", 42)
    assert status is None
    assert msg is None


def test_qemu_backend_can_handle(warnings):
    backend = QemuBackend()
    assert backend.can_handle({"function": "other"}) is None
    assert backend.can_handle({"function": "snapshots"}) == {"ret": 1}

    backend.variables["QEMU_DISABLE_SNAPSHOTS"] = 1
    assert backend.can_handle({"function": "snapshots"}) is None
    del backend.variables["QEMU_DISABLE_SNAPSHOTS"]

    backend.variables["HDDMODEL"] = "nvme"
    assert backend.can_handle({"function": "snapshots"}) is None
    assert len(warnings) == 1
    assert "NVMe drives can not be migrated" in warnings[0][0]

    assert backend.can_handle({"function": "snapshots", "no_warn": True}) is None
    assert len(warnings) == 1


def test_qemu_backend_children_and_version(monkeypatch):
    backend = QemuBackend()
    calls = []

    class DummyProc:
        def __init__(self, pid):
            self.pid = pid

        def terminate(self):
            calls.append(("terminate", self.pid))

        def wait(self, timeout=None):
            calls.append(("wait", self.pid, timeout))

    monkeypatch.setattr(qemu_module.subprocess, "Popen", lambda cmd: DummyProc(999))
    pid = backend._start_child_process(["dummy-cmd"])
    assert pid == 999
    backend._stop_children_processes()
    assert ("terminate", 999) in calls
    assert ("wait", 999, 5) in calls
    assert backend._children_processes == []

    monkeypatch.setattr(qemu_module.osutils, "run", lambda *args: (0, "QEMU emulator version 8.2.0"))
    assert backend.determine_qemu_version("qemu-system-x86_64") == "8.2.0"
    assert backend.qemu_version == "8.2.0"

    monkeypatch.setattr(qemu_module.osutils, "run", lambda *args: (1, ""))
    assert not backend.determine_qemu_version("qemu-system-x86_64")
    assert not backend.qemu_version


def test_start_qemu_minimal_execution(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    backend = QemuBackend({
        "ARCH": "x86_64",
        "QEMU_NO_KVM": 1,
        "QEMU_NO_TABLET": 1,
        "QEMU_NO_FDC_SET": 1,
        "QEMU_VIRTIO_RNG": 0,
    })

    fake_qmp = FakeQmp()
    monkeypatch.setattr(backend, "_init_qemu_binaries", lambda: ("/usr/bin/qemu-system-x86_64", "/usr/bin/qemu-img"))
    monkeypatch.setattr(backend.proc, "init_blockdev_images", lambda: None)
    monkeypatch.setattr(backend.proc, "exec_qemu", lambda cmdline: 42)
    monkeypatch.setattr(backend.proc, "connect_qmp", lambda: fake_qmp)
    monkeypatch.setattr(qemu_module.osutils, "run", lambda *args: (0, ""))
    backend.start_qemu()

    assert backend.qemupipe == 42
    assert backend.qmpsocket is fake_qmp
    assert ("qmp_capabilities", None, False, None) in fake_qmp.calls
    assert ("cont", None, False, None) in fake_qmp.calls
    assert (tmp_path / "vars.json").exists()
    assert (tmp_path / "raid").is_dir()
    assert backend.select_read.get_name(42) == "qemu::start_qemu::qemu_pipe"
    assert backend.select_write.get_name(42) == "qemu::start_qemu::qemu_pipe"


def test_start_qemu_argv_matches_the_perl_builder(tmp_path, monkeypatch):
    fixture = {
        "ARCH": "x86_64",
        "QEMUCPUS": 2,
        "QEMURAM": 1024,
        "QEMU_NO_KVM": 1,
        "QEMU_NO_TABLET": 1,
        "QEMU_NO_FDC_SET": 1,
        "QEMU_VIRTIO_RNG": 0,
        "BOOTFROM": "d",
        "QEMU_APPEND": "version -M ?",
    }
    qemu_bin = "/usr/bin/qemu-system-x86_64"
    monkeypatch.setenv("QEMU", qemu_bin)

    workdir = tmp_path / "python"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    backend = QemuBackend(dict(fixture))
    captured: list[str] = []
    for name in ("configure_controllers", "configure_blockdevs", "configure_pflash", "init_blockdev_images"):
        monkeypatch.setattr(backend.proc, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(backend.proc, "exec_qemu", lambda cmdline: captured.extend(cmdline) or 42)
    monkeypatch.setattr(backend.proc, "connect_qmp", FakeQmp)

    backend.start_qemu()

    oracle_dir = tmp_path / "perl"
    oracle_dir.mkdir()
    (oracle_dir / "testresults").mkdir()
    vars_file = oracle_dir / "vars.json"
    vars_file.write_text(json.dumps(fixture), encoding="utf-8")
    script = oracle_dir / "oracle.pl"
    script.write_text(PERL_QEMU_ORACLE, encoding="utf-8")
    repo_root = Path(__file__).resolve().parents[1]
    perl = shutil.which("perl")
    assert perl is not None
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
        [
            perl,
            f"-I{repo_root}",
            f"-I{repo_root / 'external/os-autoinst-common/lib'}",
            str(script),
            str(vars_file),
            str(oracle_dir),
        ],
        cwd=repo_root,
        env=dict(os.environ),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    expected = result.stdout.split("\0")
    assert captured == expected
    assert captured[0] == qemu_bin


def test_start_qemu_defaults_follow_bmwqemu(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    default_disks = QemuBackend({"ARCH": "x86_64"})
    default_disks._prepare_settings()
    assert default_disks.variables["NUMDISKS"] == 1

    raid = QemuBackend({"ARCH": "x86_64", "RAIDLEVEL": 5})
    raid._prepare_settings()
    assert raid.variables["NUMDISKS"] == 4

    disabled = QemuBackend({"ARCH": "x86_64", "VIRTIO_CONSOLE": 0})
    disabled._prepare_settings()
    assert disabled.variables["VIRTIO_CONSOLE"] == 0

    enabled = QemuBackend({"ARCH": "x86_64", "VIRTIO_CONSOLE": 1})
    enabled._prepare_settings()
    assert enabled.variables["VIRTIO_CONSOLE"] == 1


def test_ppc_floppy_is_not_gated_by_qemu_no_fdc_set():
    backend = QemuBackend({"ARCH": "ppc64le", "QEMU_NO_FDC_SET": 1})
    builder = QemuBuilder()
    backend._add_audio_and_fdc(builder, "ppc64le")
    assert builder.params[-2:] == ["-global", "isa-fdc.fdtypeA=none"]

    x86 = QemuBuilder()
    QemuBackend({"ARCH": "x86_64", "QEMU_NO_FDC_SET": 1})._add_audio_and_fdc(x86, "x86_64")
    assert "-global" not in x86.params


def test_qemu_append_follows_perl_splitting():
    builder = QemuBuilder()
    QemuBackend._apply_qemu_append(builder, "-nographic -vga none")
    assert builder.params == ["--nographic", "-vga", "none"]

    builder = QemuBuilder()
    QemuBackend._apply_qemu_append(builder, "version -M ? - -chartest")
    assert builder.params == ["-version", "-M", "?", "-", "-chartest"]


def test_start_qemu_variants(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(qemu_module.osutils, "run", lambda *args: (0, "version 8.0"))

    # 1. Missing binaries
    b_no_img = QemuBackend()
    monkeypatch.setattr(qemu_module, "find_qemu_img", lambda: None)
    monkeypatch.setattr(qemu_module, "find_qemu_binary", lambda vars: "/usr/bin/qemu")
    with pytest.raises(RuntimeError, match="no kvm-img/qemu-img found"):
        b_no_img.start_qemu()

    b_no_bin = QemuBackend()
    monkeypatch.setattr(qemu_module, "find_qemu_img", lambda: "/usr/bin/qemu-img")
    monkeypatch.setattr(qemu_module, "find_qemu_binary", lambda vars: None)
    with pytest.raises(RuntimeError, match="no Qemu/KVM found"):
        b_no_bin.start_qemu()

    # 2. QEMU_ONLY_EXEC
    monkeypatch.setattr(qemu_module, "find_qemu_binary", lambda vars: "/usr/bin/qemu")
    b_only_exec = QemuBackend({"QEMU_ONLY_EXEC": 1, "ARCH": "x86_64", "VIRTIO_CONSOLE": 0})
    monkeypatch.setattr(b_only_exec.proc, "init_blockdev_images", lambda: None)
    monkeypatch.setattr(b_only_exec.proc, "exec_qemu", lambda cmd: 10)
    b_only_exec.start_qemu()
    assert b_only_exec.qemupipe == 10
    assert b_only_exec.qmpsocket is None

    # 3. KEEPHDDS / SKIPTO
    b_keep = QemuBackend({"KEEPHDDS": 1, "QEMU_ONLY_EXEC": 1})
    state_loaded = []
    monkeypatch.setattr(b_keep.proc, "load_state", lambda: state_loaded.append(True))
    monkeypatch.setattr(b_keep.proc, "init_blockdev_images", lambda: None)
    monkeypatch.setattr(b_keep.proc, "exec_qemu", lambda cmd: 11)
    b_keep.start_qemu()
    assert state_loaded == [True]


def test_start_qemu_comprehensive_builder_wiring(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    dmi_dir = tmp_path / "dmidata" / "my_laptop"
    dmi_dir.mkdir(parents=True)
    bin_file = dmi_dir / "smbios_type_1.bin"
    bin_file.write_text("bin")

    ipxe = tmp_path / "ipxe.lkrn"
    ipxe.write_text("ipxe")

    variables = {
        "ARCH": "aarch64",
        "QEMU_NO_KVM": 0,
        "QEMURAM": "2048",
        "QEMUMACHINE": "virt",
        "QEMUCPU": "cortex-a57",
        "OFFLINE_SUT": 1,
        "QEMU_HUGE_PAGES_PATH": "/dev/hugepages",
        "QEMU_BALLOON_TARGET": 512,
        "QEMU_VIRTIO_RNG": 1,
        "QEMU_SMBIOS": "type=1,serial=123",
        "LAPTOP": "my_laptop",
        "NBF": "storage_disk",
        "WORKER_HOSTNAME": "localhost",
        "BOOTFROM": "c",
        "BOOT_MENU_TIMEOUT": "3000",
        "FIDO2": 1,
        "QEMU_VIRTIO_KEYBOARD": 1,
        "VNC": 2,
        "VNC_EXTRA_VARS": "password=on",
        "VNCKB": "en-us",
        "VIRTIO_CONSOLE": 1,
        "QEMU_APPEND": "-nographic -vga none",
        "DELAYED_START": 1,
        "NICTYPE": "tap",
        "OVS_DEBUG": 1,
        "MULTIPATH": 1,
    }

    backend = QemuBackend(variables)
    fake_qmp = FakeQmp()

    monkeypatch.setattr(backend, "_init_qemu_binaries", lambda: ("/usr/bin/qemu-system-aarch64", "/usr/bin/qemu-img"))
    monkeypatch.setattr(backend, "determine_qemu_version", lambda bin: "8.2.0")
    backend.qemu_version = "8.2.0"
    monkeypatch.setattr(backend.proc, "init_blockdev_images", lambda: None)
    captured_cmd = []
    monkeypatch.setattr(backend.proc, "exec_qemu", lambda cmdline: captured_cmd.extend(cmdline) or 77)
    monkeypatch.setattr(backend.proc, "connect_qmp", lambda: fake_qmp)
    monkeypatch.setattr(qemu_module.osutils, "run", lambda *args: (0, ""))
    monkeypatch.setattr(qemu_module.os, "access", lambda path, mode: True)
    monkeypatch.setattr(backend, "_dbus_call", lambda fn, *args: (0, "ovs info"))
    monkeypatch.setattr(qemu_module.Path, "parents", [None, None, None, tmp_path])
    monkeypatch.setattr(
        qemu_module,
        "check_laptop",
        lambda vars, topdir=None: None,
    )

    def fake_socket_gethostbyname(name):
        return "127.0.0.1"

    monkeypatch.setattr(socket, "gethostbyname", fake_socket_gethostbyname)

    registry = ConsoleRegistry({}, env={"OS_AUTOINST_IMPL_CONSOLE_SUT": "python"}, classes={"vnc-base": DummyConsole})
    backend.console_registry = registry

    backend.start_qemu()

    assert backend.qemupipe == 77
    assert option_values(captured_cmd, "-m") == ["2048"]
    assert option_values(captured_cmd, "-machine") == ["virt"]
    assert option_values(captured_cmd, "-cpu") == ["cortex-a57"]
    assert option_values(captured_cmd, "-net") == ["none"]
    assert option_values(captured_cmd, "-mem-path") == ["/dev/hugepages"]
    devices = option_values(captured_cmd, "-device")
    assert "virtio-balloon,deflate-on-oom=on" in devices
    assert "virtio-rng-pci,rng=rng0" in devices
    assert "canokey,file=canokey" in devices
    assert "virtio-keyboard" in devices
    assert "virtio-serial" in devices
    assert "type=1,serial=123" in option_values(captured_cmd, "-smbios")
    assert any(
        value.startswith("file=") and "dmidata/my_laptop" in value for value in option_values(captured_cmd, "-smbios")
    )
    assert option_values(captured_cmd, "-append") == ["dhcp && sanhook iscsi:127.0.0.1::3260:1:storage_disk"]
    assert len(option_values(captured_cmd, "-vnc")) == 1
    assert option_values(captured_cmd, "-vnc") == [":2,share=force-shared,password=on"]
    assert option_values(captured_cmd, "-k") == ["en-us"]
    append_index = captured_cmd.index("--nographic")
    assert captured_cmd[append_index : append_index + 3] == ["--nographic", "-vga", "none"]
    assert "-nographic" not in captured_cmd
    assert "-enable-kvm" in captured_cmd
    assert ("cont", None, False, None) not in fake_qmp.calls


def test_start_qemu_vde_and_ofw_and_s390x(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    commands = []
    monkeypatch.setattr(qemu_module.osutils, "runcmd", lambda *args: commands.append(args) or 0)

    # VDE setup
    backend_vde = QemuBackend({
        "ARCH": "s390x",
        "NICTYPE": "vde",
        "NICVLAN": "100",
        "VDE_USE_SLIRP": 1,
        "QEMU_ONLY_EXEC": 1,
        "OFW": 1,
        "PXEBOOT": 1,
        "BOOTFROM": "d",
    })
    monkeypatch.setattr(backend_vde, "_init_qemu_binaries", lambda: ("/usr/bin/qemu-system-s390x", "/usr/bin/qemu-img"))
    monkeypatch.setattr(backend_vde, "determine_qemu_version", lambda bin: "")
    monkeypatch.setattr(backend_vde, "_start_child_process", lambda cmd: 123)
    monkeypatch.setattr(backend_vde.proc, "init_blockdev_images", lambda: None)
    monkeypatch.setattr(backend_vde.proc, "exec_qemu", lambda cmd: 55)
    backend_vde.start_qemu()

    assert any("port/create" in cmd for cmd in commands)
    assert any("vlan/create" in cmd for cmd in commands)


def test_start_qemu_nbf_errors(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    b1 = QemuBackend({"NBF": "target", "QEMU_ONLY_EXEC": 1})
    monkeypatch.setattr(b1, "_init_qemu_binaries", lambda: ("/usr/bin/qemu", "/usr/bin/qemu-img"))
    monkeypatch.setattr(b1, "determine_qemu_version", lambda bin: "")
    monkeypatch.setattr(b1.proc, "init_blockdev_images", lambda: None)
    with pytest.raises(RuntimeError, match="Need variable WORKER_HOSTNAME"):
        b1.start_qemu()

    b2 = QemuBackend({"NBF": "target", "WORKER_HOSTNAME": "badhost", "QEMU_ONLY_EXEC": 1})
    monkeypatch.setattr(b2, "_init_qemu_binaries", lambda: ("/usr/bin/qemu", "/usr/bin/qemu-img"))
    monkeypatch.setattr(b2, "determine_qemu_version", lambda bin: "")
    monkeypatch.setattr(b2.proc, "init_blockdev_images", lambda: None)

    def failing_gethostbyname(_name):
        raise OSError("DNS resolution failure")

    monkeypatch.setattr(socket, "gethostbyname", failing_gethostbyname)
    with pytest.raises(RuntimeError, match="Unable to determine worker IP"):
        b2.start_qemu()


def test_start_qemu_registers_and_selects_sut_without_vnc(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    backend = QemuBackend({"ARCH": "x86_64"})
    monkeypatch.setattr(backend, "_init_qemu_binaries", lambda: ("/usr/bin/qemu", "/usr/bin/qemu-img"))
    monkeypatch.setattr(backend, "determine_qemu_version", lambda bin: "")
    monkeypatch.setattr(backend.proc, "init_blockdev_images", lambda: None)
    monkeypatch.setattr(backend.proc, "exec_qemu", lambda cmd: 100)
    monkeypatch.setattr(backend.proc, "connect_qmp", lambda: FakeQmp())
    monkeypatch.setattr(qemu_module.osutils, "run", lambda *args: (0, ""))

    class FailingConsole(DummyConsole):
        def select(self):
            raise RuntimeError("Connection to VNC failed")

    registry = ConsoleRegistry({}, env={"OS_AUTOINST_IMPL_CONSOLE_SUT": "python"}, classes={"vnc-base": DummyConsole})
    backend.console_registry = registry
    backend.start_qemu()
    assert registry.console("sut").args["port"] == 5900

    failing = QemuBackend({"ARCH": "x86_64"})
    monkeypatch.setattr(failing, "_init_qemu_binaries", lambda: ("/usr/bin/qemu", "/usr/bin/qemu-img"))
    monkeypatch.setattr(failing, "determine_qemu_version", lambda bin: "")
    monkeypatch.setattr(failing.proc, "init_blockdev_images", lambda: None)
    monkeypatch.setattr(failing.proc, "exec_qemu", lambda cmd: 100)
    monkeypatch.setattr(failing.proc, "connect_qmp", lambda: FakeQmp())
    failing.console_registry = ConsoleRegistry(
        {}, env={"OS_AUTOINST_IMPL_CONSOLE_SUT": "python"}, classes={"vnc-base": FailingConsole}
    )
    with pytest.raises(RuntimeError, match="Connection to VNC failed"):
        failing.start_qemu()


def test_do_start_vm_calls_start_qemu():
    backend = QemuBackend()
    called = []
    backend.start_qemu = lambda: called.append(True)
    res = backend.do_start_vm()
    assert res == {}
    assert called == [True]


def test_dbus_do_call(monkeypatch):
    calls = []
    monkeypatch.setattr(qemu_module.osutils, "run", lambda *args: calls.append(args) or (0, "output"))
    status, out = QemuBackend._dbus_do_call("get_status", "arg1")
    assert status == 0
    assert out == "output"
    assert "busctl" in calls[0]


def test_find_qemu_binary_fallbacks(tmp_path):
    assert find_qemu_binary({"QEMU": "nonexistent"}, environ={}, directories=[str(tmp_path)]) is None
    assert (
        find_qemu_binary({"WORKER_CLASS": "qemu_x86_64,qemu_other"}, environ={}, directories=[str(tmp_path / "empty")])
        is None
    )


def test_check_uefi_and_laptop_variations(tmp_path):
    uefi_vars = {"UEFI": 1, "ARCH": "x86_64", "UEFI_PFLASH_CODE": "/path/to/CODE.fd"}
    check_firmware(uefi_vars)
    assert uefi_vars["UEFI_PFLASH_VARS"] == "/path/to/VARS.fd"

    dmi_dir = tmp_path / "dmidata" / "dell_e6330"
    dmi_dir.mkdir(parents=True)
    check_laptop({"LAPTOP": "dell_e6330"}, topdir=tmp_path)


def test_add_network_devices_branches(tmp_path):
    backend = QemuBackend({
        "NICTYPE": "user",
        "NICMODEL": "virtio-net",
        "NICTYPE_USER_OPTIONS": "hostfwd=tcp::20002-:22",
        "QEMU_ENABLE_SMBD": 1,
        "NICPCIADDR": 3,
        "PXEBOOT": 1,
    })
    builder = QemuBuilder()
    settings = {"count": 1, "nicmac": ["52:54:00:12:34:56"]}
    backend._add_network_devices(builder, tmp_path / "raid", settings)
    netdevs = option_values(builder.params, "-netdev")
    assert netdevs[0].split(",") == [
        "user",
        "id=qanet0",
        "hostfwd=tcp::20002-:22",
        f"smb={tmp_path}",
    ]
    assert option_values(builder.params, "-device") == [
        "virtio-net,netdev=qanet0,mac=52:54:00:12:34:56,bootindex=1,bus=pci.0,addr=0x3"
    ]

    backend_multi = QemuBackend({
        "NICTYPE": "user",
        "NICMODEL": "virtio-net",
        "NICPCIADDR": 3,
        "PXEBOOT": 1,
    })
    builder_multi = QemuBuilder()
    backend_multi._add_network_devices(
        builder_multi,
        tmp_path / "raid",
        {"count": 2, "nicmac": ["52:54:00:12:00:00", "52:54:00:12:00:01"]},
    )
    assert option_values(builder_multi.params, "-netdev") == ["user,id=qanet0", "user,id=qanet1"]
    assert option_values(builder_multi.params, "-device") == [
        "virtio-net,netdev=qanet0,mac=52:54:00:12:00:00,bootindex=1,bus=pci.0,addr=0x3",
        "virtio-net,netdev=qanet1,mac=52:54:00:12:00:01,bootindex=2,bus=pci.0,addr=0x4",
    ]

    backend_tap = QemuBackend({"NICTYPE": "tap", "NICMODEL": "virtio-net"})
    builder_tap = QemuBuilder()
    backend_tap._add_network_devices(
        builder_tap,
        tmp_path / "raid",
        {"count": 1, "tapdev": ["tap0"], "tapscript": ["no"], "tapdownscript": ["no"], "nicmac": ["52:54:00:12:34:56"]},
    )
    assert option_values(builder_tap.params, "-netdev") == ["tap,id=qanet0,ifname=tap0,script=no,downscript=no"]
    assert option_values(builder_tap.params, "-device") == ["virtio-net,netdev=qanet0,mac=52:54:00:12:34:56"]

    backend_vde = QemuBackend({"NICTYPE": "vde", "NICMODEL": "virtio-net", "VDE_PORT": 4})
    builder_vde = QemuBuilder()
    backend_vde._add_network_devices(
        builder_vde,
        tmp_path / "raid",
        {"count": 1, "nicmac": ["52:54:00:12:34:56"]},
    )
    assert option_values(builder_vde.params, "-netdev") == ["vde,id=qanet0,sock=./vde.ctl,port=4"]

    backend_bad = QemuBackend({"NICTYPE": "bad_type", "NICMODEL": "virtio-net"})
    with pytest.raises(ValueError, match="unknown NICTYPE"):
        backend_bad._add_network_devices(
            QemuBuilder(), tmp_path / "raid", {"count": 1, "nicmac": ["52:54:00:12:34:56"]}
        )


def test_add_boot_and_audio_and_input_branches(tmp_path):
    backend = QemuBackend({
        "ARCH": "x86_64",
        "PXEBOOT": "once",
        "BIOS": str(tmp_path / "bios.bin"),
        "KERNEL": str(tmp_path / "kernel"),
        "INITRD": str(tmp_path / "initrd"),
        "APPEND": "console=ttyS0",
        "QEMU_AUDIODEV": "ac97",
        "QEMU_AUDIOBACKEND": "alsa",
    })
    backend.qemu_version = "8.2.0"
    (tmp_path / "bios.bin").write_text("b")
    (tmp_path / "kernel").write_text("k")
    (tmp_path / "initrd").write_text("i")
    builder = QemuBuilder()
    backend._add_boot(builder, "x86_64")
    backend._add_audio_and_fdc(builder, "x86_64")
    backend._add_input(builder, "x86_64", use_usb_kbd=True)
    cmd = " ".join(builder.params)
    assert "once=n" in cmd
    assert "-bios" in cmd
    assert "-kernel" in cmd
    assert "-initrd" in cmd
    assert "-append console=ttyS0" in cmd
    assert "-audiodev alsa,id=snd0" in cmd
    assert "-device ac97,audiodev=snd0" in cmd
    assert "-device usb-kbd" in cmd

    backend_old = QemuBackend({"ARCH": "x86_64", "QEMU_SOUNDHW": "sb16"})
    backend_old.qemu_version = "4.0.0"
    builder_old = QemuBuilder()
    backend_old._add_audio_and_fdc(builder_old, "x86_64")
    assert "-soundhw sb16" in " ".join(builder_old.params)


def test_start_qemu_vnc_legacy_console_and_vde_vlan_zero(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    backend = QemuBackend({
        "ARCH": "x86_64",
        "VNC": 1,
        "NUMDISKS": 1,
        "NICTYPE": "vde",
        "NICVLAN": "0",
        "VDE_USE_SLIRP": 1,
        "QEMU_APPEND": " -vga none - ",
    })
    monkeypatch.setattr(backend, "_init_qemu_binaries", lambda: ("/usr/bin/qemu", "/usr/bin/qemu-img"))
    monkeypatch.setattr(backend, "determine_qemu_version", lambda bin: "")
    monkeypatch.setattr(backend.proc, "init_blockdev_images", lambda: None)
    monkeypatch.setattr(backend.proc, "exec_qemu", lambda cmd: 101)
    fake_qmp = FakeQmp()
    monkeypatch.setattr(backend.proc, "connect_qmp", lambda: fake_qmp)
    monkeypatch.setattr(qemu_module.osutils, "run", lambda *args: (0, ""))
    monkeypatch.setattr(qemu_module.osutils, "runcmd", lambda *args: 0)
    monkeypatch.setattr(backend, "_start_child_process", lambda cmd: 99)

    backend.start_qemu()
    assert backend.qemupipe == 101


def test_start_qemu_tap_and_snapshots_branches(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    backend_tap = QemuBackend({
        "ARCH": "x86_64",
        "NICTYPE": "tap",
        "OVS_DEBUG": 1,
        "BOOTFROM": "c",
        "QEMU_VIDEO_DEVICE": "virtio-vga-gl",
    })
    monkeypatch.setattr(backend_tap, "_init_qemu_binaries", lambda: ("/usr/bin/qemu", "/usr/bin/qemu-img"))
    monkeypatch.setattr(backend_tap, "determine_qemu_version", lambda bin: "")
    monkeypatch.setattr(backend_tap.proc, "init_blockdev_images", lambda: None)
    captured = []
    monkeypatch.setattr(backend_tap.proc, "exec_qemu", lambda cmd: captured.extend(cmd) or 88)
    monkeypatch.setattr(backend_tap.proc, "connect_qmp", lambda: FakeQmp())
    dbus_calls = []
    monkeypatch.setattr(backend_tap, "_dbus_call", lambda fn, *args: dbus_calls.append((fn, args)) or (0, "ovs info"))

    backend_tap.start_qemu()
    assert backend_tap.qemupipe == 88
    assert ("set_vlan", ("tap254", 0)) in dbus_calls
    assert ("show", ()) in dbus_calls
    assert option_values(captured, "-boot") == ["order=c"]
    assert "-only-migratable" not in captured

    backend_tap.proc.stop_qemu = lambda: None
    backend_tap.stop_qemu()
    assert ("unset_vlan", ("tap254", 0)) in dbus_calls
    assert backend_tap.allocated_networks == 0
    backend_tap.stop_qemu()
    assert [call for call in dbus_calls if call[0] == "unset_vlan"] == [("unset_vlan", ("tap254", 0))]

    backend_tap_nodebug = QemuBackend({
        "ARCH": "x86_64",
        "NICTYPE": "tap",
        "BOOTFROM": "c",
    })
    monkeypatch.setattr(backend_tap_nodebug, "_init_qemu_binaries", lambda: ("/usr/bin/qemu", "/usr/bin/qemu-img"))
    monkeypatch.setattr(backend_tap_nodebug, "determine_qemu_version", lambda bin: "")
    monkeypatch.setattr(backend_tap_nodebug.proc, "init_blockdev_images", lambda: None)
    monkeypatch.setattr(backend_tap_nodebug.proc, "exec_qemu", lambda cmd: 87)
    monkeypatch.setattr(backend_tap_nodebug.proc, "connect_qmp", lambda: FakeQmp())
    backend_tap_nodebug._dbus_call = lambda fn, *args: (0, "")
    backend_tap_nodebug.start_qemu()
    assert backend_tap_nodebug.qemupipe == 87

    backend_vde_no_slirp = QemuBackend({
        "NICTYPE": "vde",
        "QEMU_ONLY_EXEC": 1,
        "QEMU_DISABLE_SNAPSHOTS": 1,
    })
    monkeypatch.setattr(backend_vde_no_slirp, "_init_qemu_binaries", lambda: ("/usr/bin/qemu", "/usr/bin/qemu-img"))
    monkeypatch.setattr(backend_vde_no_slirp, "determine_qemu_version", lambda bin: "")
    monkeypatch.setattr(backend_vde_no_slirp.proc, "init_blockdev_images", lambda: None)
    monkeypatch.setattr(backend_vde_no_slirp.proc, "exec_qemu", lambda cmd: 89)
    monkeypatch.setattr(qemu_module.osutils, "runcmd", lambda *args: 0)
    backend_vde_no_slirp.start_qemu()
    assert backend_vde_no_slirp.qemupipe == 89
