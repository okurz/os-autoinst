# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
# ruff: file-ignore[private-member-access, undocumented-public-class, undocumented-public-method, undocumented-public-function, undocumented-public-init, no-self-use, unused-method-argument, unused-lambda-argument, builtin-import-shadowing, magic-value-comparison]

from __future__ import annotations

import json
import socket
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from os_autoinst import autotest, basetest, lua_host, perl_host, testapi_input, testapi_vars, vars
from os_autoinst.backend.base import Backend
from os_autoinst.backend.consoles import ConsoleBackend
from os_autoinst.backend.errors import LegacyConsoleError, UnknownCommandError


class FakeNeedle:
    unregistered = False
    file = "fake.png"
    area = ({"type": "match", "xpos": 0, "ypos": 0, "width": 1, "height": 1, "margin": 0},)

    def get_image(self):
        return object()

    def to_json(self):
        return {"area": [dict(area) for area in self.area]}

    def unregister(self, _reason):
        self.unregistered = True


class FakeImage:
    def search(self, _reference, _roi, _margin):
        return types.SimpleNamespace(similarity=1_000_000)


def test_backend_assert_screen_helpers(monkeypatch, tmp_path):
    monkeypatch.setattr(autotest, "isotovideo", None)
    backend = Backend({"CASEDIR": str(tmp_path)})
    monkeypatch.setattr(backend, "cont_vm", lambda: "resumed")
    assert backend.resume_vm() == "resumed"
    assert backend.set_assert_screen_timeout(1) > 0
    needles = [FakeNeedle()]
    monkeypatch.setattr(backend, "last_image", FakeImage())
    backend.assert_screen_needles = needles
    assert backend._search_assert_screen_needles()["found"]["needle"]["area"]
    backend.last_image = None
    assert backend._search_assert_screen_needles() is None
    monkeypatch.setattr("os_autoinst.needle.tags_search", lambda _tag: needles)
    monkeypatch.setattr("os_autoinst.log.fctinfo", lambda *_args: None)
    assert backend.set_tags_to_assert({"mustmatch": "one two"})["tags"] == ["one", "two"]
    assert backend.set_tags_to_assert({"mustmatch": [42]})["tags"] == []
    monkeypatch.setattr("os_autoinst.needle.tags_search", lambda _tag: [needles[0], needles[0]])
    assert backend.set_tags_to_assert({"mustmatch": ["a", "b"]})["tags"] == ["a", "b"]
    backend.assert_screen_deadline = 0
    assert backend.check_asserted_screen() == {"timeout": 1, "failed_screens": []}
    backend.assert_screen_deadline = 10**12
    monkeypatch.setattr(backend, "_search_assert_screen_needles", lambda: None)
    assert backend.check_asserted_screen() is None
    backend.assert_screen_deadline = 0
    monkeypatch.setattr(backend, "_search_assert_screen_needles", lambda: {"found": 1})
    assert backend.check_asserted_screen() == {"found": 1}
    monkeypatch.setattr("os_autoinst.needle.init", lambda: None)
    monkeypatch.setattr("os_autoinst.needle.tags_search", lambda _tag: needles)
    backend.variables["VERSION"] = "1"
    backend.reload_needles()
    assert needles[0].unregistered is True


def test_backend_handle_command_dispatch(monkeypatch, tmp_path):
    monkeypatch.setattr("os_autoinst.needle.init", lambda: None)
    monkeypatch.setattr("os_autoinst.needle.tags_search", lambda _tag: [])
    backend = Backend({"CASEDIR": str(tmp_path)})
    reply = backend.handle_command({"cmd": "set_tags_to_assert", "arguments": {"mustmatch": "tag", "timeout": 1}})
    assert reply == {"tags": ["tag"]}
    backend.assert_screen_deadline = 10**12
    monkeypatch.setattr(backend, "_search_assert_screen_needles", lambda: None)
    assert backend.handle_command({"cmd": "check_asserted_screen", "arguments": {}}) is None
    with pytest.raises(UnknownCommandError):
        backend.handle_command({"cmd": "no_such_command", "arguments": {}})


def test_backend_console_selection_error():
    class Failing(ConsoleBackend):
        def _activate_console(self, _name):
            raise RuntimeError("console exploded")

    assert Failing().select_console({"testapi_console": "x"}) == {"error": "console exploded"}

    class LegacyFailing(ConsoleBackend):
        def _activate_console(self, _name):
            raise LegacyConsoleError("legacy console died")

    with pytest.raises(LegacyConsoleError, match="legacy console died"):
        LegacyFailing().select_console({"testapi_console": "x"})


def test_basetest_records_serial_result(monkeypatch):
    test = basetest.BaseTest("serial")
    screenshots = []
    results = []
    monkeypatch.setattr("os_autoinst.testapi.is_serial_terminal", lambda: False)
    monkeypatch.setattr(test, "take_screenshot", lambda: screenshots.append(True))
    monkeypatch.setattr(test, "record_resultfile", lambda *args, **kwargs: results.append((args, kwargs)))
    test.record_serialresult("pattern", "ok", "output")
    assert screenshots == [True]
    assert results[0][1]["result"] == "ok"


def test_lua_host_perl_helpers(monkeypatch, tmp_path):
    monkeypatch.setattr(lua_host.subprocess, "run", lambda *_args, **_kwargs: types.SimpleNamespace(stdout="names"))
    host = lua_host.LuaHost(tmp_path)
    assert host._dispatch_call("__perl_names", ["testapi"]) == "names"
    assert host._dispatch_call("__perl_call", ["module", "func", 1]) == "names"
    assert host._dispatch_call("missing", []) is None


def test_perl_host_json_and_dispatch(monkeypatch):
    assert perl_host._json_safe([1, {"a": object()}]) == [1, {"a": None}]
    assert perl_host._json_safe(object()) is None
    fake = MagicMock()
    monkeypatch.setattr(autotest, "get_distri", lambda: fake)
    host = perl_host.PerlHost()
    assert host._dispatch_call("distribution", "add_console", [1], {}) is None
    fake.add_console.side_effect = RuntimeError("Can't locate consoles/foo")
    assert host._dispatch_call("distribution", "add_console", [1], {}) is None
    fake.add_console.side_effect = RuntimeError("other")
    with pytest.raises(RuntimeError, match="other"):
        host._dispatch_call("distribution", "add_console", [1], {})
    monkeypatch.setattr(host, "request", lambda _cmd: {"ret": {"flag": 1}})
    assert host.test_flags("x") == {"flag": 1}
    monkeypatch.setattr(host, "request", lambda _cmd: {"ret": 1})
    assert host.is_applicable("x") is True
    assert host.test_flags("x") == {}


def test_testapi_input_and_vars(monkeypatch):
    calls = []
    monkeypatch.setattr("os_autoinst.autotest.query_isotovideo", lambda *_args: calls.append(True))
    monkeypatch.setattr("os_autoinst.testapi_screen.wait_screen_change", lambda **_kwargs: calls.append(True))
    monkeypatch.setattr("os_autoinst.testapi_screen.wait_still_screen", lambda *_args, **_kwargs: calls.append(True))
    testapi_input.type_string("secret", wait_screen_change=True, wait_still_screen=1)
    assert len(calls) == 3
    fake = MagicMock()
    monkeypatch.setattr(autotest, "get_distri", lambda: fake)
    testapi_vars.set_distribution({"a": 1})
    assert fake.init.called
    assert testapi_vars.get_distribution() is fake
    vars.set_var("BACKEND", "qemu")
    vars.set_var("QEMU_HOST_IP", "")
    assert testapi_vars.host_ip() == "10.0.2.2"
    assert "?a=1" in testapi_vars.autoinst_url("p", {"a": 1})


def test_autotest_perl_and_lua_proxies(monkeypatch):
    host = MagicMock()
    host.test_flags.return_value = {"fatal": 1}
    host.is_applicable.return_value = True
    host.run_module.return_value = {"status": "ok"}
    host.post_fail_hook.return_value = {}
    monkeypatch.setattr(autotest, "_perl_host", host)
    proxy = autotest._perl_test_proxy("tests")
    proxy.class_name = "boot"
    proxy.script = "tests/boot.pm"
    assert proxy.test_flags() == {"fatal": 1}
    assert proxy.is_applicable() is True
    proxy.run()
    host.run_module.return_value = {"status": "error", "message": "module failed"}
    with pytest.raises(RuntimeError, match="module failed"):
        proxy.run()
    assert proxy.post_fail_hook() == 1

    class FakeLua:
        def __init__(self, _casedir):
            pass

        def run_script(self, _path):
            return {"status": "ok"}

    monkeypatch.setattr(lua_host, "LuaHost", FakeLua)
    lua_proxy = autotest._lua_test(Path("test.lua"), "tests")
    lua_proxy.run()

    class FailingLua(FakeLua):
        def run_script(self, _path):
            return {"status": "error", "stdout": "lua failed"}

    monkeypatch.setattr(lua_host, "LuaHost", FailingLua)
    with pytest.raises(RuntimeError, match="lua failed"):
        autotest._lua_test(Path("test.lua"), "tests").run()


def test_autotest_python_module_loading(tmp_path):
    script = tmp_path / "sample.py"
    script.write_text(
        "class sample:\n    def __init__(self, category=None):\n        self.category = category\n", encoding="utf-8"
    )
    loaded = autotest._python_test(script, "sample", "tests", "sample.py")
    assert loaded.category == "tests"
    module = types.SimpleNamespace(
        run=lambda self: None,
        test_flags=lambda self: {"fatal": 1},
        post_fail_hook=lambda self: 2,
    )
    wrapped = autotest._python_module_test(module, "tests")
    wrapped.run()
    assert wrapped.test_flags() == {"fatal": 1}
    assert wrapped.post_fail_hook() == 2
    module_no_hooks = types.SimpleNamespace(run=lambda self: None)
    wrapped = autotest._python_module_test(module_no_hooks, "tests")
    assert wrapped.test_flags() == {}
    assert wrapped.post_fail_hook() == 1


def test_autotest_schedule_and_run_all(monkeypatch, tmp_path):
    monkeypatch.setattr(autotest, "testorder", [])
    vars.set_var("CASEDIR", str(tmp_path))
    monkeypatch.setattr(autotest, "_perl_host", object())
    called = []
    monkeypatch.setattr("os_autoinst.isotovideo.utils.load_test_schedule", lambda: called.append(True))
    autotest._load_schedule_for_autotest()
    assert called == [True]
    monkeypatch.setattr(autotest, "_load_schedule_for_autotest", lambda: None)
    monkeypatch.setattr(autotest, "runalltests", lambda: 1)
    sent = []
    monkeypatch.setattr(autotest, "isotovideo", object())
    monkeypatch.setattr(autotest, "query_isotovideo", lambda cmd, args: sent.append((cmd, args)))
    autotest.run_all()
    assert sent == [("tests_done", {"died": 0, "completed": 1})]
    monkeypatch.setattr(autotest, "runalltests", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    autotest.run_all()
    assert sent[-1] == ("tests_done", {"died": 1, "completed": 0})


def test_autotest_process_and_child(monkeypatch, tmp_path):
    fake = MagicMock()
    fake.poll.return_value = None
    fake.pid = 12
    process = autotest.AutotestProcess(fake)
    assert process.is_running()
    process.stop()
    fake.terminate.assert_called_once()
    fake2 = MagicMock()
    fake2.poll.return_value = 1
    autotest.AutotestProcess(fake2).stop()
    fake3 = MagicMock()
    fake3.poll.return_value = None
    fake3.wait.side_effect = [autotest.subprocess.TimeoutExpired("x", 1), 0]
    autotest.AutotestProcess(fake3).stop()
    fake3.kill.assert_called_once()
    monkeypatch.setattr(autotest, "_perl_host", None)
    fake_host = MagicMock()
    monkeypatch.setattr("os_autoinst.perl_host.PerlHost", lambda **_kwargs: fake_host)
    assert autotest._ensure_perl_host() is fake_host
    monkeypatch.setattr(autotest, "_ensure_perl_host", lambda: fake_host)
    assert autotest.load_main("main.pm") == fake_host.load_main.return_value
    monkeypatch.setattr(autotest.subprocess, "Popen", lambda *_args, **_kwargs: fake)
    proc, parent = autotest.start_process()
    assert proc.pid == 12
    parent.close()
    vars_path = tmp_path / "vars.json"
    vars_path.write_text(json.dumps({"CASEDIR": str(tmp_path)}), encoding="utf-8")
    parent, child = socket.socketpair()
    monkeypatch.setenv("OS_AUTOINST_AUTOTEST_FD", str(child.fileno()))
    monkeypatch.setenv("OS_AUTOINST_WORKDIR", str(tmp_path))
    monkeypatch.setattr(autotest, "run_all", lambda: None)
    monkeypatch.setattr("os_autoinst.testapi.init", lambda: None)
    parent.sendall(b"GO\n")
    assert autotest._child_main() == 0
    parent.close()


def test_backend_needle_search_edge_paths(monkeypatch):
    monkeypatch.setattr("os_autoinst.needle.init", lambda: None)
    monkeypatch.setattr("os_autoinst.needle.tags_search", lambda _tag: [])

    class Candidate:
        unregistered = False
        file = "candidate.png"
        area = ({"type": "match", "xpos": 0, "ypos": 0, "width": 1, "height": 1, "margin": 0},)

        def __init__(self, area, image):
            self.area = area
            self._image = image

        def get_image(self):
            return self._image

        def to_json(self):
            return {"area": [dict(area) for area in self.area]}

    class NoMatch:
        def search(self, *_args):
            return None

    backend = Backend({})
    backend.last_image = NoMatch()
    backend.assert_screen_needles = [
        type("Unregistered", (Candidate,), {"unregistered": True})(Candidate.area, object()),
        Candidate([{"type": "ocr", "xpos": 0, "ypos": 0, "width": 1, "height": 1, "margin": 0}], object()),
        Candidate([{"type": "match", "xpos": 0, "ypos": 0, "width": 1, "height": 1, "margin": 0}], None),
        Candidate(Candidate.area, object()),
    ]
    assert backend._search_assert_screen_needles() is None
    backend.set_tags_to_assert({"mustmatch": ["tag"], "timeout": 2})
    assert backend.assert_screen_deadline > 0
    backend.reload_needles({"variables": {"VERSION": "2"}})
    assert backend.variables["VERSION"] == "2"


def test_autotest_loadtest_pm_lua_and_python_fallback(monkeypatch, tmp_path):
    autotest.testorder.clear()
    autotest.tests.clear()
    autotest.scheduled_basenames.clear()
    autotest.tests_running = False
    (tmp_path / "tests").mkdir()
    pm = tmp_path / "tests" / "sample.pm"
    pm.write_text("1;\n", encoding="utf-8")
    lua = tmp_path / "tests" / "samplelua.lua"
    lua.write_text("", encoding="utf-8")
    py = tmp_path / "tests" / "plain.py"
    py.write_text("def run(self):\n    pass\n", encoding="utf-8")
    vars.set_var("CASEDIR", str(tmp_path))
    host = MagicMock()
    host.test_flags.return_value = {}
    host.is_applicable.return_value = True
    monkeypatch.setattr(autotest, "_perl_host", host)
    assert autotest.loadtest("tests/sample.pm") is not None
    monkeypatch.setattr(autotest, "_perl_host", None)
    assert autotest.loadtest("tests/samplelua.lua") is not None
    assert autotest._python_test(py, "plain", "tests", "tests/plain.py") is not None
    monkeypatch.setattr("importlib.util.spec_from_file_location", lambda *_args: None)
    with pytest.raises(ImportError, match="Unable to load"):
        autotest._load_python_file(py, "plain")
    monkeypatch.undo()
    autotest._load_python_file(py, "plain")
    autotest._load_python_file(py, "plain")


def test_autotest_child_main_empty_socket(monkeypatch):
    parent, child = socket.socketpair()
    monkeypatch.setenv("OS_AUTOINST_AUTOTEST_FD", str(child.fileno()))
    parent.close()
    assert autotest._child_main() == 0


def test_basetest_serial_terminal_path(monkeypatch):
    test = basetest.BaseTest("serial")
    results = []
    monkeypatch.setattr("os_autoinst.testapi.is_serial_terminal", lambda: True)
    monkeypatch.setattr(test, "take_screenshot", lambda: results.append("shot"))
    monkeypatch.setattr(test, "record_resultfile", lambda *args, **kwargs: results.append("result"))
    test.record_serialresult("pattern", "ok")
    assert results == ["result"]


def _plain_object():
    return object()


def test_apply_scalars_ignores_non_dict():
    host = perl_host.PerlHost()
    host._apply_scalars(None)
    host._apply_scalars("not a dict")


def test_perl_host_non_callable_distribution_method(monkeypatch):
    monkeypatch.setattr(autotest, "get_distri", _plain_object)
    host = perl_host.PerlHost()
    with pytest.raises(RuntimeError, match="Undefined subroutine"):
        host._dispatch_call("distribution", "missing", [], {})


def test_testapi_input_wait_branches(monkeypatch):
    calls = []
    monkeypatch.setattr("os_autoinst.autotest.query_isotovideo", lambda *_args: None)
    monkeypatch.setattr("os_autoinst.testapi_screen.wait_screen_change", lambda **_kwargs: calls.append("change"))
    monkeypatch.setattr("os_autoinst.testapi_screen.wait_still_screen", lambda *_args, **_kwargs: calls.append("still"))
    testapi_input.type_string("x", wait_screen_change=True)
    testapi_input.type_string("x", wait_still_screen=1)
    assert calls == ["change", "still"]


def test_testapi_vars_set_distribution_without_dict(monkeypatch):
    fake = MagicMock()
    monkeypatch.setattr(autotest, "get_distri", lambda: fake)
    testapi_vars.set_distribution(None)
    assert not fake.init.called
