#!/usr/bin/env python3
# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise the video_base and video_stream consoles against the Perl oracle fixtures."""

# ruff: file-ignore[private-member-access]

import math
import os
import shlex
import struct
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from os_autoinst import osutils
from os_autoinst.backend.errors import LegacyConsoleError

CORE_LIBRARY = Path(__file__).resolve().parent.parent / "rust/target/release/libos_autoinst_core.so"


def _build_core_library() -> None:
    """Build the image core the console decodes frames with unless it is present."""
    if CORE_LIBRARY.is_file():
        return
    status, output = osutils.run(
        "cargo", "build", "--release", "--manifest-path", "rust/Cargo.toml", "-p", "os-autoinst-core"
    )
    assert status == 0, output


_build_core_library()

from os_autoinst import core
from os_autoinst import vars as runtime_vars
from os_autoinst.console import video_stream
from os_autoinst.console.registry import ConsoleRegistry
from os_autoinst.console.video_base import VideoBaseConsole
from os_autoinst.console.video_stream import (
    DV_TIMINGS_CHECK_INTERVAL,
    STALL_THRESHOLD,
    USTREAMER_MAGIC,
    VideoStreamConsole,
)

DATA = Path(__file__).resolve().parent / "data"
SHM = Path("/dev/shm")  # ruff: ignore[hardcoded-temp-file]
SINK = SHM / "raw-sink-dev-video0.raw"
SPARE_SINK = SHM / "raw-sink-dev-video9.raw"

V4L2 = textwrap.dedent("""\
    #!/bin/sh
    printf '%s\\n' "$*" >> "$V4L2_LOG"
    case "$*" in
      *--set-edid*) printf '%s' "$V4L2_EDID" ;;
      *--set-dv-bt-timings*) printf '%s' "$V4L2_SET_DV" ;;
      *--get-dv-timings*) printf '%s' "$V4L2_GET" ;;
      *--query-dv-timings*) printf '%s' "$V4L2_QUERY" ;;
    esac
    exit "${V4L2_STATUS:-0}"
""")
SSH = '#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$SSH_LOG"\nshift\nexec "$@"\n'
FFMPEG = '#!/bin/sh\ncat "$FRAME_SOURCE"\n'
FFMPEG_HOLD = '#!/bin/sh\ncat "$FRAME_SOURCE"\nexec sleep 60\n'
FFMPEG_CLOSED = "#!/bin/sh\nexec 1>&-\nsleep 60\n"
FFMPEG_IDLE = "#!/bin/sh\nexec sleep 60\n"
USTREAMER = "#!/bin/sh\nexec sleep 60\n"

INPUT_HELPER = textwrap.dedent("""\
    import sys
    from pathlib import Path
    with Path(sys.argv[1]).open("a") as target:
        for line in sys.stdin:
            target.write(line)
            target.flush()
            sys.stdout.write("ok\\n")
            sys.stdout.flush()
""")
BAD_INPUT_HELPER = textwrap.dedent("""\
    import sys
    from pathlib import Path
    with Path(sys.argv[1]).open("a") as target:
        for line in sys.stdin:
            target.write(line)
            target.flush()
            sys.stdout.write("no\\n")
            sys.stdout.flush()
""")


class Backend:
    """Backend surface the console reads, mirroring the Perl test's mock backend."""

    def __init__(self) -> None:
        """Create a backend with the resolution of the Perl oracle."""
        self.xres = 1024
        self.yres = 768
        self.capture_calls: list[float | None] = []

    def run_capture_loop(self, timeout: float | None = None) -> None:
        """Record one capture loop request."""
        self.capture_calls.append(timeout)


def make_console(
    url: str = "udp://@:5004",
    *,
    variables: dict[str, object] | None = None,
    with_backend: bool = True,
    **args: object,
) -> VideoStreamConsole:
    """Create a video stream console for one URL and set of console arguments."""
    settings: dict[str, object] = {"url": url, **args}
    backend = Backend() if with_backend else None
    return VideoStreamConsole("video-stream", settings, backend=backend, variables=variables or {})


@pytest.fixture(name="tools")
def tools_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Provide a PATH whose first entry holds fake helper binaries."""
    directory = tmp_path / "bin"
    directory.mkdir()

    def install(name: str, script: str) -> Path:
        path = directory / name
        path.write_text(script)
        path.chmod(0o755)
        return path

    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    return SimpleNamespace(install=install)


@pytest.fixture(name="v4l2")
def v4l2_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tools: SimpleNamespace) -> SimpleNamespace:
    """Provide a fake v4l2-ctl whose answer and exit status each test scripts."""
    tools.install("v4l2-ctl", V4L2)
    log = tmp_path / "v4l2.log"
    monkeypatch.setenv("V4L2_LOG", str(log))
    values: dict[str, str] = {}
    names = {
        "get": "V4L2_GET",
        "set_dv": "V4L2_SET_DV",
        "edid": "V4L2_EDID",
        "query": "V4L2_QUERY",
        "status": "V4L2_STATUS",
    }

    def configure(**changes: str) -> None:
        values.clear()
        values.update({"get": "", "set_dv": "", "edid": "", "query": "", "status": "0"})
        values.update(changes)
        for key, value in values.items():
            monkeypatch.setenv(names[key], value)

    def calls() -> list[str]:
        return log.read_text().splitlines() if log.exists() else []

    configure()
    return SimpleNamespace(configure=configure, calls=calls, clear=lambda: log.unlink(missing_ok=True))


@pytest.fixture(name="sink")
def sink_fixture() -> Path:
    """Provide the ustreamer memsink path the console opens for /dev/video0.

    Yields:
        The sink path, removed again after the test.

    """
    SINK.write_bytes(b"")
    try:
        yield SINK
    finally:
        SINK.unlink(missing_ok=True)


def raster(image: object, directory: Path, name: str) -> bytes:
    """Encode one image as PPM and return the bytes."""
    path = directory / f"{name}.ppm"
    assert image.write(path)  # type: ignore[attr-defined]
    return path.read_bytes()


def reference(directory: Path, name: str) -> bytes:
    """Encode the PPM raster of one PNG fixture."""
    return raster(core.Image.read(DATA / name), directory, name)


def mean_difference(actual: bytes, expected: bytes) -> float:
    """Return the mean absolute byte difference of two PPM rasters, infinite when they differ in size."""
    if len(actual) != len(expected):
        return math.inf
    header = expected.index(b"\n255\n") + 5
    left = actual[header:]
    right = expected[header:]
    return sum(abs(a - b) for a, b in zip(left, right, strict=True)) / len(left)


def wait_for_screen(console: VideoStreamConsole, directory: Path, expected: bytes, tolerance: float = 0.0) -> object:
    """Poll the console until the decoded frame matches the reference raster."""
    deadline = time.monotonic() + 10
    while True:
        screen = console.current_screen()
        if screen is not None and mean_difference(raster(screen, directory, "screen"), expected) <= tolerance:
            return screen
        assert time.monotonic() < deadline, "console produced no matching frame"
        time.sleep(0.01)


def wait_for_update(console: VideoStreamConsole) -> None:
    """Poll the console until it reports a received frame."""
    deadline = time.monotonic() + 10
    while not console.update_framebuffer():
        assert time.monotonic() < deadline, "console received no frame"
        time.sleep(0.01)


def write_helper(directory: Path, script: str) -> Path:
    """Write one input helper script and return its path."""
    path = directory / f"helper-{len(list(directory.iterdir()))}.py"
    path.write_text(script)
    return path


def input_command(directory: Path, script: str, log: Path) -> str:
    """Return the shell command line starting one input helper."""
    helper = write_helper(directory, script)
    return f"{shlex.quote(sys.executable)} -u {shlex.quote(str(helper))} {shlex.quote(str(log))}"


def serve_keyboard(recorded: list[str], status: int = 200) -> ThreadingHTTPServer:
    """Start an HTTP server standing in for the RPi Pico W keyboard emulator."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # ruff: ignore[invalid-function-name]
            recorded.append(self.path)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(b"hallo\n")

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def ustreamer_frame(
    *,
    version: int = 7,
    frame_id: int = 1,
    used: int | None = None,
    format_name: bytes = b"RGB3",
    width: int = 2,
    height: int = 2,
    data: bytes = b"",
) -> bytes:
    """Build one memsink mapping from the documented ustreamer shared struct layout."""
    layouts = {4: (112, 32, 129), 7: (32, 52, 128), 10: (32, 68, 160)}
    clock_offset, meta_offset, data_offset = layouts[version]
    used = len(data) if used is None else used
    buffer = bytearray(data_offset + len(data))
    buffer[0:32] = struct.pack("<QL4xQQ", USTREAMER_MAGIC, version, frame_id, used)
    buffer[meta_offset : meta_offset + 16] = struct.pack("<II4sI", width, height, format_name, width * 3)
    buffer[data_offset : data_offset + len(data)] = data
    assert clock_offset < data_offset
    return bytes(buffer)


def test_connect_stream(v4l2: SimpleNamespace, tools: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """Detect DV timings support and honour the device and EDID arguments."""
    tools.install("ffmpeg", FFMPEG_HOLD)
    monkeypatch.setenv("FRAME_SOURCE", str(DATA / "frame1.ppm"))
    console = make_console()
    console.connect_remote({"url": "udp://@:5004"})
    assert console.dv_timings_supported == 0
    assert v4l2.calls() == []
    console.disable_video()

    v4l2.configure(get="")
    console.connect_remote({"url": "/dev/video0"})
    assert console.dv_timings_supported == 0
    assert v4l2.calls() == ["--device /dev/video0 --concise --get-dv-timings"]
    console.disable_video()

    v4l2.clear()
    v4l2.configure(get="0x0pnan")
    console.connect_remote({"url": "/dev/video0"})
    assert console.dv_timings_supported == 1
    assert not console.dv_timings
    assert v4l2.calls() == [
        "--device /dev/video0 --concise --get-dv-timings",
        "--device /dev/video0 --concise --set-dv-bt-timings query",
    ]
    console.disable_video()

    v4l2.clear()
    v4l2.configure(get="640x480p60", set_dv="BT timings set")
    console.connect_remote({"url": "/dev/video0"})
    assert console.dv_timings_supported == 1
    assert console.dv_timings == "640x480p60"
    assert v4l2.calls() == [
        "--device /dev/video0 --concise --get-dv-timings",
        "--device /dev/video0 --concise --set-dv-bt-timings query",
        "--device /dev/video0 --concise --get-dv-timings",
    ]
    console.disable_video()

    v4l2.clear()
    v4l2.configure(edid="type=hdmi", get="640x480p60", set_dv="BT timings set")
    console.connect_remote({"url": "/dev/video0", "edid": "type=hdmi"})
    assert v4l2.calls() == [
        "--device /dev/video0 --concise --set-edid type=hdmi",
        "--device /dev/video0 --concise --get-dv-timings",
        "--device /dev/video0 --concise --set-dv-bt-timings query",
        "--device /dev/video0 --concise --get-dv-timings",
    ]
    console.disable_video()

    v4l2.configure(status="1")
    with pytest.raises(RuntimeError, match="Failed to set EDID"):
        console.connect_remote({"url": "/dev/video0", "edid": "type=hdmi"})
    v4l2.configure(status="0")


def test_v4l2_ctl(
    tools: SimpleNamespace, v4l2: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run v4l2-ctl through the command prefix, strip its marker and report failures."""
    tools.install("ssh", SSH)
    monkeypatch.setenv("SSH_LOG", str(tmp_path / "ssh.log"))
    v4l2.configure(get="DV timings: 1280x720p60")
    assert VideoStreamConsole._v4l2_ctl("/dev/video0?fps=3", "ssh host", "--get-dv-timings") == "1280x720p60"
    assert v4l2.calls() == ["--device /dev/video0 --concise --get-dv-timings"]
    v4l2.configure(status="1")
    assert VideoStreamConsole._v4l2_ctl("/dev/video0", None, "--get-dv-timings") is None
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    assert VideoStreamConsole._v4l2_ctl("/dev/video0", None, "--get-dv-timings") is None


def test_ffmpeg_cmd() -> None:
    """Build the ffmpeg command lines of the Perl oracle."""
    console = make_console()
    assert console._get_ffmpeg_cmd("udp://@:5004") == [
        "ffmpeg",
        "-loglevel",
        "fatal",
        "-i",
        "udp://@:5004",
        "-vcodec",
        "ppm",
        "-f",
        "rawvideo",
        "-r",
        "4",
        "-",
    ]
    assert console._get_ffmpeg_cmd("/dev/video0?fps=3") == [
        "ffmpeg",
        "-loglevel",
        "fatal",
        "-i",
        "/dev/video0",
        "-vcodec",
        "ppm",
        "-f",
        "rawvideo",
        "-r",
        "3",
        "-",
    ]
    with pytest.raises(RuntimeError, match="does not support format="):
        console._get_ffmpeg_cmd("/dev/video0?fps=3&format=BGR3")
    prefixed = make_console(video_cmd_prefix="ssh host")
    assert prefixed._get_ffmpeg_cmd("udp://@:5004") == [
        "ssh",
        "host",
        "ffmpeg",
        "-loglevel",
        "fatal",
        "-i",
        "udp://@:5004",
        "-vcodec",
        "ppm",
        "-f",
        "rawvideo",
        "-r",
        "4",
        "-",
    ]


def test_ustreamer_cmd() -> None:
    """Build the ustreamer command lines of the Perl oracle."""
    console = make_console()
    sink = "raw-sink-dev-video0.raw"
    assert console._get_ustreamer_cmd("/dev/video0", sink) == [
        "ustreamer",
        "--device",
        "/dev/video0",
        "-f",
        "5",
        "-m",
        "UYVY",
        "-c",
        "NOOP",
        "--raw-sink",
        sink,
        "--raw-sink-rm",
        "--persistent",
        "--dv-timings",
    ]
    assert console._get_ustreamer_cmd("/dev/video0?fps=2&format=BGR24", sink)[4:8] == ["2", "-m", "BGR24", "-c"]
    assert console._get_ustreamer_cmd("/dev/video0?format=RGB24swap", sink)[-2:] == ["--format-swap-rgb", "1"]
    assert console._get_ustreamer_cmd(
        "/dev/video0?fps=5&format=BGR24&mediadev=/dev/media-csi&mediaentity=tc358743 11-000f", sink
    ) == [
        "ustreamer",
        "--device",
        "/dev/video0",
        "-f",
        "5",
        "-m",
        "BGR24",
        "-c",
        "NOOP",
        "--raw-sink",
        sink,
        "--raw-sink-rm",
        "--persistent",
        "--dv-timings",
        "--media-device",
        "/dev/media-csi",
        "--media-entity-name",
        "tc358743 11-000f",
    ]


def test_frames_parsing(tools: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Decode single, multiple, incomplete, invalid and 16 bit PPM frames."""
    tools.install("ffmpeg", FFMPEG_HOLD)
    console = make_console()
    monkeypatch.setenv("FRAME_SOURCE", str(DATA / "frame1.ppm"))
    console.connect_remote({"url": "udp://@:5004"})
    assert wait_for_screen(console, tmp_path, reference(tmp_path, "frame1.png")) is not None
    console.disable_video()

    monkeypatch.setenv("FRAME_SOURCE", str(DATA / "frames12.ppm"))
    console.connect_remote({"url": "udp://@:5004"})
    assert wait_for_screen(console, tmp_path, reference(tmp_path, "frame2.png")) is not None
    assert (console.width, console.height) == (1024, 768)
    console.disable_video()

    tools.install("ffmpeg", FFMPEG)
    monkeypatch.setenv("FRAME_SOURCE", str(DATA / "incompleteframe.ppm"))
    console.connect_remote({"url": "udp://@:5004"})
    assert console.ffmpeg is not None
    console.ffmpeg.wait()
    assert console.update_framebuffer() == 0
    console.disable_video()

    monkeypatch.setenv("FRAME_SOURCE", str(DATA / "accept-ssh-host-key.png"))
    console.connect_remote({"url": "udp://@:5004"})
    assert console.ffmpeg is not None
    console.ffmpeg.wait()
    with pytest.raises(RuntimeError, match="Invalid PPM header"):
        console.update_framebuffer()
    console.disable_video()

    wide = tmp_path / "wide.ppm"
    wide.write_bytes(b"P6\n2 2\n65535\n" + b"\x00\x01" * 12)
    tools.install("ffmpeg", FFMPEG_HOLD)
    monkeypatch.setenv("FRAME_SOURCE", str(wide))
    console.connect_remote({"url": "udp://@:5004"})
    wait_for_update(console)
    assert (console.width, console.height) == (2, 2)
    console.disable_video()


def test_ffmpeg_without_process() -> None:
    """Refuse to read frames when no ffmpeg process was started."""
    console = make_console()
    with pytest.raises(RuntimeError, match="ffmpeg is not running"):
        console._receive_frame_ffmpeg()


def test_ffmpeg_without_output(tools: SimpleNamespace) -> None:
    """Report no frame when a finished ffmpeg left an empty pipe."""
    tools.install("ffmpeg", "#!/bin/sh\nexit 0\n")
    console = make_console()
    console.connect_remote({"url": "udp://@:5004"})
    assert console.ffmpeg is not None
    console.ffmpeg.wait()
    assert console.update_framebuffer() == 0
    console.disable_video()


def test_ffmpeg_closed_while_running(tools: SimpleNamespace) -> None:
    """Die when the ffmpeg pipe closes although the process still runs."""
    tools.install("ffmpeg", FFMPEG_CLOSED)
    console = make_console()
    console.connect_remote({"url": "udp://@:5004"})
    deadline = time.monotonic() + 5
    message = ""
    while not message:
        try:
            console.update_framebuffer()
        except RuntimeError as error:
            message = str(error)
            break
        assert time.monotonic() < deadline, "ffmpeg pipe was never closed"
        time.sleep(0.01)
    assert "ffmpeg closed: 0" in message
    console.disable_video()


def test_missing_helper_binaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Report the console URL when a helper program cannot be started."""
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    console = make_console()
    with pytest.raises(RuntimeError, match="Failed to start ffmpeg for video stream at udp://@:5004"):
        console.connect_remote_video("udp://@:5004")
    with pytest.raises(RuntimeError, match="Failed to start ustreamer for video stream at ustreamer:///dev/video9"):
        console.connect_remote_video("ustreamer:///dev/video9")


def test_ustreamer_startup_failures(tools: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """Report a ustreamer startup timeout, an unsupported arch and an unopenable memsink."""
    tools.install("ustreamer", USTREAMER)
    monkeypatch.setattr(video_stream, "USTREAMER_STARTUP_ATTEMPTS", 2)
    monkeypatch.setattr(video_stream, "USTREAMER_STARTUP_INTERVAL", 0.001)
    console = make_console(url="ustreamer:///dev/video9")
    with pytest.raises(RuntimeError, match="ustreamer startup timeout"):
        console.connect_remote_video("ustreamer:///dev/video9")
    console.disable_video()

    machine = video_stream.platform.machine
    monkeypatch.setattr(video_stream.platform, "machine", lambda: "riscv64")
    with pytest.raises(RuntimeError, match="unsupported arch"):
        console.connect_remote_video("ustreamer:///dev/video9")
    monkeypatch.setattr(video_stream.platform, "machine", machine)

    SPARE_SINK.write_bytes(b"")
    SPARE_SINK.chmod(0o000)
    try:
        with pytest.raises(RuntimeError, match="Failed to open ustreamer memsink"):
            console.connect_remote_video("ustreamer:///dev/video9")
    finally:
        SPARE_SINK.chmod(0o600)
        SPARE_SINK.unlink(missing_ok=True)
    console.disable_video()


def test_ustreamer_frames(tools: SimpleNamespace, sink: Path, tmp_path: Path) -> None:
    """Decode the ustreamer shared memory fixtures of every supported version and format."""
    tools.install("ustreamer", USTREAMER)
    cases = [
        ("ustreamer-shared-no-signal", "ustreamer-shared-no-signal.png", "ustreamer:///dev/video0", 1.0),
        ("ustreamer-shared-full-frame", "ustreamer-shared-full-frame.png", "ustreamer:///dev/video0", 0.0),
        ("ustreamer7-shared-no-signal", "ustreamer7-shared-no-signal.png", "ustreamer:///dev/video0", 0.0),
        ("ustreamer7-shared-full-frame-rgb3", "ustreamer7-shared-full-frame-rgb3.png", "ustreamer:///dev/video0", 0.0),
        ("ustreamer7-shared-full-frame", "ustreamer7-shared-full-frame.png", "ustreamer:///dev/video0", 0.0),
        ("ustreamer7-shared-full-frame-bgr3", "ustreamer7-shared-full-frame-bgr3.png", "ustreamer:///dev/video0", 0.0),
        (
            "ustreamer10-shared-full-frame-jpeg",
            "ustreamer10-shared-full-frame-jpeg.png",
            "ustreamer:///dev/video0?format=JPEG",
            1.0,
        ),
    ]
    for fixture, png, url, tolerance in cases:
        sink.write_bytes((DATA / fixture).read_bytes())
        console = make_console(url=url)
        console.connect_remote({"url": url})
        assert wait_for_screen(console, tmp_path, reference(tmp_path, png), tolerance) is not None
        assert console.update_framebuffer() == 0
        console.disable_video()


def test_ustreamer_rejects_bad_mappings(tools: SimpleNamespace, sink: Path) -> None:
    """Refuse frames with an invalid magic, an unsupported version or format and unreadable data."""
    tools.install("ustreamer", USTREAMER)

    def connected() -> VideoStreamConsole:
        console = make_console(url="ustreamer:///dev/video0")
        console.connect_remote({"url": "ustreamer:///dev/video0"})
        return console

    sink.write_bytes((DATA / "frame1.ppm").read_bytes())
    console = connected()
    assert console.update_framebuffer() == 0
    assert console.ustreamer_last_id == 0
    console.disable_video()

    sink.write_bytes((DATA / "ustreamer6-invalid").read_bytes())
    console = connected()
    with pytest.raises(RuntimeError, match="Unsupported ustreamer version '6'"):
        console.update_framebuffer()
    console.disable_video()

    sink.write_bytes(ustreamer_frame(format_name=b"XV30", data=b"\x00\x00\x00\x00"))
    console = connected()
    with pytest.raises(RuntimeError, match="Unsupported video format 'XV30'"):
        console.update_framebuffer()
    console.disable_video()

    sink.write_bytes(ustreamer_frame(format_name=b"JPEG", data=b"not a jpeg"))
    console = connected()
    screen = console.current_screen()
    assert screen is not None
    assert screen.width == 0
    console.disable_video()


def test_ustreamer_used_and_frame_id(tools: SimpleNamespace, sink: Path) -> None:
    """Skip an empty sink, an empty frame and a frame that repeats the last frame id."""
    tools.install("ustreamer", USTREAMER)
    sink.write_bytes(b"")
    console = make_console(url="ustreamer:///dev/video0")
    console.connect_remote({"url": "ustreamer:///dev/video0"})
    assert console.update_framebuffer() == 0
    console.disable_video()

    sink.write_bytes(ustreamer_frame(used=0))
    console.connect_remote({"url": "ustreamer:///dev/video0"})
    assert console.update_framebuffer() == 0
    console.disable_video()

    sink.write_bytes(ustreamer_frame(frame_id=2, data=b"\x01\x02\x03\x04\x05\x06\x07\x08\x09\x0a\x0b\x0c"))
    console.connect_remote({"url": "ustreamer:///dev/video0"})
    assert console.update_framebuffer() == 1
    assert console.update_framebuffer() == 0
    console.disable_video()


def test_ustreamer_without_sink() -> None:
    """Refuse to read frames when no ustreamer sink was opened."""
    console = make_console(url="ustreamer:///dev/video0")
    with pytest.raises(RuntimeError, match="ustreamer is not running"):
        console._receive_frame_ustreamer()


def test_v4l2_resolution(
    v4l2: SimpleNamespace, tools: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reconnect when the DV timings change and stop on a disconnected signal."""
    tools.install("ffmpeg", FFMPEG_HOLD)
    tools.install("ssh", SSH)
    monkeypatch.setenv("SSH_LOG", str(tmp_path / "ssh.log"))
    monkeypatch.setenv("FRAME_SOURCE", str(DATA / "frame1.ppm"))
    v4l2.configure(get="640x480p60", set_dv="BT timings set", query="640x480p60")
    console = make_console(url="/dev/video0", video_cmd_prefix="ssh host")
    console.activate()
    assert console.dv_timings == "640x480p60"
    assert (tmp_path / "ssh.log").read_text().splitlines()[-1] == (
        "host v4l2-ctl --device /dev/video0 --concise --get-dv-timings"
    )

    v4l2.clear()
    console.dv_timings_last_check = DV_TIMINGS_CHECK_INTERVAL
    console.update_framebuffer()
    assert console.dv_timings == "640x480p60"
    assert v4l2.calls() == ["--device /dev/video0 --concise --query-dv-timings"]

    v4l2.clear()
    console.update_framebuffer()
    assert v4l2.calls() == []

    v4l2.configure(query="1024x768p60", get="1024x768p60", set_dv="BT timings set")
    console.dv_timings_last_check = DV_TIMINGS_CHECK_INTERVAL
    console.update_framebuffer()
    assert console.dv_timings == "1024x768p60"
    assert v4l2.calls() == [
        "--device /dev/video0 --concise --query-dv-timings",
        "--device /dev/video0 --concise --set-dv-bt-timings query",
        "--device /dev/video0 --concise --get-dv-timings",
    ]

    v4l2.clear()
    v4l2.configure(query="0")
    console.dv_timings_last_check = DV_TIMINGS_CHECK_INTERVAL
    console.update_framebuffer()
    assert not console.dv_timings
    assert v4l2.calls() == ["--device /dev/video0 --concise --query-dv-timings"]
    console.disable_video()


def test_request_screen_update(tools: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reconnect a stalled ffmpeg stream and leave a live one and an idle console alone."""
    tools.install("ffmpeg", FFMPEG_HOLD)
    monkeypatch.setenv("FRAME_SOURCE", str(DATA / "frame1.ppm"))
    console = make_console()
    console.connect_remote({"url": "udp://@:5004"})
    assert wait_for_screen(console, tmp_path, reference(tmp_path, "frame1.png")) is not None
    console.request_screen_update()
    assert console.ffmpeg is not None
    console.disable_video()

    tiny = tmp_path / "tiny.ppm"
    tiny.write_bytes(b"P6\n2 2\n255\n" + b"\x20\x40\x60" * 4)
    monkeypatch.setenv("FRAME_SOURCE", str(tiny))
    tools.install("ffmpeg", FFMPEG)
    live = make_console()
    live.connect_remote({"url": "udp://@:5004"})
    assert live.ffmpeg is not None
    live.ffmpeg.wait()
    live.request_screen_update()
    assert live.current_screen() is not None
    live.disable_video()
    monkeypatch.setenv("FRAME_SOURCE", str(DATA / "frame1.ppm"))

    tools.install("ffmpeg", FFMPEG_IDLE)
    console.connect_remote({"url": "udp://@:5004"})
    assert console.ffmpeg is not None
    stalled = console.ffmpeg
    console._last_update_received = time.time() - STALL_THRESHOLD - 1
    console.request_screen_update()
    assert console.ffmpeg is not None
    assert console.ffmpeg.pid != stalled.pid
    assert stalled.poll() is not None
    console.disable_video()

    idle = make_console()
    idle.request_screen_update()
    assert idle.ffmpeg is None


def test_input_events(tools: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Send pointer and key commands through the input helper of the Perl oracle."""
    tools.install("ffmpeg", FFMPEG_HOLD)
    monkeypatch.setenv("FRAME_SOURCE", str(DATA / "frame1.ppm"))
    log = tmp_path / "commands.log"
    console = make_console(input_cmd=input_command(tmp_path, INPUT_HELPER, log))
    console.activate()
    console.mouse_set({"x": 320, "y": 420})
    console.mouse_set({"x": 320, "y": 420})
    console.mouse_button({"button": "left", "bstate": 1})
    console.mouse_button({"button": "left", "bstate": 0})
    console.mouse_button({"button": "middle", "bstate": 1})
    console.mouse_button({"button": "middle", "bstate": 0})
    console.mouse_button({"button": "right", "bstate": 1})
    console.mouse_button({"button": "right", "bstate": 0})
    console.mouse_button({"button": "unknown", "bstate": 1})
    console.mouse_set({"x": 900, "y": 100})
    console.mouse_set({"x": 900, "y": 100})
    console.mouse_hide({"border_offset": "10"})
    console.disable()
    assert log.read_text().splitlines() == [
        "mouse_move 320 420",
        "mouse_move 325 420",
        "mouse_move 320 420",
        "mouse_button 1",
        "mouse_button 0",
        "mouse_button 4",
        "mouse_button 0",
        "mouse_button 2",
        "mouse_button 0",
        "mouse_button 0",
        "mouse_move 900 100",
        "mouse_move 895 100",
        "mouse_move 900 100",
        "mouse_move 1013 757",
    ]

    console.activate()
    console.send_key({"key": "a"})
    console.send_key({"key": "ctrl-x"})
    console.type_string({"text": "some test\n"})
    console.type_string({"text": "a-b\n\r"})
    console.type_string({"text": "a", "max_interval": 4})
    assert console.get_last_mouse_set() == {"x": -1, "y": -1}
    console.disable()
    assert log.read_text().splitlines()[14:] == [
        "a",
        "ctrl-x",
        "s",
        "o",
        "m",
        "e",
        "spc",
        "t",
        "e",
        "s",
        "t",
        "ret",
        "a",
        "minus",
        "b",
        "ret",
        "a",
    ]


def test_input_helper_rejects_bad_replies(tools: SimpleNamespace, tmp_path: Path) -> None:
    """Die when the input helper refuses a key, pointer move or button."""
    tools.install("ffmpeg", FFMPEG_HOLD)
    log = tmp_path / "commands.log"
    command = input_command(tmp_path, BAD_INPUT_HELPER, log)
    console = make_console(input_cmd=command)
    console.activate()
    with pytest.raises(RuntimeError, match="Send key failed: no"):
        console.send_key_event("a", 0.1)
    with pytest.raises(RuntimeError, match="Mouse move failed: no"):
        console.mouse_move_to(1, 2)
    with pytest.raises(RuntimeError, match="Mouse button failed: no"):
        console.mouse_button({"button": "left", "bstate": 1})
    console.disable()

    silent = make_console()
    silent.send_key_event("a", 0.1)
    silent.mouse_move_to(1, 2)
    assert silent.mouse_button({"button": "left", "bstate": 1}) is None


def test_input_pipe_closed(tools: SimpleNamespace, tmp_path: Path) -> None:
    """Report a key whose input pipe cannot be written to or read from."""
    tools.install("ffmpeg", FFMPEG_HOLD)
    console = make_console(input_cmd=input_command(tmp_path, INPUT_HELPER, tmp_path / "first.log"))
    console.activate()
    assert console.input_process is not None
    assert console.input_process.stdin is not None
    console.input_process.stdin.close()
    with pytest.raises(RuntimeError, match="failed to send 'a' input event"):
        console.send_key_event("a", 0.1)
    console.disable()

    silent = make_console(input_cmd=input_command(tmp_path, INPUT_HELPER, tmp_path / "second.log"))
    silent.activate()
    assert silent.input_process is not None
    assert silent.input_process.stdout is not None
    silent.input_process.stdout.close()
    with pytest.raises(RuntimeError, match="Send key failed: "):
        silent.send_key_event("a", 0.1)
    silent.disable()


def test_keyboard_emulator(tools: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Send key and type requests to the configured keyboard emulator."""
    tools.install("ffmpeg", FFMPEG_HOLD)
    monkeypatch.setenv("FRAME_SOURCE", str(DATA / "frame1.ppm"))
    recorded: list[str] = []
    server = serve_keyboard(recorded)
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/cmd"
        log = tmp_path / "commands.log"
        console = make_console(
            variables={"GENERAL_HW_KEYBOARD_URL": url},
            input_cmd=input_command(tmp_path, INPUT_HELPER, log),
        )
        console.activate()
        assert console.send_key({"key": "a"}) == {}
        assert console.send_key({"key": "ctrl-x"}) == {}
        assert console.type_string({"text": "some test\n"}) == {}
        console.disable()
        assert recorded == ["/cmd?sendkey=a", "/cmd?sendkey=ctrl-x", "/cmd?type=some+test%0A"]
        assert not log.read_text()
    finally:
        server.shutdown()
        server.server_close()

    recorded.clear()
    server = serve_keyboard(recorded, status=500)
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/cmd"
        console = make_console(variables={"GENERAL_HW_KEYBOARD_URL": url})
        assert console.send_key({"key": "a"}) == {}
        assert recorded == ["/cmd?sendkey=a"]
    finally:
        server.shutdown()
        server.server_close()


def test_typing_limit() -> None:
    """Read the typing limit from the console variables and the global store."""
    assert make_console()._typing_limit() == pytest.approx(30.0)
    assert make_console(variables={"TYPING_LIMIT": 10})._typing_limit() == pytest.approx(10.0)
    assert make_console(variables={"TYPING_LIMIT": 0})._typing_limit() == pytest.approx(1.0)
    runtime_vars.set_var("TYPING_LIMIT", 7)
    try:
        assert make_console()._typing_limit() == pytest.approx(7.0)
    finally:
        runtime_vars.set_var("TYPING_LIMIT", None)


def test_mouse_without_backend() -> None:
    """Refuse mouse coordinates without a backend resolution."""
    console = make_console(with_backend=False)
    with pytest.raises(RuntimeError, match="no backend"):
        console.mouse_width()
    with pytest.raises(RuntimeError, match="no backend"):
        console.mouse_height()
    with pytest.raises(ValueError, match="need parameter"):
        console._mouse_move(None, 1)
    with pytest.raises(ValueError, match="Need x/y arguments"):
        console.mouse_set({})
    with pytest.raises(ValueError, match="Need x/y arguments"):
        console.mouse_set({"x": 1})
    base = VideoBaseConsole("video-base", {}, variables={})
    assert base.activate() is None
    base.send_key({"key": "a"})
    base.type_string({"text": "a"})
    assert base.screen() is base
    assert base.get_last_mouse_set() == {"x": -1, "y": -1}


def test_screen_and_teardown(tools: SimpleNamespace, sink: Path) -> None:
    """Return the console as its screen and stop every helper process once."""
    tools.install("ustreamer", USTREAMER)
    console = make_console(url="ustreamer:///dev/video0")
    assert console.screen() is console
    assert console.current_screen() is None
    assert console.update_framebuffer() == 0
    console.connect_remote({"url": "ustreamer:///dev/video0"})
    assert console._stop_process("ffmpeg") is None
    assert console.disable_video() == -15
    assert console._stop_process("ustreamer") is None
    assert console.disable_video() is None
    assert console.disable() is None


def test_registry_resolution() -> None:
    """Resolve the video consoles from the registry and let the legacy override win."""
    config = {
        "video-stream": {"class": "consoles::video_stream", "args": {"url": "udp://@:5004"}},
        "video-base": {"class": "consoles::video_base", "args": {}},
    }
    legacy = ConsoleRegistry(config, env={}, variables={})
    with pytest.raises(LegacyConsoleError):
        legacy.console("video-stream")
    assert legacy.implementation("video-stream") == "legacy"

    env = {"OS_AUTOINST_IMPL_CONSOLE_VIDEO_STREAM": "python", "OS_AUTOINST_IMPL_CONSOLE_VIDEO_BASE": "python"}
    registry = ConsoleRegistry(config, env=env, variables={"GENERAL_HW_KEYBOARD_URL": "http://127.0.0.1/cmd"})
    stream = registry.console("video-stream")
    assert isinstance(stream, VideoStreamConsole)
    assert stream.args["url"] == "udp://@:5004"
    base = registry.console("video-base")
    assert isinstance(base, VideoBaseConsole)
    assert base._variable("GENERAL_HW_KEYBOARD_URL") == "http://127.0.0.1/cmd"
