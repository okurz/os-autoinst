# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
# ruff: file-ignore[private-member-access, unused-lambda-argument, pytest-composite-assertion, suspicious-url-open-usage, builtin-import-shadowing, undocumented-public-class, undocumented-public-method, undocumented-public-init, unused-method-argument, unused-variable]

import json
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from os_autoinst import autotest, perl_forwarders, perl_host, testapi

SAMPLE_PM = textwrap.dedent(
    """
    package sample;
    use feature 'signatures';
    use testapi;
    sub new ($class) { bless {}, $class }
    sub run ($self, $run_args) {
        main::loadtest('tests/other.pm', name => 'other#1');
        main::loadtest('tests/another.pm');
        testapi::assert_screen('bootmenu', 30);
        testapi::record_info('Info', 'detail');
        testapi::set_var('FROM_PERL', 'perl_value');
        die 'sample failed' if $run_args && $run_args->{fail};
        return {result => 'ok'};
    }
    sub post_fail_hook ($self) { main::loadtest('tests/post.pm'); return 1 }
    1;
    """
).lstrip()

MAIN_PM = textwrap.dedent(
    """
    use sample;
    use testapi;
    testapi::set_var('MAIN_RAN', 1);
    1;
    """
).lstrip()


@pytest.fixture(autouse=True)
def _clean_host_state() -> None:
    testapi.set_var("PERL_HOST_VAR", "from_python")


def test_forwarder_render_and_write(tmp_path: Path) -> None:
    for module in perl_forwarders.FORWARDER_MODULES:
        source = perl_forwarders.render(module)
        assert f"package {module};" in source
        assert "main::rpc_call" in source

    with pytest.raises(ValueError, match="no forwarder for module unknown"):
        perl_forwarders.render("unknown")

    written = perl_forwarders.write_all(tmp_path / "forwarders")
    assert [p.name for p in written] == [f"{m}.pm" for m in perl_forwarders.FORWARDER_MODULES]
    assert all(p.is_file() for p in written)


def test_request_before_start() -> None:
    host = perl_host.PerlHost()
    assert host.request({"cmd": "echo"}) == {"status": "error", "message": "host not started"}
    with pytest.raises(RuntimeError, match="host not started"):
        host._reply({"ret": 1})


def test_unknown_module_and_function() -> None:
    host = perl_host.PerlHost()
    assert host._dispatch_call("no_such_module", "anything", []) is None
    assert host._dispatch_call("testapi", "no_such_function", []) is None


def test_main_pm_loadtest_and_run_over_rpc(tmp_path: Path) -> None:
    class_dir = tmp_path / "tests"
    class_dir.mkdir()
    (class_dir / "sample.pm").write_text(SAMPLE_PM, encoding="utf-8")
    main_pm = tmp_path / "main.pm"
    main_pm.write_text(MAIN_PM, encoding="utf-8")

    registered: list[tuple[str, dict[str, object]]] = []

    def fake_loadtest(script: str, **kwargs: object) -> MagicMock:
        registered.append((script, kwargs))
        test = MagicMock()
        test.name = script
        return test

    screen = MagicMock(return_value={"needle": "bootmenu"})
    info = MagicMock(return_value=None)

    host = perl_host.PerlHost(casedir=tmp_path, productdir=class_dir)
    host.start()
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(autotest, "loadtest", fake_loadtest)
            patch.setattr(testapi, "assert_screen", screen)
            patch.setattr(testapi, "record_info", info)
            testapi.set_var("FROM_PERL", None)

            assert host.load_main(main_pm)["status"] == "ok"
            assert testapi.get_var("MAIN_RAN") == 1

            assert host.run_module("sample")["status"] == "ok"
            assert screen.call_args.args[:2] == ("bootmenu", 30)
            assert info.call_args.args == ("Info", "detail")
            assert testapi.get_var("FROM_PERL") == "perl_value"
            assert [script for script, _ in registered] == ["tests/other.pm", "tests/another.pm"]
            assert registered[0][1] == {"name": "other#1"}

            registered.clear()
            assert host.post_fail_hook("sample")["status"] == "ok"
            assert [script for script, _ in registered] == ["tests/post.pm"]

            failed = host.run_module("sample", {"fail": 1})
            assert failed["status"] == "error"
            assert "sample failed" in str(failed["message"])
    finally:
        host.close()
    assert host.sock is None
    assert host.process is None
    assert host.forwarder_dir is None
    host.close()


def test_unknown_command_and_disconnect(tmp_path: Path) -> None:
    host = perl_host.PerlHost(casedir=tmp_path)
    host.start()
    try:
        unknown = host.request({"cmd": "no_such_command"})
        assert unknown == {"status": "unknown command", "message": "no_such_command"}

        assert host.process is not None
        host.process.kill()
        host.process.wait()
        assert host.request({"cmd": "load_main", "path": "x"}) == {
            "status": "error",
            "message": "perl host disconnected",
        }
    finally:
        if host.process is not None and host.process.returncode is None:
            host.process.kill()
            host.process.wait()
        if host.sock is not None:
            host.sock.close()
            host.sock = None
        host.close()


def test_broken_main_pm_reports_error(tmp_path: Path) -> None:
    broken = tmp_path / "broken.pm"
    broken.write_text("this is not perl;\n", encoding="utf-8")
    host = perl_host.PerlHost(casedir=tmp_path)
    host.start()
    try:
        response = host.load_main(broken)
        assert response["status"] == "error"
        assert response["message"]
    finally:
        host.close()


def test_rpc_payload_roundtrip_is_json() -> None:
    host = perl_host.PerlHost()
    host.start()
    try:
        assert host.sock is not None
        host.sock.sendall((json.dumps({"cmd": "no_such_command"}) + "\n").encode())
        assert json.loads(host.sock.recv(4096).decode())["status"] == "unknown command"
    finally:
        host.close()


class _Wire:
    """Test double for the socket wire, so every framing branch is reachable."""

    def __init__(self, replies: list[bytes | Exception]) -> None:
        self.replies = list(replies)
        self.sent: list[bytes] = []

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def recv(self, _size: int) -> bytes:
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def test_framing_branches() -> None:
    host = perl_host.PerlHost()
    host.sock = _Wire([ConnectionResetError()])  # type: ignore[assignment]
    assert host.request({"cmd": "x"}) == {"status": "error", "message": "perl host disconnected"}

    host.sock = _Wire([b""])  # type: ignore[assignment]
    assert host.request({"cmd": "x"}) == {"status": "error", "message": "perl host disconnected"}

    host.sock = _Wire([b"\n", b'{"status":"done"}\n'])  # type: ignore[assignment]
    assert host.request({"cmd": "x"}) == {"status": "done"}
