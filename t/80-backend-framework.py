# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

# ruff: file-ignore[unused-method-argument, undocumented-public-class, undocumented-public-method, undocumented-public-function, undocumented-public-init, no-self-use, private-member-access]
import json
import os
import signal
import socket
import time

import pytest
from os_autoinst import ipc
from os_autoinst.backend import base as backend_base
from os_autoinst.backend.base import Backend, NamedSelect
from os_autoinst.backend.errors import (
    ERR_UNKNOWN_COMMAND,
    BackendError,
    BackendNotImplementedError,
    ConsoleReadError,
    UnknownCommandError,
)
from os_autoinst.console.base import Console
from os_autoinst.console.registry import ConsoleRegistry


class FakeImage:
    def __init__(self, similarity=0, ppm=b"PPM"):
        self._similarity = similarity
        self._ppm = ppm
        self.scaled_to = None

    def scale(self, width, height):
        self.scaled_to = (width, height)
        return self

    def similarity(self, other):
        assert isinstance(other, FakeImage)
        return self._similarity

    def ppm_data(self):
        return self._ppm


class FakeConsole(Console):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.selected = 0
        self.disabled = 0
        self.serial = False
        self.screen_value = FakeScreen()

    def activate(self):
        return None

    def screen(self):
        return self.screen_value

    def disable(self):
        self.disabled += 1

    def is_serial_terminal(self):
        return self.serial


class FakeScreen:
    def __init__(self):
        self.calls = []

    def current_screen(self):
        return None

    def request_screen_update(self, args):
        self.calls.append(("request_screen_update", args))

    def send_key(self, args):
        self.calls.append(("send_key", args))

    def hold_key(self, args):
        self.calls.append(("hold_key", args))

    def release_key(self, args):
        self.calls.append(("release_key", args))

    def type_string(self, args):
        self.calls.append(("type_string", args))

    def mouse_set(self, args):
        self.calls.append(("mouse_set", args))

    def mouse_hide(self, args):
        self.calls.append(("mouse_hide", args))

    def mouse_button(self, args):
        self.calls.append(("mouse_button", args))

    def get_last_mouse_set(self, args):
        self.calls.append(("get_last_mouse_set", args))

    def read_until(self, regexp, timeout, **kwargs):
        self.calls.append(("read_until", regexp, timeout, kwargs))
        return {"matched": 1, "string": "serial"}


class _FailingConsole(FakeConsole):
    def activate(self):
        raise RuntimeError("cannot activate")


class _TestBackend(Backend):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.events = []

    def echo(self, args):
        return args

    def postpone(self, args):
        return {"postponed": 1}

    def finish(self, args):
        os.close(self.cmdpipe)
        self.cmdpipe = None
        return args

    def do_start_vm(self):
        self.events.append("start")

    def do_stop_vm(self):
        self.events.append("stop")


def make_backend(monkeypatch, env=None, variables=None):
    monkeypatch.setattr(backend_base, "_CURRENT", None)
    return _TestBackend(variables or {}, registry=ConsoleRegistry({}, env=env or {}))


def test_dispatch_and_errors(monkeypatch):
    backend = make_backend(monkeypatch)
    assert backend.handle_command({"cmd": "echo", "arguments": {"value": 1}}) == {"value": 1}
    with pytest.raises(UnknownCommandError, match=ERR_UNKNOWN_COMMAND.format(name="missing")):
        backend.handle_command({"cmd": "missing"})
    with pytest.raises(UnknownCommandError):
        backend.handle_command({"arguments": {}})
    with pytest.raises(BackendError, match="no command"):
        backend._handle_cmd({})
    assert backend.can_handle({}) is False
    assert backend.is_shutdown({}) == -1
    assert backend.cpu_stat() == []
    assert backend.get_wait_still_screen_on_here_doc_input({}) == 0
    with pytest.raises(BackendNotImplementedError, match="power"):
        backend.power({})
    backend.freeze_vm()
    backend.cont_vm()
    backend.retry_assert_screen({})


def test_run_dispatches_over_socketpair(monkeypatch):
    backend = make_backend(monkeypatch)
    cmd_parent, cmd_child = socket.socketpair()
    rsp_parent, rsp_child = socket.socketpair()
    cmd_parent.sendall(
        ipc.encode_message({"cmd": "echo", "arguments": {"a": 1}, "json_cmd_token": "t1"}).encode() + b"\n"
    )
    cmd_parent.sendall(ipc.encode_message({"cmd": "finish", "json_cmd_token": "t2"}).encode() + b"\n")
    previous_handler = signal.getsignal(signal.SIGTERM)
    try:
        backend.run(cmd_child, rsp_child)
        first = ipc.read_json(rsp_parent, "t1")
        second = ipc.read_json(rsp_parent, "t2")
        assert first == {"rsp": {"a": 1}, "json_cmd_token": "t1"}
        assert second == {"rsp": 0, "json_cmd_token": "t2"}
    finally:
        signal.signal(signal.SIGTERM, previous_handler)
        monkeypatch.setattr(backend_base, "_CURRENT", None)
        ipc.set_interleaved_command_handler(None)
        for sock in (cmd_parent, cmd_child, rsp_parent, rsp_child):
            sock.close()


def test_run_rejects_second_backend(monkeypatch):
    backend = make_backend(monkeypatch)
    monkeypatch.setattr(backend_base, "_CURRENT", object())
    with pytest.raises(BackendError, match="only one"):
        backend.run(0, 1)


def test_handle_cmd_response_paths(monkeypatch):
    backend = make_backend(monkeypatch)
    rsp_parent, rsp_child = socket.socketpair()
    backend.rsppipe = os.dup(rsp_child.fileno())
    backend._handle_cmd({"cmd": "echo", "arguments": [], "json_cmd_token": "token"})
    assert ipc.read_json(rsp_parent, "token") == {"rsp": [], "json_cmd_token": "token"}
    backend._handle_cmd({"cmd": "postpone", "json_cmd_token": "later"})
    assert backend._postponed_cmd_token == "later"
    backend.rsppipe = None
    backend._handle_cmd({"cmd": "echo", "arguments": None})
    os.close(backend.rsppipe) if backend.rsppipe is not None else None
    rsp_parent.close()
    rsp_child.close()


def test_select_sets():
    read_set = NamedSelect()
    write_set = NamedSelect()
    reader = os.open("/dev/null", os.O_RDONLY)
    read_set.add(reader, "reader")
    write_set.add(reader, "writer")
    assert read_set.select() == [reader]
    assert read_set.get_name(reader) == "reader"
    assert write_set.get_name(reader) == "writer"
    read_set.remove(reader)
    assert read_set.select() == []
    assert read_set.get_name(reader) is None
    os.close(reader)


def test_screenshot_bucket(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    backend = make_backend(monkeypatch)
    backend.screenshot_interval = 0
    first = FakeImage(similarity=0)
    backend.enqueue_screenshot(first)
    assert first.scaled_to == (1024, 768)
    assert backend.last_image is first
    assert backend.video_frame_data == [b"E 3\n", b"PPM"]
    assert backend.video_frame_number == 1

    backend.vtt_caption_file = (tmp_path / "time.vtt").open("w", encoding="utf-8")
    external_read, external_write = os.pipe()
    backend.external_video_encoder_cmd_pipe = external_write
    first._similarity = 10_000
    second = FakeImage(similarity=10_000)
    backend.last_image_data = None
    backend.enqueue_screenshot(second)
    assert backend.last_image is first
    assert backend.video_frame_data[-1] == b"R\n"
    assert backend.external_video_encoder_image_data == []
    assert backend.vtt_caption_file.tell() > 0

    first._similarity = 0
    third = FakeImage(similarity=0, ppm=b"NEW")
    backend.enqueue_screenshot(third)
    assert backend.external_video_encoder_image_data == [b"NEW"]
    assert third.scaled_to == (1024, 768)
    backend.vtt_caption_file.close()
    backend.vtt_caption_file = None
    os.close(external_read)
    os.close(external_write)

    backend.encoder_pipe = os.open("/dev/null", os.O_WRONLY)
    backend.external_video_encoder_cmd_pipe = None
    backend.variables["NO_DEBUG_IO"] = True
    backend.enqueue_screenshot(FakeImage(similarity=0, ppm=b"ENC"))
    assert backend.select_read.get_name(backend.encoder_pipe) == "baseclass::encoder_pipe"
    os.close(backend.encoder_pipe)
    backend.encoder_pipe = None


def test_screenshot_bucket_keeps_minimum(monkeypatch):
    backend = make_backend(monkeypatch)
    backend.last_image = FakeImage(similarity=60)
    backend.enqueue_screenshot(FakeImage(similarity=60))
    assert backend.min_image_similarity == 60
    assert backend.min_video_similarity == 60


def test_format_vtt_timestamp(monkeypatch):
    backend = make_backend(monkeypatch)
    backend.video_frame_number = 0
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    assert backend.format_vtt_timestamp(1_543_917_024.24_791) == (
        "\n0\n00:00:00.000 --> 00:00:00.041\n[2018-12-04T09:50:24.247]\n"
    )


def test_check_select_rate():
    buckets = {}
    for _ in range(3):
        assert Backend.check_select_rate(buckets, 5, 3, 42, 0) is False
    assert Backend.check_select_rate(buckets, 5, 3, 42, 6) is True

    buckets = {}
    for _ in range(3):
        Backend.check_select_rate(buckets, 5, 3, 42, 0)
    for _ in range(2):
        Backend.check_select_rate(buckets, 5, 3, 43, 0)
    assert Backend.check_select_rate(buckets, 5, 3, 42, 6) is False
    assert buckets["BUCKET"] == {42: 1}


def test_screen_change_and_still(monkeypatch):
    backend = make_backend(monkeypatch)
    rsp_parent, rsp_child = socket.socketpair()
    backend.rsppipe = os.dup(rsp_child.fileno())
    backend._postponed_cmd_token = "token"
    backend.last_image = FakeImage(similarity=10_000)
    backend.reference_screenshot = FakeImage(similarity=10_000)
    assert backend.similiarity_to_reference(None) == {"sim": 10_000}
    backend.reference_screenshot = None
    assert backend.similiarity_to_reference(None) == {"sim": 10_000}
    backend.reference_screenshot = FakeImage(similarity=10_000)

    backend._wait_screen_change = {"starttime": 20, "timeout": 10, "similarity_level": 10_000}
    assert backend._check_for_screen_change(25) is None
    assert backend._wait_screen_change is not None
    backend.last_image = FakeImage(similarity=10_000)
    assert backend._check_for_screen_change(31) is True
    assert backend._wait_screen_change is None
    assert ipc.read_json(rsp_parent, "token")["rsp"]["timed_out"] is True

    assert backend.wait_screen_change({"similarity_level": 10, "timeout": 4}) == {"postponed": 1}
    backend._wait_screen_change["starttime"] = 20
    backend.last_image = FakeImage(similarity=0)
    backend.reference_screenshot = FakeImage(similarity=0)
    assert backend._check_for_screen_change(21) is True
    ipc.read_json(rsp_parent, "token")

    backend._wait_screen_change = {"starttime": 20, "timeout": 10, "similarity_level": 10}
    backend.rsppipe = None
    assert backend._check_for_screen_change(31) is None
    backend.rsppipe = os.dup(rsp_child.fileno())

    backend.last_image = FakeImage(similarity=50)
    backend.reference_screenshot = FakeImage(similarity=50)
    backend._wait_still_screen = {
        "starttime": 10,
        "lastchangetime": 10,
        "timeout": 100,
        "stilltime": 10,
        "similarity_level": 50,
    }
    assert backend._check_for_still_screen(11) is None
    backend._wait_still_screen["starttime"] = 10
    backend._wait_still_screen["lastchangetime"] = 10
    assert backend._check_for_still_screen(21) is True
    ipc.read_json(rsp_parent, "token")

    backend.last_image = FakeImage(similarity=0)
    backend.reference_screenshot = FakeImage(similarity=100)
    backend._wait_still_screen = {
        "starttime": 10,
        "lastchangetime": 10,
        "timeout": 5,
        "stilltime": 10,
        "similarity_level": 50,
    }
    assert backend._check_for_still_screen(16) is True
    assert backend._wait_still_screen is None
    ipc.read_json(rsp_parent, "token")

    backend._wait_still_screen = {
        "starttime": 10,
        "lastchangetime": 10,
        "timeout": 5,
        "stilltime": 10,
        "similarity_level": 50,
    }
    assert backend._check_for_still_screen(21) is True
    ipc.read_json(rsp_parent, "token")
    assert backend.wait_still_screen({"similarity_level": 50, "timeout": 5, "stilltime": 5}) == {"postponed": 1}
    assert backend._wait_still_screen["lastchangetime"] == backend._wait_still_screen["starttime"]
    os.close(backend.rsppipe)
    backend.rsppipe = None
    rsp_parent.close()
    rsp_child.close()


def test_serial(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    backend = make_backend(monkeypatch)
    (tmp_path / "serial0").write_text("first\nsecond value\n", encoding="utf-8")
    assert backend.clear_serial_buffer() == 19
    assert backend.read_serial(0) == ("first\nsecond value\n", 19)
    backend.serial_offset = 0
    assert backend.wait_serial({"regexp": "second", "timeout": 1}) == {"matched": True, "string": "first\nsecond"}
    backend.serial_offset = 0
    assert backend.wait_serial({"regexp": "missing", "timeout": 0}) == {"matched": False, "string": ""}
    backend.serial_offset = 0
    assert backend.wait_serial({"regexp": "value", "timeout": 1, "no_regex": True}) == {
        "matched": True,
        "string": "first\nsecond value",
    }

    backend.serial_offset = 0
    original_run = backend.run_capture_loop

    def append_and_wait(_timeout):
        with (tmp_path / "serial0").open("a", encoding="utf-8") as handle:
            handle.write(" appended")
        time.sleep(0.01)
        return original_run(0)

    monkeypatch.setattr(backend, "run_capture_loop", append_and_wait)
    assert backend.wait_serial({"regexp": "appended", "timeout": 1}) == {
        "matched": True,
        "string": "first\nsecond value\n appended",
    }

    console = FakeConsole("serial")
    console.serial = True
    backend.current_console = console
    backend.current_screen = FakeScreen()
    assert backend.wait_serial({"regexp": "x", "timeout": 1}) == {"matched": 1, "string": "serial"}

    (tmp_path / "serial0").unlink()
    assert backend.clear_serial_buffer() == 0


def test_die_handler_and_signal(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    backend = make_backend(monkeypatch)
    backend.started = True
    (tmp_path / "backend.run").write_text("{}", encoding="utf-8")
    cmd_parent, cmd_child = socket.socketpair()
    rsp_parent, rsp_child = socket.socketpair()
    backend.cmdpipe = os.dup(cmd_child.fileno())
    backend.rsppipe = os.dup(rsp_child.fileno())

    def fake_exit(code):
        raise SystemExit(code)

    monkeypatch.setattr(backend_base.os, "_exit", fake_exit)
    with pytest.raises(SystemExit):
        backend.die_handler("backend exploded\n")
    assert backend.events == ["stop"]
    assert not (tmp_path / "backend.run").exists()
    assert json.loads((tmp_path / "autoinst-status.json").read_text().splitlines()[0]) == {
        "component": "backend",
        "msg": "backend exploded",
    }
    for sock in (cmd_parent, cmd_child, rsp_parent, rsp_child):
        sock.close()

    stopped = []
    monkeypatch.setattr(backend, "stop_vm", lambda *_args: stopped.append(True))
    backend.backend_signalhandler(signal.SIGTERM)
    assert stopped == [True]


def test_stop_vm_without_start(monkeypatch):
    backend = make_backend(monkeypatch)
    exited = []
    monkeypatch.setattr(backend, "close_pipes", lambda *_args, **_kwargs: exited.append(True))
    backend.stop_vm()
    assert exited == [True]


def test_capture_helpers(monkeypatch):
    backend = make_backend(monkeypatch)
    assert backend._additional_intervals() == []
    backend._wait_screen_change = {"no_wait": True}
    assert backend._additional_intervals() == [0.1]
    backend._wait_screen_change = None

    now = time.time()
    backend.last_update_request = 0
    backend.update_request_interval = 10
    requested = []
    monkeypatch.setattr(backend, "request_screen_update", lambda *_args: requested.append(True))
    assert backend._maybe_request_update(now, [], 5) == 5
    assert requested == [True]

    backend.assert_screen_last_check = 1
    backend.last_screenshot = now - 100
    backend.screenshot_interval = 1
    backend._maybe_detect_stall(now)
    assert backend.stall_detected == 1

    backend.last_screenshot = None
    assert backend._maybe_capture_screenshot(now, []) == 1
    assert backend.last_screenshot == now
    backend.last_screenshot = now - 2
    assert backend._maybe_capture_screenshot(now, []) == 1


def test_do_capture_and_loop(monkeypatch):
    backend = make_backend(monkeypatch)
    assert backend.do_capture({}) is False
    cmd_parent, cmd_child = socket.socketpair()
    backend.cmdpipe = os.dup(cmd_child.fileno())
    backend.select_read.add(backend.cmdpipe, "cmd")
    backend.select_write.add(backend.cmdpipe, "cmd")
    backend.last_screenshot = time.time()
    assert backend.do_capture({}, 0.01, time.time()) is True
    assert backend.do_capture({}, 0, time.time()) is False
    os.close(backend.cmdpipe)
    backend.cmdpipe = None
    cmd_parent.close()
    cmd_child.close()

    backend.do_capture = lambda *_args: False
    backend.last_screenshot = None
    backend.run_capture_loop()

    def explode(*args):
        raise RuntimeError("boom")

    closed = []
    backend.do_capture = explode
    monkeypatch.setattr(backend, "close_pipes", lambda *_args, **_kwargs: closed.append(True))
    backend.run_capture_loop()
    assert closed == [True]


def test_write_buffered_data(monkeypatch):
    backend = make_backend(monkeypatch)
    handle = os.open("/dev/null", os.O_WRONLY)
    buffers = [b"abc"]
    calls = iter([1, 2, 0])

    def fake_write(_handle, data):
        amount = next(calls)
        assert data
        return amount

    monkeypatch.setattr(backend_base.os, "write", fake_write)
    backend._write_buffered_data_to_file_handle("Encoder", buffers, handle)
    backend._write_buffered_data_to_file_handle("Encoder", buffers, handle)
    assert buffers == []
    monkeypatch.setattr(backend_base.os, "write", lambda *_args: (_ for _ in ()).throw(OSError("nope")))
    with pytest.raises(BackendError, match="not accepting data"):
        backend._write_buffered_data_to_file_handle("Encoder", [b"x"], handle)
    os.close(handle)


def test_read_and_write_sets(monkeypatch):
    backend = make_backend(monkeypatch)
    assert backend._handle_write_set([]) is None
    cmd_parent, cmd_child = socket.socketpair()
    backend.cmdpipe = os.dup(cmd_child.fileno())
    backend._handle_write_set([backend.cmdpipe])
    with pytest.raises(BackendError, match="error checking socket for write"):
        backend._handle_write_set([os.open("/dev/null", os.O_RDONLY)])
    os.close(backend.cmdpipe)
    backend.cmdpipe = None
    cmd_parent.close()
    cmd_child.close()

    read_handle = os.open("/dev/null", os.O_RDONLY)
    with pytest.raises(BackendError, match="error checking socket for read"):
        backend._handle_read_set([read_handle], {})
    os.close(read_handle)
    with pytest.raises(BackendError, match="error checking socket for read"):
        backend._handle_read_set([-1], {})

    buckets = {"TIME": 0, "BUCKET": {42: 100}}
    backend.hits_limit = 1
    backend.wait_time_limit = 1
    with pytest.raises(ConsoleReadError, match="hit the read attempts threshold"):
        backend._handle_read_set([42], buckets)


def test_stop_video_encoder(monkeypatch):
    backend = make_backend(monkeypatch)
    assert backend._stop_video_encoder() is None
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    backend.video_encoders = {pid: {"name": "encoder", "pipe": write_fd, "frames": [b"x"]}}
    monkeypatch.setattr(
        backend, "_write_buffered_data_to_file_handle", lambda _program, _buffers, _handle: _buffers.clear()
    )
    time.sleep(0.1)
    backend._stop_video_encoder()
    os.close(read_fd)

    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        time.sleep(5)
        os._exit(0)
    backend.video_encoders = {pid: {"name": "stuck", "pipe": write_fd, "frames": []}}

    class FakeTime:
        values = iter([0, 100])

        @classmethod
        def time(cls):
            return next(cls.values, 100)

        @staticmethod
        def sleep(_seconds):
            return None

    monkeypatch.setattr(backend_base, "time", FakeTime)
    backend._stop_video_encoder()
    os.waitpid(pid, 0)
    os.close(read_fd)


def test_bouncer_and_console_helpers(monkeypatch):
    backend = make_backend(monkeypatch)
    assert backend.bouncer("send_key", {}) is None
    screen = FakeScreen()
    backend.current_screen = screen
    assert backend.send_key({"hold_duration": 1}) == {}
    assert ("hold_key", {"hold_duration": 1}) in screen.calls
    assert ("release_key", {"hold_duration": 1}) in screen.calls
    backend.current_screen = None
    assert backend.send_key({"hold_duration": 1}) is None
    backend.current_screen = screen
    assert backend.send_key({"key": "a"}) is None
    for name in (
        "hold_key",
        "release_key",
        "type_string",
        "mouse_set",
        "mouse_hide",
        "mouse_button",
        "get_last_mouse_set",
    ):
        backend.bouncer(name, {"x": 1})
    backend.hold_key({"x": 1})
    backend.release_key({"x": 1})
    backend.type_string({"x": 1})
    backend.mouse_set({"x": 1})
    backend.mouse_hide({"x": 1})
    backend.mouse_button({"x": 1})
    backend.get_last_mouse_set({"x": 1})
    backend.current_console = FakeConsole("console")
    assert backend.is_serial_terminal({}) == {"yesorno": False}
    assert backend.request_screen_update() is None
    backend.current_screen = screen
    backend.request_screen_update({"incremental": 0})
    assert ("request_screen_update", {"incremental": 0}) in screen.calls

    def current_image():
        return FakeImage()

    screen.current_screen = current_image
    captured = []
    monkeypatch.setattr(backend, "enqueue_screenshot", captured.append)
    backend.capture_screenshot()
    assert captured
    assert backend.last_screenshot_data({}) == {}
    backend.last_image = FakeImage()
    assert backend.last_screenshot_data({}) == {"image": "UFBN", "frame": 0}
    backend.set_reference_screenshot({})
    assert backend.reference_screenshot is backend.last_image


def test_console_operations(monkeypatch):
    registry = ConsoleRegistry(
        {
            "one": {"class": "consoles::fake", "args": {}, "persistent": False},
            "two": {"class": "consoles::fake", "args": {}, "persistent": True},
        },
        classes={"consoles::fake": FakeConsole},
        env={
            "OS_AUTOINST_IMPL_CONSOLE_ONE": "python",
            "OS_AUTOINST_IMPL_CONSOLE_TWO": "python",
        },
    )
    backend = _TestBackend({}, registry=registry)
    backend.current_console = None
    backend.current_screen = None
    result = backend.select_console({"testapi_console": "one"})
    assert result == {"activated": True}
    assert backend.current_console is registry.console("one")
    backend.deactivate_console({"testapi_console": "one"})
    assert backend.current_console is None
    backend.reset_console({"testapi_console": "one"})
    backend.reset_consoles()
    backend.disable_consoles()
    backend.reenable_consoles()
    backend.save_console_snapshots("snap")
    backend.load_console_snapshots("snap")


def test_truncate_and_close_pipes(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    backend = make_backend(monkeypatch)
    (tmp_path / "serial0").write_text("data", encoding="utf-8")
    backend.truncate_serial_file()
    assert not (tmp_path / "serial0").read_text()
    monkeypatch.setattr(backend, "close_pipes", lambda *_args, **_kwargs: None)
    backend.start_vm()
    assert backend.started is True


def test_abstract_methods_raise(monkeypatch):
    backend = Backend({})
    for name in (
        "insert_cd",
        "eject_cd",
        "disconnect_usb",
        "do_start_vm",
        "do_stop_vm",
        "stop",
        "cont",
        "do_extract_assets",
        "switch_network",
        "save_memory_dump",
        "save_storage",
    ):
        arguments = () if name in {"do_start_vm", "do_stop_vm", "stop", "cont"} else ({},)
        with pytest.raises(BackendNotImplementedError):
            getattr(backend, name)(*arguments)


def test_die_handler_without_exit(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    backend = make_backend(monkeypatch)
    called = []
    monkeypatch.setattr(backend, "stop_vm", lambda: called.append("stop"))
    monkeypatch.setattr(backend, "close_pipes", lambda: called.append("close"))
    backend.die_handler("fatal")
    assert called == ["stop", "close"]


def test_still_screen_change(monkeypatch):
    backend = make_backend(monkeypatch)
    backend.last_image = FakeImage(similarity=0)
    backend.reference_screenshot = FakeImage(similarity=0)
    backend._wait_still_screen = {
        "starttime": 10,
        "lastchangetime": 10,
        "timeout": 100,
        "stilltime": 20,
        "similarity_level": 50,
    }
    changed = []

    def record_reference(args):
        changed.append(args)

    monkeypatch.setattr(backend, "set_reference_screenshot", record_reference)
    assert backend._check_for_still_screen(15) is None
    assert backend._wait_still_screen["lastchangetime"] == 15
    assert changed == [{}]


def test_maybe_request_update_positive(monkeypatch):
    backend = make_backend(monkeypatch)
    backend.update_request_interval = 10
    backend.last_update_request = 100
    assert backend._maybe_request_update(101, [2], 20) == 1


def test_write_set_encoders(monkeypatch):
    backend = make_backend(monkeypatch)
    encoder_read, encoder_write = os.pipe()
    external_read, external_write = os.pipe()
    backend.encoder_pipe = encoder_write
    backend.external_video_encoder_cmd_pipe = external_write
    written = []
    monkeypatch.setattr(backend, "_write_buffered_data_to_file_handle", lambda *args: written.append(args))
    monkeypatch.setattr(backend, "check_socket", lambda *_args, **_kwargs: True)
    backend._handle_write_set([encoder_write, external_write, 999])
    assert [item[0] for item in written] == ["Encoder", "External encoder"]

    monkeypatch.setattr(backend, "check_socket", lambda *_args, **_kwargs: True)
    backend.encoder_pipe = None
    backend.external_video_encoder_cmd_pipe = None
    backend._handle_write_set([999, 1000])
    os.close(encoder_read)
    os.close(encoder_write)
    os.close(external_read)
    os.close(external_write)


def test_do_capture_interleaved(monkeypatch):
    backend = make_backend(monkeypatch)
    backend.cmdpipe = 1
    backend.last_screenshot = 0
    backend.last_update_request = 0
    backend.update_request_interval = 1000
    backend.screenshot_interval = 1000
    handled = []

    def record_command(command):
        handled.append(command)

    monkeypatch.setattr(backend, "_handle_cmd", record_command)
    monkeypatch.setattr(backend_base.select_module, "select", lambda *_args: ([], [], []))
    backend.interleaved_cmds = [[{"cmd": "later"}, 0]]
    assert backend.do_capture({}) is True
    assert handled == [{"cmd": "later"}]
    assert backend.interleaved_cmds == []
    backend.cmdpipe = None


def test_reap_encoder_child_process_error(monkeypatch):
    monkeypatch.setattr(backend_base.os, "waitpid", lambda *_args: (_ for _ in ()).throw(ChildProcessError()))
    assert Backend._reap_encoder(12345) is True


def test_stop_video_encoder_loops(monkeypatch):
    backend = make_backend(monkeypatch)
    backend.video_encoders = {1: {"name": "loop", "pipe": -1, "frames": []}}
    results = iter([False, True])
    monkeypatch.setattr(backend, "_reap_encoder", lambda _pid: next(results))
    backend._stop_video_encoder()
    assert backend.video_encoders == {}


def test_close_pipes_paths(monkeypatch):
    backend = make_backend(monkeypatch)
    backend.cmdpipe = None
    backend.rsppipe = None
    backend.close_pipes()
    backend.cmdpipe = 1
    monkeypatch.setattr(backend_base.os, "close", lambda _fd: (_ for _ in ()).throw(OSError("bad")))
    with pytest.raises(BackendError, match="close"):
        backend.close_pipes()
    backend.cmdpipe = None
    rsp_parent, rsp_child = socket.socketpair()
    backend.rsppipe = os.dup(rsp_child.fileno())
    with pytest.raises(BackendError, match="close"):
        backend.close_pipes()
    rsp_parent.close()
    rsp_child.close()


def test_select_console_error_and_deactivate_other(monkeypatch):
    failing = ConsoleRegistry(
        {"fail": {"class": "consoles::fail", "args": {}}},
        classes={"consoles::fail": _FailingConsole},
        env={"OS_AUTOINST_IMPL_CONSOLE_FAIL": "python"},
    )
    backend = _TestBackend({}, registry=failing)
    result = backend.select_console({"testapi_console": "fail"})
    assert "error" in result
    other = FakeConsole("other")
    backend.current_console = other

    def different_console(name):
        return FakeConsole(name)

    monkeypatch.setattr(backend, "console", different_console)
    backend.deactivate_console({"testapi_console": "different"})
    assert backend.current_console is other


def test_serial_no_regex_list(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "serial0").write_text("alpha beta", encoding="utf-8")
    backend = make_backend(monkeypatch)
    backend.serial_offset = 0
    assert backend.wait_serial({"regexp": ["missing", "beta"], "timeout": 1, "no_regex": True}) == {
        "matched": True,
        "string": "alpha beta",
    }


def test_screenshot_r_frame_with_previous_data(monkeypatch):
    backend = make_backend(monkeypatch)
    backend.last_image = FakeImage(similarity=100)
    backend.last_image_data = b"previous"
    read_fd, write_fd = os.pipe()
    backend.external_video_encoder_cmd_pipe = write_fd
    backend.enqueue_screenshot(FakeImage(similarity=100))
    assert backend.external_video_encoder_image_data == [b"previous"]
    os.close(read_fd)
    os.close(write_fd)
    backend.external_video_encoder_cmd_pipe = None


def test_do_capture_screen_change_skips_still(monkeypatch):
    backend = make_backend(monkeypatch)
    backend.cmdpipe = 1
    backend._check_for_screen_change = lambda _now: True
    still = []
    backend._check_for_still_screen = still.append
    monkeypatch.setattr(backend_base.select_module, "select", lambda *_args: ([], [], []))
    assert backend.do_capture({}) is True
    assert still == []
    backend.cmdpipe = None
