# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Backend base class mirroring backend/baseclass.pm."""

from __future__ import annotations

import base64
import contextlib
import math
import os
import pathlib
import re
import select as select_module
import signal
import time

from os_autoinst import ipc, log, state
from os_autoinst.backend.errors import (
    ERR_CLOSE,
    ERR_ENCODER_WRITE,
    ERR_NO_COMMAND,
    ERR_ONLY_ONE,
    ERR_READ_ATTEMPTS,
    ERR_READ_SOCKET,
    ERR_UNKNOWN_COMMAND,
    ERR_WRITE_SOCKET,
    BackendError,
    BackendNotImplementedError,
    ConsoleReadError,
    UnknownCommandError,
)
from os_autoinst.console.registry import ConsoleRegistry

_CURRENT = None
_MAGIC_MIN_IMAGE_SIMILARITY = 54
_MAGIC_MIN_VIDEO_SIMILARITY = 50


def _fileno(handle: object) -> int:
    return handle if isinstance(handle, int) else int(handle.fileno())


class NamedSelect:
    """Small IO select set that keeps the Perl-side names for diagnostics."""

    def __init__(self) -> None:
        """Create an empty select set."""
        self._handles: dict[int, object] = {}
        self._names: dict[int, str] = {}

    def add(self, handle: object, name: str) -> None:
        """Add a handle under a diagnostic name."""
        fd = _fileno(handle)
        self._handles[fd] = handle
        self._names[fd] = name

    def remove(self, handle: object) -> None:
        """Remove a handle if present."""
        fd = _fileno(handle)
        self._handles.pop(fd, None)
        self._names.pop(fd, None)

    def select(self) -> list[object]:
        """Return the registered handles."""
        return list(self._handles.values())

    def get_name(self, handle: object) -> str | None:
        """Return the diagnostic name of a handle."""
        return self._names.get(_fileno(handle))


class Backend:
    """The backend process: command dispatch, capture loop and console access."""

    def __init__(
        self,
        variables: dict[str, object] | None = None,
        *,
        registry: ConsoleRegistry | None = None,
    ) -> None:
        """Initialise the backend with variables and an optional console registry."""
        self.variables = variables or {}
        self.update_request_interval = 0.0
        self.last_update_request = float("-inf")
        self.screenshot_interval = 0.5
        self.last_screenshot: float | None = None
        self.last_image: object = None
        self.last_image_data: bytes | None = None
        self.reference_screenshot: object = None
        self.assert_screen_check: object = None
        self.assert_screen_last_check: object = None
        self.stall_detected = 0
        self.started = False
        self.serialfile = "serial0"
        self.serial_offset = 0
        self.video_frame_data: list[bytes] = []
        self.video_frame_number = 0
        self.video_encoders: dict[int, dict[str, object]] = {}
        self.external_video_encoder_image_data: list[bytes] = []
        self.vtt_caption_file: object = None
        self.min_image_similarity = 10_000
        self.min_video_similarity = 10_000
        self.xres = self.variables.get("XRES", 1024)
        self.yres = self.variables.get("YRES", 768)
        self.stall_detect_factor = self.variables.get("STALL_DETECT_FACTOR", 20)
        self.needle_check_factor = self.variables.get("NEEDLE_CHECK_FACTOR", 1)
        self.wait_time_limit = self.variables.get("_CHKSEL_RATE_WAIT_TIME", 30)
        self.hits_limit = self.variables.get("_CHKSEL_RATE_HITS", 30_000)
        self.cmdpipe: int | None = None
        self.rsppipe: int | None = None
        self.select_read = NamedSelect()
        self.select_write = NamedSelect()
        self.interleaved_cmds: list[list[object]] = []
        self.current_console: object = None
        self.current_screen: object = None
        self.encoder_pipe: int | None = None
        self.external_video_encoder_cmd_pipe: int | None = None
        self._wait_screen_change: dict[str, object] | None = None
        self._wait_still_screen: dict[str, object] | None = None
        self._postponed_cmd_token: str | None = None
        self._encoder_write_offset: dict[int, int] = {}
        self.console_registry = registry if registry is not None else ConsoleRegistry({})

    def truncate_serial_file(self) -> None:
        """Truncate the serial capture file."""
        with pathlib.Path(self.serialfile).open("w", encoding="utf-8"):
            pass

    def handle_command(self, cmd: dict[str, object]) -> object:
        """Dispatch one command mapping by method name."""
        name = cmd.get("cmd")
        func = getattr(self, name, None) if isinstance(name, str) else None
        if not callable(func):
            raise UnknownCommandError(ERR_UNKNOWN_COMMAND.format(name=name))
        return func(cmd.get("arguments"))

    def die_handler(self, msg: str) -> None:
        """Record a fatal backend error, stop the VM and close the pipes."""
        text = msg.removesuffix("\n")
        log.fctinfo(f"Backend process died, backend errors are reported below in the following lines:\n{text}")
        state.serialize_state("backend", text)
        self.stop_vm()
        self.close_pipes()

    def backend_signalhandler(self, sig: int, _frame: object = None) -> None:
        """Stop the VM when the backend receives a terminating signal."""
        log.diag(f"backend got {sig}")
        self.stop_vm()

    def run(self, cmdpipe: object, rsppipe: object) -> None:
        """Read the command pipe until it closes, answering on the response pipe."""
        global _CURRENT  # ruff: ignore[global-statement]
        if _CURRENT is not None:
            raise BackendError(ERR_ONLY_ONE)
        _CURRENT = self
        signal.signal(signal.SIGTERM, self.backend_signalhandler)
        self.cmdpipe = os.dup(_fileno(cmdpipe))
        self.rsppipe = os.dup(_fileno(rsppipe))
        log.diag(f"{os.getpid()}: cmdpipe {self.cmdpipe}, rsppipe {self.rsppipe}")
        self.select_read.add(self.cmdpipe, "baseclass::cmdpipe")
        self.select_write.add(self.cmdpipe, "baseclass::cmdpipe")
        self.last_update_request = float("-inf")
        self.last_screenshot = None
        self.screenshot_interval = self.variables.get("SCREENSHOTINTERVAL") or 0.5
        self.update_request_interval = self.screenshot_interval / 2
        self.console_registry.attach(self)
        ipc.set_interleaved_command_handler(self.interleaved_cmds)
        self.run_capture_loop()
        log.diag(f"management process exit at {time.strftime('%F %T', time.gmtime())}")

    def _write_buffered_data_to_file_handle(
        self,
        program_name: str,
        buffers: list[bytes],
        handle: int,
    ) -> None:
        """Write as much buffered data as the encoder accepts."""
        data = buffers[0]
        offset = self._encoder_write_offset.get(handle, 0)
        try:
            written = os.write(handle, data[offset:])
        except OSError as err:
            raise BackendError(ERR_ENCODER_WRITE.format(program=program_name, error=err)) from err
        offset += written
        if offset == len(data):
            buffers.pop(0)
            self._encoder_write_offset[handle] = 0
        else:
            self._encoder_write_offset[handle] = offset
        if not buffers:
            self.select_read.remove(handle)
            self.select_write.remove(handle)

    def _check_for_screen_change(self, now: float) -> bool | None:
        """Answer a postponed wait_screen_change command once it can be decided."""
        wait = self._wait_screen_change
        if wait is None:
            return None
        similarity = self.similiarity_to_reference(None)
        similarity["elapsed"] = now - wait["starttime"]
        screen_changed = similarity["sim"] < wait["similarity_level"]
        similarity["timed_out"] = similarity["elapsed"] > wait["timeout"]
        if not screen_changed and not similarity["timed_out"]:
            return None
        self._wait_screen_change = None
        if self.rsppipe is None:
            return None
        ipc.send_json(self.rsppipe, {"rsp": similarity, "json_cmd_token": self._postponed_cmd_token})
        return True

    def _check_for_still_screen(self, now: float) -> bool | None:
        """Answer a postponed wait_still_screen command once it can be decided."""
        wait = self._wait_still_screen
        if wait is None:
            return None
        similarity = self.similiarity_to_reference(None)
        similarity["elapsed"] = now - wait["starttime"]
        screen_changed = similarity["sim"] < wait["similarity_level"]
        timed_out = similarity["elapsed"] > wait["timeout"]
        if screen_changed:
            wait["lastchangetime"] = now
            self.set_reference_screenshot({})
        is_still = now - wait["lastchangetime"] >= wait["stilltime"]
        if not is_still and not timed_out:
            return None
        similarity["timed_out"] = False if is_still else timed_out
        self._wait_still_screen = None
        ipc.send_json(self.rsppipe, {"rsp": similarity, "json_cmd_token": self._postponed_cmd_token})
        return True

    @staticmethod
    def check_select_rate(
        buckets: dict[str, object],
        wait_time_limit: float,
        hits_limit: int,
        bucket_id: int,
        now: float,
    ) -> bool:
        """Return True when every file descriptor exhausted its read budget."""
        lower_limit = buckets.setdefault("TIME", now)
        upper_limit = lower_limit + wait_time_limit
        if now > upper_limit:
            buckets["TIME"] = now
            counts = buckets.get("BUCKET", {})
            for count in counts.values():
                if count < hits_limit:
                    buckets["BUCKET"] = {bucket_id: 1}
                    return False
            return True
        buckets.setdefault("BUCKET", {})[bucket_id] = buckets.setdefault("BUCKET", {}).get(bucket_id, 0) + 1
        return False

    def _additional_intervals(self) -> list[float]:
        pending = self._wait_screen_change or self._wait_still_screen
        return [0.1] if pending and pending.get("no_wait") else []

    def _maybe_request_update(
        self,
        now: float,
        additional_intervals: list[float],
        time_to_timeout: float,
    ) -> float:
        time_to_update = min([self.update_request_interval, *additional_intervals])
        time_to_update -= now - self.last_update_request
        if time_to_update <= 0:
            self.request_screen_update()
            self.last_update_request = now
            return time_to_timeout
        return time_to_update

    def _maybe_detect_stall(self, now: float) -> None:
        if (
            self.assert_screen_last_check
            and self.last_screenshot is not None
            and now - self.last_screenshot > self.screenshot_interval * self.stall_detect_factor
        ):
            self.stall_detected = 1
            diff = now - self.last_screenshot
            log.fctwarn(f"There is some problem with your environment, we detected a stall for {diff} seconds")

    def _maybe_capture_screenshot(self, now: float, additional_intervals: list[float]) -> float:
        screenshot_interval = min([self.screenshot_interval, *additional_intervals])
        if self.last_screenshot is None:
            self.last_screenshot = now
        time_to_screenshot = screenshot_interval - (now - self.last_screenshot)
        if time_to_screenshot <= 0:
            self.capture_screenshot()
            self.last_screenshot = now
            return screenshot_interval
        return time_to_screenshot

    def _handle_write_set(self, write_set: list[object]) -> None:
        video_encoder = external_encoder = other = False
        for handle in write_set:
            if self.encoder_pipe is not None and _fileno(handle) == self.encoder_pipe:
                self._write_buffered_data_to_file_handle("Encoder", self.video_frame_data, self.encoder_pipe)
                video_encoder = True
            elif (
                self.external_video_encoder_cmd_pipe is not None
                and _fileno(handle) == self.external_video_encoder_cmd_pipe
            ):
                self._write_buffered_data_to_file_handle(
                    "External encoder",
                    self.external_video_encoder_image_data,
                    self.external_video_encoder_cmd_pipe,
                )
                external_encoder = True
            elif not other:
                other = True
                if not self.check_socket(handle, write=True):
                    raise BackendError(ERR_WRITE_SOCKET.format(fh=handle))
            if video_encoder and external_encoder and other:
                break

    def _handle_read_set(self, read_set: list[object], buckets: dict[str, object]) -> None:
        for handle in read_set:
            fd = _fileno(handle)
            if (
                fd
                and fd != -1
                and self.check_select_rate(buckets, self.wait_time_limit, self.hits_limit, fd, time.time())
            ):
                console = self.current_console
                console_name = getattr(console, "testapi_console", None)
                count = buckets["BUCKET"][fd]
                name = self.select_read.get_name(handle)
                raise ConsoleReadError(
                    ERR_READ_ATTEMPTS.format(
                        fd=fd,
                        name=name,
                        count=count,
                        hits_limit=self.hits_limit,
                        wait_time_limit=self.wait_time_limit,
                        console=console_name,
                    )
                )
            if not self.check_socket(handle, write=False):
                raise BackendError(ERR_READ_SOCKET.format(fh=handle))
            break

    def do_capture(
        self,
        buckets: dict[str, object],
        timeout: float | None = None,
        starttime: float | None = None,
    ) -> bool:
        """Run one iteration of the capture loop and report whether to continue."""
        if self.cmdpipe is None:
            return False
        now = time.time()
        time_to_timeout = math.inf
        if timeout is not None and starttime is not None:
            time_to_timeout = timeout - (now - starttime)
            if time_to_timeout <= 0:
                return False
        additional_intervals = self._additional_intervals()
        time_to_update = self._maybe_request_update(now, additional_intervals, time_to_timeout)
        self._maybe_detect_stall(now)
        time_to_screenshot = self._maybe_capture_screenshot(now, additional_intervals)
        if not self._check_for_screen_change(now):
            self._check_for_still_screen(now)
        time_to_next = min(time_to_screenshot, time_to_update, time_to_timeout)
        read_set, write_set, _errors = select_module.select(
            self.select_read.select(),
            self.select_write.select(),
            [],
            max(0.0, time_to_next),
        )
        self._handle_write_set(write_set)
        self._handle_read_set(read_set, buckets)
        for command, _socket in self.interleaved_cmds:
            self._handle_cmd(command)
        self.interleaved_cmds.clear()
        return True

    def run_capture_loop(self, timeout: float | None = None) -> None:
        """Run the capture loop for a timeout or until the command pipe closes."""
        starttime = time.time()
        if self.last_screenshot is None:
            self.last_screenshot = starttime
        try:
            buckets: dict[str, object] = {}
            while self.do_capture(buckets, timeout, starttime):
                pass
        except Exception as err:  # ruff: ignore[blind-except]
            log.fctwarn(f"capture loop failed {err}")
            self.close_pipes()

    def start_vm(self, *_args: object) -> object:
        """Start video encoding and the backend-specific VM."""
        self.started = True
        self.start_encoder()
        return self.do_start_vm()

    def stop_vm(self, *_args: object) -> None:
        """Stop the VM and close every pipe, ending the backend process."""
        if self.started:
            with contextlib.suppress(FileNotFoundError):
                pathlib.Path("backend.run").unlink()
            self.do_stop_vm()
            self.started = False
        self._stop_video_encoder()
        self.close_pipes(_closeall=True)

    def start_encoder(self) -> None:
        """Start the video encoders. Encoding itself is a QEMU-stage concern."""

    def _stop_video_encoder(self) -> None:
        """Give remaining frames to the encoders, then terminate them."""
        encoders = self.video_encoders
        if not encoders:
            return
        self.video_encoders = {}
        for info in encoders.values():
            if info.get("frames"):
                self._write_buffered_data_to_file_handle(info["name"], info["frames"], info["pipe"])
            with contextlib.suppress(OSError):
                os.close(info["pipe"])
        remaining = dict(encoders)
        deadline = time.time() + 30
        while remaining and time.time() < deadline:
            for pid in list(remaining):
                if self._reap_encoder(pid):
                    log.diag(f"The {remaining[pid]['name']} (pid {pid}) terminated")
                    del remaining[pid]
            if remaining:
                time.sleep(0.05)
        for pid, info in remaining.items():
            log.diag(f"Unable to terminate {info['name']}, sending SIGKILL")
            os.kill(pid, signal.SIGKILL)

    @staticmethod
    def _reap_encoder(pid: int) -> bool:
        try:
            waited, _status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            waited = pid
        return waited == pid

    def notimplemented(self, method: str) -> None:
        """Raise for a backend-specific method this class does not implement."""
        msg = f"backend method '{method}' not implemented for class '{type(self).__name__}'"
        raise BackendNotImplementedError(msg)

    def power(self, _args: object) -> None:
        """Power the VM."""
        self.notimplemented("power")

    def insert_cd(self, _args: object = None) -> None:
        """Insert a CD."""
        self.notimplemented("insert_cd")

    def eject_cd(self, _args: object = None) -> None:
        """Eject a CD."""
        self.notimplemented("eject_cd")

    def disconnect_usb(self, _args: object = None) -> None:
        """Disconnect a USB device."""
        self.notimplemented("disconnect_usb")

    def do_start_vm(self, *_args: object) -> object:
        """Start the backend-specific VM."""
        self.notimplemented("do_start_vm")

    def do_stop_vm(self, *_args: object) -> None:
        """Stop the backend-specific VM."""
        self.notimplemented("do_stop_vm")

    def stop(self) -> None:
        """Pause or stop the VM."""
        self.notimplemented("stop")

    def cont(self) -> None:
        """Continue the VM."""
        self.notimplemented("cont")

    def can_handle(self, _args: object) -> bool:  # ruff: ignore[no-self-use]
        """Return whether this backend can handle an optional feature."""
        return False

    def do_extract_assets(self, _args: object) -> None:
        """Extract assets from the SUT."""
        self.notimplemented("do_extract_assets")

    def is_shutdown(self, *_args: object) -> int:  # ruff: ignore[no-self-use]
        """Return the shutdown state of the VM."""
        return -1

    def switch_network(self, _args: object) -> None:
        """Switch a virtual network link."""
        self.notimplemented("switch_network")

    def save_memory_dump(self, _args: object) -> None:
        """Save a memory dump."""
        self.notimplemented("save_memory_dump")

    def save_storage(self, _args: object) -> None:
        """Save storage."""
        self.notimplemented("save_storage")

    def cpu_stat(self) -> list[object]:  # ruff: ignore[no-self-use]
        """Return CPU statistics."""
        return []

    def format_vtt_timestamp(self, walltime: float) -> str:
        """Format one WebVTT caption for the current video frame."""
        frametime_ms = 1000 * self.video_frame_number / 24
        caption = f"\n{self.video_frame_number}\n"
        caption += time.strftime("%H:%M:%S", time.gmtime(frametime_ms / 1000)) + f".{int(frametime_ms % 1000):03d}"
        frametime_ms += 1000 / 24
        caption += " --> "
        caption += time.strftime("%H:%M:%S", time.gmtime(frametime_ms / 1000)) + f".{int(frametime_ms % 1000):03d}\n"
        caption += time.strftime("[%Y-%m-%dT%H:%M:%S", time.localtime(walltime))
        caption += f".{int(1000 * (walltime - int(walltime))):03d}]\n"
        return caption

    def enqueue_screenshot(self, image: object) -> None:
        """Record one frame in the screenshot and video buckets."""
        start = time.time()
        scaled = image.scale(self.xres, self.yres)
        similarity = 0
        if self.last_image is not None:
            similarity = self.last_image.similarity(scaled)
        self.min_image_similarity -= 1
        self.min_image_similarity = min(self.min_image_similarity, similarity)
        self.min_video_similarity -= 1
        self.min_video_similarity = min(self.min_video_similarity, similarity)
        if self.vtt_caption_file is not None:
            self.vtt_caption_file.write(self.format_vtt_timestamp(time.time()))
        if self.min_image_similarity <= _MAGIC_MIN_IMAGE_SIMILARITY:
            self.last_image = scaled
            self.min_image_similarity = 10_000
        if self.min_video_similarity > _MAGIC_MIN_VIDEO_SIMILARITY:
            self.video_frame_data.append(b"R\n")
            if self.external_video_encoder_cmd_pipe is not None and self.last_image_data is not None:
                self.external_video_encoder_image_data.append(self.last_image_data)
        else:
            image_data = scaled.ppm_data()
            self.last_image_data = image_data
            self.video_frame_data.append(f"E {len(image_data)}\n".encode())
            self.video_frame_data.append(image_data)
            self.min_video_similarity = 10_000
            if self.external_video_encoder_cmd_pipe is not None:
                self.external_video_encoder_image_data.append(image_data)
        if self.encoder_pipe is not None:
            self.select_read.add(self.encoder_pipe, "baseclass::encoder_pipe")
            self.select_write.add(self.encoder_pipe, "baseclass::encoder_pipe")
        if self.external_video_encoder_cmd_pipe is not None:
            self.select_read.add(self.external_video_encoder_cmd_pipe, "baseclass::external_video_encoder_cmd_pipe")
            self.select_write.add(self.external_video_encoder_cmd_pipe, "baseclass::external_video_encoder_cmd_pipe")
        self.video_frame_number += 1
        elapsed = time.time() - start
        if elapsed > self.screenshot_interval and not self.variables.get("NO_DEBUG_IO"):
            log.fctwarn(f"enqueue_screenshot took {elapsed:.2f} seconds")

    def wait_screen_change(self, args: dict[str, object]) -> dict[str, int]:
        """Queue a postponed wait for the screen to change."""
        args["starttime"] = time.time()
        self._wait_screen_change = args
        return {"postponed": 1}

    def wait_still_screen(self, args: dict[str, object]) -> dict[str, int]:
        """Queue a postponed wait for the screen to become still."""
        args["starttime"] = time.time()
        args["lastchangetime"] = args["starttime"]
        self.set_reference_screenshot({})
        self._wait_still_screen = args
        return {"postponed": 1}

    def close_pipes(self, *, _closeall: bool = False) -> None:
        """Close the command pipe and send QUIT before exiting."""
        if self.cmdpipe is not None:
            try:
                os.close(self.cmdpipe)
            except OSError as err:
                raise BackendError(ERR_CLOSE.format(error=err)) from err
            self.cmdpipe = None
        if self.rsppipe is None:
            return
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        log.diag("sending magic and exit")
        ipc.send_json(self.rsppipe, {"QUIT": 1})
        try:
            os.close(self.rsppipe)
        except OSError as err:
            raise BackendError(ERR_CLOSE.format(error=err)) from err
        self.rsppipe = None
        os._exit(0)

    def _handle_cmd(self, cmd: dict[str, object]) -> None:
        """Run one command and send its response unless it was postponed."""
        if not cmd.get("cmd"):
            raise BackendError(ERR_NO_COMMAND.format(command=cmd))
        rsp = self.handle_command(cmd)
        if rsp is None:
            rsp = 0
        if isinstance(rsp, dict) and rsp.get("postponed"):
            self._postponed_cmd_token = cmd.get("json_cmd_token")
        elif self.rsppipe is not None:
            ipc.send_json(self.rsppipe, {"rsp": rsp, "json_cmd_token": cmd.get("json_cmd_token")})

    def check_socket(self, handle: object, *, write: bool = False) -> bool:
        """Handle readiness of the command pipe, ignoring all other handles."""
        if self.cmdpipe is None or _fileno(handle) != self.cmdpipe:
            return False
        if write:
            return True
        for command in ipc.read_json(self.cmdpipe, multi=True):
            self._handle_cmd(command)
        return True

    def select_console(self, args: dict[str, object]) -> dict[str, object]:
        """Select a console and make it the current screen."""
        name = args["testapi_console"]
        selected = self.console(name)
        result = self.console_registry.select(name)
        if "error" in result:
            return result
        self.current_console = selected
        self.current_screen = selected.screen()
        self.capture_screenshot()
        return result

    def reset_consoles(self, _args: dict[str, object] | None = None) -> None:
        """Reset every non-persistent console."""
        for name in self.console_registry.names():
            if self.console_registry.persistent(name):
                continue
            self.reset_console({"testapi_console": name})

    def reset_console(self, args: dict[str, object]) -> None:
        """Reset one console."""
        self.console(args["testapi_console"]).reset()

    def deactivate_console(self, args: dict[str, object]) -> None:
        """Deactivate one console and clear it as the current console."""
        name = args["testapi_console"]
        console = self.console(name)
        if self.current_console is console:
            self.current_console = None
        console.disable()

    def disable_consoles(self, _args: dict[str, object] | None = None) -> None:
        """Disable every console."""
        self.console_registry.disable()

    def reenable_consoles(self, _args: dict[str, object] | None = None) -> None:
        """Re-enable every console that was active."""
        self.console_registry.reenable()

    def save_console_snapshots(self, name: str) -> None:
        """Ask every console with state to save its snapshot."""
        self.console_registry.save_snapshots(name)

    def load_console_snapshots(self, name: str) -> None:
        """Ask every console with state to load its snapshot."""
        self.console_registry.load_snapshots(name)

    def request_screen_update(self, args: dict[str, object] | None = None) -> object:
        """Request a screen update through the current console."""
        return self.bouncer("request_screen_update", args)

    def console(self, name: str) -> object:
        """Return a console from the registry."""
        return self.console_registry.console(name)

    def bouncer(self, call: str, args: object) -> object:
        """Forward a call to the current screen."""
        if self.current_screen is None:
            return None
        return getattr(self.current_screen, call)(args)

    def send_key(self, args: dict[str, object]) -> object:
        """Send a key, holding it for the requested duration if given."""
        hold_duration = args.get("hold_duration") if isinstance(args, dict) else None
        if hold_duration:
            if self.current_screen is None:
                return None
            self.hold_key(args)
            try:
                self.run_capture_loop(hold_duration)
            finally:
                self.release_key(args)
            return {}
        return self.bouncer("send_key", args)

    def hold_key(self, args: dict[str, object]) -> object:
        """Hold a key down."""
        return self.bouncer("hold_key", args)

    def release_key(self, args: dict[str, object]) -> object:
        """Release a held key."""
        return self.bouncer("release_key", args)

    def type_string(self, args: dict[str, object]) -> object:
        """Type a string."""
        return self.bouncer("type_string", args)

    def mouse_set(self, args: dict[str, object]) -> object:
        """Move the mouse."""
        return self.bouncer("mouse_set", args)

    def mouse_hide(self, args: dict[str, object]) -> object:
        """Hide the mouse cursor."""
        return self.bouncer("mouse_hide", args)

    def mouse_button(self, args: dict[str, object]) -> object:
        """Press a mouse button."""
        return self.bouncer("mouse_button", args)

    def get_last_mouse_set(self, args: dict[str, object]) -> object:
        """Return the last mouse position."""
        return self.bouncer("get_last_mouse_set", args)

    def is_serial_terminal(self, _args: dict[str, object] | None = None) -> dict[str, bool]:
        """Return whether the current console is a serial terminal."""
        return {"yesorno": bool(self.current_console.is_serial_terminal())}

    def get_wait_still_screen_on_here_doc_input(self, _args: dict[str, object] | None = None) -> int:  # ruff: ignore[no-self-use]
        """Return the here-document wait policy."""
        return 0

    def capture_screenshot(self) -> None:
        """Capture the current screen if a console is selected."""
        if self.current_screen is None:
            return
        screen = self.current_screen.current_screen()
        if screen is not None:
            self.enqueue_screenshot(screen)

    def clear_serial_buffer(self) -> int:
        """Set the serial offset to the current file size."""
        try:
            self.serial_offset = pathlib.Path(self.serialfile).stat().st_size
        except FileNotFoundError:
            self.serial_offset = 0
        return self.serial_offset

    def read_serial(self, position: int, whence: int = 0) -> tuple[str, int]:
        """Read the serial capture file from a position and return data and offset."""
        with pathlib.Path(self.serialfile).open(encoding="utf-8", errors="replace", newline="") as handle:
            handle.seek(position, whence)
            data = handle.read()
            return data, handle.tell()

    def wait_serial(self, args: dict[str, object]) -> dict[str, object]:
        """Wait for a pattern in the serial capture file."""
        regexp = args.get("regexp")
        timeout = args.get("timeout", 0)
        console = self.current_console
        if console is not None and console.is_serial_terminal():
            return console_screen_read(self.current_screen, regexp, timeout, args)
        patterns = regexp if isinstance(regexp, list) else [regexp]
        initial_time = time.time()
        current_offset = self.serial_offset
        read_pos = self.serial_offset
        collected = ""
        matched = False
        while time.time() < initial_time + timeout:
            chunk, read_pos = self.read_serial(read_pos)
            collected += chunk
            for pattern in patterns:
                if args.get("no_regex"):
                    index = collected.find(pattern)
                    if index >= 0:
                        current_offset += len(pattern) + index
                        collected = collected[: index + len(pattern)]
                        matched = True
                        break
                else:
                    found = re.search(pattern, collected)
                    if found:
                        current_offset += found.end()
                        collected = collected[: found.end()]
                        matched = True
                        break
            if matched:
                break
            self.run_capture_loop(1)
        self.serial_offset = current_offset
        return {"matched": matched, "string": collected}

    def set_reference_screenshot(self, _args: dict[str, object] | None = None) -> None:
        """Use the last image as the reference for still/change detection."""
        self.reference_screenshot = self.last_image

    def similiarity_to_reference(self, _args: dict[str, object] | None = None) -> dict[str, int]:
        """Return the similarity between the reference and last image."""
        if self.reference_screenshot is None or self.last_image is None:
            return {"sim": 10_000}
        return {"sim": self.reference_screenshot.similarity(self.last_image)}

    def freeze_vm(self, *_args: object) -> None:  # ruff: ignore[no-self-use]
        """Do nothing; freezing is backend-specific."""
        log.diag("ignored freeze_vm")

    def cont_vm(self, *_args: object) -> None:  # ruff: ignore[no-self-use]
        """Do nothing; continuing is backend-specific."""
        log.diag("ignored cont_vm")

    def last_screenshot_data(self, _args: dict[str, object] | None = None) -> dict[str, object]:
        """Return the last screenshot as base64 data."""
        if self.last_image is None:
            return {}
        return {"image": base64.b64encode(self.last_image.ppm_data()).decode(), "frame": self.video_frame_number}

    def retry_assert_screen(self, _args: dict[str, object]) -> None:
        """Continue the VM after a failed assert_screen."""


def console_screen_read(screen: object, regexp: object, timeout: float, args: dict[str, object]) -> object:
    """Forward a serial terminal read to the console screen."""
    options = {key: value for key, value in args.items() if key not in {"regexp", "timeout"}}
    return screen.read_until(regexp, timeout, **options)
