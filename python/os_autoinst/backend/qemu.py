# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""QEMU backend parameter derivation and process lifecycle."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import socket
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from os_autoinst import log, osutils
from os_autoinst import vars as vars_mod
from os_autoinst.backend.base import Backend
from os_autoinst.backend.errors import ERR_KEY_EVENT_QUEUE_FULL, BackendError, LegacyConsoleError
from os_autoinst.qemu.builder import QemuBuilder, is_arm, is_ppc, is_riscv, is_s390x, is_x86
from os_autoinst.qemu.network import DEFAULT_MAC, network_settings
from os_autoinst.qemu.proc import Proc

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from os_autoinst.console.registry import ConsoleRegistry
    from os_autoinst.qemu.qmp import QmpClient

OVMF_LOCATIONS = (
    "/usr/share/qemu/ovmf-x86_64-ms-4m-code.bin",
    "/usr/share/qemu/ovmf-x86_64-ms-code.bin",
    "/usr/share/edk2.git/ovmf-x64/OVMF_CODE-pure-efi.fd",
    "/usr/share/edk2/ovmf/OVMF_CODE.fd",
    "/usr/share/OVMF/OVMF_CODE.fd",
)
EDID_DEVICES = frozenset({"VGA", "virtio-vga", "virtio-vga-gl", "virtio-gpu-pci", "bochs-display", "virtio-gpu"})
_LEGACY_VGA_DEVICES = {"virtio": "virtio-vga", "qxl": "qxl-vga", "cirrus": "cirrus-vga", "std": "VGA"}
_VERSION = re.compile(r"[0-9]+(?:[.][0-9]+)+")
TPM2_VERSION = 2.0
TPM_EPSILON = 1e-6
SEABIOS_LOCATIONS = ("/usr/share/qemu", "/usr/share/seabios")
QEMU_ALLOWED_EXECS = (
    "kvm",
    "qemu-kvm",
    "qemu",
    "qemu-system-x86_64",
    "qemu-system-ppc64",
    "qemu-system-aarch64",
    "qemu-system-s390x",
)


def find_ovmf(locations: Iterable[str] = OVMF_LOCATIONS) -> str | None:
    """Return the first existing OVMF code image, like `find_ovmf` does."""
    for location in locations:
        if Path(location).exists():
            return location
    return None


def version_key(version: str) -> tuple[int, ...]:
    """Return comparable key for the dotted version strings QEMU reports."""
    match = _VERSION.search(version)
    if not match:
        return ()
    return tuple(int(part) for part in match.group(0).split("."))


def requires_audiodev(qemu_version: str) -> bool:
    """Whether `-audiodev` is mandatory for `wavcapture`, true from QEMU 4.2 on."""
    return version_key(qemu_version) >= version_key("4.2")


def wrap_hmc(command_line: str) -> dict[str, object]:
    """QMP payload for a human monitor command, as `_wrap_hmc` builds it."""
    return {"execute": "human-monitor-command", "arguments": {"command-line": command_line}}


def start_audiocapture_payload(filename: str, qemu_version: str) -> dict[str, object]:
    """QMP payload that starts a wav capture, with the audiodev id QEMU 4.2 requires."""
    audiodev_id = "snd0" if requires_audiodev(qemu_version) else ""
    return wrap_hmc(f"wavcapture {filename} {audiodev_id} 44100 16 1")


def stop_audiocapture_payload() -> dict[str, object]:
    """QMP payload that stops the first wav capture."""
    return wrap_hmc("stopcapture 0")


def virtio_console_names(variables: Mapping[str, object]) -> list[str]:
    """Console names the virtio console devices and fifos use, empty without VIRTIO_CONSOLE."""
    if not variables.get("VIRTIO_CONSOLE"):
        return []
    count = int(variables.get("VIRTIO_CONSOLE_NUM") or 1)  # type: ignore[arg-type]
    return ["virtio_console", "virtio_console_user", *(f"virtio_console{index}" for index in range(1, count))]


def virtio_console_fifo_names(variables: Mapping[str, object]) -> list[str]:
    """Return the `.in`/`.out` fifo names of all virtio consoles."""
    return [f"{name}.{direction}" for name in virtio_console_names(variables) for direction in ("in", "out")]


def console_fifo(name: str) -> None:
    """Replace an existing fifo or file at `name` by a fresh fifo."""
    try:
        Path(name).unlink()
    except FileNotFoundError:
        pass
    except OSError as error:
        log.fctwarn(f"Could not unlink existing pipe {name}: {error}")
    try:
        os.mkfifo(name, 0o666)
    except OSError as error:
        log.fctwarn(f"Failed to create pipe {name}: {error}")


def create_virtio_console_fifos(variables: Mapping[str, object]) -> None:
    """Create the fifo pair per virtio console."""
    for name in virtio_console_fifo_names(variables):
        console_fifo(name)


def delete_virtio_console_fifos(variables: Mapping[str, object]) -> None:
    """Remove the virtio console fifos, warning about everything but a missing file."""
    for name in virtio_console_fifo_names(variables):
        try:
            Path(name).unlink()
        except FileNotFoundError:
            pass
        except OSError as error:
            log.fctwarn(f"Could not unlink {name}: {error}")


def qemu_params_ofw(builder: QemuBuilder, variables: dict[str, object], xres: int, yres: int) -> bool:
    """Set the Open Firmware default machine and the initial resolution."""
    variables.setdefault("QEMUMACHINE", "usb=off")
    builder.static_param("g", f"{xres}x{yres}")
    return True


def graphics_backend_params(variables: Mapping[str, object], xres: int, yres: int) -> list[tuple[str, str]]:
    """Return the `-device`/`-display` arguments `_set_graphics_backend` adds."""
    device = None
    options = ""
    if variables.get("QEMU_VIDEO_DEVICE"):
        if variables.get("QEMUVGA"):
            log.fctwarn("Both QEMUVGA and QEMU_VIDEO_DEVICE set, ignoring deprecated QEMUVGA!")
        device = str(variables["QEMU_VIDEO_DEVICE"])
    elif variables.get("QEMUVGA"):
        log.fctwarn("QEMUVGA is deprecated, please set QEMU_VIDEO_DEVICE")
        device = _LEGACY_VGA_DEVICES.get(str(variables["QEMUVGA"]))
    elif variables.get("QEMU_OVERRIDE_VIDEO_DEVICE_AARCH64"):
        log.fctwarn("QEMU_OVERRIDE_VIDEO_DEVICE_AARCH64 is deprecated, please set QEMU_VIDEO_DEVICE=VGA instead")
    elif is_arm(str(variables.get("ARCH") or "")):
        device = "virtio-gpu-pci"
    elif is_s390x(str(variables.get("ARCH") or "")):
        device = "virtio-gpu"
    device = device or "VGA"
    if device in EDID_DEVICES:
        options = f",edid=on,xres={xres},yres={yres}"
    if variables.get("QEMU_VIDEO_DEVICE_OPTIONS"):
        options += f",{variables['QEMU_VIDEO_DEVICE_OPTIONS']}"
    params = [("device", f"{device}{options}")]
    if device == "virtio-vga-gl":
        params.append(("display", "egl-headless,gl=on"))
    return params


def add_graphics_backend(builder: QemuBuilder, variables: Mapping[str, object], xres: int, yres: int) -> None:
    """Add the graphics device arguments to the QEMU command line."""
    for parameter, value in graphics_backend_params(variables, xres, yres):
        builder.static_param(parameter, value)


def tpm_setup(
    builder: QemuBuilder,
    variables: Mapping[str, object],
    run: Callable[..., int] = osutils.runcmd,
) -> bool:
    """Start the swtpm daemon and add its chardev and device, like `setup_tpm`."""
    if not variables.get("QEMUTPM"):
        return False
    tpm = variables["QEMUTPM"]
    tpm_name = variables.get("WORKER_INSTANCE") if tpm == "instance" else tpm
    default_prefix = str(Path(tempfile.gettempdir()) / "mytpm")
    path = Path(f"{variables.get('QEMUTPM_PATH_PREFIX') or default_prefix}{tpm_name}")
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True)
    socket_path = path / "swtpm-sock"
    args = [
        "swtpm",
        "socket",
        "--tpmstate",
        f"dir={path}",
        "--ctrl",
        f"type=unixio,path={socket_path}",
        "--log",
        "level=20",
        "-d",
    ]
    if _is_tpm2(variables.get("QEMUTPM_VER")):
        args.append("--tpm2")
    run(*args)
    builder.static_param("chardev", f"socket,id=chrtpm,path={socket_path}")
    builder.static_param("tpmdev", "emulator,id=tpm0,chardev=chrtpm")
    arch = str(variables.get("ARCH") or "")
    if is_x86(arch):
        builder.static_param("device", "tpm-tis,tpmdev=tpm0")
    elif is_ppc(arch):
        builder.static_param("device", "tpm-spapr,tpmdev=tpm0")
        builder.static_param("device", "spapr-vscsi,id=scsi9,reg=0x00002000")
    else:
        builder.static_param("device", "tpm-tis-device,tpmdev=tpm0")
    return True


def _is_tpm2(version: object) -> bool:
    try:
        val = float(str(version if version is not None else TPM2_VERSION))
        return abs(val - TPM2_VERSION) < TPM_EPSILON
    except ValueError:
        return False


def parse_qemu_version(output: str) -> str:
    """Return the version determine_qemu_version logs, empty when QEMU prints none."""
    match = _VERSION.search(output)
    return match.group(0) if match else ""


def extract_hostfwd_ports(arguments: str) -> list[str]:
    """Guest host-forwarded ports of a QEMU argument string, as `_extract_hostfwd_ports`."""
    return re.findall(r"hostfwd=(?:tcp|udp)::(\d+)-", arguments)


def process_qemu_output(buffer: str) -> None:
    """Route QEMU output to the log, dying on a full key event queue."""
    for line in buffer.split("\n"):
        if "key event queue full" in line:
            raise BackendError(ERR_KEY_EVENT_QUEUE_FULL)
        if re.match(r"\s*qemu-system-[^:]+: (?!terminating on signal)", line):
            log.fctwarn(line, "")
        else:
            log.diag(f"QEMU: {line}")


def find_qemu_img(directories: Iterable[str] = ("/usr/bin",)) -> str | None:
    """Find kvm-img or qemu-img executable."""
    for directory in directories:
        found = osutils.find_bin(directory, "kvm-img", "qemu-img")
        if found:
            return str(found)
    return None


def _find_worker_class_binary(worker_class: str, dirs: list[str]) -> str | None:
    cleaned = worker_class.replace("qemu_", "qemu-system-")
    allowed = set(QEMU_ALLOWED_EXECS)
    for candidate in re.split(r"\s*,\s*", cleaned):
        if candidate in allowed:
            for directory in dirs:
                found = osutils.find_bin(directory, candidate)
                if found:
                    return str(found)
    return None


def find_qemu_binary(
    variables: Mapping[str, object],
    environ: Mapping[str, str] = os.environ,
    directories: Iterable[str] = ("/usr/bin", "/usr/libexec"),
) -> str | None:
    """Find the matching QEMU system binary."""
    if environ.get("QEMU"):
        return str(environ["QEMU"])
    dirs = list(directories)
    if variables.get("QEMU"):
        for directory in dirs:
            found = osutils.find_bin(directory, f"qemu-system-{variables['QEMU']}")
            if found:
                return str(found)
        return None
    worker_class = str(variables.get("WORKER_CLASS") or "")
    if worker_class:
        found = _find_worker_class_binary(worker_class, dirs)
        if found:
            return found
    for directory in dirs:
        found = osutils.find_bin(directory, *QEMU_ALLOWED_EXECS)
        if found:
            return str(found)
    return None


def _check_uefi(variables: dict[str, object], arch: str) -> None:
    if not (variables.get("UEFI") and arch == "x86_64"):
        return
    if not variables.get("UEFI_PFLASH_CODE"):
        variables["UEFI_PFLASH_CODE"] = find_ovmf()
    if variables.get("UEFI_PFLASH_CODE") and not variables.get("UEFI_PFLASH_VARS"):
        code = str(variables["UEFI_PFLASH_CODE"])

        def replace_code(m: re.Match[str]) -> str:
            return m.group(0).translate(str.maketrans("codeCODE", "varsVARS"))

        variables["UEFI_PFLASH_VARS"] = re.sub(r"code", replace_code, code, flags=re.IGNORECASE)
    if not variables.get("UEFI_PFLASH_CODE"):
        msg = (
            "No UEFI firmware can be found! Please specify UEFI_PFLASH_CODE/UEFI_PFLASH_VARS "
            "or BIOS or UEFI_BIOS or install an appropriate package"
        )
        raise RuntimeError(msg)


def check_firmware(variables: dict[str, object], seabios_locations: Iterable[str] = SEABIOS_LOCATIONS) -> None:
    """Validate and resolve UEFI and BIOS firmware paths."""
    _check_uefi(variables, str(variables.get("ARCH") or ""))

    if variables.get("BIOS") and "/" not in str(variables["BIOS"]):
        bios_name = str(variables["BIOS"])
        candidates = [f"{loc}/{bios_name}" for loc in seabios_locations]
        found = next((candidate for candidate in candidates if Path(candidate).exists()), None)
        if not found:
            msg = f"'{bios_name}' not found in any of: {' '.join(candidates)}, check BIOS\n"
            raise RuntimeError(msg)
        variables["BIOS"] = found

    for attribute in ("KERNEL", "INITRD", "BIOS"):
        val = variables.get(attribute)
        if val:
            path = Path(str(val)).resolve()
            if not path.exists():
                msg = f"'{path}' missing, check {attribute}\n"
                raise RuntimeError(msg)
            variables[attribute] = str(path)


def check_laptop(variables: Mapping[str, object], topdir: Path | None = None) -> None:
    """Validate LAPTOP variable and dmidata availability."""
    laptop = variables.get("LAPTOP")
    if not laptop:
        return
    laptop_str = str(laptop)
    if "/" in laptop_str or ".." in laptop_str:
        msg = "invalid characters in LAPTOP\n"
        raise ValueError(msg)
    if laptop_str == "1":
        laptop_str = "hp_elitebook_820g1"
    base = topdir or Path(__file__).resolve().parents[3]
    dmi_dir = base / "dmidata" / laptop_str
    if not dmi_dir.is_dir():
        msg = f"no dmi data for '{laptop_str}'\n"
        raise RuntimeError(msg)


def assert_port_availability(port: int, service: str) -> int:
    """Ensure a TCP port on localhost is available."""
    log.fctinfo(f"checking {port} port availability")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(1.0)
    try:
        sock.connect(("127.0.0.1", port))
        sock.close()
        msg = f"Port {port} ({service}) is already in use\n"
        raise RuntimeError(msg)
    except OSError:
        pass
    finally:
        sock.close()
    return 0


class QemuBackend(Backend):
    """The QEMU backend: command line derivation, process lifecycle and QMP control."""

    def __init__(
        self,
        variables: dict[str, object] | None = None,
        *,
        registry: ConsoleRegistry | None = None,
    ) -> None:
        """Initialise the QEMU backend with variables and an optional console registry."""
        super().__init__(variables, registry=registry)
        self.pidfilename = "qemu.pid"
        self.proc = Proc()
        self.proc.pidfile = self.pidfilename
        self.expected_shutdown = False
        self.qemu_version = ""
        self.qemupipe: int | None = None
        self.qmpsocket: QmpClient | None = None
        self.stop_only_qemu = False
        self.allocated_networks = 0
        self.allocated_tap_devices: list[str] = []
        self.allocated_vlan_tags: list[object] = []
        self._qemu_saved_request_interval: float | None = None
        self._children_processes: list[subprocess.Popen[bytes]] = []

    def determine_qemu_version(self, qemubin: str) -> str:
        """Query QEMU for its version and store it on this backend."""
        status, output = osutils.run(qemubin, "--version")
        version = parse_qemu_version(output) if status == 0 else ""
        self.qemu_version = version
        log.diag(f"Using provided QEMU: {qemubin} (version: {version})")
        return version

    @staticmethod
    def _dbus_do_call(fn: str, *args: object) -> tuple[int, str]:
        """Perform a D-Bus method call on org.opensuse.os_autoinst.switch."""
        cmd = [
            "busctl",
            "call",
            "org.opensuse.os_autoinst.switch",
            "/switch",
            "org.opensuse.os_autoinst.switch",
            fn,
            "".join("s" for _ in args),
            *(str(a) for a in args),
        ]
        status, output = osutils.run(*cmd)
        return status, output.strip()

    def _dbus_call(self, fn: str, *args: object) -> tuple[int | None, str | None]:
        """Invoke an Open vSwitch D-Bus command."""
        status, message = self._dbus_do_call(fn, *args)
        if status != 0:
            arg_str = " ".join(str(a) for a in args)
            msg = f"Open vSwitch command '{fn}' with arguments '{arg_str}' failed: {message}\n"
            if not self.variables.get("QEMU_NON_FATAL_DBUS_CALL"):
                raise RuntimeError(msg)
            log.diag(msg)
            return None, None
        return status, message

    def can_handle(self, args: dict[str, object]) -> dict[str, object] | None:
        """Check whether the QEMU backend can handle optional features like snapshots."""
        if not isinstance(args, dict) or args.get("function") != "snapshots":
            return None
        if self.variables.get("QEMU_DISABLE_SNAPSHOTS"):
            return None
        num_disks = int(self.variables.get("NUMDISKS") or 0)
        models = [
            self.variables.get("HDDMODEL"),
            *(self.variables.get(f"HDDMODEL_{i}") for i in range(1, num_disks + 1)),
        ]
        if any(str(m or "") == "nvme" for m in models):
            if not args.get("no_warn"):
                log.fctwarn("NVMe drives can not be migrated which is required for snapshotting")
            return None
        return {"ret": 1}

    def handle_qmp_command(
        self,
        cmd: dict[str, object],
        *,
        fatal: bool = False,
        send_fd: int | None = None,
    ) -> dict[str, object] | None:
        """Send a QMP command to QEMU and return its response."""
        _ = send_fd
        if self.variables.get("QEMU_ONLY_EXEC"):
            payload = json.dumps(cmd)
            log.fctinfo(f"Skipping the following qmp_command because QEMU_ONLY_EXEC is enabled:\n{payload}")
            return None
        if self.qmpsocket is None:
            if "query-status" in str(cmd.get("execute")) and self.expected_shutdown:
                return {"return": {"status": "shutdown"}}
            if self.expected_shutdown:
                payload = json.dumps(cmd)
                warn_msg = (
                    "The following qmp_command failed because qemu was explicitly stopped from "
                    f"test code via power('off'):\n{payload}"
                )
                log.fctwarn(warn_msg)
            msg = "handle_qmp_command: Unexpected error: QMP socket not connected"
            raise RuntimeError(msg)
        try:
            return self.qmpsocket.qmp_cmd(
                str(cmd["execute"]),
                cmd.get("arguments") if isinstance(cmd.get("arguments"), dict) else None,
                fatal=fatal,
            )
        except Exception as err:
            if "query-status" in str(cmd.get("execute")) and self.expected_shutdown:
                return {"return": {"status": "shutdown"}}
            if self.expected_shutdown:
                payload = json.dumps(cmd)
                warn_msg = (
                    "The following qmp_command failed because qemu was explicitly stopped from "
                    f"test code via power('off'):\n{payload}"
                )
                log.fctwarn(warn_msg)
            msg = f"handle_qmp_command: Unexpected error: {err}"
            raise RuntimeError(msg) from err

    def execute_qmp_command(self, args: dict[str, object]) -> dict[str, object] | None:
        """Forward a query command to handle_qmp_command."""
        query = args.get("query") if isinstance(args, dict) else None
        return self.handle_qmp_command(query if isinstance(query, dict) else {})

    def _start_child_process(self, cmd: list[str]) -> int:
        """Spawn a managed background child process (e.g. slirpvde)."""
        proc = subprocess.Popen(cmd)  # ruff: ignore[subprocess-without-shell-equals-true]
        self._children_processes.append(proc)
        return proc.pid

    def _stop_children_processes(self) -> None:
        """Terminate all managed child processes."""
        for proc in self._children_processes:
            with contextlib.suppress(OSError):
                proc.terminate()
                proc.wait(timeout=5)
        self._children_processes.clear()

    def do_start_vm(self, *_args: object) -> dict[str, object]:
        """Start the QEMU virtual machine."""
        self.start_qemu()
        return {}

    def _init_qemu_binaries(self) -> tuple[str, str]:
        """Find QEMU and qemu-img binaries, store them on the proc wrapper and return them."""
        qemubin = find_qemu_binary(self.variables)
        qemuimg = find_qemu_img()
        if not qemuimg:
            msg = "no kvm-img/qemu-img found\n"
            raise RuntimeError(msg)
        if not qemubin:
            msg = "no Qemu/KVM found\n"
            raise RuntimeError(msg)
        self.proc.qemu_bin = qemubin
        self.proc.qemu_img_bin = qemuimg
        self.determine_qemu_version(qemubin)
        return qemubin, qemuimg

    def _prepare_settings(self) -> tuple[str, dict[str, object]]:
        """Normalize job variables, boot settings, and network configuration."""
        check_firmware(self.variables)
        check_laptop(self.variables)

        bootfrom = QemuBuilder._bootfrom(self.variables)  # ruff: ignore[private-member-access]

        if self.variables.get("MULTIPATH"):
            self.variables.setdefault("HDDMODEL", "scsi-hd")
            self.variables.setdefault("PATHCNT", 2)
        if self.variables.get("NUMDISKS") is None:
            has_disk = bool(
                self.variables.get("HDD_1") or self.variables.get("HDDSIZEGB_1") or self.variables.get("HDDMODEL_1")
            )
            self.variables["NUMDISKS"] = 1 if has_disk else 0
        self.variables.setdefault("HDDSIZEGB", 10)
        self.variables.setdefault("CDMODEL", "scsi-cd")
        self.variables.setdefault("HDDMODEL", "virtio-blk")

        self.variables.setdefault("NICMODEL", "virtio-net")
        self.variables.setdefault("NICTYPE", "user")
        if self.variables["NICTYPE"] == "user":
            self.variables.setdefault("NICMAC", DEFAULT_MAC)
        if self.variables["NICTYPE"] == "vde":
            self.variables.setdefault("VDE_SOCKETDIR", ".")
            worker_id = int(self.variables.get("WORKER_ID") or 0)
            self.variables.setdefault("VDE_PORT", worker_id * 2 + 2)

        settings = network_settings(self.variables)
        self.variables["NICMAC"] = ",".join(settings["nicmac"])
        self.variables["NICVLAN"] = ",".join(str(v) for v in settings["nicvlan"])
        if self.variables["NICTYPE"] == "tap":
            self.variables["TAPDEV"] = ",".join(settings["tapdev"])
            self.variables["TAPSCRIPT"] = ",".join(settings["tapscript"])
            self.variables["TAPDOWNSCRIPT"] = ",".join(settings["tapdownscript"])

        if self.variables["NICTYPE"] == "vde":
            self._setup_vde(settings)

        vars_mod.save_vars("vars.json", vars_dict=self.variables)
        return bootfrom, settings

    def _setup_vde(self, settings: dict[str, object]) -> None:
        """Run vdecmd and slirpvde setup for VDE networking."""
        mgmt_socket = f"{self.variables['VDE_SOCKETDIR']}/vde.mgmt"
        port = str(self.variables["VDE_PORT"])
        vlan = str(settings["nicvlan"][0]) if settings["nicvlan"] else "0"
        osutils.runcmd("vdecmd", "-s", mgmt_socket, "port/remove", port)
        osutils.runcmd("vdecmd", "-s", mgmt_socket, "port/create", port)
        if vlan != "0":
            osutils.runcmd("vdecmd", "-s", mgmt_socket, "vlan/create", vlan)
            osutils.runcmd("vdecmd", "-s", mgmt_socket, "port/setvlan", port, vlan)
        if self.variables.get("VDE_USE_SLIRP"):
            cmd = [
                "slirpvde",
                "--dhcp",
                "-s",
                f"{self.variables['VDE_SOCKETDIR']}/vde.ctl",
                "--port",
                str(int(port) + 1),
            ]
            child_pid = self._start_child_process(cmd)
            log.diag(f"{' '.join(cmd)} started with pid {child_pid}")
            if vlan != "0":
                osutils.runcmd("vdecmd", "-s", mgmt_socket, "port/setvlan", str(int(port) + 1), vlan)

    def _setup_storage(self, bootfrom: str, basedir: Path) -> None:
        """Initialise or restore block device state."""
        log.diag("Configuring storage controllers and block devices")
        if self.variables.get("KEEPHDDS") or self.variables.get("SKIPTO"):
            self.proc.load_state()
        else:
            self.proc.configure_controllers(self.variables)
            self.proc.configure_blockdevs(bootfrom, str(basedir), self.variables)
            self.proc.configure_pflash(self.variables)
        log.diag("Initializing block device images")
        self.proc.init_blockdev_images()

    def _add_network_devices(self, builder: QemuBuilder, basedir: Path, settings: dict[str, object]) -> None:
        num_networks = settings["count"]
        for i in range(num_networks):
            nictype = self.variables.get("NICTYPE")
            if nictype == "user":
                options = str(self.variables.get("NICTYPE_USER_OPTIONS") or "")
                for port in extract_hostfwd_ports(options):
                    assert_port_availability(int(port), "hostfwd")
                nictype_user_options = f",{options}" if options else ""
                if self.variables.get("QEMU_ENABLE_SMBD"):
                    nictype_user_options += f",smb={basedir.parent}"
                builder.static_param("netdev", [f"user,id=qanet{i}{nictype_user_options}"])
            elif nictype == "tap":
                netdev = (
                    f"tap,id=qanet{i},ifname={settings['tapdev'][i]},"
                    f"script={settings['tapscript'][i]},downscript={settings['tapdownscript'][i]}"
                )
                builder.static_param("netdev", [netdev])
            elif nictype == "vde":
                netdev = (
                    f"vde,id=qanet0,sock={self.variables.get('VDE_SOCKETDIR', '.')}/vde.ctl,"
                    f"port={self.variables.get('VDE_PORT')}"
                )
                builder.static_param("netdev", [netdev])
            else:
                msg = f"unknown NICTYPE {nictype}\n"
                raise ValueError(msg)

            bootorder = f"bootindex={i + 1}" if self.variables.get("PXEBOOT") else ""
            nicpciaddr = (
                f" bus=pci.0 addr=0x{int(self.variables['NICPCIADDR']) + i:x}"
                if self.variables.get("NICPCIADDR") and nictype == "user"
                else ""
            )
            builder.static_param(
                "device",
                [f"{self.variables['NICMODEL']},netdev=qanet{i},mac={settings['nicmac'][i]}, {bootorder}{nicpciaddr}"],
            )

    def _add_boot(self, builder: QemuBuilder, arch: str) -> None:
        boot_args: list[str] = []
        if self.variables.get("BOOT_MENU") is None and self.variables.get("BOOTFROM") and arch == "aarch64":
            self.variables["BOOT_MENU"] = 1
        if self.variables.get("BOOT_MENU"):
            boot_args.append(f"menu=on,splash-time={self.variables.get('BOOT_MENU_TIMEOUT', '5000')}")
        arch_supports_boot_order = (
            0 if self.variables.get("UEFI") or is_arm(arch) or is_riscv(arch) or is_s390x(arch) else 1
        )
        if arch_supports_boot_order:
            if self.variables.get("PXEBOOT"):
                boot_args.append("once=n" if self.variables["PXEBOOT"] == "once" else "n")
            elif self.variables.get("BOOTFROM"):
                boot_args.append(f"order={self.variables['BOOTFROM']}")
            else:
                boot_args.append("once=d")
        if boot_args:
            builder.static_param("boot", ",".join(boot_args))

        if not self.variables.get("UEFI") and self.variables.get("BIOS"):
            builder.static_param("bios", self.variables["BIOS"])

        for attr in ("KERNEL", "INITRD", "APPEND"):
            if self.variables.get(attr):
                builder.static_param(attr.lower(), self.variables[attr])

    def _add_input(self, builder: QemuBuilder, arch: str, *, use_usb_kbd: bool) -> None:
        if not self.variables.get("QEMU_NO_TABLET"):
            tablet_dev = (
                "nec-usb-xhci"
                if (self.variables.get("OFW") or arch == "aarch64")
                else ("virtio-tablet" if is_s390x(arch) else "qemu-xhci")
            )
            builder.static_param("device", tablet_dev)
            if not is_s390x(arch):
                builder.static_param("device", "usb-tablet")

        if use_usb_kbd:
            builder.static_param("device", "usb-kbd")
        if self.variables.get("QEMU_VIRTIO_KEYBOARD") if "QEMU_VIRTIO_KEYBOARD" in self.variables else is_s390x(arch):
            builder.static_param("device", "virtio-keyboard")
        if self.variables.get("FIDO2"):
            builder.static_param("device", "canokey,file=canokey")

    def _add_audio_and_fdc(self, builder: QemuBuilder, arch: str) -> None:
        if not is_s390x(arch):
            if requires_audiodev(self.qemu_version):
                audiodev = str(self.variables.get("QEMU_AUDIODEV") or "intel-hda")
                audiobackend = str(self.variables.get("QEMU_AUDIOBACKEND") or "none")
                builder.static_param("audiodev", f"{audiobackend},id=snd0")
                if audiodev == "intel-hda":
                    builder.static_param("device", audiodev)
                    audiodev = "hda-output"
                builder.static_param("device", f"{audiodev},audiodev=snd0")
            else:
                soundhw = str(self.variables.get("QEMU_SOUNDHW") or "hda")
                builder.static_param("soundhw", soundhw)

        if (is_ppc(arch) or is_x86(arch)) and not self.variables.get("QEMU_NO_FDC_SET"):
            builder.static_param("global", "isa-fdc.fdtypeA=none")

    def _add_base_hardware(self, builder: QemuBuilder) -> None:
        if self.variables.get("QEMURAM"):
            builder.static_param("m", self.variables["QEMURAM"])
        if self.variables.get("QEMUMACHINE"):
            builder.static_param("machine", self.variables["QEMUMACHINE"])
        if self.variables.get("QEMUCPU"):
            builder.static_param("cpu", self.variables["QEMUCPU"])
        if self.variables.get("OFFLINE_SUT"):
            builder.static_param("net", "none")
        if self.variables.get("QEMU_HUGE_PAGES_PATH"):
            builder.static_param("mem-prealloc")
            builder.static_param("mem-path", self.variables["QEMU_HUGE_PAGES_PATH"])
        if self.variables.get("QEMU_BALLOON_TARGET"):
            builder.static_param("device", "virtio-balloon,deflate-on-oom=on")

    def _add_smbios_and_nbf(self, builder: QemuBuilder) -> None:
        if self.variables.get("QEMU_SMBIOS"):
            builder.static_param("smbios", self.variables["QEMU_SMBIOS"])

        if self.variables.get("LAPTOP"):
            topdir = Path(__file__).resolve().parents[3]
            laptop_path = topdir / "dmidata" / str(self.variables["LAPTOP"])
            for f in sorted(laptop_path.glob("*.bin")):
                builder.static_param("smbios", f"file={f}")

        if self.variables.get("NBF"):
            if not self.variables.get("WORKER_HOSTNAME"):
                msg = "Need variable WORKER_HOSTNAME\n"
                raise RuntimeError(msg)
            ipxe_binary = "ipxe-x86_64.efi" if self.variables.get("UEFI") else "ipxe.lkrn"
            ipxe_path = Path(f"/usr/share/ipxe/{ipxe_binary}")
            kernel_path = str(ipxe_path) if ipxe_path.exists() else f"/usr/share/qemu/{ipxe_binary}"
            builder.static_param("kernel", kernel_path)
            try:
                worker_ip = socket.gethostbyname(str(self.variables["WORKER_HOSTNAME"]))
            except OSError as err:
                msg = "Unable to determine worker IP from WORKER_HOSTNAME\n"
                raise RuntimeError(msg) from err
            builder.static_param(
                "append",
                f"dhcp && sanhook iscsi:{worker_ip}::3260:1:{self.variables['NBF']}",
            )

    def _add_display_and_consoles(self, builder: QemuBuilder) -> None:
        if self.variables.get("VNC"):
            builder.with_vnc(self.variables["VNC"], self.variables.get("VNC_EXTRA_VARS"))
            if self.variables.get("VNCKB"):
                builder.static_param("k", self.variables["VNCKB"])

        virtio_consoles = virtio_console_names(self.variables)
        if virtio_consoles:
            builder.static_param("device", "virtio-serial")
            for name in virtio_consoles:
                builder.static_param("chardev", [f"pipe,id={name},path={name},logfile={name}.log,logappend=on"])
                builder.static_param("device", [f"virtconsole,chardev={name},name=org.openqa.console.{name}"])

        builder.with_qmp("qmp_socket")
        builder.static_param("S")

        if self.variables.get("QEMU_APPEND"):
            for opt in str(self.variables["QEMU_APPEND"]).split(" -"):
                cleaned = opt.removeprefix("-").strip()
                if cleaned:
                    builder.static_param(*cleaned.split(" "))

    def _build_cmdline(
        self,
        builder: QemuBuilder,
        basedir: Path,
        settings: dict[str, object],
        *,
        use_usb_kbd: bool,
    ) -> list[str]:
        """Assemble all QEMU parameters and generate the final command line."""
        arch = str(self.variables.get("ARCH") or "")
        if (
            self.can_handle({"function": "snapshots", "no_warn": True})
            and str(self.variables.get("QEMU_VIDEO_DEVICE") or "") != "virtio-vga-gl"
        ):
            builder.static_param("only-migratable")
        builder.static_param("chardev", "ringbuf,id=serial0,logfile=serial0,logappend=on")
        builder.static_param("serial", "chardev:serial0")

        self._add_audio_and_fdc(builder, arch)
        self._add_base_hardware(builder)
        self._add_network_devices(builder, basedir, settings)

        if self.variables.get("QEMU_VIRTIO_RNG", 1):
            rngdev = "virtio-rng" if is_s390x(arch) else "virtio-rng-pci"
            builder.static_param("object", "rng-random,filename=/dev/urandom,id=rng0")
            builder.static_param("device", f"{rngdev},rng=rng0")

        self._add_smbios_and_nbf(builder)
        tpm_setup(builder, self.variables)
        self._add_boot(builder, arch)
        self._add_input(builder, arch, use_usb_kbd=use_usb_kbd)

        builder.with_smp(self.variables)
        builder.with_numa(self.variables)

        if os.access("/dev/kvm", os.R_OK) and not self.variables.get("QEMU_NO_KVM"):
            builder.static_param("enable-kvm")
        builder.static_param("no-shutdown")
        self._add_display_and_consoles(builder)
        return builder.cmdline()

    def _start_process_and_wiring(self, cmdline: list[str], settings: dict[str, object]) -> None:
        """Spawn the QEMU process, connect QMP, and set up consoles and networking."""
        create_virtio_console_fifos(self.variables)
        self.qemupipe = self.proc.exec_qemu(cmdline)
        if self.variables.get("QEMU_ONLY_EXEC"):
            log.fctinfo("Not connecting to QEMU as requested by QEMU_ONLY_EXEC")
            return
        self.qmpsocket = self.proc.connect_qmp()
        self.handle_qmp_command({"execute": "qmp_capabilities"})

        if self.variables.get("VNC"):
            vncport = 5900 + int(self.variables["VNC"])
            self.console_registry.add_console(
                "sut",
                {
                    "hostname": "localhost",
                    "connect_timeout": 3,
                    "port": vncport,
                    "description": "QEMU's VNC",
                },
                class_name="vnc-base",
            )
            self.console_registry.attach(self)
            try:
                ret = self.select_console({"testapi_console": "sut"})
                if isinstance(ret, dict) and ret.get("error"):
                    msg = str(ret["error"])
                    raise RuntimeError(msg)
            except LegacyConsoleError:
                pass

        if self.variables.get("NICTYPE") == "tap":
            num_networks = settings["count"]
            self.allocated_networks = num_networks
            self.allocated_tap_devices = list(settings["tapdev"])
            self.allocated_vlan_tags = list(settings["nicvlan"])
            for i in range(num_networks):
                self._dbus_call("set_vlan", settings["tapdev"][i], settings["nicvlan"][i])
            if self.variables.get("OVS_DEBUG") == 1:
                _status, output = self._dbus_call("show")
                log.diag("Open vSwitch networking status:")
                log.diag(output or "")

        if self.variables.get("DELAYED_START"):
            log.diag("DELAYED_START set, not starting CPU, waiting for resume_vm()")
        else:
            log.diag("Start CPU")
            self.handle_qmp_command({"execute": "cont"})

        self.select_read.add(self.qemupipe, "qemu::start_qemu::qemu_pipe")
        self.select_write.add(self.qemupipe, "qemu::start_qemu::qemu_pipe")

    def start_qemu(self) -> None:
        """Configure QEMU, start its child process and establish communication."""
        qemubin, qemuimg = self._init_qemu_binaries()
        builder = QemuBuilder(qemu_bin=qemubin, qemu_img_bin=qemuimg)
        builder.proc = self.proc

        bootfrom, settings = self._prepare_settings()

        add_graphics_backend(builder, self.variables, int(self.xres), int(self.yres))

        arch = str(self.variables.get("ARCH") or "")
        use_usb_kbd = False
        if is_arm(arch) or is_riscv(arch):
            use_usb_kbd = True
        elif self.variables.get("OFW"):
            use_usb_kbd = qemu_params_ofw(builder, self.variables, int(self.xres), int(self.yres))

        basedir = Path("raid").resolve()
        basedir.mkdir(parents=True, exist_ok=True)
        osutils.run("/usr/bin/chattr", "+C", str(basedir))

        self._setup_storage(bootfrom, basedir)
        cmdline = self._build_cmdline(builder, basedir, settings, use_usb_kbd=use_usb_kbd)
        self._start_process_and_wiring(cmdline, settings)
