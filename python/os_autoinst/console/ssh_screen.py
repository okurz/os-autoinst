# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""SSH screen transport mirroring consoles/ssh_screen.pm and consoles/serial_screen.pm."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import IO

from os_autoinst import log
from os_autoinst.backend.errors import BackendError

TYPE_STRING_TIMEOUT = 60.0
SOCKET_READ_BUFFER_SIZE = 4096
LIBSSH2_ERROR_EAGAIN = -37
MASKED_TEXT = "[masked]"

ERR_TRYING_TO_USE_KEYS = (
    "Virtio terminal and svirt serial terminal do not support send_key. Use\n"
    "type_string (possibly with an ANSI/XTERM escape sequence), or switch to a\n"
    "console which sends key presses, not terminal codes.\n"
)


class SshScreenError(BackendError):
    """Error raised during SSH screen operations."""


class SshTimeoutError(BackendError, TimeoutError):
    """Timeout raised during SSH screen operations."""


def parse_ssh_error(err: object) -> tuple[int, str]:
    """Extract integer error code and string message from SSH error return."""
    if isinstance(err, tuple):
        code = err[0] if err else 0
        desc = str(err[-1]) if len(err) > 1 else ""
        return int(code), desc
    return (int(err), "") if isinstance(err, int) else (0, str(err))


def logged_type_string(nargs: dict[str, object]) -> dict[str, object]:
    """Return type_string arguments safe for logging, masking secrets."""
    if not nargs.get("secret"):
        return nargs
    return {**nargs, "text": MASKED_TEXT}


class SerialScreen:
    """Base class for stream-based terminal screens."""

    def __init__(self, fd_read: object, fd_write: object = None) -> None:
        """Initialize serial screen with read and write descriptors."""
        self.fd_read = fd_read
        self.fd_write = fd_write if fd_write is not None else fd_read
        self.carry_buffer = ""

    def __getitem__(self, key: str) -> object:
        """Allow dict-like access to attributes."""
        return getattr(self, key)

    def __setitem__(self, key: str, value: object) -> None:
        """Allow dict-like mutation of attributes."""
        setattr(self, key, value)

    @staticmethod
    def thetime() -> float:
        """Return current monotonic timestamp."""
        return time.monotonic()

    @classmethod
    def elapsed(cls, start: float) -> float:
        """Return seconds elapsed since start."""
        return cls.thetime() - start

    @classmethod
    def remaining(cls, start: float, timeout: float) -> float:
        """Return remaining seconds until timeout."""
        return timeout - cls.elapsed(start)

    def send_key(self, nargs: dict[str, object]) -> None:
        """Send a key event, only supporting ret as newline."""
        if nargs.get("key") != "ret":
            raise SshScreenError(ERR_TRYING_TO_USE_KEYS)
        args = dict(nargs)
        args["text"] = "\n"
        self.type_string(args)

    @staticmethod
    def hold_key(_args: dict[str, object]) -> None:
        """Raise error as hold_key is unsupported."""
        raise SshScreenError(ERR_TRYING_TO_USE_KEYS)

    @staticmethod
    def release_key(_args: dict[str, object]) -> None:
        """Raise error as release_key is unsupported."""
        raise SshScreenError(ERR_TRYING_TO_USE_KEYS)

    def type_string(self, nargs: dict[str, object]) -> None:
        """Write string to the write descriptor."""
        log.diag(f"type_string: {logged_type_string(nargs)}")
        text = str(nargs.get("text", ""))
        terminate_with = nargs.get("terminate_with")
        if terminate_with == "ETX":
            text += "\x03"
        elif terminate_with == "EOT":
            text += "\x04"
        write_fn = getattr(self.fd_write, "write", None)
        if callable(write_fn):
            write_fn(text)

    def do_read(
        self,
        buffer_ref: list[str] | None = None,
        *,
        max_size: int = 2048,
        _timeout: float | None = None,
    ) -> tuple[int, str] | None:
        """Read data from the read descriptor."""
        read_fn = getattr(self.fd_read, "read", None)
        if callable(read_fn):
            data = read_fn(max_size)
            if data is not None:
                text = data if isinstance(data, str) else data.decode("utf-8", errors="replace")
                if buffer_ref is not None:
                    buffer_ref[0] = text
                return len(text), text
        return None

    @staticmethod
    def _match_pattern(
        rbuf: str,
        pattern: str | list[str],
        *,
        no_regex: bool,
    ) -> tuple[str, str, str] | None:
        """Check for pattern in carry buffer, returning (match, prematch, postmatch) if matched."""
        if no_regex:
            patterns = pattern if isinstance(pattern, list) else [pattern]
            for p in patterns:
                idx = rbuf.find(p)
                if idx >= 0:
                    return p, rbuf[:idx], rbuf[idx + len(p) :]
            return None

        re_pattern = (
            re.compile("|".join(f"({p})" for p in pattern)) if isinstance(pattern, list) else re.compile(pattern)
        )
        m = re_pattern.search(rbuf)
        if m:
            return m.group(0), rbuf[: m.start()], rbuf[m.end() :]
        return None

    def read_until(  # ruff: ignore[too-many-arguments]
        self,
        pattern: str | list[str],
        timeout: float,
        *,
        buffer_size: int = SOCKET_READ_BUFFER_SIZE,
        record_output: bool = False,
        exclude_match: bool = False,
        no_regex: bool = False,
    ) -> dict[str, object] | str:
        """Monitor the serial console for a character sequence matching pattern."""
        buflen = buffer_size or SOCKET_READ_BUFFER_SIZE
        overflow: str | None = "" if record_output else None
        sttime = self.thetime()
        rbuf = self.carry_buffer
        loops = 0

        while True:
            loops += 1
            hit = self._match_pattern(rbuf, pattern, no_regex=no_regex)
            if hit is not None:
                match, prematch, self.carry_buffer = hit
                break

            if self.elapsed(sttime) >= timeout:
                self.carry_buffer = rbuf
                return {"matched": 0, "string": (overflow or "") + rbuf}

            rem = self.remaining(sttime, timeout)
            read_res = self.do_read(max_size=buflen // 2, _timeout=rem)
            if read_res is None:
                continue

            read_len, chunk = read_res
            if len(rbuf) + read_len > buflen:
                remove_len = read_len - (buflen - len(rbuf))
                if overflow is not None:
                    overflow += rbuf[:remove_len]
                rbuf = rbuf[remove_len:]
            rbuf += chunk

        elapsed = self.elapsed(sttime)
        log.fctinfo(f"Matched output from SUT in {loops} loops & {elapsed} seconds: {match}")
        out = overflow or ""
        if exclude_match:
            return out + prematch
        return {"matched": 1, "string": out + prematch + match}

    def peak(self, *, buffer_size: int = SOCKET_READ_BUFFER_SIZE) -> str:
        """Read and return pending data without consuming from carry buffer."""
        buflen = buffer_size
        total_read = 0
        while True:
            res = self.do_read(max_size=buflen, _timeout=0)
            if res is None:
                break
            count, text = res
            self.carry_buffer += text
            total_read += count
            if count == 0 or total_read >= buflen:
                break
        log.fctinfo(f"Peaked {total_read + len(self.carry_buffer)} bytes")
        return self.carry_buffer

    @staticmethod
    def current_screen() -> int:
        """Return 0 as serial screen has no graphical screen."""
        return 0

    @staticmethod
    def request_screen_update(*_args: object, **_kwargs: object) -> None:
        """Screen updates are no-op for serial screens."""


class SshScreen(SerialScreen):
    """SSH transport screen wrapping an SSH connection and channel."""

    def __init__(
        self,
        args_or_connection: object = None,
        *,
        ssh_connection: object = None,
        ssh_channel: object = None,
        logfile: str | Path | None = None,
    ) -> None:
        """Create an SSH screen from connection and channel."""
        conn = ssh_connection
        chan = ssh_channel
        log_path = logfile
        if isinstance(args_or_connection, dict):
            conn = args_or_connection.get("ssh_connection", conn)
            chan = args_or_connection.get("ssh_channel", chan)
            log_path = args_or_connection.get("logfile", log_path)
        elif args_or_connection is not None and conn is None:
            conn = args_or_connection

        if conn is None:
            msg = "Missing parameter ssh_connection"
            raise ValueError(msg)
        if chan is None:
            msg = "Missing parameter ssh_channel"
            raise ValueError(msg)

        self.ssh_connection = conn
        self.ssh_channel = chan
        self.logfile = Path(log_path) if log_path else None
        self.loghandle: IO[str] | None = None
        if self.logfile:
            self.logfile.parent.mkdir(parents=True, exist_ok=True)
            self.loghandle = self.logfile.open("a", encoding="utf-8")

        super().__init__(fd_read=chan, fd_write=chan)

    def close(self) -> None:
        """Close logfile handle if open."""
        if self.loghandle is not None:
            self.loghandle.close()
            self.loghandle = None

    def _log_read_error(self, error_seen: set[object]) -> None:
        """Query connection error and log once per seen error code."""
        err_func = getattr(self.ssh_connection, "error", None)
        if not callable(err_func):
            return
        errcode, errstr = parse_ssh_error(err_func())
        if errcode not in error_seen:
            error_seen.add(errcode)
            log.diag(f"SSH read error: {errcode} {errstr}")

    def do_read(
        self,
        buffer_ref: list[str] | None = None,
        *,
        max_size: int = 2048,
        _timeout: float | None = None,
    ) -> tuple[int, str] | None:
        """Read data from non-blocking SSH channel."""
        blocking = getattr(self.ssh_channel, "blocking", None)
        if callable(blocking) and blocking():
            msg = "We expect to get a none blocking SSH channel"
            raise SshScreenError(msg)

        stime = self.thetime()
        error_seen: set[object] = {LIBSSH2_ERROR_EAGAIN}

        while _timeout is None or _timeout == 0 or self.elapsed(stime) < _timeout:
            read_res = self.ssh_channel.read(max_size)
            if read_res is not None:
                data = read_res if isinstance(read_res, str) else read_res.decode("utf-8", errors="replace")
                if self.loghandle:
                    self.loghandle.write(data)
                    self.loghandle.flush()
                if buffer_ref is not None:
                    buffer_ref[0] = data
                return len(data), data

            self._log_read_error(error_seen)
            if _timeout == 0:
                break
            time.sleep(0.25)

        return None

    def _handle_write_error(self, chunk: object) -> None:
        """Check SSH channel write error and sleep on EAGAIN."""
        if chunk is None:
            err_func = getattr(self.ssh_connection, "error", None)
            errcode, errstr = parse_ssh_error(err_func()) if callable(err_func) else (0, "")
            if errcode != LIBSSH2_ERROR_EAGAIN:
                msg = f"Lost SSH connection to SUT: {errcode} {errstr}"
                raise SshScreenError(msg)
            time.sleep(0.1)
        elif chunk != LIBSSH2_ERROR_EAGAIN:
            msg = f"Lost SSH connection to SUT: {chunk}"
            raise SshScreenError(msg)
        else:
            time.sleep(0.1)

    def type_string(self, nargs: dict[str, object]) -> None:
        """Send keystrokes or text over the SSH channel."""
        log.diag(f"type_string: {logged_type_string(nargs)}")
        text = str(nargs.get("text", ""))
        terminate_with = nargs.get("terminate_with", "")
        if terminate_with == "ETX":
            text += "\x03"

        written = 0
        stime = self.thetime()

        while written < len(text):
            elapsed = self.elapsed(stime)
            if elapsed > TYPE_STRING_TIMEOUT:
                msg = f"consoles::ssh_screen::type_string: Timed out after {elapsed} seconds."
                raise SshTimeoutError(msg)

            chunk = self.ssh_channel.write(text[written:])
            if chunk is None or (isinstance(chunk, int) and chunk < 0):
                self._handle_write_error(chunk)
            else:
                written += int(chunk)

        if terminate_with == "EOT":
            eof_fn = getattr(self.ssh_channel, "send_eof", None)
            if callable(eof_fn):
                eof_fn()
