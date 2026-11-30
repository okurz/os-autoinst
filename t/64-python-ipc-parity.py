# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

import array
import errno
import os
import socket
import subprocess
from typing import Any, cast

import pytest
from os_autoinst.ipc import (
    FilenoCapable,
    _IpcState,
    decode_message,
    encode_message,
    random_token,
    read_json,
    recv_fds,
    send_fds,
    send_json,
    set_interleaved_command_handler,
)


def test_encode_decode_helpers() -> None:
    msg = {"alpha": 1, "beta": "two"}
    encoded = encode_message(msg)
    assert decode_message(encoded) == msg


def test_random_token_alphabet_and_length() -> None:
    tok = random_token(8)
    assert len(tok) == 8
    assert tok.isalpha()


def test_ipc_parity_with_perl_oracle() -> None:
    py_sock, pl_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    os.set_inheritable(pl_sock.fileno(), True)

    perl_script = r"""
use strict;
use warnings;
use lib qw(. ppmclibs);
use myjsonrpc;
use cv;
cv::init();
require tinycv;
use POSIX ();
use Socket;
use Socket::MsgHdr;

my $fd = $ARGV[0];
open(my $sk, "+<&", $fd) or die "Cannot open fd $fd: $!";
$sk->autoflush(1);

# 1. Token reply
my $req = myjsonrpc::read_json($sk);
die "missing req" unless $req;
my $token = $req->{json_cmd_token};
myjsonrpc::send_json($sk, {reply => "ack", json_cmd_token => $token});

# 2. Token-less unsolicited message
myjsonrpc::read_json($sk);
myjsonrpc::send_json($sk, {unsolicited => "event_42"});

# 3. Multi-flag message batch
myjsonrpc::read_json($sk);
myjsonrpc::send_json($sk, {batch => 1, json_cmd_token => "b1"});
myjsonrpc::send_json($sk, {batch => 2, json_cmd_token => "b2"});

# 4. Interleaved messages
myjsonrpc::read_json($sk);
myjsonrpc::send_json($sk, {interleaved => "first", json_cmd_token => "tok_b"});
myjsonrpc::send_json($sk, {interleaved => "second", json_cmd_token => "tok_a"});

# 5. Receive FD from Python via SCM_RIGHTS
my $msghdr = Socket::MsgHdr->new(buflen => 1024, controllen => 64);
recvmsg($sk, $msghdr);
my @cmsg = $msghdr->cmsghdr();
my $recv_fd = unpack("i", $cmsg[2]);
POSIX::write($recv_fd, "py2perl_ok", 10);
POSIX::close($recv_fd);

# 6. Send FD from Perl to Python via tinycv::send_with_fd
myjsonrpc::read_json($sk);
my ($pipe_r, $pipe_w) = POSIX::pipe();
tinycv::send_with_fd($sk, "perl2py_fd", $pipe_w);
POSIX::close($pipe_w);
my $read_back = "";
POSIX::read($pipe_r, $read_back, 10);
POSIX::close($pipe_r);
die "pipe readback failed: $read_back" unless $read_back eq "perl2py_ok";

# 7. Magic close (QUIT)
my $quit = myjsonrpc::read_json($sk);
die "quit not undef" if defined $quit;

myjsonrpc::send_json($sk, {QUIT => 1});
close $sk;
exit 0;
"""

    proc = subprocess.Popen(
        ["perl", "-e", perl_script, str(pl_sock.fileno())],
        pass_fds=[pl_sock.fileno()],
    )
    pl_sock.close()

    try:
        # 1. Token request and reply
        token = send_json(py_sock, {"cmd": "hello"})
        reply = read_json(py_sock, token=token)
        assert isinstance(reply, dict)
        assert reply.get("reply") == "ack"
        assert reply.get("json_cmd_token") == token

        # 2. Token-less unsolicited message
        send_json(py_sock, {"req": "send_unsolicited"})
        unsolicited = read_json(py_sock)
        assert isinstance(unsolicited, dict)
        assert unsolicited.get("unsolicited") == "event_42"

        # 3. Multi-flag read
        send_json(py_sock, {"req": "send_batch"})
        batch = read_json(py_sock, multi=True)
        assert isinstance(batch, list)
        if len(batch) < 2:
            extra = read_json(py_sock, multi=True)
            if isinstance(extra, list):
                batch.extend(extra)
        assert len(batch) == 2
        assert [b.get("batch") for b in batch if isinstance(b, dict)] == [1, 2]

        # 4. Interleaved command handling
        captured: list[list[Any]] = []
        set_interleaved_command_handler(captured)
        send_json(py_sock, {"req": "send_interleaved"})
        item_a = read_json(py_sock, token="tok_a")
        assert isinstance(item_a, dict)
        assert item_a.get("interleaved") == "second"
        assert len(captured) == 1
        assert captured[0][0].get("interleaved") == "first"
        set_interleaved_command_handler(None)

        # 5. Send FD from Python to Perl
        pipe_r, pipe_w = os.pipe()
        send_fds(py_sock, b"py_fd_msg", [pipe_w])
        os.close(pipe_w)
        received_by_perl = os.read(pipe_r, 10)
        os.close(pipe_r)
        assert received_by_perl == b"py2perl_ok"

        # 6. Receive FD from Perl into Python
        send_json(py_sock, {"req": "send_fd"})
        msg, received_fds = recv_fds(py_sock, bufsize=64, max_fds=2)
        assert msg == b"perl2py_fd"
        assert len(received_fds) == 1
        os.write(received_fds[0], b"perl2py_ok")
        os.close(received_fds[0])

        # 7. Magic close in both directions
        send_json(py_sock, {"QUIT": 1})
        quit_reply = read_json(py_sock)
        assert quit_reply is None

        proc.wait(timeout=5)
        assert proc.returncode == 0
    finally:
        py_sock.close()
        if proc.poll() is None:
            proc.kill()


class DummyFileno:
    def __init__(self, fd: int) -> None:
        self._fd = fd

    def fileno(self) -> int:
        return self._fd


def test_ipc_unit_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    s1, s2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        # Test FilenoCapable wrapper and preserving custom token
        dummy = DummyFileno(s1.fileno())
        assert isinstance(dummy, FilenoCapable)
        tok = send_json(dummy, {"json_cmd_token": "custom123", "value": 99})
        assert tok == "custom123"

        # Read back with matching token
        res = read_json(s2.fileno(), token="custom123")
        assert isinstance(res, dict)
        assert res.get("value") == 99

        # Test buffered results without multi
        send_json(s1, {"json_cmd_token": "first_msg"})
        send_json(s1, {"json_cmd_token": "second_msg"})
        m2 = read_json(s2, token="second_msg")
        assert isinstance(m2, dict)
        assert m2.get("json_cmd_token") == "second_msg"
        m1 = read_json(s2)
        assert isinstance(m1, dict)
        assert m1.get("json_cmd_token") == "first_msg"

        # Test multi with pre-buffered results
        send_json(s1, {"json_cmd_token": "t1"})
        send_json(s1, {"json_cmd_token": "t2"})
        # Read with a non-matching token to buffer both
        set_interleaved_command_handler(None)
        # We can directly trigger multi when results already buffered
        m_list = read_json(s2, multi=True)
        assert isinstance(m_list, list)
        if len(m_list) < 2:
            m_list.extend(read_json(s2, multi=True))
        assert len(m_list) == 2

        # Test pre-buffered multi return
        send_json(s1, {"json_cmd_token": "m_pre"})
        send_json(s1, {"json_cmd_token": "other_token"})
        m_other = read_json(s2, token="other_token")
        assert isinstance(m_other, dict)
        assert m_other.get("json_cmd_token") == "other_token"
        # Now m_pre is in buffered results!
        multi_from_cache = read_json(s2, multi=True)
        assert isinstance(multi_from_cache, list)
        assert len(multi_from_cache) == 1
        item_pre = multi_from_cache[0]
        assert isinstance(item_pre, dict)
        assert item_pre.get("json_cmd_token") == "m_pre"

        # Test callable interleaved handler
        handler_calls: list[dict[str, Any]] = []

        def my_handler(msg: dict[str, object], fd: int) -> None:
            handler_calls.append(msg)

        set_interleaved_command_handler(my_handler)
        send_json(s1, {"json_cmd_token": "skip_me"})
        send_json(s1, {"json_cmd_token": "target_me"})
        target = read_json(s2, token="target_me")
        assert isinstance(target, dict)
        assert target.get("json_cmd_token") == "target_me"
        assert len(handler_calls) == 1
        assert handler_calls[0].get("json_cmd_token") == "skip_me"
        set_interleaved_command_handler(None)

        # Test None in cached results skipped when searching for token
        _IpcState.results[s2.fileno()] = [None, {"json_cmd_token": "found_it"}]
        res_token = read_json(s2, token="found_it")
        assert isinstance(res_token, dict)
        assert res_token.get("json_cmd_token") == "found_it"
        # The leftover None can now be read
        assert read_json(s2) is None

        # Test partial JSON buffer decode error branch
        _IpcState.buffers[s2.fileno()] = '{"split":'
        s1.sendall(b'"chunk"}\n')
        m_split = read_json(s2)
        assert isinstance(m_split, dict)
        assert m_split.get("split") == "chunk"

        # Test broken pipe on send_json
        s2.close()
        with pytest.raises(ConnectionResetError, match="myjsonrpc: remote end terminated connection"):
            send_json(s1, {"msg": "fail"})

        # Test EOF on read_json
        s1.close()
        s3, s4 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        s3.close()
        assert read_json(s4) is None
        assert read_json(s4, multi=True) == []

        # Test OSError during socket read in _read_more_data
        s5, s6 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        s5.sendall(b"trigger_read")

        def mock_read_err(fd: int, sz: int) -> bytes:
            raise OSError("simulated read err")

        monkeypatch.setattr(os, "read", mock_read_err)
        assert read_json(s6) is None
        s5.close()
        s6.close()
        s4.close()
    finally:
        s1.close()
        s2.close()


def test_fd_passing_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    s1, s2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        # Test send_fds and recv_fds with integer file descriptors
        p_r, p_w = os.pipe()
        send_fds(s1.fileno(), b"data", [p_r])
        os.close(p_r)

        msg, fds = recv_fds(s2.fileno(), max_fds=4)
        assert msg == b"data"
        assert len(fds) == 1
        os.write(p_w, b"ok")
        os.close(p_w)
        read_back = os.read(fds[0], 2)
        os.close(fds[0])
        assert read_back == b"ok"

        # Test recv_fds when ancdata contains non-SCM_RIGHTS data
        class MockSocket:
            def recvmsg(self, bufsize: int, cmsg_space: int) -> tuple[bytes, list[Any], int, Any]:
                return b"non_fd", [(socket.SOL_SOCKET, 9999, b"\x00" * 4)], 0, None

        msg2, fds2 = recv_fds(cast(socket.socket, MockSocket()), max_fds=2)
        assert msg2 == b"non_fd"
        assert fds2 == []
    finally:
        s1.close()
        s2.close()


def test_write_error_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    s1, s2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        # Simulate os.write returning 0
        monkeypatch.setattr(os, "write", lambda fd, data: 0)
        with pytest.raises(BrokenPipeError, match="Zero bytes written"):
            send_json(s1, {"x": 1})

        # Simulate os.write raising EPIPE OSError
        def mock_epipe(fd: int, data: bytes) -> int:
            err = OSError(errno.EPIPE, "Broken pipe")
            err.errno = errno.EPIPE
            raise err

        monkeypatch.setattr(os, "write", mock_epipe)
        with pytest.raises(ConnectionResetError, match="myjsonrpc: remote end terminated connection"):
            send_json(s1, {"x": 1})

        # Simulate os.write raising other OSError
        def mock_other_err(fd: int, data: bytes) -> int:
            raise OSError(errno.EIO, "I/O error")

        monkeypatch.setattr(os, "write", mock_other_err)
        with pytest.raises(OSError, match="I/O error"):
            send_json(s1, {"x": 1})
    finally:
        s1.close()
        s2.close()
