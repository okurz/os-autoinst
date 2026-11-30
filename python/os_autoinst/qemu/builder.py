# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""QEMU command line builder for the portable subset used by the framework."""

from __future__ import annotations

import os
from pathlib import Path

from os_autoinst import osutils
from os_autoinst.qemu.network import network_settings
from os_autoinst.qemu.proc import Proc


def is_arm(arch: str) -> bool:
    """Return whether an architecture is 32/64 bit ARM."""
    return any(token in arch for token in ("armv6", "armv7", "arm", "aarch64"))


def is_ppc(arch: str) -> bool:
    """Return whether an architecture is PowerPC."""
    return "ppc" in arch


def is_riscv(arch: str) -> bool:
    """Return whether an architecture is RISC-V 64."""
    return arch == "riscv64"


def is_s390x(arch: str) -> bool:
    """Return whether an architecture is s390x."""
    return arch == "s390x"


def is_x86(arch: str) -> bool:
    """Return whether an architecture is x86."""
    return arch in {"i586", "x86_64"}


_PARAM_WITH_VALUE = 2


class QemuBuilder:
    """Build the QEMU command line and its structured storage configuration."""

    def __init__(self, qemu_bin: str = "qemu-kvm", qemu_img_bin: str = "qemu-img") -> None:
        """Create a builder around a QEMU process."""
        self.proc = Proc(qemu_bin, qemu_img_bin)
        self.params: list[str] = []
        self.variables: dict[str, object] = {}
        self.bootfrom = ""

    def static_param(self, *args: object) -> QemuBuilder:
        """Append one plain QEMU parameter, mirroring Proc.static_param."""
        if len(args) < _PARAM_WITH_VALUE:
            self.params.append(f"-{args[0]}")
        else:
            osutils.gen_params(self.params, str(args[0]), args[1], *args[2:])
        return self

    def hw_args(self, variables: dict[str, object]) -> QemuBuilder:
        """Build the hardware arguments from os-autoinst variables."""
        self.variables = variables
        arch = str(variables.get("ARCH") or "")
        self.bootfrom = self._bootfrom(variables)
        variables.setdefault("NICMODEL", "virtio-net")
        variables.setdefault("NICTYPE", "user")
        if variables["NICTYPE"] == "user":
            variables.setdefault("NICMAC", "52:54:00:12:34:56")
        self.with_memory(variables.get("QEMURAM"))
        self.with_machine(variables.get("QEMUMACHINE"))
        self.with_cpu(variables.get("QEMUCPU"))
        if variables.get("OFFLINE_SUT"):
            self.static_param("net", "none")
        self.with_network(variables)
        if variables.get("QEMU_VIRTIO_RNG", 1):
            rng = "virtio-rng" if is_s390x(arch) else "virtio-rng-pci"
            self.static_param("object", "rng-random,filename=/dev/urandom,id=rng0")
            self.static_param("device", f"{rng},rng=rng0")
        self.static_param("smbios", variables.get("QEMU_SMBIOS"))
        self.with_boot(variables, arch)
        self.with_smp(variables)
        self.with_numa(variables)
        if os.access("/dev/kvm", os.R_OK) and not variables.get("QEMU_NO_KVM"):
            self.static_param("enable-kvm")
        self.static_param("no-shutdown")
        if variables.get("VNC"):
            self.with_vnc(variables["VNC"], variables.get("VNC_EXTRA_VARS"))
        self.with_qmp()
        self.static_param("S")
        if variables.get("QEMU_APPEND"):
            for option in str(variables["QEMU_APPEND"]).split(" -"):
                self.static_param(*option.split(" "))
        return self

    @staticmethod
    def _bootfrom(variables: dict[str, object]) -> str:
        if variables.get("BOOT_HDD_IMAGE") and not variables.get("BOOTFROM"):
            variables["BOOTFROM"] = "c"
        value = variables.get("BOOTFROM")
        if value in {"d", "cdrom"}:
            variables["BOOTFROM"] = "d"
            return "cdrom"
        if value in {"c", "disk"}:
            variables["BOOTFROM"] = "c"
            return "disk"
        if value in {"n", "net"}:
            variables["BOOTFROM"] = "n"
            return "net"
        if value:
            msg = f"unknown/unsupported boot order: {value}"
            raise ValueError(msg)
        return ""

    def with_memory(self, memory: object) -> QemuBuilder:
        """Add the memory size."""
        self.static_param("m", memory)
        return self

    def with_machine(self, machine: object) -> QemuBuilder:
        """Add the machine type."""
        self.static_param("machine", machine)
        return self

    def with_cpu(self, cpu: object) -> QemuBuilder:
        """Add the CPU model."""
        self.static_param("cpu", cpu)
        return self

    def with_smp(self, variables: dict[str, object]) -> QemuBuilder:
        """Add the SMP topology."""
        smp: list[object] = [variables.get("QEMUCPUS")]
        for key, name in (
            ("QEMUSOCKETS", "sockets"),
            ("QEMUDIES", "dies"),
            ("QEMUCLUSTERS", "clusters"),
            ("QEMUCORES", "cores"),
            ("QEMUTHREADS", "threads"),
        ):
            if key in variables:
                smp.append(f"{name}={variables[key]}")
        self.static_param("smp", smp)
        return self

    def with_numa(self, variables: dict[str, object]) -> QemuBuilder:
        """Add one NUMA node per CPU when QEMU_NUMA is set."""
        if not variables.get("QEMU_NUMA"):
            return self
        cpus = int(variables["QEMUCPUS"])
        ram = int(variables["QEMURAM"])
        for index in range(cpus):
            memory = ram // cpus
            if index == 0:
                memory += ram % cpus
            self.static_param("object", f"memory-backend-ram,size={memory}m,id=m{index}")
            self.static_param("numa", [f"node,nodeid={index},memdev=m{index},cpus={index}"])
        return self

    def with_network(self, variables: dict[str, object]) -> QemuBuilder:
        """Add netdev and NIC arguments for every configured network."""
        settings = network_settings(variables)
        nictype = variables["NICTYPE"]
        for index in range(settings["count"]):
            if nictype == "user":
                options = variables.get("NICTYPE_USER_OPTIONS") or ""
                suffix = f",{options}" if options else ""
                if variables.get("QEMU_ENABLE_SMBD"):
                    suffix += f",smb={Path(variables.get('BASEDIR', 'raid')).parent}"
                self.static_param("netdev", [f"user,id=qanet{index}{suffix}"])
            elif nictype == "tap":
                netdev = (
                    f"tap,id=qanet{index},ifname={settings['tapdev'][index]},"
                    f"script={settings['tapscript'][index]},downscript={settings['tapdownscript'][index]}"
                )
                self.static_param("netdev", [netdev])
            elif nictype == "vde":
                netdev = (
                    f"vde,id=qanet0,sock={variables.get('VDE_SOCKETDIR', '.')}/vde.ctl,port={variables.get('VDE_PORT')}"
                )
                self.static_param("netdev", [netdev])
            else:
                msg = f"unknown NICTYPE {nictype}\n"
                raise ValueError(msg)
            bootorder = f"bootindex={index + 1}" if variables.get("PXEBOOT") else ""
            pci = ""
            if variables.get("NICPCIADDR") and nictype == "user":
                pci = f" bus=pci.0 addr=0x{variables['NICPCIADDR'] + index:x}"
            self.static_param(
                "device",
                [f"{variables['NICMODEL']},netdev=qanet{index},mac={settings['nicmac'][index]}, {bootorder}{pci}"],
            )
        return self

    def with_boot(self, variables: dict[str, object], arch: str) -> QemuBuilder:
        """Add boot menu and boot order arguments."""
        boot_args: list[str] = []
        boot_menu = variables.get("BOOT_MENU")
        if boot_menu is None and variables.get("BOOTFROM") and arch == "aarch64":
            boot_menu = 1
        if boot_menu:
            boot_args.append(f"menu=on,splash-time={variables.get('BOOT_MENU_TIMEOUT', '5000')}")
        supports_order = not variables.get("UEFI") and not (is_arm(arch) or is_s390x(arch) or is_riscv(arch))
        if supports_order:
            if variables.get("PXEBOOT"):
                boot_args.append("once=n" if variables["PXEBOOT"] == "once" else "n")
            elif variables.get("BOOTFROM"):
                boot_args.append(f"order={variables['BOOTFROM']}")
            else:
                boot_args.append("once=d")
        if boot_args:
            self.static_param("boot", ",".join(boot_args))
        return self

    def with_vnc(self, port: object, extra_vars: object = None) -> QemuBuilder:
        """Add the VNC display."""
        vncport = str(port) if ":" in str(port) else f":{port}"
        extra = f" {extra_vars}" if extra_vars is not None else ""
        self.static_param("vnc", [f"{vncport},share=force-shared{extra}"])
        return self

    def with_qmp(self, socket_path: str = "qmp_socket") -> QemuBuilder:
        """Add the QMP socket chardev."""
        self.static_param(
            "chardev",
            [f"socket,path={socket_path},server=on,wait=off,id={socket_path},logfile={socket_path}.log,logappend=on"],
        )
        self.static_param("qmp", f"chardev:{socket_path}")
        return self

    def with_pci(self, controller_id: str, model: str = "pci-bridge") -> QemuBuilder:
        """Add a PCI controller."""
        self.proc.controller_conf.add_controller(model, controller_id)
        return self

    def with_nbd(
        self,
        node_name: str,
        host: str,
        port: int,
        export_name: str | None = None,
        *,
        tls: bool = False,
    ) -> QemuBuilder:
        """Add an NBD block device."""
        options = [
            "driver=nbd",
            f"node-name={node_name}",
            "server.type=inet",
            f"server.host={host}",
            f"server.port={port}",
        ]
        if export_name is not None:
            options.append(f"export={export_name}")
        if tls:
            options.append("tls-creds=tls0")
        self.static_param("blockdev", options)
        return self

    def add_controller(self, model: str, controller_id: str) -> QemuBuilder:
        """Add a controller to the structured configuration."""
        self.proc.controller_conf.add_controller(model, controller_id)
        return self

    def add_drive(self, *args: object, **kwargs: object) -> QemuBuilder:
        """Add a drive through the structured block device configuration."""
        self.proc.blockdev_conf.add_new_drive(*args, **kwargs)
        return self

    def cmdline(self) -> list[str]:
        """Return the complete QEMU command line."""
        return [
            self.proc.qemu_bin,
            *self.params,
            *self.proc.controller_conf.gen_cmdline(),
            *self.proc.blockdev_conf.gen_cmdline(),
        ]
