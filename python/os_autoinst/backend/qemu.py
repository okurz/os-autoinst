# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""QEMU backend parameter derivation and process lifecycle."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import socket
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from os_autoinst import log, osutils
from os_autoinst import vars as vars_mod
from os_autoinst.backend.base import Backend
from os_autoinst.backend.capture import _fileno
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
VM_SNAPSHOTS_DIR = "vm-snapshots"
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
                send_fd=send_fd,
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

    def cpu_stat(self) -> list[str]:
        """Return utime and stime from /proc/<pid>/stat."""
        pid = self.proc.qemu_pid()
        if pid is None:
            return []
        stat_path = Path(f"/proc/{pid}/stat")
        if not stat_path.exists():
            return []
        parts = stat_path.read_text(encoding="utf-8").split()
        return [parts[13], parts[14]]

    def power(self, args: dict[str, object] | None = None) -> None:
        """Control virtual machine power via ACPI, reset or quit."""
        action_to_cmd = {
            "acpi": "system_powerdown",
            "reset": "system_reset",
            "off": "quit",
        }
        action = str((args or {}).get("action", ""))
        if action == "off":
            self.expected_shutdown = True
            self.disable_consoles()
        log.diag(f"POWER: action: {action}, expected_shutdown: {1 if self.expected_shutdown else 0}")
        cmd = action_to_cmd.get(action)
        if cmd:
            self.handle_qmp_command({"execute": cmd})

    def eject_cd(self, args: dict[str, object] | None = None) -> None:
        """Eject optical disc and remove its block device medium."""
        arguments = args or {}
        if "device" in arguments and arguments["device"] is not None:
            msg = "'device' parameter is not supported anymore, use 'id'"
            raise RuntimeError(msg)
        cd_id = str(arguments.get("id") or "cd0-device")
        force = bool(arguments["force"]) if "force" in arguments and arguments["force"] is not None else True
        self.handle_qmp_command({
            "execute": "eject",
            "arguments": {"id": cd_id, "force": force},
        })
        self.handle_qmp_command({
            "execute": "blockdev-remove-medium",
            "arguments": {"id": cd_id},
        })

    def disconnect_usb(self, args: dict[str, object] | None = None) -> None:
        """Disconnect USB device via device_del."""
        arguments = args or {}
        usb_id = str(arguments.get("id") or "usbstick-device")
        self.handle_qmp_command({"execute": "device_del", "arguments": {"id": usb_id}})

    def freeze_vm(self, *_args: object) -> dict[str, object] | None:
        """Stop VM execution and pause screen updates."""
        ret = self.handle_qmp_command({"execute": "stop"}, fatal=True)
        if self._qemu_saved_request_interval is None:
            self._qemu_saved_request_interval = self.update_request_interval
            self.update_request_interval = 1000.0
        return ret

    def cont_vm(self, *_args: object) -> dict[str, object] | None:
        """Resume VM execution and restore screen update interval."""
        if self._qemu_saved_request_interval is not None:
            self.update_request_interval = self._qemu_saved_request_interval
            self._qemu_saved_request_interval = None
        return self.handle_qmp_command({"execute": "cont"})

    def stop(self) -> None:
        """Pause the VM."""
        self.freeze_vm()

    def cont(self) -> None:
        """Resume the VM."""
        self.cont_vm()

    def switch_network(self, args: dict[str, object] | None = None) -> None:
        """Switch virtual network link state (up/down)."""
        arguments = args or {}
        name = str(arguments.get("network_link_name") or "qanet0")
        up = (
            bool(arguments["network_enabled"])
            if "network_enabled" in arguments and arguments["network_enabled"] is not None
            else True
        )
        self.handle_qmp_command(
            {"execute": "set_link", "arguments": {"name": name, "up": up}},
            fatal=True,
        )

    def inflate_balloon(self) -> None:
        """Inflate memory balloon to target size."""
        target = self.variables.get("QEMU_BALLOON_TARGET")
        if not target:
            return
        target_bytes = int(target) * 1_048_576
        self.handle_qmp_command({"execute": "balloon", "arguments": {"value": target_bytes}}, fatal=True)
        rsp = self.handle_qmp_command({"execute": "query-balloon"}, fatal=True) or {}
        return_dict = rsp.get("return") if isinstance(rsp.get("return"), dict) else {}
        prev_actual = int(return_dict.get("actual") or 0)
        timeout = int(self.variables.get("QEMU_BALLOON_TIMEOUT") or 5)
        for _ in range(timeout):
            time.sleep(1)
            rsp = self.handle_qmp_command({"execute": "query-balloon"}, fatal=True) or {}
            ret = rsp.get("return") if isinstance(rsp.get("return"), dict) else {}
            if prev_actual <= int(ret.get("actual") or 0):
                break

    def deflate_balloon(self) -> None:
        """Deflate memory balloon back to full RAM."""
        if not self.variables.get("QEMU_BALLOON_TARGET"):
            return
        ram_bytes = int(self.variables.get("QEMURAM") or 0) * 1_048_576
        self.handle_qmp_command({"execute": "balloon", "arguments": {"value": ram_bytes}}, fatal=True)

    def set_migrate_capability(self, name: str, *, state: bool) -> None:
        """Set a migration capability flag."""
        self.handle_qmp_command(
            {
                "execute": "migrate-set-capabilities",
                "arguments": {
                    "capabilities": [{"capability": name, "state": bool(state)}],
                },
            },
            fatal=True,
        )

    def _wait_while_status_is(self, status_pattern: str, timeout: float, fail_msg: str) -> None:
        """Wait until QEMU status no longer matches status_pattern."""
        rsp = self.handle_qmp_command({"execute": "query-status"}, fatal=True) or {}
        ret = rsp.get("return") if isinstance(rsp.get("return"), dict) else {}
        current_status = str(ret.get("status") or "")
        pattern = re.compile(status_pattern)
        elapsed = 0
        while pattern.search(current_status):
            elapsed += 1
            if elapsed > timeout:
                msg = f"{fail_msg}; QEMU status is {current_status}"
                raise RuntimeError(msg)
            time.sleep(1)
            rsp = self.handle_qmp_command({"execute": "query-status"}, fatal=True) or {}
            ret = rsp.get("return") if isinstance(rsp.get("return"), dict) else {}
            current_status = str(ret.get("status") or "")

    def _wait_for_migrate(self) -> None:
        """Wait for QEMU migration to complete."""
        start_time = time.time()
        max_time = float(self.variables.get("QEMU_MAX_MIGRATION_TIME") or 240)
        while True:
            time.sleep(0.5)
            execution_time = time.time() - start_time
            rsp = self.handle_qmp_command({"execute": "query-migrate"}, fatal=True) or {}
            ret = rsp.get("return") if isinstance(rsp.get("return"), dict) else {}
            status = ret.get("status")
            if status == "failed":
                msg = "Migrate to file failed"
                raise RuntimeError(msg)
            ram = ret.get("ram") if isinstance(ret.get("ram"), dict) else {}
            log.diag(f"Migrating total bytes:     \t{ram.get('total')}")
            log.diag(f"Migrating remaining bytes:   \t{ram.get('remaining')}")
            if execution_time > max_time:
                self.handle_qmp_command({"execute": "migrate_cancel"})
                msg = f"Migrate to file failed, it has been running for more than {max_time} seconds"
                raise RuntimeError(msg)
            if status == "completed":
                break

        remaining_time = max_time - (time.time() - start_time)
        self._wait_while_status_is(
            "paused|finish-migrate", max(0.0, remaining_time), "Timed out waiting for migration to finalize"
        )

    def open_file_and_send_fd_to_qemu(self, path: str | Path, fdname: str) -> None:
        """Open a file and pass its file descriptor to QEMU via getfd."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(target), os.O_CREAT | os.O_RDWR, 0o666)
        try:
            self.handle_qmp_command(
                {"execute": "getfd", "arguments": {"fdname": fdname}},
                send_fd=fd,
                fatal=True,
            )
        finally:
            os.close(fd)

    def _migrate_to_file(  # ruff: ignore[too-many-arguments]
        self,
        *,
        filename: str | Path,
        compress_level: int = 0,
        compress_threads: int = 2,
        multifd_channels: int = 2,
        migration_use_multifd: bool | None = None,
        max_bandwidth: int | None = None,
    ) -> None:
        """Migrate running machine state to a file."""
        fdname = "dumpfd"
        use_multifd = (
            migration_use_multifd
            if migration_use_multifd is not None
            else version_key(self.qemu_version) >= version_key("9.1")
        )
        bandwidth = int(max_bandwidth) if max_bandwidth is not None else 9223372036854775807
        self.set_migrate_capability("events", state=True)

        if use_multifd:
            self.set_migrate_capability("multifd", state=True)
            self.set_migrate_capability("mapped-ram", state=True)
            self.handle_qmp_command(
                {
                    "execute": "migrate-set-parameters",
                    "arguments": {
                        "multifd-channels": int(multifd_channels),
                        "direct-io": False,
                        "max-bandwidth": bandwidth,
                    },
                },
                fatal=True,
            )
        else:
            if compress_level > 0:
                self.set_migrate_capability("compress", state=True)
            self.handle_qmp_command(
                {
                    "execute": "migrate-set-parameters",
                    "arguments": {
                        "compress-level": int(compress_level),
                        "compress-threads": int(compress_threads),
                        "max-bandwidth": bandwidth,
                    },
                },
                fatal=True,
            )

        self.open_file_and_send_fd_to_qemu(filename, fdname)
        self.freeze_vm()
        strategy = "file" if use_multifd else "fd"
        self.handle_qmp_command(
            {"execute": "migrate", "arguments": {"uri": f"{strategy}:{fdname}"}},
            fatal=True,
        )
        self._wait_for_migrate()

    def save_memory_dump(self, args: dict[str, object] | None = None) -> None:
        """Create and compress a VM memory dump via migration."""
        arguments = args or {}
        compress_method = (
            str(self.variables["QEMU_DUMP_COMPRESS_METHOD"]) if "QEMU_DUMP_COMPRESS_METHOD" in self.variables else "xz"
        )
        compress_level = int(self.variables.get("QEMU_COMPRESS_LEVEL") or 6)
        compress_threads = int(self.variables.get("QEMU_COMPRESS_THREADS") or self.variables.get("QEMUCPUS") or 2)
        migration_use_multifd = version_key(self.qemu_version) >= version_key("9.1")
        multifd_channels = int(self.variables.get("QEMU_MULTIFD_CHANNELS") or 2)
        filename = f"{arguments.get('filename')}-vm-memory-dump"

        rsp = self.handle_qmp_command({"execute": "query-status"}, fatal=True) or {}
        ret = rsp.get("return") if isinstance(rsp.get("return"), dict) else {}
        current_status = str(ret.get("status") or "")
        log.diag(f"Migrating the machine (Current VM state is {current_status})")
        was_running = current_status == "running"

        ulogs_dir = Path("ulogs")
        ulogs_dir.mkdir(parents=True, exist_ok=True)
        dump_path = ulogs_dir / filename

        self._migrate_to_file(
            filename=dump_path,
            compress_level=compress_level if compress_method == "internal" else 0,
            compress_threads=compress_threads,
            multifd_channels=multifd_channels,
            migration_use_multifd=migration_use_multifd,
            max_bandwidth=int(self.variables["QEMU_MAX_BANDWIDTH"]) if "QEMU_MAX_BANDWIDTH" in self.variables else None,
        )
        log.diag("Memory dump completed")

        if was_running:
            self.cont_vm()

        if not compress_method:
            return

        if compress_method == "xz":
            if shutil.which("xz"):
                osutils.runcmd("xz", "--no-warn", "-T", str(compress_threads), f"-v{compress_level}", str(dump_path))
            else:
                log.fctwarn("xz not found; falling back to bzip2")
                compress_method = "bzip2"
        if compress_method == "bzip2":
            osutils.runcmd("bzip2", f"-v{compress_level}", str(dump_path))

    def save_storage(self, args: dict[str, object] | None = None) -> None:
        """Save storage devices to assets_public."""
        arguments = args or {}
        fname = str(arguments.get("filename") or "")
        rsp = self.handle_qmp_command({"execute": "query-status"}, fatal=True) or {}
        ret = rsp.get("return") if isinstance(rsp.get("return"), dict) else {}
        current_status = str(ret.get("status") or "")
        log.diag(f"Saving storage devices (current VM state is {current_status})")
        was_running = current_status == "running"
        if was_running:
            self.inflate_balloon()
            self.freeze_vm()

        Path("assets_public").mkdir(parents=True, exist_ok=True)
        name = self.variables.get("NAME")

        def backup_drive(drive: object) -> None:
            drive_obj = getattr(drive, "drive", None)
            size = getattr(drive_obj, "size", None)
            node = str(getattr(drive_obj, "node_name", "") or "")
            if re.search(r"cd[0-9]-overlay", node) or not name:
                return
            drive_id = getattr(drive, "id", node)
            backup_id = f"{drive_id}-backup-{fname}"
            my_node = f"{node}-{fname}"
            bck_file = f"assets_public/{my_node}-{name}.qcow2"
            osutils.runcmd("qemu-img", "create", "-f", "qcow2", bck_file, str(size))
            self.handle_qmp_command(
                {
                    "execute": "blockdev-add",
                    "arguments": {
                        "driver": "qcow2",
                        "node-name": my_node,
                        "file": {"driver": "file", "filename": bck_file},
                    },
                },
                fatal=True,
            )
            self.handle_qmp_command(
                {
                    "execute": "blockdev-backup",
                    "arguments": {"device": node, "target": my_node, "sync": "full", "job-id": backup_id},
                },
                fatal=True,
            )
            timeout = int(self.variables.get("SAVE_STORAGE_TIMEOUT") or 900)
            while timeout > 0:
                jobs_rsp = self.handle_qmp_command({"execute": "query-jobs"}, fatal=True) or {}
                jobs = jobs_rsp.get("return")
                if not jobs:
                    break
                time.sleep(1)
                timeout -= 1
            if timeout == 0:
                msg = f"Saving volume {node} exceeded the timeout"
                raise RuntimeError(msg)

        self.proc.blockdev_conf.for_each_drive(backup_drive)
        log.diag("Saving storage complete")
        if was_running:
            self.cont_vm()
            self.deflate_balloon()

    def save_snapshot(self, args: dict[str, object]) -> None:
        """Create a VM snapshot including block devices and migration state."""
        vmname = str(args.get("name") or "")
        rsp = self.handle_qmp_command({"execute": "query-status"}, fatal=True) or {}
        ret = rsp.get("return") if isinstance(rsp.get("return"), dict) else {}
        current_status = str(ret.get("status") or "")
        log.diag(f"Saving snapshot (Current VM state is {current_status})")
        was_running = current_status == "running"
        if was_running:
            self.inflate_balloon()
            self.freeze_vm()

        self.save_console_snapshots(vmname)
        snapshot = self.proc.snapshot_conf.add_snapshot(vmname)

        def snapshot_drive(drive: object) -> None:
            overlay = self.proc.blockdev_conf.add_snapshot_to_drive(drive, snapshot)
            req = {
                "execute": "blockdev-snapshot-sync",
                "arguments": {
                    "node-name": overlay.backing_file.node_name,
                    "snapshot-node-name": overlay.node_name,
                    "snapshot-file": overlay.file,
                    "format": overlay.driver,
                },
            }
            res = self.handle_qmp_command(req) or {}
            if res.get("error"):
                arguments = req.get("arguments", {})
                arguments.pop("node-name", None)
                arguments["device"] = overlay.backing_file.node_name
                self.handle_qmp_command(req)

        self.proc.blockdev_conf.for_each_drive(snapshot_drive)
        snapshot_dir = Path(VM_SNAPSHOTS_DIR)
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        self._migrate_to_file(
            filename=snapshot_dir / snapshot.name,
            compress_level=int(self.variables.get("QEMU_COMPRESS_LEVEL") or 6),
            compress_threads=int(self.variables.get("QEMU_COMPRESS_THREADS") or self.variables.get("QEMUCPUS") or 2),
            multifd_channels=int(self.variables.get("QEMU_MULTIFD_CHANNELS") or 2),
            migration_use_multifd=version_key(self.qemu_version) >= version_key("9.1"),
            max_bandwidth=int(self.variables["QEMU_MAX_BANDWIDTH"]) if "QEMU_MAX_BANDWIDTH" in self.variables else None,
        )
        log.diag("Snapshot complete")
        if was_running:
            self.cont_vm()
            self.deflate_balloon()

    def load_snapshot(self, args: dict[str, object]) -> None:
        """Restore a previously saved snapshot."""
        vmname = str(args.get("name") or "")
        migration_use_multifd = version_key(self.qemu_version) >= version_key("9.1")
        fdname = "dumpfd"

        rsp = self.handle_qmp_command({"execute": "query-status"}, fatal=True) or {}
        ret = rsp.get("return") if isinstance(rsp.get("return"), dict) else {}
        current_status = str(ret.get("status") or "")
        log.diag(f"Loading snapshot (Current VM state is {current_status})")
        was_running = current_status == "running"
        if was_running:
            self.freeze_vm()

        self.disable_consoles()
        self.stop_only_qemu = True
        self.close_pipes()
        self.stop_only_qemu = False

        snapshot = self.proc.revert_to_snapshot(vmname)
        create_virtio_console_fifos(self.variables)
        qemu_pipe = self.proc.exec_qemu()
        self.qemupipe = qemu_pipe
        self.qmpsocket = self.proc.connect_qmp()
        self.handle_qmp_command({"execute": "qmp_capabilities"})
        self.select_read.add(qemu_pipe, "qemu::load_snapshot::qemu_pipe")
        self.select_write.add(qemu_pipe, "qemu::load_snapshot::qemu_pipe")

        self.set_migrate_capability("events", state=True)

        snapshot_path = f"{VM_SNAPSHOTS_DIR}/{snapshot.name}"
        if migration_use_multifd:
            self.set_migrate_capability("multifd", state=True)
            self.set_migrate_capability("mapped-ram", state=True)
            self.open_file_and_send_fd_to_qemu(snapshot_path, fdname)
            self.handle_qmp_command({"execute": "migrate-incoming", "arguments": {"uri": f"file:{fdname}"}}, fatal=True)
        else:
            self.set_migrate_capability("compress", state=True)
            self.handle_qmp_command(
                {"execute": "migrate-incoming", "arguments": {"uri": f"exec:cat {snapshot_path}"}}, fatal=True
            )

        self.load_console_snapshots(vmname)
        self._wait_while_status_is("migrate", 300, "Timed out while loading snapshot")
        self.reenable_consoles()
        if "sut" in self.console_registry.names():
            with contextlib.suppress(LegacyConsoleError):
                self.select_console({"testapi_console": "sut"})
        log.diag("Restored snapshot")
        self.cont_vm()
        self.deflate_balloon()

    def do_extract_assets(self, args: dict[str, object]) -> None:
        """Extract block device or pflash images to a directory."""
        name = str(args.get("name") or "")
        img_dir = str(args.get("dir") or "")
        hdd_num = int(args.get("hdd_num") or 0) - 1
        pattern = "^pflash-vars$" if args.get("pflash_vars") else f"^hd{hdd_num}$"
        if not self.proc.has_state():
            self.proc.load_state()
        Path(img_dir).mkdir(parents=True, exist_ok=True)
        log.fctinfo(f"Extracting {pattern}")
        compress = bool(self.variables.get("QEMU_COMPRESS_QCOW2", 1))
        res = self.proc.export_blockdev_images(pattern, img_dir, name, compress=compress)
        if res != 1:
            msg = f"Expected one drive to be exported, not {res}"
            raise RuntimeError(msg)

    _assert_port_availability = staticmethod(assert_port_availability)

    def read_qemupipe(self) -> int:
        """Read pending QEMU process output, route it to log, and return byte count."""
        if self.qemupipe is None:
            return 0
        try:
            chunk = os.read(self.qemupipe, 1000)
        except OSError:
            return 0
        if not chunk:
            return 0
        text = chunk.decode("utf-8", errors="replace").rstrip("\n")
        process_qemu_output(text)
        return len(chunk)

    def check_socket(self, handle: object, *, write: bool = False) -> bool:
        """Check readable/writable socket, draining qemupipe if active."""
        if self.qemupipe is not None and _fileno(handle) == self.qemupipe:
            if not write and not self.read_qemupipe():
                self.close_pipes()
            return True
        return super().check_socket(handle, write=write)

    def is_shutdown(self, *_args: object) -> int:
        """Return whether QEMU has reached the shutdown state."""
        rsp = self.handle_qmp_command({"execute": "query-status"}) or {}
        ret = rsp.get("return") if isinstance(rsp.get("return"), dict) else {}
        status = str(ret.get("status") or "unknown")
        if status != "shutdown":
            log.diag(f"QEMU status is not 'shutdown', it is '{status}'")
            return 0
        return 1

    def _release_tap_networks(self) -> None:
        """Unset the VLAN tags this backend allocated for its tap devices."""
        if self.stop_only_qemu:
            return
        for index in range(self.allocated_networks):
            with contextlib.suppress(RuntimeError, OSError):
                self._dbus_call("unset_vlan", self.allocated_tap_devices[index], self.allocated_vlan_tags[index])
        self.allocated_networks = 0

    def stop_qemu(self) -> None:
        """Terminate the QEMU process, remove fifos, and stop child processes."""
        self.proc.stop_qemu()
        delete_virtio_console_fifos(self.variables)
        self._stop_children_processes()
        self._release_tap_networks()

    def do_stop_vm(self, *_args: object) -> None:
        """Stop the virtual machine and save QEMU state."""
        if self.variables.get("QEMU_WAIT_FINISH") and self.proc.qemu_pid() is not None:
            self.proc.waitpid()
        self.proc.save_state()
        self.stop_qemu()

    def close_pipes(self, *, _closeall: bool = False, closeall: bool = False) -> None:
        """Close QEMU process pipe, QMP socket, and communication pipes."""
        if self.started:
            self.do_stop_vm()

        if self.qemupipe is not None:
            with contextlib.suppress(OSError):
                flags = fcntl.fcntl(self.qemupipe, fcntl.F_GETFL)
                fcntl.fcntl(self.qemupipe, fcntl.F_SETFL, flags | os.O_NONBLOCK)
            self.read_qemupipe()
            self.select_read.remove(self.qemupipe)
            self.select_write.remove(self.qemupipe)
            with contextlib.suppress(OSError):
                os.close(self.qemupipe)
            self.qemupipe = None

        if self.qmpsocket is not None:
            self.qmpsocket.close()
            self.qmpsocket = None

        all_pipes = _closeall or closeall
        if all_pipes or not (self.stop_only_qemu or self.expected_shutdown):
            super().close_pipes(_closeall=all_pipes)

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

        virtio_console = self.variables.get("VIRTIO_CONSOLE")
        if str("" if virtio_console is None else virtio_console) != "0":
            self.variables["VIRTIO_CONSOLE"] = 1

        bootfrom = QemuBuilder._bootfrom(self.variables)  # ruff: ignore[private-member-access]

        if self.variables.get("MULTIPATH"):
            self.variables.setdefault("HDDMODEL", "scsi-hd")
            self.variables.setdefault("PATHCNT", 2)
        if self.variables.get("NUMDISKS") is None:
            self.variables["NUMDISKS"] = 4 if self.variables.get("RAIDLEVEL") is not None else 1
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

            device_parts = [str(self.variables["NICMODEL"]), f"netdev=qanet{i}", f"mac={settings['nicmac'][i]}"]
            if self.variables.get("PXEBOOT"):
                device_parts.append(f"bootindex={i + 1}")
            if self.variables.get("NICPCIADDR") and nictype == "user":
                device_parts.extend(("bus=pci.0", f"addr=0x{int(self.variables['NICPCIADDR']) + i:x}"))
            builder.static_param("device", ",".join(device_parts))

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

        if is_ppc(arch) or (is_x86(arch) and not self.variables.get("QEMU_NO_FDC_SET")):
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
                no_quotes=True,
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
            self._apply_qemu_append(builder, self.variables["QEMU_APPEND"])

    @staticmethod
    def _apply_qemu_append(builder: QemuBuilder, qemu_append: object) -> None:
        """Append extra QEMU options exactly as `sp(split ' ') for split / -/` does."""
        for chunk in str(qemu_append).split(" -"):
            parts = chunk.split()
            if parts:
                builder.static_param(*parts)
            else:
                builder.static_param()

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

        vncport = 5900 + int(self.variables.get("VNC") or 0)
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
                log.fctinfo(f"VNC port details:\n{osutils.port_details(vncport)}")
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
