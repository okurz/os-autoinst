# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Minimal RFB console used by the Python QEMU backend."""

from __future__ import annotations

import socket
import struct
import tempfile
import time
from pathlib import Path

from os_autoinst import core, log
from os_autoinst.console.base import Console

RFB_VERSION = b"RFB 003.008\n"
SECURITY_NONE = 1
SET_PIXEL_FORMAT = 0
SET_ENCODINGS = 2
FRAMEBUFFER_UPDATE_REQUEST = 3
KEY_EVENT = 4
RAW_ENCODING = 0
BYTES_PER_PIXEL = 4
DEFAULT_PORT = 5900
KEY_NAMES = {
    "ret": 0xFF0D,
    "return": 0xFF0D,
    "esc": 0xFF1B,
    "escape": 0xFF1B,
    "tab": 0xFF09,
    "spc": 0x20,
    "space": 0x20,
    "backspace": 0xFF08,
    "delete": 0xFFFF,
    "home": 0xFF50,
    "end": 0xFF57,
    "up": 0xFF52,
    "down": 0xFF54,
    "left": 0xFF51,
    "right": 0xFF53,
}
ERR_HANDSHAKE = "VNC handshake failed: "
ERR_SECURITY = "VNC security type not supported: "
SHIFTED_SYMBOLS = {
    "!": "1",
    "@": "2",
    "#": "3",
    "$": "4",
    "%": "5",
    "^": "6",
    "&": "7",
    "*": "8",
    "(": "9",
    ")": "0",
    "_": "-",
    "+": "=",
    "{": "[",
    "}": "]",
    "|": "\\",
    ":": ";",
    '"': "'",
    "<": ",",
    ">": ".",
    "?": "/",
    "~": "`",
}
SHIFT_KEYSYM = 0xFFE1
HMP_BASE = {
    ",": "comma",
    ".": "dot",
    "/": "slash",
    ";": "semicolon",
    "'": "apostrophe",
    "-": "minus",
    "=": "equal",
    "[": "bracket_left",
    "]": "bracket_right",
    "\\": "backslash",
    "`": "grave_accent",
}


def _hmp_key(key: str) -> str | None:
    result: str | None = None
    if key in {"\n", "\r"}:
        result = "ret"
    elif key == " ":
        result = "spc"
    elif key in KEY_NAMES:
        result = key
    elif len(key) == 1:
        if key.isupper():
            result = f"shift-{key.lower()}"
        elif key in SHIFTED_SYMBOLS:
            base = SHIFTED_SYMBOLS[key]
            result = "shift-" + HMP_BASE.get(base, base)
        else:
            result = HMP_BASE.get(key, key)
    return result


class VncConsole(Console):
    """RFB client that exposes screenshots and keyboard input to the backend."""

    def __init__(self, testapi_console: str, args: dict[str, object] | None = None, **kwargs: object) -> None:
        """Create a VNC console with host and port defaults from its arguments."""
        super().__init__(testapi_console, args, **kwargs)  # type: ignore[arg-type]
        self.sock: socket.socket | None = None
        self.width = 0
        self.height = 0

    def _read_exactly(self, count: int) -> bytes:
        if self.sock is None:
            raise RuntimeError(ERR_HANDSHAKE + "not connected")
        data = b""
        while len(data) < count:
            chunk = self.sock.recv(count - len(data))
            if not chunk:
                raise RuntimeError(ERR_HANDSHAKE + "connection closed")
            data += chunk
        return data

    def _security(self) -> None:
        self.sock.sendall(RFB_VERSION)  # type: ignore[union-attr]
        count = self._read_exactly(1)[0]
        types = self._read_exactly(count)
        if SECURITY_NONE not in types:
            raise RuntimeError(ERR_SECURITY + ",".join(str(value) for value in types))
        self.sock.sendall(bytes([SECURITY_NONE]))  # type: ignore[union-attr]
        result = struct.unpack("!I", self._read_exactly(4))[0]
        if result != 0:
            raise RuntimeError(ERR_HANDSHAKE + f"security result {result}")

    def _server_init(self) -> None:
        self.sock.sendall(b"\x01")  # type: ignore[union-attr]
        self.width, self.height = struct.unpack("!HH", self._read_exactly(4))
        self._read_exactly(16)
        name_length = struct.unpack("!I", self._read_exactly(4))[0]
        if name_length:
            self._read_exactly(name_length)
        pixel_format = struct.pack("!BBBBHHHBBBxxx", 32, 24, 0, 1, 255, 255, 255, 0, 8, 16)
        self.sock.sendall(struct.pack("!Bxxx", SET_PIXEL_FORMAT) + pixel_format)  # type: ignore[union-attr]
        self.sock.sendall(struct.pack("!BxH", SET_ENCODINGS, 1) + struct.pack("!i", RAW_ENCODING))  # type: ignore[union-attr]

    def activate(self) -> object:
        """Connect to the VNC server and negotiate the RFB session."""
        host = str(self.args.get("hostname") or "localhost")
        port = int(self.args.get("port") or DEFAULT_PORT)
        timeout = float(self.args.get("connect_timeout") or 3)
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(5)
        version = self._read_exactly(12)
        if not version.startswith(b"RFB "):
            raise RuntimeError(ERR_HANDSHAKE + version.decode(errors="replace"))
        self._security()
        self._server_init()
        return True

    def screen(self) -> object:
        """Return this console as the screen provider."""
        return self

    def _write_ppm(self, payloads: list[tuple[int, int, int, int, bytes]]) -> core.Image | None:
        rows: dict[int, bytearray] = {}
        for x, y, width, height, payload in payloads:
            for row in range(height):
                start = row * width * BYTES_PER_PIXEL
                pixels = payload[start : start + width * BYTES_PER_PIXEL]
                rgb = bytearray()
                for index in range(0, len(pixels), BYTES_PER_PIXEL):
                    rgb.extend(pixels[index : index + 3])
                target = rows.setdefault(y + row, bytearray(b" " * (self.width * 3)))
                target[x * 3 : (x + width) * 3] = rgb
        image = bytearray(f"P6\n{self.width} {self.height}\n255\n".encode())
        for row in range(self.height):
            image.extend(rows.get(row, bytearray(b" " * (self.width * 3))))
        with tempfile.NamedTemporaryFile(suffix=".ppm", delete=False) as handle:
            handle.write(image)
            path = Path(handle.name)
        try:
            return core.Image.read(path)
        finally:
            path.unlink(missing_ok=True)

    def request_screen_update(self, _args: dict[str, object] | None = None) -> None:
        """Keep the RFB session; the next current_screen call requests a full update."""

    def current_screen(self) -> core.Image | None:
        """Request a full framebuffer update and return it as an image."""
        if self.sock is None:
            self.activate()
        self.sock.sendall(  # type: ignore[union-attr]
            struct.pack("!BBHHHH", FRAMEBUFFER_UPDATE_REQUEST, 0, 0, 0, self.width, self.height)
        )
        message_type = self._read_exactly(1)[0]
        if message_type != 0:
            raise RuntimeError(ERR_HANDSHAKE + f"unexpected message {message_type}")
        self._read_exactly(1)
        rect_count = struct.unpack("!H", self._read_exactly(2))[0]
        payloads: list[tuple[int, int, int, int, bytes]] = []
        for _ in range(rect_count):
            header = self._read_exactly(12)
            x, y, width, height, encoding = struct.unpack("!HHHHi", header)
            if encoding != RAW_ENCODING:
                raise RuntimeError(ERR_HANDSHAKE + f"unexpected encoding {encoding}")
            payloads.append((x, y, width, height, self._read_exactly(width * height * BYTES_PER_PIXEL)))
        return self._write_ppm(payloads)

    def _send_key(self, keysym: int, down: int) -> None:
        if self.sock is None:
            return
        self.sock.sendall(struct.pack("!BBxxI", KEY_EVENT, down, keysym))

    def send_key(self, args: dict[str, object]) -> object:
        """Press and release one key named by the test API."""
        key = str(args.get("key") or "")
        hmp_key = _hmp_key(key)
        qmp = getattr(self.backend, "qmpsocket", None) if self.backend is not None else None
        needs_qmp = key in KEY_NAMES or key in SHIFTED_SYMBOLS or key.isupper() or key in {"\n", "\r"}
        if qmp is not None and hmp_key is not None and needs_qmp:
            try:
                repeats = 5 if key in {"ret", "return"} else 1
                for _ in range(repeats):
                    qmp.qmp_cmd("human-monitor-command", {"command-line": f"sendkey {hmp_key}"})  # type: ignore[attr-defined]
                    if repeats > 1:
                        time.sleep(0.2)
            except Exception as err:  # ruff: ignore[blind-except]
                log.fctwarn(f"QMP sendkey failed for {key}: {err}")
            else:
                return {}
        if key in KEY_NAMES:
            self._send_key(KEY_NAMES[key], 1)
            self._send_key(KEY_NAMES[key], 0)
            return {}
        if len(key) != 1:
            log.fctwarn(f"unknown VNC key {key}")
            return {}
        shifted = key.isupper() or key in SHIFTED_SYMBOLS
        keysym = ord(key.lower()) if key.isupper() else ord(SHIFTED_SYMBOLS.get(key, key))
        if shifted:
            self._send_key(SHIFT_KEYSYM, 1)
        self._send_key(keysym, 1)
        self._send_key(keysym, 0)
        if shifted:
            self._send_key(SHIFT_KEYSYM, 0)
        return {}

    def type_string(self, args: dict[str, object]) -> object:
        """Type every character of a string using RFB key events."""
        text = str(args.get("text") or "")
        for char in text:
            self.send_key({"key": "\n" if char == "\n" else char})
            time.sleep(0.02)
        return {}

    def type_password(self, args: dict[str, object]) -> object:
        """Type a password without logging it."""
        return self.type_string({"text": str(args.get("text") or "")})

    def hold_key(self, args: dict[str, object]) -> object:
        """Press a key without releasing it."""
        keysym = KEY_NAMES.get(str(args.get("key") or ""), ord(str(args.get("key") or " ")[0]))
        self._send_key(keysym, 1)
        return {}

    def release_key(self, args: dict[str, object]) -> object:
        """Release a key previously pressed."""
        keysym = KEY_NAMES.get(str(args.get("key") or ""), ord(str(args.get("key") or " ")[0]))
        self._send_key(keysym, 0)
        return {}

    def disable(self) -> None:
        """Close the RFB connection."""
        if self.sock is not None:
            self.sock.close()
            self.sock = None
