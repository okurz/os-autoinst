# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

# ruff: file-ignore[unused-method-argument, undocumented-public-class, undocumented-public-method, undocumented-public-function, undocumented-public-init, no-self-use, private-member-access]
import json
import shutil
import socket
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from os_autoinst.qemu import builder as builder_module
from os_autoinst.qemu import network
from os_autoinst.qemu import proc as proc_module
from os_autoinst.qemu.blockdev import BlockDev, BlockDevConf
from os_autoinst.qemu.builder import QemuBuilder, is_arm, is_ppc, is_riscv, is_s390x, is_x86
from os_autoinst.qemu.controller import ControllerConf, DriveController
from os_autoinst.qemu.drive import DriveDevice, DrivePath
from os_autoinst.qemu.mutparams import MutParams
from os_autoinst.qemu.pflash import PFlashDevice
from os_autoinst.qemu.proc import Proc
from os_autoinst.qemu.qmp import ERR_NO_SOCKET, ERR_QEMU_GONE, QmpClient, QmpError
from os_autoinst.qemu.snapshot import Snapshot, SnapshotConf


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


def test_mutparams_abstract():

    params = MutParams()
    with pytest.raises(NotImplementedError):
        params.gen_cmdline()
    with pytest.raises(NotImplementedError):
        params.to_map()
    with pytest.raises(NotImplementedError):
        params.from_map({})
    with pytest.raises(NotImplementedError):
        params.has_state()
    target = []
    MutParams.push_ifdef(target, "x=", None)
    MutParams.push_ifdef(target, "x=", 1)
    assert target == ["x=1"]


def test_snapshot_model():
    first = Snapshot()
    assert first.sequence == -1
    assert first.equals(Snapshot(-1, "other"))
    assert first.to_map() == {"sequence": -1, "name": "none"}
    assert first.gen_cmdline() == []
    assert first.has_state() is False
    loaded = Snapshot().from_map({"sequence": 3, "name": "three"})
    assert loaded.sequence == 3

    conf = SnapshotConf()
    assert conf.gen_cmdline() == []
    assert conf.has_state() is False
    one = conf.add_snapshot("one")
    two = conf.add_snapshot("two")
    assert conf.gen_cmdline() == ["-incoming", "defer"]
    assert conf.get_snapshot(1) is one
    with pytest.raises(ValueError, match="Could not find snapshot"):
        conf.get_snapshot(99)
    assert conf.revert_to_snapshot("one") is one
    with pytest.raises(ValueError, match="Could not find snapshot 'missing'"):
        conf.revert_to_snapshot("missing")
    state = conf.to_map()
    assert state == {"snapshots": [{"sequence": 1, "name": "one"}]}
    restored = SnapshotConf().from_map({"snapshots": [{"sequence": 1, "name": "one"}]})
    assert restored.head.name == "one"
    with pytest.raises(ValueError, match="Sequence mismatch"):
        SnapshotConf().from_map({"snapshots": [{"sequence": 2, "name": "bad"}]})
    assert two.sequence == 2


def test_controller_conf():
    controller = DriveController("virtio-scsi-pci", "scsi0")
    assert controller.gen_cmdline() == ["-device", "virtio-scsi-pci,id=scsi0"]
    assert controller.to_map() == {"model": "virtio-scsi-pci", "id": "scsi0"}
    assert controller.has_state() is True
    assert DriveController().has_state() is False
    conf = ControllerConf()
    assert conf.gen_cmdline() == []
    assert conf.has_state() is False
    conf.add_controller("virtio-scsi-pci", "scsi0")
    conf.add_controller("qemu-xhci", "xhci0")
    assert conf.get_controller("scsi0").id == "scsi0"
    assert conf.get_controller("missing") is None
    assert [item.id for item in conf.get_controllers("scsi")] == ["scsi0"]
    assert conf.gen_cmdline() == [
        "-device",
        "virtio-scsi-pci,id=scsi0",
        "-device",
        "qemu-xhci,id=xhci0",
    ]
    restored = ControllerConf().from_map(conf.to_map())
    assert restored.has_state() is True
    assert restored.get_controller("xhci0").model == "qemu-xhci"


def test_blockdev_model(tmp_path):
    base = BlockDev().configure("hd0", "raid/hd0", "10G")
    assert base.node_name == "hd0"
    assert base.gen_cmdline() == [
        "-blockdev",
        "driver=file,node-name=hd0-file,filename=raid/hd0,cache.no-flush=on",
        "-blockdev",
        "driver=qcow2,node-name=hd0,file=hd0-file,cache.no-flush=on,discard=unmap",
    ]
    base.needs_creating = True
    assert base.gen_qemu_img_cmdlines() == [["create", "-f", "qcow2", "raid/hd0", "10G"]]
    assert base.gen_unlink_list() == ["raid/hd0"]
    base.needs_creating = False
    overlay = BlockDev().configure("hd0-overlay0", "raid/hd0-overlay0", "10G")
    overlay.backing_file = base
    base.overlay = overlay
    assert base.overlay is overlay
    assert overlay.gen_qemu_img_cmdlines() == []
    overlay.needs_creating = True
    assert overlay.gen_qemu_img_cmdlines() == [
        ["create", "-f", "qcow2", "-F", "qcow2", "-b", "raid/hd0", "raid/hd0-overlay0", "10G"]
    ]
    assert base.gen_unlink_list() == []
    state = overlay.to_map()
    assert state["snapshot"] == -1
    snapshot_conf = SnapshotConf()
    restored = BlockDev().from_map([state, base.to_map()], snapshot_conf)
    assert restored.file == "raid/hd0-overlay0"
    assert restored.backing_file.file == "raid/hd0"
    assert BlockDev().configure("x", "x.qcow2", 1).deduce_driver().driver == "qcow2"
    assert BlockDev().configure("x", "x.vmdk", 1).deduce_driver().driver == "vmdk"
    assert BlockDev().configure("x", "x.raw", 1).deduce_driver().driver == "raw"
    assert BlockDev().has_state() is False


def test_drive_device():
    base = BlockDev().configure("hd0", "raid/hd0", "10G")
    device = DriveDevice(base, "virtio-blk", "hd0")
    assert device.node_name() == "hd0-device"
    assert device.generated_node_name(1, None) == "hd0-device"
    assert device.generated_node_name(2, "path0") == "hd0-device-path0"
    assert device.gen_cmdline() == [
        *base.gen_cmdline(),
        "-device",
        "virtio-blk,id=hd0-device,drive=hd0",
    ]
    assert device.gen_qemu_img_cmdlines() == []
    assert drive_convert(device) == ["convert", "-c", "-W", "-O", "qcow2", "raid/hd0", "out/hd0"]
    assert drive_convert(device, compress=False) == ["convert", "-O", "qcow2", "raid/hd0", "out/hd0"]
    assert device.gen_unlink_list() == []
    overlays = []
    device.for_each_overlay(overlays.append)
    assert overlays == [base]
    state = device.to_map()
    restored = DriveDevice().from_map(state, ControllerConf(), SnapshotConf())
    assert restored.id == "hd0"
    assert restored.has_state() is True

    path = DrivePath("path0", DriveController("virtio-scsi-pci", "scsi0"))
    device.paths = [path, DrivePath("path1", DriveController("virtio-scsi-pci", "scsi1"))]
    device.bootindex = 0
    device.serial = "serial"
    device.num_queues = 4
    device.sector_size = 512
    assert any("share-rw=true" in item for item in device.gen_cmdline())
    assert any("bootindex=0" in item for item in device.gen_cmdline())
    assert any("num_queues=4" in item for item in device.gen_cmdline())
    assert any("logical_block_size=512" in item for item in device.gen_cmdline())
    mapped = path.to_map()
    assert mapped == {"id": "path0", "controller": "scsi0"}
    assert DrivePath().gen_cmdline() == []
    assert DrivePath().has_state() is False
    assert DrivePath().from_map({"id": "path0", "controller": None}, ControllerConf()).controller is None

    empty = DriveDevice()
    assert empty.gen_cmdline() == ["-device", "None,id=None-device,drive="]
    assert empty.gen_qemu_img_cmdlines() == []
    assert empty.gen_unlink_list() == []

    pflash = PFlashDevice()
    pflash.drive = base
    pflash.id = "pflash"
    pflash.unit = 0
    pflash.readonly = "on"
    assert pflash.gen_cmdline() == [
        "-drive",
        "id=hd0,if=pflash,file=raid/hd0,unit=0,readonly=on",
    ]


def drive_convert(device, *, compress=True):
    return device.gen_qemu_img_convert("out", "hd0", compress=compress)


def test_blockdev_conf(tmp_path):  # ruff: ignore[too-many-locals]
    conf = BlockDevConf()
    assert conf.has_state() is False
    with pytest.raises(ValueError, match="PFlash drives are not supported"):
        conf.push_new_drive_dev("p", BlockDev(), "pflash")
    drive = conf.add_new_drive("hd0", "virtio-blk", "10G")
    assert drive.drive.file == "raid/hd0"
    existing = conf.add_existing_drive("hd1", "base.qcow2", "virtio-blk", "20G", num_queues=2, sector_size=4096)
    assert existing.drive.backing_file.driver == "qcow2"
    iso = conf.add_iso_drive("cd0", "image.iso", "scsi-cd", "1G")
    assert iso.drive.backing_file.driver == "raw"
    pflash = conf.add_pflash_drive("pflash", "firmware.bin", "1M")
    assert pflash.drive.backing_file.driver == "raw"
    controller = ControllerConf().add_controller("virtio-scsi-pci", "scsi0")
    path = conf.add_path_to_drive("path0", drive, controller)
    assert path.controller is controller
    snapshots = SnapshotConf()
    snapshot = snapshots.add_snapshot("snap")
    overlay = conf.add_snapshot_to_drive(drive, snapshot)
    assert overlay.snapshot is snapshot
    state = conf.to_map()
    restored = BlockDevConf().from_map(state, ControllerConf(), snapshots)
    assert restored.has_state() is True
    assert any(isinstance(item, PFlashDevice) for item in restored.drives)
    assert conf.gen_cmdline()
    assert conf.gen_qemu_img_cmdlines()
    assert conf.gen_unlink_list()
    assert conf.gen_qemu_img_convert("hd1", "out", "name", compress=True)
    assert conf.for_each_drive(lambda item: item) is conf
    conf.mark_all_created()
    assert all(not item.needs_creating for item in overlay.gen_qemu_img_cmdlines())

    revert_conf = BlockDevConf()
    reverting = revert_conf.add_new_drive("hd0", "virtio-blk", "10G")
    revert_conf.mark_all_created()
    revert_snapshots = SnapshotConf()
    first = revert_snapshots.add_snapshot("first")
    second = revert_snapshots.add_snapshot("second")
    revert_conf.add_snapshot_to_drive(reverting, first)
    revert_conf.add_snapshot_to_drive(reverting, second)
    deleted = revert_conf.revert_to_snapshot(reverting, first)
    assert deleted
    with pytest.raises(ValueError, match="does not contain snapshot"):
        revert_conf.revert_to_snapshot(reverting, Snapshot(99, "missing"))
    only_snapshot = BlockDevConf().add_new_drive("hd0", "virtio-blk", "1G")
    snap_conf = SnapshotConf()
    snap = snap_conf.add_snapshot("only")
    only_snapshot.drive.snapshot = snap
    with pytest.raises(ValueError, match="is a snapshot"):
        BlockDevConf().revert_to_snapshot(only_snapshot, snap)


def test_proc_img_fields(monkeypatch):
    proc = Proc()
    monkeypatch.setattr(proc_module.osutils, "run", lambda *_args: (0, '{"virtual-size": 42, "format": "qcow2"}'))
    assert proc.get_img_size("image") == 42
    assert proc.get_img_format("image") == "qcow2"
    monkeypatch.setattr(
        proc_module.osutils, "run", lambda *_args: (0, 'get_mempolicy: Operation not permitted{"virtual-size": 1}')
    )
    assert proc.get_img_size("image") == 1
    monkeypatch.setattr(proc_module.osutils, "run", lambda *_args: (0, "not json"))
    with pytest.raises(ValueError, match="not json"):
        proc.get_img_json_field("image", "format")
    monkeypatch.setattr(proc_module.osutils, "run", lambda *_args: (0, '{"other": 1}'))
    with pytest.raises(ValueError, match="No format field"):
        proc.get_img_json_field("image", "format")


def test_proc_controllers():
    proc = Proc()
    variables = {
        "HDDMODEL": "scsi-hd",
        "CDMODEL": "scsi-cd",
        "ARCH": "x86_64",
        "MULTIPATH": True,
        "ATACONTROLLER": "ich9-ahci",
        "USBBOOT": True,
    }
    proc.configure_controllers(variables)
    assert variables["SCSICONTROLLER"] == "virtio-scsi-pci"
    assert [item.id for item in proc.controller_conf.controllers] == ["scsi0", "scsi1", "ahci0", "xhci0"]
    with pytest.raises(ValueError, match="Set HDDMODEL"):
        Proc().configure_controllers({"HDDMODEL": "virtio-scsi-pci", "CDMODEL": ""})
    s390 = {}
    Proc().configure_controllers({"HDDMODEL": "scsi-hd", "CDMODEL": "", "ARCH": "s390x"})
    assert "SCSICONTROLLER" not in s390
    default = {}
    Proc().configure_controllers({"HDDMODEL": "", "CDMODEL": ""})
    assert default == {}


def test_proc_blockdevs(monkeypatch, tmp_path):  # ruff: ignore[too-many-statements]
    proc = Proc()
    variables = {
        "NUMDISKS": 2,
        "HDDMODEL": "virtio-blk",
        "HDDSIZEGB": "5",
        "HDDSERIAL_2": "serial2",
        "HDDNUMQUEUES_2": 4,
        "HDDSECTORSIZE_1": 512,
        "MULTIPATH": True,
        "PATHCNT": 2,
    }
    proc.configure_controllers({"HDDMODEL": "scsi-hd", "CDMODEL": "", "MULTIPATH": True})
    proc.configure_blockdevs("disk", str(tmp_path / "raid"), variables)
    assert len(proc.blockdev_conf.drives) == 2
    assert proc.blockdev_conf.drives[0].bootindex == 0
    assert proc.blockdev_conf.drives[1].serial == "serial2"
    assert proc.blockdev_conf.drives[0].paths

    proc = Proc()
    monkeypatch.setattr(proc, "get_img_size", lambda _path: 1024)
    variables = {"NUMDISKS": 1, "HDD_1": str(tmp_path / "base.qcow2"), "HDDMODEL": "virtio-blk"}
    (tmp_path / "base.qcow2").write_text("x", encoding="utf-8")
    proc.configure_blockdevs("disk", str(tmp_path / "raid"), variables)
    assert proc.blockdev_conf.drives[0].drive.backing_file.implicit is True

    sized = {"NUMDISKS": 1, "HDD_1": str(tmp_path / "base.qcow2"), "HDDSIZEGB_1": "7", "HDDMODEL": "virtio-blk"}
    proc = Proc()
    proc.configure_blockdevs("disk", str(tmp_path / "raid"), sized)
    assert proc.blockdev_conf.drives[0].drive.backing_file.size == "7G"
    sized_new = {"NUMDISKS": 1, "HDDSIZEGB_1": "7", "HDDMODEL": "virtio-blk"}
    proc = Proc()
    proc.configure_blockdevs("disk", str(tmp_path / "raid"), sized_new)
    assert proc.blockdev_conf.drives[0].drive.size == "7G"

    proc = Proc()
    monkeypatch.setattr(proc, "get_img_size", lambda _path: 1024)
    iso = tmp_path / "image.iso"
    iso.write_text("x", encoding="utf-8")
    variables = {"NUMDISKS": 0, "ISO": str(iso), "CDMODEL": "scsi-cd", "USBBOOT": True, "USBSIZEGB": "3"}
    proc.configure_blockdevs("cdrom", str(tmp_path / "raid"), variables)
    usb = proc.blockdev_conf.drives[0]
    assert usb.bootindex == 0
    assert usb.drive.backing_file.size == "3G"
    variables = {"NUMDISKS": 0, "ISO": str(iso), "CDMODEL": "scsi-cd", "USBBOOT": True}
    proc = Proc()
    proc.get_img_size = lambda _path: 1024
    proc.configure_blockdevs("disk", str(tmp_path / "raid"), variables)
    assert proc.blockdev_conf.drives[0].bootindex is None
    variables = {"NUMDISKS": 0, "ISO": str(iso), "CDMODEL": "scsi-cd"}
    proc = Proc()
    proc.get_img_size = lambda _path: 1024
    proc.configure_blockdevs("disk", str(tmp_path / "raid"), variables)
    assert proc.blockdev_conf.drives[0].bootindex is None

    proc = Proc()
    monkeypatch.setattr(proc, "get_img_size", lambda _path: 1024)
    variables = {
        "NUMDISKS": 0,
        "ISO": str(iso),
        "CDMODEL": "scsi-cd",
        "ISO_1": str(iso),
    }
    (tmp_path / "image.iso").write_text("x", encoding="utf-8")
    proc.configure_blockdevs("cdrom", str(tmp_path / "raid"), variables)
    assert proc.blockdev_conf.drives[0].bootindex == 0
    proc = Proc()
    monkeypatch.setattr(proc, "get_img_size", lambda _path: 1024)
    variables = {"NUMDISKS": 0, "ISO_1": str(iso), "CDMODEL": "scsi-cd", "ISO_2": ""}
    proc.configure_blockdevs("cdrom", str(tmp_path / "raid"), variables)
    assert proc.blockdev_conf.drives[0].bootindex == 0


def test_proc_xz(monkeypatch, tmp_path):
    proc = Proc()
    archive = tmp_path / "foo.xz"
    archive.write_text("data", encoding="utf-8")

    def fake_runcmd(*args):
        Path(args[-1]).unlink()
        Path(args[-1][:-3]).write_text("data", encoding="utf-8")

    monkeypatch.setattr(proc, "get_img_size", lambda _path: 4)
    monkeypatch.setattr(proc_module.osutils, "runcmd", fake_runcmd)
    monkeypatch.setattr(proc_module.osutils, "find_bin", lambda *_args: Path("/usr/bin/unxz"))
    variables = {"NUMDISKS": 1, "HDD_1": str(archive), "HDDMODEL": "virtio-blk"}
    proc.configure_blockdevs("disk", str(tmp_path / "raid"), variables)
    assert proc.blockdev_conf.drives[0].drive.backing_file.file == str(tmp_path / "foo")
    monkeypatch.setattr(proc_module.osutils, "find_bin", lambda *_args: None)
    with pytest.raises(RuntimeError, match="unxz was not found"):
        Proc().configure_blockdevs(
            "disk", str(tmp_path / "raid"), {"NUMDISKS": 1, "HDD_1": str(archive), "HDDMODEL": "x"}
        )


def test_proc_pflash(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    proc = Proc()
    monkeypatch.setattr(proc, "get_img_size", lambda _path: 1024)
    code = tmp_path / "code.bin"
    code.write_text("code", encoding="utf-8")
    assert proc.configure_pflash({}) is proc
    proc.configure_pflash({"UEFI": True, "UEFI_PFLASH": True, "BIOS": str(code)})
    assert proc.blockdev_conf.drives[0].id == "pflash"
    with pytest.raises(ValueError, match="Mixing old and new"):
        Proc().configure_pflash({"UEFI": True, "UEFI_PFLASH": True, "UEFI_PFLASH_CODE": "x", "BIOS": "b"})

    variables = tmp_path / "vars.bin"
    variables.write_text("vars", encoding="utf-8")
    proc = Proc()
    monkeypatch.setattr(proc, "get_img_size", lambda _path: 1024)
    proc.configure_pflash({"UEFI": True, "UEFI_PFLASH_CODE": str(code), "UEFI_PFLASH_VARS": str(variables)})
    assert proc.blockdev_conf.drives[0].readonly == "on"
    assert proc.blockdev_conf.drives[1].unit == 1
    with pytest.raises(ValueError, match="Need UEFI_PFLASH_VARS"):
        Proc().configure_pflash({"UEFI": True, "UEFI_PFLASH_CODE": str(code)})
    with pytest.raises(ValueError, match="Need UEFI_PFLASH_CODE"):
        Proc().configure_pflash({"UEFI": True, "UEFI_PFLASH_VARS": str(variables)})
    assert Proc().configure_pflash({"UEFI": True}) is not None

    calls = []
    monkeypatch.setattr(proc_module.osutils, "runcmd", lambda *_args: calls.append(_args))
    proc = Proc()
    monkeypatch.setattr(proc, "get_img_size", lambda _path: 1024)
    proc.configure_pflash({
        "UEFI": True,
        "UEFI_PFLASH_CODE": str(code),
        "UEFI_PFLASH_VARS": str(variables),
        "UEFI_PFLASH_SECURE_BOOT": True,
        "UEFI_PFLASH_CERTS": "a;b",
        "UEFI_PFLASH_RESOLUTION": "800x600",
    })
    assert calls
    assert (tmp_path / "resolution-fw-conf.json").exists()
    assert proc.blockdev_conf.drives[1].drive.backing_file.file.endswith("vars-adjusted.bin")
    assert Proc.make_secure_boot_configuration(enable=None) == ()
    assert Proc.make_secure_boot_configuration(enable=False) == (
        "--set-false",
        "SecureBootEnable",
        "--set-true",
        "CustomMode",
    )
    with pytest.raises(ValueError, match="invalid"):
        Proc.make_resolution_configuration("bad")


def test_proc_images_and_state(monkeypatch, tmp_path):  # ruff: ignore[too-many-statements]
    monkeypatch.chdir(tmp_path)
    proc = Proc()
    proc.blockdev_conf.add_new_drive("hd0", "virtio-blk", "10G")
    commands = []
    monkeypatch.setattr(proc_module.osutils, "runcmd", lambda *_args: commands.append(_args))
    stale = tmp_path / "raid" / "hd0"
    stale.parent.mkdir()
    stale.write_text("old")
    proc.init_blockdev_images()
    assert commands
    assert not stale.exists()

    proc = Proc()
    proc.static_param("m", "1024")
    proc.static_param("S")
    assert proc.gen_cmdline() == ["qemu-kvm", "-m", "1024", "-S"]

    proc = Proc()
    proc.blockdev_conf.add_new_drive("hd0", "virtio-blk", "10G")
    proc.controller_conf.add_controller("virtio-scsi-pci", "scsi0")
    proc.snapshot_conf.add_snapshot("snap")
    state = proc.serialise_state()
    assert json.loads(state)["snapshot_conf"]["snapshots"]
    proc.save_state()
    loaded = Proc().load_state()
    assert loaded.has_state() is True
    with pytest.raises(RuntimeError, match="on top of existing state"):
        loaded.load_state()
    empty = Proc()
    empty.save_state()
    assert empty.deserialise_state(state).has_state() is True

    proc = Proc()
    proc.blockdev_conf.add_new_drive("hd0", "virtio-blk", "10G")
    monkeypatch.setenv("QEMU_IMG_CREATE_TRIES", "3")
    attempts = []
    proc = Proc()
    proc.blockdev_conf.add_new_drive("hd0", "virtio-blk", "1G")

    def flaky(*args):
        attempts.append(args)
        if len(attempts) < 3:
            raise RuntimeError("fail")

    monkeypatch.setattr(proc_module.osutils, "runcmd", flaky)
    proc.run_img_cmd(["create"])
    assert len(attempts) == 3
    monkeypatch.setattr(proc_module.osutils, "runcmd", lambda *_args: (_ for _ in ()).throw(RuntimeError("always")))
    with pytest.raises(RuntimeError, match="failed after 3 tries"):
        proc.run_img_cmd(["create"])

    exporting = Proc()
    exporting.blockdev_conf.add_new_drive("hd0", "virtio-blk", "1G")
    monkeypatch.setattr(proc_module.osutils, "runcmd", lambda *_args: None)
    monkeypatch.setattr(exporting, "get_img_format", lambda _path: "qcow2")
    assert exporting.export_blockdev_images("hd0", "out", "name", compress=True) == 1
    monkeypatch.setattr(exporting, "get_img_format", lambda _path: "raw")
    with pytest.raises(RuntimeError, match="unexpected format"):
        exporting.export_blockdev_images("hd0", "out", "name", compress=True)


def test_proc_revert(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    proc = Proc()
    proc.blockdev_conf.add_new_drive("hd0", "virtio-blk", "1G")
    proc.blockdev_conf.mark_all_created()
    first = proc.snapshot_conf.add_snapshot("first")
    proc.blockdev_conf.add_snapshot_to_drive(proc.blockdev_conf.drives[0], first)
    second = proc.snapshot_conf.add_snapshot("second")
    overlay = proc.blockdev_conf.add_snapshot_to_drive(proc.blockdev_conf.drives[0], second)
    overlay.needs_creating = False
    monkeypatch.setattr(proc_module.osutils, "runcmd", lambda *_args: None)
    reverted = proc.revert_to_snapshot("first")
    assert reverted is first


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


class FakeQmpServer:
    def __init__(self, path, replies):
        self.path = path
        self.replies = list(replies)
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.error = None

    def start(self):
        self.thread.start()
        for _ in range(1000):
            if Path(self.path).exists():
                break
            threading.Event().wait(0.001)
        return self

    def run(self):
        try:  # ruff: ignore[too-many-statements-in-try-clause]
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(self.path)
                server.listen(1)
                connection, _ = server.accept()
                with connection:
                    connection.sendall(b'{"QMP": {"version": {}}}\n')
                    stream = connection.makefile("rwb", buffering=0)
                    for reply in self.replies:
                        stream.readline()
                        for message in reply:
                            stream.write((json.dumps(message) + "\n").encode())
        except Exception as err:  # ruff: ignore[blind-except]
            self.error = err

    def join(self):
        self.thread.join(5)
        assert self.error is None


def test_qmp_client(tmp_path):
    path = str(tmp_path / "qmp")
    server = FakeQmpServer(path, [[{"return": {}}], [{"event": "RESET"}, {"return": {"status": "running"}}]]).start()
    client = QmpClient(path, attempts=50, interval=0.01)
    assert client.connect() is client
    assert client.greeting == {"QMP": {"version": {}}}
    assert client.negotiate_capabilities() == {"return": {}}
    assert client.qmp_cmd("query-status") == {"return": {"status": "running"}}
    assert len(client.events) == 1
    client.close()
    server.join()

    path = str(tmp_path / "cap")
    server = FakeQmpServer(path, [[{"return": {}}]]).start()
    client = QmpClient(path, attempts=50, interval=0.01).connect()
    assert client.negotiate_capabilities(["oob"]) == {"return": {}}
    client.close()
    server.join()

    path = str(tmp_path / "error")
    server = FakeQmpServer(path, [[{"error": {"class": "GenericError", "desc": "no"}}]]).start()
    client = QmpClient(path, attempts=50, interval=0.01).connect()
    with pytest.raises(QmpError, match="failed"):
        client.qmp_cmd("bad", fatal=True)
    client.close()
    server.join()

    with pytest.raises(ConnectionError, match=ERR_NO_SOCKET):
        QmpClient(str(tmp_path / "missing"), attempts=1, interval=0).connect()
    with pytest.raises(ConnectionError, match=ERR_QEMU_GONE):
        QmpClient(str(tmp_path / "missing2"), attempts=1, interval=0).connect(lambda: False)
    with pytest.raises(QmpError, match="closed"):
        QmpClient().qmp_cmd("x")
    with pytest.raises(QmpError, match="closed"):
        QmpClient()._read_message()
    closed = QmpClient()
    closed.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    closed.close()
    assert closed.socket is None
    QmpClient().close()
    empty_server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    empty_path = str(tmp_path / "empty")
    empty_server.bind(empty_path)
    empty_server.listen(1)
    empty_client = QmpClient(empty_path, attempts=50, interval=0.01)

    def close_empty_connection():
        empty_server.accept()[0].close()

    thread = threading.Thread(target=close_empty_connection, daemon=True)
    thread.start()
    with pytest.raises(QmpError, match="closed"):
        empty_client.connect()
    thread.join(5)
    empty_server.close()


def test_proc_connect_qmp(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    path = str(tmp_path / "qmp_socket")
    server = FakeQmpServer(path, []).start()
    proc = Proc()
    proc.process = subprocess.Popen([shutil.which("sleep"), "5"])  # ruff: ignore[subprocess-without-shell-equals-true]
    client = proc.connect_qmp()
    assert client.greeting is not None
    client.close()
    server.join()
    proc.process.kill()
    proc.process.wait(10)


def _assert_qmp_ready(socket_path):
    client = QmpClient(str(socket_path), attempts=50, interval=0.01).connect()
    client.negotiate_capabilities()
    assert client.qmp_cmd("query-status")["return"]["status"] in {"prelaunch", "running"}
    client.close()


@pytest.mark.skipif(shutil.which("qemu-system-x86_64") is None, reason="qemu-system-x86_64 not installed")
def test_qemu_end_to_end(tmp_path):
    socket_path = tmp_path / "qmp"
    proc = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true]
        [
            shutil.which("qemu-system-x86_64"),
            "-machine",
            "none",
            "-S",
            "-display",
            "none",
            "-qmp",
            f"unix:{socket_path},server=on,wait=off",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        client = QmpClient(str(socket_path), attempts=20, interval=0.05).connect()
        client.negotiate_capabilities()
        assert client.qmp_cmd("query-status")["return"]["status"] in {"prelaunch", "running"}
        client.close()
    finally:
        proc.terminate()
        proc.wait(10)


def test_stop_qemu_graceful_branch(monkeypatch):
    proc = Proc()
    events = []

    class Process:
        pid = 42

        def poll(self):
            return None

        def terminate(self):
            events.append("terminate")

    proc.process = Process()
    monkeypatch.setattr(proc, "waitpid", lambda _timeout=None: 42)
    proc.stop_qemu(1)
    assert events == ["terminate"]
