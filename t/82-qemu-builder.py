# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

# ruff: file-ignore[unused-method-argument, undocumented-public-class, undocumented-public-method, undocumented-public-function, undocumented-public-init, no-self-use, private-member-access]
from types import SimpleNamespace

import pytest
from os_autoinst.qemu import builder as builder_module
from os_autoinst.qemu import network
from os_autoinst.qemu.builder import QemuBuilder, is_arm, is_ppc, is_riscv, is_s390x, is_x86


def test_architecture_helpers():
    assert is_arm("aarch64")
    assert is_arm("armv7l")
    assert not is_arm("x86_64")
    assert is_ppc("ppc64le")
    assert not is_ppc("x86_64")
    assert is_riscv("riscv64")
    assert not is_riscv("x86_64")
    assert is_s390x("s390x")
    assert not is_s390x("x86_64")
    assert is_x86("i586")
    assert is_x86("x86_64")
    assert not is_x86("aarch64")


def test_builder(monkeypatch, tmp_path):  # ruff: ignore[too-many-statements]
    builder = QemuBuilder()
    builder.static_param("S")
    builder.static_param("m", "1024")
    assert builder.params == ["-S", "-m", "1024"]
    variables = {
        "ARCH": "x86_64",
        "QEMUCPUS": 2,
        "QEMURAM": 1024,
        "QEMUMACHINE": "pc",
        "QEMUCPU": "host",
        "BOOTFROM": "d",
        "VNC": 1,
        "QEMU_APPEND": "version -M ?",
        "QEMU_NO_KVM": True,
        "QEMU_NO_FDC_SET": True,
    }
    builder.hw_args(variables)
    assert "-machine" in builder.params
    assert "order=d" in builder.params
    assert "share=force-shared" in " ".join(builder.params)
    assert "-version" in builder.params
    assert builder.cmdline()[0] == "qemu-kvm"

    numa = QemuBuilder()
    numa.with_numa({"QEMU_NUMA": True, "QEMUCPUS": 2, "QEMURAM": 1025})
    assert "memory-backend-ram,size=513m,id=m0" in numa.params
    assert QemuBuilder().with_numa({}).params == []

    tap = QemuBuilder()
    tap.with_network({
        "NICTYPE": "tap",
        "NICMODEL": "virtio-net",
        "NICMAC": "52:54:00:12:34:56",
        "WORKER_INSTANCE": 3,
        "PXEBOOT": True,
    })
    assert any("ifname=tap2" in item for item in tap.params)
    vde = QemuBuilder()
    vde.with_network({"NICTYPE": "vde", "NICMODEL": "virtio-net", "VDE_SOCKETDIR": "/run/vde", "VDE_PORT": 3})
    assert any("vde,id=qanet0" in item for item in vde.params)
    with pytest.raises(ValueError, match="unknown NICTYPE"):
        QemuBuilder().with_network({"NICTYPE": "bad", "NICMODEL": "x"})
    offline = QemuBuilder().hw_args({
        "ARCH": "x86_64",
        "QEMUCPUS": 1,
        "QEMURAM": 1,
        "OFFLINE_SUT": True,
        "QEMU_NO_KVM": True,
    })
    assert "none" in offline.params
    assert QemuBuilder().with_network({"NICTYPE": "user", "NICMODEL": "x", "QEMU_ENABLE_SMBD": True}).params

    boot = QemuBuilder()
    boot.with_boot({"BOOTFROM": "d", "PXEBOOT": "once", "UEFI": True, "BOOT_MENU": True}, "x86_64")
    assert "menu=on,splash-time=5000" in boot.params
    assert QemuBuilder().with_boot({"BOOTFROM": "c", "BOOT_MENU": 0}, "aarch64").params == []
    assert "order=c" in QemuBuilder().with_boot({"BOOTFROM": "c"}, "x86_64").params
    assert "once=d" in QemuBuilder().with_boot({}, "x86_64").params
    assert "n" in QemuBuilder().with_boot({"PXEBOOT": "n"}, "x86_64").params

    assert QemuBuilder().with_vnc(1).params[-1] == ":1,share=force-shared"
    assert ":2,share=force-shared extra" in QemuBuilder().with_vnc(2, "extra").params
    assert QemuBuilder().with_qmp().params
    pci = QemuBuilder().with_pci("pci.0")
    assert pci.proc.controller_conf.get_controller("pci.0").model == "pci-bridge"
    assert QemuBuilder().with_nbd("nbd0", "localhost", 10809).params
    assert any(
        "export=disk" in item for item in QemuBuilder().with_nbd("nbd0", "localhost", 10809, "disk", tls=True).params
    )
    drive_builder = QemuBuilder().add_controller("virtio-scsi-pci", "scsi0").add_drive("hd0", "virtio-blk", "1G")
    assert any("scsi0" in item for item in drive_builder.cmdline())
    with pytest.raises(ValueError, match="unknown/unsupported boot order"):
        QemuBuilder().hw_args({"ARCH": "x86_64", "QEMUCPUS": 1, "QEMURAM": 1, "BOOTFROM": "bad", "QEMU_NO_KVM": True})
    monkeypatch.setattr(builder_module, "os", SimpleNamespace(access=lambda *_args: True, R_OK=4))
    kvm = QemuBuilder().hw_args({
        "ARCH": "x86_64",
        "QEMUCPUS": 1,
        "QEMURAM": 1,
        "QEMU_VIRTIO_RNG": 0,
        "NICTYPE": "tap",
        "NICMAC": "aa",
    })
    assert "-enable-kvm" in kvm.params
    assert "rng-random,filename=/dev/urandom,id=rng0" not in kvm.params
    assert (
        QemuBuilder()
        .hw_args({"ARCH": "x86_64", "QEMUCPUS": 1, "QEMURAM": 1, "BOOT_HDD_IMAGE": True, "QEMU_NO_KVM": True})
        .bootfrom
        == "disk"
    )
    assert QemuBuilder()._bootfrom({"BOOTFROM": "disk"}) == "disk"
    assert QemuBuilder()._bootfrom({"BOOTFROM": "net"}) == "net"
    smp = QemuBuilder().with_smp({
        "QEMUCPUS": 2,
        "QEMUSOCKETS": 1,
        "QEMUDIES": 1,
        "QEMUCLUSTERS": 1,
        "QEMUCORES": 1,
        "QEMUTHREADS": 1,
    })
    assert any("sockets=1" in str(item) for item in smp.params)
    pci_network = QemuBuilder().with_network({"NICTYPE": "user", "NICMODEL": "virtio-net", "NICPCIADDR": 3})
    assert any("bus=pci.0 addr=0x3" in item for item in pci_network.params)
    auto_menu = QemuBuilder().with_boot({"BOOTFROM": "c"}, "aarch64")
    assert any("menu=on" in item for item in auto_menu.params)


def test_network_helpers(monkeypatch):
    assert network.generate_mac(0, 0) == "52:54:00:12:00:00"
    assert network.generate_mac(511, 3) == "52:54:00:12:c1:ff"
    assert network.tap_device_name(None, 0) == "tap254"
    assert network.tap_device_name("manual", 1) == "tap318"
    assert network.tap_device_name(3, 1) == "tap66"
    settings = network.network_settings({"NICMAC": "a,b", "NICVLAN": "1,2", "TAPDEV": "tap0,auto"})
    assert settings["count"] == 2
    assert settings["tapdev"][1].startswith("tap")
    offline = network.network_settings({"OFFLINE_SUT": True})
    assert offline["count"] == 0
    existing = network.network_settings({"TAPDEV": "tap0"})
    assert existing["tapdev"] == ["tap0"]

    calls = []
    monkeypatch.setattr(network.osutils, "run", lambda *_args: (0, ""))
    monkeypatch.setattr(network.osutils, "run", lambda *_args: calls.append(_args) or (0, ""))
    network.tap_create("tap0")
    network.tap_delete("tap0")
    network.ovs_add_port("br0", "tap0")
    network.ovs_delete_port("br0", "tap0")
    assert len(calls) == 4
    monkeypatch.setattr(network.osutils, "run", lambda *_args: (1, "error"))
    for function, args in (
        (network.tap_create, ("tap0",)),
        (network.tap_delete, ("tap0",)),
        (network.ovs_add_port, ("br0", "tap0")),
        (network.ovs_delete_port, ("br0", "tap0")),
    ):
        with pytest.raises(RuntimeError, match="error"):
            function(*args)
