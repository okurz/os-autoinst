# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Video stream console reading ustreamer or ffmpeg frames (consoles/video_stream.pm)."""

from __future__ import annotations

import ctypes
import fcntl
import importlib
import mmap
import os
import platform
import re
import struct
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

from os_autoinst import log, osutils
from os_autoinst.console.registry import register_console
from os_autoinst.console.video_base import VideoBaseConsole

if TYPE_CHECKING:
    from types import ModuleType

    from os_autoinst import core
    from os_autoinst.backend.base import Backend

DV_TIMINGS_CHECK_INTERVAL = 3
STALL_THRESHOLD = 4
DEFAULT_MAX_RES_X = 1680
DEFAULT_MAX_RES_Y = 1050
DEFAULT_BYTES_PER_PIXEL = 3
DEFAULT_PPM_HEADER_BYTES = 20
DEFAULT_VIDEO_STREAM_PIPE_BUFFER_SIZE = (
    DEFAULT_MAX_RES_X * DEFAULT_MAX_RES_Y * DEFAULT_BYTES_PER_PIXEL + DEFAULT_PPM_HEADER_BYTES
)
USTREAMER_MAGIC = 14_627_333_968_358_193_854
USTREAMER_HEADER_BYTES = 32
MAX_8BIT_VALUE = 256
USTREAMER_STARTUP_ATTEMPTS = 100
USTREAMER_STARTUP_INTERVAL = 0.1
USTREAMER_CLOCK_BYTES = 16
SUPPORTED_ARCHES = ("aarch64", "x86_64")
USTREAMER_LAYOUTS = {
    4: (112, 32, 129),
    7: (32, 52, 128),
    8: (32, 52, 128),
    10: (32, 68, 160),
}
V4L2_DEVICE = re.compile(r"^(?:ustreamer://)?(/dev/video\d+)")
SINK_DIRECTORY = Path("/dev/shm")  # ruff: ignore[hardcoded-temp-file]
FRAME_ABI = {
    "from_ppm": ("_Z14image_from_ppmPKhm", [ctypes.c_char_p, ctypes.c_size_t], ctypes.c_void_p),
    "new_image": ("_Z9image_newll", [ctypes.c_long, ctypes.c_long], ctypes.c_void_p),
    "map_uyvy": ("_Z23image_map_raw_data_uyvyP5ImagePKh", [ctypes.c_void_p, ctypes.c_char_p], None),
}

_FUNCTIONS: dict[str, object] = {}


def _core() -> ModuleType:
    """Return the image core binding, imported on first frame decode."""
    return importlib.import_module("os_autoinst.core")


def _functions() -> dict[str, object]:
    """Declare the frame constructor ABI of the image core once."""
    if not _FUNCTIONS:
        library = ctypes.CDLL(str(_core().library_path()))
        for name, (symbol, arguments, result) in FRAME_ABI.items():
            function = getattr(library, symbol)
            function.argtypes = arguments
            function.restype = result
            _FUNCTIONS[name] = function
    return _FUNCTIONS


def _call(name: str, *arguments: object) -> object:
    """Invoke one declared frame constructor."""
    return _functions()[name](*arguments)  # type: ignore[operator]


def _decode_ppm(data: bytes) -> core.Image:
    """Decode a binary PPM frame through the image core ABI."""
    return _core().Image(_call("from_ppm", data, len(data)))  # type: ignore[arg-type]


def _decode_file(data: bytes) -> core.Image:
    """Decode JPEG frame bytes through the core file decoder, empty image if undecodable."""
    with tempfile.NamedTemporaryFile(suffix=".jpg") as handle:
        handle.write(data)
        handle.flush()
        return _core().Image.read(handle.name) or _decode_ppm(b"")


def _new_image(width: int, height: int) -> core.Image:
    """Create an empty image of the given size."""
    return _core().Image(_call("new_image", width, height))  # type: ignore[arg-type]


def _swap_red_blue(data: bytes) -> bytes:
    """Swap the red and blue bytes of a packed 3-byte-per-pixel raster."""
    swapped = bytearray(data)
    swapped[0::3] = data[2::3]
    swapped[2::3] = data[0::3]
    return bytes(swapped)


def _decode_ustreamer_frame(format_name: bytes, data: bytes, width: int, height: int) -> core.Image:
    """Decode one raw ustreamer frame according to its V4L2 format."""
    if format_name == b"JPEG":
        return _decode_file(data)
    if format_name in {b"RGB3", b"BGR3"}:
        raster = data if format_name == b"RGB3" else _swap_red_blue(data)
        return _decode_ppm(f"P6\n{width} {height}\n255\n".encode() + raster)
    if format_name == b"UYVY":
        image = _new_image(width, height)
        _call("map_uyvy", image.pointer, data)
        return image
    message = f"Unsupported video format '{format_name.decode(errors='replace')}'"
    raise RuntimeError(message)


def _read_exact(descriptor: int, count: int) -> bytes:
    """Read exactly count bytes from a blocking descriptor, less only at end of file."""
    chunks: list[bytes] = []
    missing = count
    while missing > 0:
        chunk = os.read(descriptor, missing)
        if not chunk:
            break
        chunks.append(chunk)
        missing -= len(chunk)
    return b"".join(chunks)


def _v4l2_significant(result: str | None) -> bool:
    """Return whether Perl would treat one v4l2-ctl result as true."""
    return bool(result) and result != "0"


def _ustreamer_header(data: bytes | mmap.mmap) -> tuple[int, int, int, int]:
    """Return magic, version, frame id and used bytes of a memsink mapping."""
    if len(data) < USTREAMER_HEADER_BYTES:
        return 0, 0, 0, 0
    return struct.unpack_from("<QL4xQQ", data, 0)


class VideoStreamConsole(VideoBaseConsole):
    """Console reading a live video stream and sending input events to the SUT."""

    def __init__(
        self,
        testapi_console: str,
        args: dict[str, object] | None = None,
        *,
        backend: Backend | None = None,
        variables: dict[str, object] | None = None,
    ) -> None:
        """Create a video stream console with no helper process running yet."""
        super().__init__(testapi_console, args, backend=backend, variables=variables)
        self._last_update_received = 0.0
        self._framebuffer: core.Image | None = None
        self.width = 0
        self.height = 0
        self.dv_timings: str | None = None
        self.dv_timings_supported = 0
        self.dv_timings_last_check = 0.0
        self.ustreamer_last_id = 0
        self.ffmpeg: subprocess.Popen[bytes] | None = None
        self.ustreamer: subprocess.Popen[bytes] | None = None
        self.ustreamer_pipe: object = None
        self.input_process: subprocess.Popen[bytes] | None = None

    def screen(self) -> object:
        """Return the screen object for this console."""
        return self

    def _stop_process(self, name: str) -> int | None:
        """Terminate one helper process, close its pipes and reap it."""
        process: subprocess.Popen[bytes] | None = getattr(self, name, None)
        if process is None:
            return None
        setattr(self, name, None)
        pipe = getattr(self, f"{name}_pipe", None)
        if pipe is not None:
            setattr(self, f"{name}_pipe", None)
            pipe.close()
        process.terminate()
        process.stdout.close()
        return process.wait()

    def disable_video(self) -> int | None:
        """Stop the ffmpeg or ustreamer process feeding the console."""
        result = self._stop_process("ffmpeg")
        if not result:
            result = self._stop_process("ustreamer")
        return result

    def disable(self) -> int | None:
        """Stop the video source and the input helper process."""
        result = self.disable_video()
        process = self.input_process
        if process is not None:
            self.input_process = None
            process.stdin.close()
            process.stdout.close()
            process.wait()
        return result

    @staticmethod
    def _v4l2_ctl(device: object, cmd_prefix: object, cmd: str) -> str | None:
        """Run v4l2-ctl and return its first output line, or None when it fails."""
        command = str(cmd_prefix or "").split()
        stripped = re.sub(r"\?fps=[0-9]+", "", str(device))
        command.extend(["v4l2-ctl", "--device", stripped, "--concise"])
        command.extend(cmd.split())
        try:
            status, output = osutils.run(*command)
        except OSError:
            return None
        if status != 0:
            return None
        return output[:50].replace("DV timings:", "").strip()

    def connect_remote(self, args: dict[str, object] | None = None) -> None:
        """Connect the video source and the optional input helper of one console."""
        settings = args or {}
        self._last_update_received = 0.0
        url = str(settings.get("url", ""))
        device = V4L2_DEVICE.match(url)
        edid = settings.get("edid")
        if device and edid:
            result = self._v4l2_ctl(device.group(1), settings.get("video_cmd_prefix"), f"--set-edid {edid}")
            if result is None:
                message = "Failed to set EDID"
                raise RuntimeError(message)
        self._detect_dv_timings(url)
        log.diag(f"Starting to receive video stream at {url}")
        self.connect_remote_video(url)
        input_cmd = settings.get("input_cmd")
        if input_cmd:
            self.connect_remote_input(str(input_cmd))

    def _detect_dv_timings(self, url: str) -> None:
        """Record whether the capture device supports DV timings."""
        if not url.startswith("/dev/video"):
            self.dv_timings_supported = 0
            return
        timings = self._v4l2_ctl(url, self.args.get("video_cmd_prefix"), "--get-dv-timings")
        if not _v4l2_significant(timings):
            self.dv_timings_supported = 0
            log.diag("DV timings not supported")
            return
        self.dv_timings = "" if timings == "0x0pnan" else timings
        self.dv_timings_supported = 1
        self.dv_timings_last_check = time.time()
        log.diag(f"Current DV timings: {timings}")

    def _get_ffmpeg_cmd(self, url: str) -> list[str]:
        """Return the ffmpeg command line reading one video URL as PPM frames."""
        match = re.search(r"[?&]fps=([0-9]+)", url)
        fps = match.group(1) if match else "4"
        url = re.sub(r"[?&]fps=([0-9]+)", "", url)
        if re.search(r"[?&]format=([A-Z0-9]+)", url):
            message = "ffmpeg url does not support format="
            raise RuntimeError(message)
        command: list[str] = []
        prefix = self.args.get("video_cmd_prefix")
        if prefix:
            command.extend(str(prefix).split())
        command.extend(["ffmpeg", "-loglevel", "fatal", "-i", url])
        command.extend(["-vcodec", "ppm", "-f", "rawvideo", "-r", fps, "-"])
        return command

    @staticmethod
    def _get_ustreamer_cmd(url: str, sink_name: str) -> list[str]:
        """Return the ustreamer command line writing raw frames to a memsink."""
        parsed = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qs(parsed.query)
        fps = (query.get("fps") or ["5"])[0]
        format_name = (query.get("format") or ["UYVY"])[0]
        mediadev = (query.get("mediadev") or [None])[0]
        mediaentity = (query.get("mediaentity") or [None])[0]
        swap = format_name.endswith("swap")
        command = [
            "ustreamer",
            "--device",
            parsed.path,
            "-f",
            fps,
            "-m",
            format_name.removesuffix("swap"),
            "-c",
            "NOOP",
            "--raw-sink",
            sink_name,
            "--raw-sink-rm",
            "--persistent",
            "--dv-timings",
        ]
        if mediadev:
            command.extend(["--media-device", mediadev])
        if mediaentity:
            command.extend(["--media-entity-name", mediaentity])
        if swap:
            command.extend(["--format-swap-rgb", "1"])
        return command

    def connect_remote_video(self, url: str) -> int | None:
        """Start the ffmpeg or ustreamer process reading the given URL."""
        if self.dv_timings_supported:
            bt_timings = self._v4l2_ctl(url, self.args.get("video_cmd_prefix"), "--set-dv-bt-timings query")
            if not _v4l2_significant(bt_timings):
                log.diag("No video signal")
                self.dv_timings = ""
                return None
            self.dv_timings = self._v4l2_ctl(url, self.args.get("video_cmd_prefix"), "--get-dv-timings")
        if url.startswith("ustreamer://"):
            if not platform.machine().startswith(SUPPORTED_ARCHES):
                message = "unsupported arch"
                raise RuntimeError(message)
            self._start_ustreamer(url)
        else:
            self._start_ffmpeg(url)
        self._last_update_received = time.time()
        return 1

    def _start_ustreamer(self, url: str) -> None:
        """Start ustreamer and open its shared memory sink."""
        device = url.removeprefix("ustreamer://")
        sink_name = re.sub(r"\?.*\.raw", ".raw", f"raw-sink{device}.raw".replace("/", "-"))
        command = self._get_ustreamer_cmd(device, sink_name)
        try:
            process = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true]
                command, stdout=subprocess.PIPE
            )
        except OSError as err:
            message = f"Failed to start ustreamer for video stream at {url}"
            raise RuntimeError(message) from err
        self.ustreamer = process
        sink_path = SINK_DIRECTORY / sink_name
        attempts = USTREAMER_STARTUP_ATTEMPTS
        while attempts and not sink_path.is_file():
            time.sleep(USTREAMER_STARTUP_INTERVAL)
            attempts -= 1
        if attempts <= 0:
            message = "ustreamer startup timeout"
            raise RuntimeError(message)
        try:
            self.ustreamer_pipe = sink_path.open("r+b")
        except OSError as err:
            message = "Failed to open ustreamer memsink"
            raise RuntimeError(message) from err

    def _start_ffmpeg(self, url: str) -> None:
        """Start ffmpeg and enlarge its output pipe to hold one frame."""
        command = self._get_ffmpeg_cmd(url)
        try:
            process = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true]
                command, stdout=subprocess.PIPE
            )
        except OSError as err:
            message = f"Failed to start ffmpeg for video stream at {url}"
            raise RuntimeError(message) from err
        self.ffmpeg = process
        descriptor = process.stdout.fileno()
        buffer_size = int(self._variable("VIDEO_STREAM_PIPE_BUFFER_SIZE") or DEFAULT_VIDEO_STREAM_PIPE_BUFFER_SIZE)
        try:
            fcntl.fcntl(descriptor, fcntl.F_SETPIPE_SZ, buffer_size)
        except OSError:
            log.diag(f"cannot enlarge video pipe to {buffer_size} bytes")
        os.set_blocking(descriptor, False)

    def connect_remote_input(self, cmd: str) -> object:
        """Start the input helper command and return its standard input."""
        self.mouse = {"x": -1, "y": -1}
        log.diag("Connecting input device")
        self.input_process = subprocess.Popen(  # ruff: ignore[subprocess-popen-with-shell-equals-true]
            cmd, shell=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
        return self.input_process.stdin

    def _write_input(self, line: str) -> bool:
        """Write one command line to the input pipe, False when the pipe is gone."""
        process = self.input_process
        try:
            process.stdin.write(line.encode())
            process.stdin.flush()
        except (OSError, ValueError):
            return False
        return True

    def _read_input(self) -> str:
        """Read one reply line from the input helper."""
        process = self.input_process
        try:
            return process.stdout.readline().decode(errors="replace")
        except (OSError, ValueError):
            return ""

    def _receive_frame_ffmpeg(self) -> core.Image | None:
        """Read at most one PPM frame from the ffmpeg pipe."""
        process = self.ffmpeg
        if process is None:
            message = "ffmpeg is not running. Probably your backend instance could not start or died."
            raise RuntimeError(message)
        descriptor = process.stdout.fileno()
        os.set_blocking(descriptor, False)
        try:
            header = os.read(descriptor, DEFAULT_PPM_HEADER_BYTES)
        except BlockingIOError:
            return None
        finally:
            os.set_blocking(descriptor, True)
        if not header:
            if process.poll() is not None:
                return None
            message = f"ffmpeg closed: 0\n{self.__dict__!r}"
            raise RuntimeError(message)
        parsed = re.match(rb"P6\n(\d+) (\d+)\n(\d+)\n", header)
        if parsed is None:
            message = f"Invalid PPM header: {header!r}"
            raise RuntimeError(message)
        width = int(parsed.group(1))
        height = int(parsed.group(2))
        bytes_per_pixel = 1 if int(parsed.group(3)) < MAX_8BIT_VALUE else 2
        remaining = parsed.end() + width * height * 3 * bytes_per_pixel - len(header)
        data = _read_exact(descriptor, remaining)
        if len(data) != remaining:
            log.diag(f"Incomplete frame (got {len(data)} instead of {remaining})")
            return None
        image = _decode_ppm(header + data)
        self._framebuffer = image
        self.width = width
        self.height = height
        self._last_update_received = time.time()
        return image

    def _receive_frame_ustreamer(self) -> core.Image | None:
        """Read at most one frame from the ustreamer shared memory sink."""
        sink = self.ustreamer_pipe
        if sink is None:
            message = "ustreamer is not running. Probably your backend instance could not start or died."
            raise RuntimeError(message)
        descriptor = sink.fileno()
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            size = os.fstat(descriptor).st_size
            data = mmap.mmap(descriptor, size, access=mmap.ACCESS_WRITE) if size else b""
            try:
                return self._parse_ustreamer_frame(data)
            finally:
                if isinstance(data, mmap.mmap):
                    data.close()
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)

    def _parse_ustreamer_frame(self, data: bytes | mmap.mmap) -> core.Image | None:
        """Decode one memsink mapping without touching the file lock."""
        magic, version, frame_id, used = _ustreamer_header(data)
        if magic != USTREAMER_MAGIC:
            log.diag(f"Invalid ustreamer magic: {magic}")
            return None
        layout = USTREAMER_LAYOUTS.get(version)
        if layout is None:
            message = f"Unsupported ustreamer version '{version}' (only versions 4, 7 and 8 are supported)"
            raise RuntimeError(message)
        clock_offset, meta_offset, data_offset = layout
        clock_value = ctypes.c_longdouble(time.clock_gettime(time.CLOCK_MONOTONIC))
        data[clock_offset : clock_offset + USTREAMER_CLOCK_BYTES] = bytes(clock_value)  # type: ignore[index]
        if self.ustreamer_last_id and frame_id == self.ustreamer_last_id:
            return None
        self.ustreamer_last_id = frame_id
        if not used:
            return None
        width, height, format_name, _stride = struct.unpack_from("<II4sI", data, meta_offset)
        image = _decode_ustreamer_frame(format_name, bytes(data[data_offset : data_offset + used]), width, height)
        self._framebuffer = image
        self.width = width
        self.height = height
        self._last_update_received = time.time()
        return image

    def _refresh_dv_timings(self) -> None:
        """Reconnect when the capture device resolution changed or vanished."""
        if time.time() - self.dv_timings_last_check < DV_TIMINGS_CHECK_INTERVAL:
            return
        url = str(self.args.get("url", ""))
        current = self._v4l2_ctl(url, self.args.get("video_cmd_prefix"), "--query-dv-timings")
        if _v4l2_significant(current) and current != self.dv_timings:
            log.diag(f"Updating DV timings, new: {current}")
            self.disable_video()
            self.connect_remote_video(url)
        elif self.dv_timings and not _v4l2_significant(current):
            log.diag("video disconnected")
            self.disable_video()
            self.dv_timings = ""
        self.dv_timings_last_check = time.time()

    def update_framebuffer(self) -> int:
        """Read every pending frame and return whether the screen changed."""
        if self.dv_timings_supported:
            self._refresh_dv_timings()
        if not (self.ffmpeg or self.ustreamer_pipe):
            return 0
        received = 0
        if self.ffmpeg:
            while self._receive_frame_ffmpeg():
                received = 1
        elif self._receive_frame_ustreamer():
            received = 1
        return received

    def current_screen(self) -> core.Image | None:
        """Read the latest frame and return it, or None before the first frame."""
        self.update_framebuffer()
        return self._framebuffer

    def request_screen_update(self, _args: dict[str, object] | None = None) -> None:
        """Reconnect a stalled ffmpeg stream after a missed resolution change."""
        if self.update_framebuffer():
            return
        if self.ffmpeg and time.time() - self._last_update_received > STALL_THRESHOLD:
            self.disable_video()
            self.connect_remote_video(str(self.args.get("url", "")))

    def send_key_event(self, key: str, _delay: float) -> None:
        """Send one key through the input helper and require its ok reply."""
        if self.input_process is None:
            return
        if not self._write_input(f"{key}\n"):
            message = f"failed to send '{key}' input event"
            raise RuntimeError(message)
        response = self._read_input()
        if response != "ok\n":
            message = f"Send key failed: {response}"
            raise RuntimeError(message)

    def _send_keyboard_emulator_cmd(self, **args: object) -> dict[str, object]:
        """Send keyboard events to the RPi Pico W based keyboard emulator."""
        parsed = urllib.parse.urlsplit(str(self._variable("GENERAL_HW_KEYBOARD_URL") or ""))
        query = urllib.parse.urlencode({name: str(value) for name, value in args.items()})
        url = urllib.parse.urlunsplit(parsed._replace(query=query))
        try:
            response = urllib.request.urlopen(url)  # ruff: ignore[suspicious-url-open-usage]
        except urllib.error.HTTPError as err:
            response = err
        with response:
            body = response.read()
        answer = body.decode(errors="replace").removesuffix("\n")
        log.diag(f"Keyboard emulator says: {answer!r}")
        return {}

    def type_string(self, args: dict[str, object] | None = None) -> dict[str, object]:
        """Type a string, through the keyboard emulator when one is configured."""
        if self._variable("GENERAL_HW_KEYBOARD_URL"):
            return self._send_keyboard_emulator_cmd(type=str((args or {}).get("text", "")))
        return super().type_string(args)

    def send_key(self, args: dict[str, object] | None = None) -> dict[str, object]:
        """Send one key combination, through the keyboard emulator when configured."""
        if self._variable("GENERAL_HW_KEYBOARD_URL"):
            return self._send_keyboard_emulator_cmd(sendkey=str((args or {}).get("key", "")))
        return super().send_key(args)

    def mouse_move_to(self, x: int, y: int) -> None:
        """Move the pointer through the input helper."""
        if self.input_process is None:
            return
        self._write_input(f"mouse_move {x} {y}\n")
        response = self._read_input()
        if response != "ok\n":
            message = f"Mouse move failed: {response}"
            raise RuntimeError(message)

    def mouse_button(self, args: dict[str, object] | None = None) -> dict[str, object] | None:
        """Press or release a pointer button through the input helper."""
        if self.input_process is None:
            return None
        settings = args or {}
        shift = {"left": 0, "right": 1, "middle": 2}.get(str(settings.get("button")))
        mask = int(settings.get("bstate") or 0) << shift if shift is not None else 0
        log.diag(f"pointer_event {mask} {self.mouse['x']}, {self.mouse['y']}")
        self._write_input(f"mouse_button {mask}\n")
        response = self._read_input()
        if response != "ok\n":
            message = f"Mouse button failed: {response}"
            raise RuntimeError(message)
        return {}


register_console("consoles::video_stream", VideoStreamConsole)
