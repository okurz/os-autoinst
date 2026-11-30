# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""QEMU backend parameter derivation, the first slice of `backend/qemu.pm`.

Everything here is pure derivation from the job variables plus the small amount of file
system work the Perl backend does before it starts QEMU: the OVMF lookup, the virtio console
fifos, the graphics device, the TPM device and the QMP payload shapes. The process, the
command line and the QMP surface follow in later slices.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING

from os_autoinst import log, osutils
from os_autoinst.backend.errors import ERR_KEY_EVENT_QUEUE_FULL, BackendError
from os_autoinst.qemu.builder import QemuBuilder, is_arm, is_ppc, is_s390x, is_x86

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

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
_TPM2_VERSION = Decimal("2.0")


def find_ovmf(locations: Iterable[str] = OVMF_LOCATIONS) -> str | None:
    """Return the first existing OVMF code image, like `find_ovmf` does."""
    for location in locations:
        if Path(location).exists():
            return location
    return None


def version_key(version: str) -> tuple[int, ...]:
    """Return a comparable key for the dotted version strings QEMU reports."""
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
    path_prefix = variables.get("QEMUTPM_PATH_PREFIX") or f"{tempfile.gettempdir()}/mytpm"
    path = Path(f"{path_prefix}{tpm_name}")
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True)
    socket = path / "swtpm-sock"
    args = [
        "swtpm",
        "socket",
        "--tpmstate",
        f"dir={path}",
        "--ctrl",
        f"type=unixio,path={socket}",
        "--log",
        "level=20",
        "-d",
    ]
    if _is_tpm2(variables.get("QEMUTPM_VER")):
        args.append("--tpm2")
    run(*args)
    builder.static_param("chardev", f"socket,id=chrtpm,path={socket}")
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
        return Decimal(str(version if version is not None else "2.0")) == _TPM2_VERSION
    except InvalidOperation:
        return False


def parse_qemu_version(output: str) -> str:
    """Return the version `determine_qemu_version` logs, empty when QEMU prints none."""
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
