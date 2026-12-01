# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

# ruff: file-ignore[private-member-access, unused-method-argument, undocumented-public-class, undocumented-public-method, undocumented-public-function, undocumented-public-init, no-self-use, import-private-name, boolean-type-hint-positional-argument, shared-clock-mock, float-equality-comparison]
from __future__ import annotations

import struct
import time
import zlib
from pathlib import Path

import os_autoinst.backend as backend_package
import pytest
from os_autoinst.console import vnc as vnc_module
from os_autoinst.console import vnc_input as vnc_input_module
from os_autoinst.console import vnc_socket as vnc_socket_module
from os_autoinst.console.vnc import (
    VNC,
    VNCProtocolError,
    VNCSetupError,
    _native,
    des_encrypt,
)
from os_autoinst.console.vnc_constants import (
    IKVM_ENC_AST2100,
    IKVM_ENC_RGB555,
    MSG_BELL,
    MSG_COLOUR_MAP,
    MSG_CUT_TEXT,
    MSG_FRAMEBUFFER_UPDATE,
    MSG_IKVM_FRONT_GROUND,
    MSG_IKVM_KEEP_ALIVE,
    MSG_IKVM_MOUSE_INFO,
    MSG_IKVM_SESSION,
    MSG_IKVM_VIDEO_INFO,
    MSG_IKVM_VIEWER_LANG,
)

DATA = Path(__file__).parent / "data"


class FakeSocket:
    def __init__(self, chunks: list[bytes] | None = None):
        self.chunks = list(chunks or [])
        self.sent = bytearray()
        self.blocking = True
        self.closed = False
        self.timeout: float | None = None
        self.sockopts: list[tuple[int, int, int]] = []

    def recv(self, size: int) -> bytes:
        if not self.chunks:
            raise BlockingIOError
        chunk = self.chunks[0]
        if len(chunk) > size:
            self.chunks[0] = chunk[size:]
            return chunk[:size]
        return self.chunks.pop(0)

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)

    def setblocking(self, value: bool) -> None:
        self.blocking = value

    def settimeout(self, value: float) -> None:
        self.timeout = value

    def setsockopt(self, level: int, option: int, value: int) -> None:
        self.sockopts.append((level, option, value))

    def close(self) -> None:
        self.closed = True

    def fileno(self) -> int:
        return -1 if self.closed else 1


def make_vnc(*chunks: bytes, variables: dict[str, object] | None = None, **attributes: object) -> VNC:
    client = VNC(attributes, variables=variables)
    client.socket = FakeSocket(list(chunks))
    return client


def server_init(
    width: int = 1024,
    height: int = 512,
    bpp: int = 32,
    depth: int = 32,
    big_endian: int = 0,
    true_colour: int = 1,
    red_max: int = 255,
    green_max: int = 255,
    blue_max: int = 255,
    red_shift: int = 16,
    green_shift: int = 8,
    blue_shift: int = 0,
    name: bytes = b"",
) -> bytes:
    return (
        struct.pack(
            ">HHBBBBHHHBBB3xI",
            width,
            height,
            bpp,
            depth,
            big_endian,
            true_colour,
            red_max,
            green_max,
            blue_max,
            red_shift,
            green_shift,
            blue_shift,
            len(name),
        )
        + name
    )


def update_message(*rectangles: bytes) -> bytes:
    return b"\x00\x00" + struct.pack(">H", len(rectangles)) + b"".join(rectangles)


def rectangle(x: int, y: int, width: int, height: int, encoding: int) -> bytes:
    return struct.pack(">HHHHi", x, y, width, height, encoding)


def test_package_import_order_is_circular_safe():
    assert backend_package.Backend is not None


def test_vnc_defaults_and_arguments():
    defaults = VNC()
    assert defaults.hostname is None
    assert defaults.width is None
    assert defaults.check_vnc_stalls == 1
    assert defaults.screen_on == 1
    configured = VNC({"hostname": "example", "port": 5901, "jpeg": 1}, variables={"VNC_TIMEOUT_LOCAL": 1})
    assert configured.hostname == "example"
    assert configured.port == 5901
    assert configured.jpeg == 1
    assert configured.variables["VNC_TIMEOUT_LOCAL"] == 1


def test_des_encrypt_matches_the_perl_oracle():
    key = bytes(int(f"{byte:08b}"[::-1], 2) for byte in b"supersecret"[:8])
    assert des_encrypt(bytes(16), key).hex() == "80d03992b0db449580d03992b0db4495"


def test_handshake_protocol_version():
    client = make_vnc(b"RFB 003.006\n")
    client._handshake_protocol_version()
    assert client._rfb_version == "003.006"
    assert bytes(client.socket.sent) == b"RFB 003.006\n"

    client = make_vnc(b"RFB 003.106\n")
    client._handshake_protocol_version()
    assert client._rfb_version == "003.008"
    assert bytes(client.socket.sent) == b"RFB 003.008\n"

    with pytest.raises(RuntimeError, match="Malformed RFB protocol"):
        make_vnc(b"REB 003.006\n")._handshake_protocol_version()
    with pytest.raises(RuntimeError, match=r"earlier than v3\.3"):
        make_vnc(b"RFB 003.002\n")._handshake_protocol_version()


def test_handshake_security_des_and_result():
    client = make_vnc(
        struct.pack("B", 1),
        struct.pack("B", 2),
        bytes(16),
        struct.pack(">I", 0),
        password="supersecret",
    )
    client._rfb_version = "003.007"
    client._handshake_security()
    assert bytes(client.socket.sent) == struct.pack("B", 2) + bytes.fromhex("80d03992b0db449580d03992b0db4495")

    client = make_vnc(struct.pack("B", 1), struct.pack("B", 2), bytes(16), struct.pack(">I", 1), password="abc")
    client._rfb_version = "003.007"
    with pytest.raises(RuntimeError, match="login failed"):
        client._handshake_security()


def test_handshake_security_rejects_empty_types_and_unknown_type():
    client = make_vnc(struct.pack("B", 0))
    client._rfb_version = "003.007"
    with pytest.raises(RuntimeError, match="Error authenticating"):
        client._handshake_security()

    client = make_vnc(struct.pack("B", 1), struct.pack("B", 30))
    client._rfb_version = "003.007"
    client.username = "user"
    with pytest.raises(RuntimeError, match="wants security"):
        client._handshake_security()


def test_handshake_security_rfb33_and_connection_result():
    client = make_vnc(struct.pack(">I", 1))
    client._rfb_version = "003.006"
    client._handshake_security()
    assert bytes(client.socket.sent) == b""

    client = make_vnc(struct.pack(">I", 1))
    client._rfb_version = "003.006"
    client.socket.close()
    with pytest.raises(RuntimeError, match="login failed"):
        client._handshake_security()

    client = make_vnc(struct.pack("B", 1), struct.pack("B", 1), struct.pack(">I", 1))
    client._rfb_version = "003.008"
    with pytest.raises(RuntimeError, match="login failed"):
        client._handshake_security()


def test_handshake_security_ikvm():
    client = make_vnc(
        struct.pack("B", 1),
        struct.pack("B", 16),
        struct.pack(">I", 0x1000001),
        bytes(20),
        struct.pack(">I", 0),
        username="nobody",
        password="supersecret",
    )
    client._rfb_version = "003.007"
    client.ikvm = 1
    client._handshake_security()
    assert client.old_ikvm == 1
    assert bytes(client.socket.sent) == (
        struct.pack("B", 16) + struct.pack("24s", b"nobody") + struct.pack("24s", b"supersecret")
    )

    client = make_vnc(
        struct.pack("B", 1),
        struct.pack("B", 16),
        struct.pack(">I", 0),
        bytes(20),
        struct.pack(">I", 0x01000000),
        username="nobody",
        password="secret",
    )
    client._rfb_version = "003.007"
    client.ikvm = 1
    with pytest.raises(RuntimeError, match="Failed to login"):
        client._handshake_security()


def test_server_initialization_negotiates_pixel_format_and_encodings():
    client = make_vnc(server_init())
    client._server_initialization()
    assert (client.depth, client._bpp, client.width, client.height) == (32, 32, 1024, 512)
    assert client._pixinfo == {
        "red_max": 255,
        "green_max": 255,
        "blue_max": 255,
        "red_shift": 16,
        "green_shift": 8,
        "blue_shift": 0,
    }
    assert bytes(client.socket.sent).startswith(struct.pack(">BBBB", 0, 0, 0, 0))
    assert struct.pack(">BBH", 2, 0, 6) in bytes(client.socket.sent)


def test_server_initialization_honours_client_depth_and_name():
    client = make_vnc(server_init(depth=32, name=b"hello"))
    client.depth = 16
    client._server_initialization()
    assert client._pixinfo == {
        "red_max": 31,
        "green_max": 31,
        "blue_max": 31,
        "red_shift": 10,
        "green_shift": 5,
        "blue_shift": 0,
    }
    assert client.name == "hello"
    assert client.depth == 16


def test_server_initialization_dell_and_jpeg_encoding_lists():
    client = make_vnc(server_init(depth=16, bpp=16))
    client.depth = 16
    client.dell = 1
    client._server_initialization()
    sent = bytes(client.socket.sent)
    header = struct.pack(">BBH", 2, 0, 5)
    assert header in sent
    assert struct.pack(">i", 16) not in sent[sent.index(header) + len(header) :]

    client = make_vnc(server_init(depth=16, bpp=16))
    client.depth = 16
    client.jpeg = 1
    client._server_initialization()
    sent = bytes(client.socket.sent)
    header = struct.pack(">BBH", 2, 0, 8)
    assert header in sent
    encodings = sent[sent.index(header) + len(header) :]
    assert struct.pack(">i", 7) in encodings
    assert struct.pack(">i", -24) in encodings


def test_server_initialization_rejects_unsupported_formats():
    with pytest.raises(RuntimeError, match="Unsupported depth 12"):
        make_vnc(server_init(depth=12))._server_initialization()
    with pytest.raises(RuntimeError, match="Unsupported bits-per-pixel"):
        make_vnc(server_init(bpp=16))._server_initialization()
    with pytest.raises(RuntimeError, match="Unsupported true colour flag"):
        make_vnc(server_init(depth=8, bpp=8, true_colour=1))._server_initialization()


def test_server_initialization_ikvm():
    client = make_vnc(server_init(), struct.pack(">4xIBBBB", 1, 2, 3, 4, 5))
    client.ikvm = 1
    client._server_initialization()
    assert client.vncinfo is None
    assert bytes(client.socket.sent) == b""

    client = make_vnc(server_init(), struct.pack(">4xIBBBB", 1, 2, 0, 4, 5))
    client.ikvm = 1
    with pytest.raises(RuntimeError, match="Can't use keyboard and mouse"):
        client._server_initialization()


def test_key_mapping_and_event_encoding(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(vnc_input_module.time, "sleep", lambda _delay: None)
    client = make_vnc()
    client.map_and_send_key("a", None, 0.001)
    client.init_x11_keymap()
    client.map_and_send_key("a", 1, 0.001)
    client.map_and_send_key("a", 0, 0.001)
    client.map_and_send_key("@", None, 0.001)
    assert bytes(client.socket.sent) == (
        struct.pack(">BBHI", 4, 1, 0, ord("a"))
        + struct.pack(">BBHI", 4, 0, 0, ord("a"))
        + struct.pack(">BBHI", 4, 1, 0, ord("a"))
        + struct.pack(">BBHI", 4, 0, 0, ord("a"))
        + struct.pack(">BBHI", 4, 1, 0, 0xFFE1)
        + struct.pack(">BBHI", 4, 1, 0, ord("@"))
        + struct.pack(">BBHI", 4, 0, 0, ord("@"))
        + struct.pack(">BBHI", 4, 0, 0, 0xFFE1)
    )

    client = make_vnc()
    client.ikvm = 1
    client.map_and_send_key("a", 1, 0.001)
    client.map_and_send_key("A", None, 0.001)
    client.map_and_send_key("f1", 1, 0.001)
    assert bytes(client.socket.sent) == (
        struct.pack(">BxBHI9x", 4, 2, 0, 0x04)
        + struct.pack(">BxBHI9x", 4, 1, 0, 0xE1)
        + struct.pack(">BxBHI9x", 4, 1, 0, 0x04)
        + struct.pack(">BxBHI9x", 4, 0, 0, 0x04)
        + struct.pack(">BxBHI9x", 4, 0, 0, 0xE1)
        + struct.pack(">BxBHI9x", 4, 2, 0, 0x3A)
    )
    with pytest.raises(RuntimeError, match="need delay"):
        client.map_and_send_key("a", 1, 0)
    with pytest.raises(RuntimeError, match="No map for"):
        client.map_and_send_key("\u00e4", 1, 0.001)


def test_keymap_builders_reject_invalid_shift_keys(monkeypatch: pytest.MonkeyPatch):
    client = make_vnc()
    client.init_x11_keymap()
    assert client.keymap
    client.init_x11_keymap()
    client = make_vnc()
    client.init_ikvm_keymap()
    assert client.keymap
    client.init_ikvm_keymap()

    monkeypatch.setattr(vnc_input_module, "SHIFT_KEYS", {"\x01": "missing"})
    with pytest.raises(RuntimeError, match="No map for"):
        make_vnc().init_x11_keymap()
    with pytest.raises(RuntimeError, match="No map for"):
        make_vnc().init_ikvm_keymap()


def test_key_event_and_pointer_encoding():
    client = make_vnc()
    client.send_key_event_down(0x61)
    client.send_key_event_up(0x61)
    client.ikvm = 1
    client.send_key_event_down(0x61)
    assert bytes(client.socket.sent) == (
        struct.pack(">BBHI", 4, 1, 0, 0x61)
        + struct.pack(">BBHI", 4, 0, 0, 0x61)
        + struct.pack(">BxBHI9x", 4, 1, 0, 0x61)
    )

    client = make_vnc()
    client.mouse_move_to(2, 3)
    client.mouse_click(5, 7)
    client.mouse_right_click(11, 13)
    client.ikvm = 1
    client.mouse_move_to(2, 3)
    assert bytes(client.socket.sent) == (
        struct.pack(">BBHH", 5, 0, 2, 3)
        + struct.pack(">BBHH", 5, 1, 5, 7)
        + struct.pack(">BBHH", 5, 0, 5, 7)
        + struct.pack(">BBHH", 5, 4, 11, 13)
        + struct.pack(">BBHH", 5, 0, 11, 13)
        + struct.pack(">BxBHH11x", 5, 0, 2, 3)
    )


def test_send_update_requests_force_and_stall(monkeypatch: pytest.MonkeyPatch):
    client = make_vnc(width=1024, height=512)
    client.send_update_request()
    assert bytes(client.socket.sent) == struct.pack(">BBHHHH", 3, 0, 0, 0, 1024, 512)

    client = make_vnc(width=1024, height=512)
    client._framebuffer = object()
    client._last_update_received = time.time() - 3
    client.send_update_request()
    assert bytes(client.socket.sent) == (
        struct.pack(">BBHHHH", 3, 0, 0, 0, 16, 16) + struct.pack(">BBHHHH", 3, 1, 0, 0, 1024, 512)
    )
    assert client._vnc_stalled == 1

    client = make_vnc(width=1024, height=512)
    client.send_update_request(0)
    assert bytes(client.socket.sent) == struct.pack(">BBHHHH", 3, 0, 0, 0, 1024, 512)

    client = make_vnc()
    client._framebuffer = object()
    client._vnc_stalled = 1
    client._last_update_received = time.time() - 100
    logged_in = []
    monkeypatch.setattr(client, "login", lambda: logged_in.append(True))
    old_socket = client.socket
    client.send_update_request()
    assert logged_in == [True]
    assert old_socket.closed
    assert client._last_update_received == 0.0

    client = make_vnc()
    assert client.send_forced_update_request() is True
    assert client._last_update_requested > 0


def test_update_framebuffer_drains_and_recovers(monkeypatch: pytest.MonkeyPatch):
    client = make_vnc()
    assert client.update_framebuffer() is False

    client = make_vnc(bytes([MSG_BELL]))
    assert client.update_framebuffer() is False

    client = make_vnc(update_message(rectangle(0, 0, 0, 0, -224)))
    assert client.update_framebuffer() is True

    client = make_vnc()
    monkeypatch.setattr(client, "_receive_message", lambda: (_ for _ in ()).throw(VNCProtocolError("bad")))
    monkeypatch.setattr(client, "login", lambda: None)
    assert client.update_framebuffer() is False

    client = make_vnc()
    monkeypatch.setattr(client, "_receive_message", lambda: (_ for _ in ()).throw(RuntimeError("other")))
    with pytest.raises(RuntimeError, match="other"):
        client.update_framebuffer()


def test_receive_message_dispatch_and_errors():
    payloads = {
        MSG_FRAMEBUFFER_UPDATE: update_message(),
        MSG_COLOUR_MAP: struct.pack(">BHH", 0, 0, 0),
        MSG_BELL: b"",
        MSG_CUT_TEXT: struct.pack(">xxxI", 0),
        MSG_IKVM_SESSION: struct.pack(">II256s", 1, 2, b"x"),
        MSG_IKVM_FRONT_GROUND: bytes(20),
        MSG_IKVM_KEEP_ALIVE: bytes(1),
        MSG_IKVM_VIDEO_INFO: bytes(4),
        MSG_IKVM_MOUSE_INFO: bytes(3),
        MSG_IKVM_VIEWER_LANG: bytes(8),
    }
    for message_type, payload in payloads.items():
        client = make_vnc(bytes([message_type]), payload)
        assert client._receive_message() == message_type
        assert client.socket.blocking is True

    client = make_vnc(bytes([MSG_IKVM_MOUSE_INFO]), bytes(2))
    client.old_ikvm = 1
    assert client._receive_message() == MSG_IKVM_MOUSE_INFO

    with pytest.raises(RuntimeError, match="unsupported message type"):
        make_vnc(bytes([0x55]))._receive_message()
    with pytest.raises(RuntimeError, match="socket closed: 0"):
        make_vnc(b"")._receive_message()
    with pytest.raises(RuntimeError, match="socket does not exist"):
        VNC()._receive_message()
    assert make_vnc()._receive_message() is None


def test_receive_raw_update_writes_the_framebuffer():
    client = make_vnc(
        update_message(rectangle(1, 1, 1, 1, 0))[1:],
        bytes([31, 37, 41, 0]),
        width=4,
        height=4,
        _bpp=32,
        _true_colour=1,
        _do_endian_conversion=0,
    )
    client.vncinfo = _native().vncinfo(
        conversion=False,
        true_colour=True,
        bpp=4,
        pix={"red_max": 255, "green_max": 255, "blue_max": 255, "red_shift": 0, "green_shift": 8, "blue_shift": 16},
    )
    assert client._receive_update() == 1
    assert client._framebuffer is not None
    assert (client._framebuffer.width, client._framebuffer.height) == (4, 4)


def test_receive_update_pseudo_encodings_and_delegation(monkeypatch: pytest.MonkeyPatch):
    client = make_vnc()
    assert client._apply_rectangle(-223, (2, 2, 8, 6), None) is not None
    assert (client.width, client.height) == (8, 6)
    assert client._apply_rectangle(-257, (1, 2, 3, 4), client._framebuffer) is not None
    assert client.absolute == 1
    client.socket.chunks.append(bytes([7]))
    assert client._apply_rectangle(-261, (0, 0, 1, 1), client._framebuffer) is not None
    assert client._apply_rectangle(-224, (0, 0, 0, 0), client._framebuffer) is client._framebuffer
    with pytest.raises(RuntimeError, match="unsupported update encoding -225"):
        client._apply_rectangle(-225, (0, 0, 0, 0), client._framebuffer)

    calls: list[object] = []
    monkeypatch.setattr(client, "_receive_tight_encoding", lambda rect: calls.append(("tight", rect)))
    monkeypatch.setattr(client, "_receive_zrle_encoding", lambda rect: calls.append(("zrle", rect)))
    monkeypatch.setattr(client, "_receive_ikvm_encoding", lambda encoding, rect: calls.append((encoding, rect)))
    client._apply_rectangle(7, (1, 2, 3, 4), None)
    client._apply_rectangle(16, (1, 2, 3, 4), None)
    client.ikvm = 1
    client._apply_rectangle(89, (1, 2, 3, 4), None)
    assert calls == [("tight", (1, 2, 3, 4)), ("zrle", (1, 2, 3, 4)), (89, (1, 2, 3, 4))]

    client = make_vnc(update_message(rectangle(0, 0, 0, 0, 0), rectangle(0, 0, 0, 0, -224))[1:])
    assert client._receive_update() == 2


def test_receive_zrle_success_and_errors():
    colour = bytes([0x11, 0x22, 0x33])
    stream = zlib.compress(bytes([1]) + colour)
    client = make_vnc(struct.pack(">I", len(stream)), stream, width=2, height=2, _bpp=32, _true_colour=1)
    client._framebuffer = _native().new_image(2, 2)
    client.vncinfo = _native().vncinfo(
        conversion=False,
        true_colour=True,
        bpp=4,
        pix={"red_max": 255, "green_max": 255, "blue_max": 255, "red_shift": 16, "green_shift": 8, "blue_shift": 0},
    )
    client._receive_zrle_encoding((0, 0, 2, 2))
    assert client._inflater_total > 0

    client = make_vnc(struct.pack(">I", 3), b"bad")
    client._framebuffer = _native().new_image(2, 2)
    with pytest.raises(VNCProtocolError, match="inflation failed"):
        client._receive_zrle_encoding((0, 0, 2, 2))

    stream = zlib.compress(bytes([1]) + colour + b"\x00")
    client = make_vnc(struct.pack(">I", len(stream)), stream)
    client._framebuffer = _native().new_image(2, 2)
    client.vncinfo = _native().vncinfo(
        conversion=False,
        true_colour=True,
        bpp=4,
        pix={"red_max": 255, "green_max": 255, "blue_max": 255, "red_shift": 16, "green_shift": 8, "blue_shift": 0},
    )
    with pytest.raises(VNCProtocolError, match="not read enough data"):
        client._receive_zrle_encoding((0, 0, 2, 2))


def test_receive_tight_fill_and_errors():
    client = make_vnc(struct.pack("B", 0x80), bytes([31, 37, 41]), _bpp=32, _true_colour=1, depth=24)
    client._framebuffer = _native().new_image(4, 4)
    client.vncinfo = _native().vncinfo(
        conversion=False,
        true_colour=True,
        bpp=4,
        pix={"red_max": 255, "green_max": 255, "blue_max": 255, "red_shift": 16, "green_shift": 8, "blue_shift": 0},
    )
    client._receive_tight_encoding((0, 0, 2, 2))

    client = make_vnc(struct.pack("B", 0x80), bytes([31, 37]), _bpp=16, _true_colour=0, depth=16)
    client._framebuffer = _native().new_image(4, 4)
    client.vncinfo = _native().vncinfo(
        conversion=False,
        true_colour=False,
        bpp=2,
        pix={"red_max": 31, "green_max": 31, "blue_max": 31, "red_shift": 10, "green_shift": 5, "blue_shift": 0},
    )
    client._receive_tight_encoding((0, 0, 2, 2))

    with pytest.raises(RuntimeError, match="Unsupported compression"):
        make_vnc(struct.pack("B", 0x70))._receive_tight_encoding((0, 0, 1, 1))


def test_receive_tight_jpeg_paths(tmp_path: Path):
    jpeg = (DATA / "frame1.jpeg").read_bytes()
    encoded_length = bytes([(len(jpeg) & 0x7F) | 0x80, ((len(jpeg) >> 7) & 0x7F) | 0x80, len(jpeg) >> 14])
    client = make_vnc(struct.pack("B", 0x90), encoded_length, jpeg)
    client._framebuffer = _native().new_image(1024, 768)
    client._receive_tight_encoding((0, 0, 1024, 768))
    assert client._framebuffer is not None

    short_path = tmp_path / "short.png"
    assert _native().new_image(2, 2).write(short_path)
    short_png = short_path.read_bytes()
    client = make_vnc(
        struct.pack("B", 0x90), bytes([(len(short_png) & 0x7F) | 0x80, (len(short_png) >> 7) & 0x7F]), short_png
    )
    client._framebuffer = _native().new_image(2, 2)
    client._receive_tight_encoding((0, 0, 2, 2))

    client = make_vnc(struct.pack("B", 0x90), bytes([3]), b"bad")
    client._framebuffer = _native().new_image(4, 4)
    with pytest.raises(VNCProtocolError, match="Invalid width/height"):
        client._receive_tight_encoding((0, 0, 4, 4))

    client = make_vnc(
        struct.pack("B", 0x90), bytes([(len(short_png) & 0x7F) | 0x80, (len(short_png) >> 7) & 0x7F]), short_png
    )
    client._framebuffer = _native().new_image(3, 3)
    with pytest.raises(VNCProtocolError, match="Invalid width/height"):
        client._receive_tight_encoding((0, 0, 3, 3))


def test_receive_ikvm_encodings():
    client = make_vnc(
        struct.pack(">II", 0, 8),
        bytes(8),
        width=2,
        height=2,
        _bpp=16,
        _true_colour=0,
        depth=16,
    )
    client._framebuffer = _native().new_image(2, 2)
    client._receive_ikvm_encoding(IKVM_ENC_RGB555, (0, 0, 2, 2))
    assert client.screen_on == 1

    client = make_vnc(struct.pack(">II", 0, 0), width=2, height=2)
    client._receive_ikvm_encoding(IKVM_ENC_RGB555, (0, 0, 2, 2))

    client = make_vnc(
        struct.pack(">II", 0, 9),
        struct.pack(">BxII", 0, 2, 1),
        struct.pack(">HHBB", 0, 0, 0, 0),
        bytes(512),
        struct.pack(">HHBB", 0, 0, 0, 1),
        bytes(512),
        width=2,
        height=2,
    )
    client._framebuffer = _native().new_image(2, 2)
    client._receive_ikvm_encoding(0, (0, 0, 2, 2))

    client = make_vnc(
        struct.pack(">II", 0, 4),
        struct.pack(">BBH", 10, 11, 444),
        width=2,
        height=2,
    )
    client._framebuffer = _native().new_image(2, 2)
    client._receive_ikvm_encoding(IKVM_ENC_AST2100, (0, 0, 2, 2))

    client = make_vnc(struct.pack(">II", 0, 0), width=2, height=2)
    client._receive_ikvm_encoding(IKVM_ENC_AST2100, (0, 0, 2, 2))

    client = make_vnc(struct.pack(">II", 0, 4), struct.pack(">BBH", 11, 11, 444), width=2, height=2)
    client._framebuffer = _native().new_image(2, 2)
    client._receive_ikvm_encoding(IKVM_ENC_AST2100, (0, 0, 2, 2))

    client = make_vnc(struct.pack(">II", 0, 4), width=2, height=2)
    client.old_ikvm = 1
    with pytest.raises(RuntimeError, match="we guessed wrong"):
        client._receive_ikvm_encoding(IKVM_ENC_AST2100, (0, 0, 2, 2))

    with pytest.raises(RuntimeError, match="unsupported encoding 88"):
        make_vnc(struct.pack(">II", 0, 0))._receive_ikvm_encoding(88, (0, 0, 1, 1))


def test_receive_ikvm_screen_off_and_resize():
    client = make_vnc(struct.pack(">II", 0, 0), width=4, height=4)
    client._framebuffer = _native().new_image(4, 4)
    client._receive_ikvm_encoding(IKVM_ENC_RGB555, (0, 0, 65535, 4))
    assert client.screen_on == 0
    assert client._framebuffer is None

    client = make_vnc(struct.pack(">II", 0, 0), width=4, height=4)
    client._framebuffer = _native().new_image(4, 4)
    client._receive_ikvm_encoding(IKVM_ENC_RGB555, (0, 0, 2, 2))
    assert (client.width, client.height) == (2, 2)


def test_receive_simple_messages_and_colour_map():
    client = make_vnc(struct.pack(">BHH", 0, 0, 1), struct.pack(">HHH", 51 * 256, 53 * 256, 57 * 256))
    client.vncinfo = _native().vncinfo(
        conversion=False,
        true_colour=False,
        bpp=1,
        pix={"red_max": 0, "green_max": 0, "blue_max": 0, "red_shift": 0, "green_shift": 0, "blue_shift": 0},
    )
    assert client._receive_colour_map() == 1
    assert _native().get_colour(client.vncinfo, 0) == (57, 53, 51)
    assert client._receive_bell() == 1

    client = make_vnc(struct.pack(">xxxI", 1), b"x")
    assert client._receive_cut_text() == 1

    client = make_vnc(struct.pack(">II256s", 1, 2, b"3"))
    assert client._receive_ikvm_session() == 1


def test_read_socket_and_discard_helpers():
    client = make_vnc(b"")
    data = bytearray(4)
    assert client._read_socket(client.socket, data, 4, 0) == 0

    client = make_vnc(bytes(3))
    assert client._read_socket(client.socket, data, 3, 1) == 3
    assert data[1:4] == bytes(3)

    client = make_vnc(bytes(2))
    client._discard_ikvm_message(0x16, 2)
    assert client.socket.chunks == []


def test_login_success_and_timeouts(monkeypatch: pytest.MonkeyPatch):
    created: list[tuple[tuple[str, int], float]] = []

    def create_connection(address: tuple[str, int], *, timeout: float) -> FakeSocket:
        created.append((address, timeout))
        return FakeSocket()

    monkeypatch.setattr(vnc_socket_module.socket, "create_connection", create_connection)
    monkeypatch.setattr(vnc_module.VNC, "_handshake_protocol_version", lambda _self: None)
    monkeypatch.setattr(vnc_module.VNC, "_handshake_security", lambda _self: None)
    monkeypatch.setattr(vnc_module.VNC, "_client_initialization", lambda _self: None)
    monkeypatch.setattr(vnc_module.VNC, "_server_initialization", lambda _self: None)

    client = VNC({"hostname": "localhost", "port": 5901}, variables={"VNC_TIMEOUT_LOCAL": 5})
    client.login()
    assert created[0] == (("localhost", 5901), 5.0)
    assert client.socket.timeout == 5.0
    assert client.socket.sockopts

    client = VNC({"hostname": "remote", "port": 5902}, variables={"VNC_TIMEOUT_REMOTE": 7})
    client.login()
    assert created[1] == (("remote", 5902), 7.0)

    client = VNC({"hostname": "localhost"}, variables={"VNC_TIMEOUT_LOCAL": 1})
    client.login(connect_timeout=1, timeout=2)
    assert created[2] == (("localhost", 5900), 2.0)


def test_login_retries_warns_and_times_out(monkeypatch: pytest.MonkeyPatch):
    clock = iter([0, 0, 0, 0, 0, 0])
    monkeypatch.setattr(vnc_socket_module.time, "time", lambda: next(clock))
    monkeypatch.setattr(vnc_input_module.time, "sleep", lambda _delay: None)
    attempts = 0

    def eventually_connect(_address: tuple[str, int], *, timeout: float) -> FakeSocket:
        nonlocal attempts
        attempts += 1
        if attempts < 4:
            raise OSError("refused")
        return FakeSocket()

    monkeypatch.setattr(vnc_socket_module.socket, "create_connection", eventually_connect)
    for name in (
        "_handshake_protocol_version",
        "_handshake_security",
        "_client_initialization",
        "_server_initialization",
    ):
        monkeypatch.setattr(vnc_module.VNC, name, lambda _self: None)
    VNC({"hostname": "localhost"}).login(connect_timeout=100)
    assert attempts == 4

    clock = iter([0, 0, 100])
    monkeypatch.setattr(vnc_socket_module.time, "time", lambda: next(clock))
    monkeypatch.setattr(
        vnc_socket_module.socket, "create_connection", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("down"))
    )
    with pytest.raises(VNCSetupError, match="Error connecting"):
        VNC({"hostname": "localhost"}).login(connect_timeout=50)


def test_login_settimeout_warning_and_handshake_failure(monkeypatch: pytest.MonkeyPatch):
    sock = FakeSocket()

    def failing_timeout(_timeout: float) -> None:
        raise OSError("timeout unsupported")

    sock.settimeout = failing_timeout  # type: ignore[method-assign]
    monkeypatch.setattr(vnc_socket_module.socket, "create_connection", lambda *_args, **_kwargs: sock)
    for name in (
        "_handshake_protocol_version",
        "_handshake_security",
        "_client_initialization",
        "_server_initialization",
    ):
        monkeypatch.setattr(vnc_module.VNC, name, lambda _self: None)
    VNC({"hostname": "localhost"}).login()

    sock = FakeSocket()
    monkeypatch.setattr(vnc_socket_module.socket, "create_connection", lambda *_args, **_kwargs: sock)
    monkeypatch.setattr(
        vnc_module.VNC, "_handshake_protocol_version", lambda _self: (_ for _ in ()).throw(RuntimeError("bad"))
    )
    client = VNC({"hostname": "localhost"})
    with pytest.raises(RuntimeError, match="bad"):
        client.login()
    assert client.socket is None


def test_read_exact_reports_short_reads():
    client = make_vnc(b"a", b"")
    with pytest.raises(VNCProtocolError, match="unexpected end of data"):
        client._read_exact(2)


def test_client_initialization_shares_only_without_ikvm():
    client = make_vnc()
    client._client_initialization()
    client.ikvm = 1
    client._client_initialization()
    assert bytes(client.socket.sent) == struct.pack("B", 1) + struct.pack("B", 0)


def test_handshake_security_rfb33_des_without_type_byte():
    client = make_vnc(struct.pack(">I", 2), bytes(16), struct.pack(">I", 0), password="abc")
    client._rfb_version = "003.006"
    client._handshake_security()
    assert bytes(client.socket.sent) == des_encrypt(
        bytes(16), bytes(int(f"{byte:08b}"[::-1], 2) for byte in b"abc" + b"\0" * 5)
    )


def test_send_update_request_without_stall_forces_normal_incremental():
    client = make_vnc(width=10, height=20)
    client._framebuffer = object()
    client._last_update_received = time.time()
    client.send_update_request()
    assert bytes(client.socket.sent) == struct.pack(">BBHHHH", 3, 1, 0, 0, 10, 20)


def test_receive_update_skips_empty_positive_rectangles():
    client = make_vnc(update_message(rectangle(0, 0, 0, 0, 7))[1:])
    assert client._receive_update() == 1
    assert bytes(client.socket.sent) == b""


def test_receive_ikvm_rgb555_skips_surplus_bytes_and_raw_clamps():
    client = make_vnc(
        struct.pack(">II", 0, 9),
        b"\x01" + bytes(8),
        width=2,
        height=2,
        _bpp=16,
        _true_colour=0,
        depth=16,
    )
    client._framebuffer = _native().new_image(2, 2)
    client._receive_ikvm_encoding(IKVM_ENC_RGB555, (0, 0, 2, 2))

    client = make_vnc(
        struct.pack(">II", 0, 0),
        struct.pack(">BxII", 0, 2, 1),
        struct.pack(">HHBB", 0, 0, 0, 0),
        bytes(512),
        struct.pack(">HHBB", 0, 0, 1, 0),
        bytes(512),
        width=8,
        height=8,
    )
    client._framebuffer = _native().new_image(8, 8)
    client._receive_ikvm_encoding(0, (0, 0, 8, 8))

    client = make_vnc(
        struct.pack(">II", 0, 0),
        struct.pack(">BxII", 0, 1, 1),
        struct.pack(">HHBB", 0, 0, 0, 0),
        bytes(512),
        width=16,
        height=16,
    )
    client._framebuffer = _native().new_image(16, 16)
    client._receive_ikvm_encoding(0, (0, 0, 16, 16))
