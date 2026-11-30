# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
# ruff: file-ignore[private-member-access, unused-lambda-argument, pytest-composite-assertion, suspicious-url-open-usage, builtin-import-shadowing, undocumented-public-class, undocumented-public-method, undocumented-public-init, unused-method-argument, unused-variable]

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from os_autoinst import autotest, testapi, vars


@pytest.fixture(autouse=True)
def _reset_testapi_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    vars.clear_vars()
    testapi._stash.clear()
    testapi.last_matched_needle = None
    testapi._current_console = None
    testapi._username = None
    testapi._password = None
    testapi._serialdev = None
    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {})


def test_credentials_default_to_undef() -> None:
    assert testapi.get_username() is None
    assert testapi.get_password() is None
    testapi.set_realname("Custom Name")
    assert testapi.get_realname() == "Custom Name"
    testapi.set_username("custom_user")
    assert testapi.get_username() == "custom_user"
    testapi.set_password("custom_pass")
    assert testapi.get_password() == "custom_pass"


def test_serialdev_matches_perl_branches() -> None:
    assert testapi.get_serialdev() is None
    testapi.init()
    assert testapi.get_serialdev() == "ttyS0"

    vars.set_var("SERIALDEV", "ttyUSB0")
    testapi.init()
    assert testapi.get_serialdev() == "ttyUSB0"

    vars.set_var("OFW", 1)
    testapi.init()
    assert testapi.get_serialdev() == "hvc0"

    vars.set_var("OFW", 0)
    vars.set_var("BACKEND", "pvm_hmc")
    testapi.init()
    assert testapi.get_serialdev() == "hvc0"

    vars.set_var("BACKEND", "qemu")
    vars.set_var("ARCH", "s390x")
    testapi.init()
    assert testapi.get_serialdev() == "ttysclp0"

    vars.set_var("ARCH", "x86_64")
    testapi.init()
    assert testapi.get_serialdev() == "ttyUSB0"

    testapi.set_serialdev("ttyS1")
    assert testapi.get_serialdev() == "ttyS1"


def test_variables_and_stash() -> None:
    vars.set_var("FOO", "bar")
    assert testapi.get_var("FOO") == "bar"
    assert testapi.get_required_var("FOO") == "bar"
    with pytest.raises(RuntimeError, match="Variable UNSET is required"):
        testapi.get_required_var("UNSET")

    assert testapi.check_var("FOO", "bar")
    assert not testapi.check_var("FOO", "baz")
    assert not testapi.check_var("UNSET", "bar")

    testapi.set_var("NEW", "1", reload_needles=True)
    assert testapi.get_var("NEW") == "1"

    vars.set_var("LIST", "a, b; c")
    assert testapi.get_var_array("LIST") == ["a", " b", " c"]
    assert testapi.check_var_array("LIST", " b")
    assert not testapi.check_var_array("LIST", "z")
    assert testapi.get_var_array("NONEXIST") == []
    assert testapi.get_var_array("NONEXIST", "d, e") == ["d", " e"]
    vars.set_var("EMPTY", "")
    assert testapi.get_var_array("EMPTY", "f") == ["f"]

    assert "http://" in testapi.autoinst_url("path/to/asset")
    assert "data/sample" in testapi.data_url("sample")

    testapi.stash("key1", "val1")
    assert testapi.stash("key1") == "val1"
    assert testapi.debug_stash() == {"key1": "val1"}
    assert testapi.stash() == {"key1": "val1"}
    assert testapi.delete_stash("key1") == "val1"
    assert testapi.delete_stash("key1") is None


def test_hashed_string_matches_perl() -> None:
    assert testapi.hashed_string("test") == "CY9rz"
    assert testapi.hashed_string("test", 8) == "CY9rzUYh"
    assert len(testapi.hashed_string("anything")) == 5
    assert all(char not in "+/" for char in testapi.hashed_string("anything"))


def test_input_payloads_and_secret_masking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, Any]] = []
    monkeypatch.setattr(autotest, "query_isotovideo", lambda cmd, payload=None: calls.append((cmd, payload)))
    log_path = tmp_path / "autoinst-log.txt"
    monkeypatch.setattr(testapi.log.logger, "path", log_path)
    current = MagicMock()
    current.script = "tests/typing.pm"
    current.category = "tests"
    current.name = "typing"
    current.test_count = 3
    monkeypatch.setattr(autotest, "current_test", current)

    testapi.send_key("ret", do_wait=True, max_interval=100)
    assert calls[-1][0] == "backend_send_key"
    assert calls[-1][1] == {"key": "ret", "do_wait": 1, "max_interval": 100}

    testapi.type_string("hello", max_interval=50)
    assert calls[-1] == ("backend_type_string", {"text": "hello", "max_interval": 50})

    testapi.enter_cmd("ls")
    assert calls[-1] == ("backend_type_string", {"text": "ls\n", "max_interval": 250})

    testapi.type_password("topsecret")
    assert calls[-1] == ("backend_type_string", {"text": "topsecret", "max_interval": 100})
    logged = log_path.read_text(encoding="utf-8")
    assert "topsecret" not in logged
    assert "[masked]" in logged
    assert "[step:" in logged
    assert "<<<" in logged

    testapi.hold_key("ctrl")
    testapi.release_key("ctrl")
    assert calls[-1][0] == "backend_release_key"

    assert not testapi.is_serial_terminal()
    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {"yesorno": 1})
    assert testapi.is_serial_terminal()
    monkeypatch.setattr(autotest, "query_isotovideo", MagicMock(side_effect=RuntimeError("err")))
    assert not testapi.is_serial_terminal()


def test_screen_payload_matches_command_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, Any]] = []
    monkeypatch.setattr(autotest, "query_isotovideo", lambda cmd, payload=None: calls.append((cmd, payload)) or {})
    fake_cur = MagicMock()
    monkeypatch.setattr(autotest, "get_current_test", lambda: fake_cur)

    assert testapi.check_screen("tag1") is None
    assert calls[-1] == (
        "check_screen",
        {"mustmatch": "tag1", "check": 1, "timeout": 0.0, "no_wait": 0},
    )

    with pytest.raises(RuntimeError, match=r"no candidate needle with tag\(s\) 'a, b' matched"):
        testapi.assert_screen(["a", "b"], timeout=30, no_wait=1)
    assert calls[-1] == (
        "check_screen",
        {"mustmatch": ["a", "b"], "check": 0, "timeout": 30.0, "no_wait": 1},
    )

    with pytest.raises(RuntimeError, match="no tags specified"):
        testapi.assert_screen([])
    with pytest.raises(RuntimeError, match="no tags specified"):
        testapi.assert_screen(None)

    vars.set_var("TIMEOUT_SCALE", 2)
    assert testapi.check_screen("tag1", timeout=10) is None
    assert calls[-1][1]["timeout"] == 20
    vars.set_var("TIMEOUT_SCALE", None)

    monkeypatch.setattr(
        autotest,
        "query_isotovideo",
        lambda *args, **kwargs: {"failed_screens": [{"candidates": [], "frame": 12}]},
    )
    assert testapi.check_screen("tag1") is None
    assert fake_cur.record_screenfail.call_args.kwargs["result"] == "unk"
    assert fake_cur.record_screenfail.call_args.kwargs["overall"] is None

    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: "not a mapping")
    with pytest.raises(RuntimeError, match="unexpected response"):
        testapi.assert_screen("tag1")


def test_screen_match_and_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_found: dict[str, object] = {
        "needle": {"name": "n1", "tags": ["tag1"]},
        "area": [{"x": 1, "y": 2, "w": 3, "h": 4}],
    }
    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {"found": fake_found})
    fake_cur = MagicMock()
    monkeypatch.setattr(autotest, "get_current_test", lambda: fake_cur)

    assert testapi.assert_screen("tag1") == fake_found
    assert fake_cur.record_screenmatch.called
    assert testapi.last_matched_needle == fake_found
    assert testapi.match_has_tag("tag1")
    assert not testapi.match_has_tag("other")

    mock_obj = MagicMock()
    mock_obj.has_tag.return_value = True
    testapi.last_matched_needle = {"needle": mock_obj}
    assert testapi.match_has_tag("tag1")

    testapi.last_matched_needle = {"needle": {"tags": ["x"]}}
    assert testapi.match_has_tag("x")

    testapi.last_matched_needle = None
    assert not testapi.match_has_tag("tag1")


def test_clickpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    needle_with_point: dict[str, object] = {
        "area": [
            {"x": 10, "y": 20, "w": 100, "h": 50, "click_point": {"xpos": 5, "ypos": 6, "id": "p1"}},
            {"x": 20, "y": 30, "w": 40, "h": 40},
        ],
    }
    assert testapi._calculate_clickpoint(needle_with_point, "p1") == (15, 26)
    assert testapi._calculate_clickpoint(needle_with_point) == (15, 26)

    needle_no_cp: dict[str, object] = {"area": [{"x": 10, "y": 20, "w": 100, "h": 50}]}
    assert testapi._calculate_clickpoint(needle_no_cp) == (60, 45)
    assert testapi._calculate_clickpoint({}) == (0, 0)
    assert testapi._calculate_clickpoint({"area": "not_a_list"}) == (0, 0)
    assert testapi._calculate_clickpoint({"area": ["not_a_dict"]}) == (0, 0)
    assert testapi._calculate_clickpoint({"area": [{"x": 1, "y": 2, "w": 3, "h": 4}]}, "unknown") == (2, 4)


def test_mouse_and_drag(monkeypatch: pytest.MonkeyPatch) -> None:
    mouse_calls: list[tuple[Any, Any]] = []
    monkeypatch.setattr(autotest, "query_isotovideo", lambda cmd, payload=None: mouse_calls.append((cmd, payload)))

    testapi.mouse_hide()
    assert mouse_calls[-1] == ("backend_mouse_hide", {"do_wait": 1})
    testapi.mouse_set(100, 200)
    assert mouse_calls[-1] == ("backend_mouse_set", {"x": 100, "y": 200})
    testapi.mouse_click("left")
    assert mouse_calls[-1][1]["action"] == "click"
    testapi.mouse_dclick("left")
    assert mouse_calls[-1][1]["action"] == "dclick"
    testapi.mouse_tclick("left")
    assert mouse_calls[-1][1]["action"] == "tclick"

    fake_needle = {"needle": {"name": "n1"}, "area": [{"x": 10, "y": 20, "w": 30, "h": 40}]}
    testapi.click_lastmatch()
    monkeypatch.setattr(testapi, "assert_screen", lambda *args, **kwargs: fake_needle)
    testapi.click_lastmatch()
    testapi.assert_and_click("tag1")
    testapi.assert_and_dclick("tag1")
    testapi.last_matched_needle = None
    testapi.assert_and_dclick("tag1")
    testapi.save_screenshot()

    testapi.mouse_drag(startx=10, starty=20, endx=30, endy=40)
    actions = [call[1].get("action") for call in mouse_calls if call[0] == "backend_mouse_button"]
    assert actions[-2:] == ["down", "up"]
    testapi.last_matched_needle = fake_needle
    testapi.mouse_drag(startmatch="start_tag", endmatch="end_tag")

    with pytest.raises(RuntimeError, match="Missing drag start point"):
        testapi.mouse_drag(startmatch=None, endmatch="end_tag")
    with pytest.raises(RuntimeError, match="Missing drag end point"):
        testapi.mouse_drag(startx=1, starty=1, endmatch=None)


def test_still_and_screen_change(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(autotest, "query_isotovideo", lambda cmd, payload=None: {"sim": 42, "timed_out": 0})
    testapi.assert_still_screen(7, 90)

    called = False

    def on_change() -> None:
        nonlocal called
        called = True

    testapi.assert_screen_change(on_change, 90)
    assert called

    monkeypatch.setattr(autotest, "query_isotovideo", lambda cmd, payload=None: {"timed_out": 1})
    with pytest.raises(RuntimeError, match="Screen did not become still"):
        testapi.assert_still_screen()
    with pytest.raises(RuntimeError, match="Screen did not change"):
        testapi.assert_screen_change()
    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: None)
    assert testapi.wait_still_screen() == {}
    assert testapi.wait_screen_change() == {}


def test_audio_and_consoles(monkeypatch: pytest.MonkeyPatch) -> None:
    cur = MagicMock()
    cur.capture_filename.return_value = "audio.wav"
    cur.stop_audiocapture.return_value = {"audio": "audio.wav"}
    monkeypatch.setattr(autotest, "get_current_test", lambda: cur)

    testapi.start_audiocapture()
    testapi.assert_recorded_sound("sound_needle")
    testapi.check_recorded_sound("sound_needle")

    monkeypatch.setattr(autotest, "get_current_test", lambda: None)
    assert testapi.check_recorded_sound("sound_needle") is None

    testapi.select_console("sut")
    assert testapi.current_console() == "sut"
    assert testapi.console() is None
    with pytest.raises(RuntimeError, match=r"Can't locate consoles/ttyConsole\.pm"):
        autotest.get_distri().add_console("sut", "tty-console")
    testapi.reset_consoles()

    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {"error": "no such console"})
    with pytest.raises(RuntimeError, match="no such console"):
        testapi.select_console("missing")


def test_serial_and_records(monkeypatch: pytest.MonkeyPatch) -> None:
    cur = MagicMock()
    monkeypatch.setattr(autotest, "get_current_test", lambda: cur)

    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {"matched": 1, "string": "OK:0:"})
    assert testapi.wait_serial("OK:(.*):") == "OK:0:"
    assert cur.record_serialresult.called

    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {"matched": 0})
    assert testapi.wait_serial("FAIL") is None

    testapi.record_soft_failure("soft reason")
    testapi.force_soft_failure("forced reason")
    assert cur.record_soft_failure_result.call_count == 2
    testapi.record_info("Info Title", "info body")
    assert cur.record_resultfile.call_args.args == ("Info Title", "info body")
    assert cur.record_resultfile.call_args.kwargs["result"] == "ok"
    with pytest.raises(RuntimeError, match="unsupported"):
        testapi.record_info("Bad", "body", result="broken")

    monkeypatch.setattr(autotest, "get_current_test", lambda: None)
    testapi.record_soft_failure("no current test")
    testapi.force_soft_failure("no current test")
    testapi.record_info("No current test")
    testapi.save_screenshot()


def test_upload_logs_and_assets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cur = MagicMock()
    cur.name = "tests-upload"
    monkeypatch.setattr(autotest, "get_current_test", lambda: cur)
    recorded: list[tuple[Any, Any]] = []
    monkeypatch.setattr(testapi, "record_info", lambda *args, **kwargs: recorded.append(args))
    commands: list[tuple[Any, Any]] = []
    monkeypatch.setattr(testapi, "script_run", lambda cmd, *args, **kwargs: commands.append((cmd, args)) or 0)
    monkeypatch.setattr(testapi, "assert_script_run", lambda cmd, *args, **kwargs: commands.append((cmd, args))) or 0
    typed: list[str] = []
    monkeypatch.setattr(testapi, "type_string", lambda text, **kwargs: typed.append(text))

    log_file = str(tmp_path / "my.log")
    asset_file = str(tmp_path / "image.qcow2")
    assert testapi.upload_logs(log_file) == "tests-upload-my.log"
    assert commands[-1][0] == (
        f"curl --form upload=@{log_file} --form upname=tests-upload-my.log http://localhost:20013//uploadlog/my.log"
    )

    testapi.upload_logs(log_file, log_name="custom.log", failok=1, timeout=20)
    assert "--max-time 20" in commands[-1][0]
    assert commands[-1][1] == (30,)

    vars.set_var("UPLOAD_METER", 1)
    testapi.set_serialdev("ttyS0")
    testapi.upload_logs(log_file)
    assert "-o /dev/ttyS0 " in commands[-1][0]
    vars.set_var("UPLOAD_METER", None)

    commands.clear()
    assert testapi.upload_asset(asset_file) is None
    assert "--form target=assets_public" not in commands[-1][0]
    testapi.upload_asset(asset_file, public=1)
    assert "--form target=assets_public" in commands[-1][0]
    testapi.upload_asset(asset_file, public=1, nocheck=1)
    assert "/upload_asset/image.qcow2" in typed[-1]

    vars.set_var("OFFLINE_SUT", 1)
    assert testapi.upload_logs(log_file) is None
    assert testapi.upload_asset(asset_file) is None
    assert len(recorded) == 2
    vars.set_var("OFFLINE_SUT", None)


def test_parse_extra_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cur = MagicMock()
    monkeypatch.setattr(autotest, "get_current_test", lambda: cur)
    monkeypatch.setattr(testapi, "upload_logs", lambda path, **kwargs: "tests-junit.xml")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "ulogs").mkdir()
    (tmp_path / "ulogs" / "tests-junit.xml").write_text(
        """<?xml version="1.0"?>
        <testsuites>
          <testsuite name="suite">
            <testcase classname="t/first.pm" name="first" time="1.5"/>
            <testcase classname="t/second.pm" name="second">
              <failure message="boom"/>
            </testcase>
            <testcase classname="t/third.pm" name="third">
              <skipped/>
            </testcase>
          </testsuite>
        </testsuites>
        """,
        encoding="utf-8",
    )

    testapi.parse_junit_log("junit.xml")
    registered = cur.register_extra_test_results.call_args.args[0]
    assert [(entry["name"], entry["result"]) for entry in registered] == [
        ("first", "ok"),
        ("second", "fail"),
        ("third", "skipped"),
    ]
    assert registered[0]["script"] == "t/first.pm"
    assert registered[0]["run_time"] == "1.5"

    with pytest.raises(RuntimeError, match="unsupported log format LTP"):
        testapi.parse_extra_log("LTP", "ltp.log")

    (tmp_path / "broken.xml").write_text("<testsuite>", encoding="utf-8")
    (tmp_path / "ulogs" / "tests-junit.xml").unlink()
    monkeypatch.setattr(testapi, "upload_logs", lambda path, **kwargs: "broken.xml")
    (tmp_path / "ulogs" / "broken.xml").write_text("<testsuite>", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Could not parse"):
        testapi.parse_junit_log("broken.xml")

    monkeypatch.setattr(testapi, "upload_logs", lambda path, **kwargs: None)
    assert testapi.parse_junit_log("offline.xml") is None


class _Clock:
    """Test double for time.sleep so the shutdown poll does not wait."""

    def __init__(self, sleeps: list[float]) -> None:
        self.sleeps = sleeps

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def test_shutdown_polling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(testapi, "time", _Clock(sleeps))
    cur = MagicMock()
    monkeypatch.setattr(autotest, "get_current_test", lambda: cur)

    answers = iter([0, 0, 1])
    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: next(answers))
    assert testapi.check_shutdown()
    assert sleeps == [1, 1]

    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: 1)
    testapi.assert_shutdown()
    assert cur.take_screenshot.call_args.args == ("ok",)

    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: 0)
    assert not testapi.check_shutdown(timeout=0)
    with pytest.raises(RuntimeError, match="Machine didn't shut down!"):
        testapi.assert_shutdown(timeout=0)
    assert cur.take_screenshot.call_args.args == ("fail",)

    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: -1)
    sleeps.clear()
    assert testapi.check_shutdown(timeout=0)
    assert sleeps == [0]

    monkeypatch.setattr(autotest, "get_current_test", lambda: None)
    testapi.assert_shutdown()


def test_vm_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, Any]] = []
    monkeypatch.setattr(autotest, "query_isotovideo", lambda cmd, payload=None: calls.append((cmd, payload)))
    testapi.power("reset")
    assert calls[-1] == ("backend_power", {"action": "reset"})
    for function, command in (
        (testapi.eject_cd, "backend_eject_cd"),
        (testapi.disconnect_usb, "backend_disconnect_usb"),
        (testapi.switch_network, "backend_switch_network"),
        (testapi.save_memory_dump, "backend_save_memory_dump"),
        (testapi.freeze_vm, "backend_freeze_vm"),
        (testapi.resume_vm, "backend_resume_vm"),
        (testapi.save_storage, "backend_save_storage"),
    ):
        function()
        assert calls[-1][0] == command


def test_distribution_delegations(monkeypatch: pytest.MonkeyPatch) -> None:
    d = MagicMock(_mock_unsafe=True)
    d.script_run.return_value = 0
    d.assert_script_run.return_value = 0
    d.script_sudo.return_value = 0
    d.assert_script_sudo.return_value = 0
    d.background_script_run.return_value = "100"
    d.script_output.return_value = "output"
    d.validate_script_output.return_value = "output"
    monkeypatch.setattr(autotest, "get_distri", lambda: d)

    assert testapi.script_run("ls") == 0
    assert testapi.assert_script_run("ls") == 0
    assert testapi.script_sudo("ls") == 0
    assert testapi.assert_script_sudo("ls") == 0
    assert testapi.background_script_run("ls") == "100"
    assert testapi.script_output("ls") == "output"
    assert testapi.validate_script_output("ls", lambda s: True) == "output"

    testapi.become_root()
    testapi.become_user("user")
    testapi.x11_start_program("app")
    testapi.ensure_installed("pkg")


def test_test_data_and_key_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert Path(testapi.save_tmp_file("sample.txt", "content")).is_file()

    vars.set_var("CASEDIR", str(tmp_path))
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "data.txt").write_text("casedir data", encoding="utf-8")
    assert testapi.get_test_data("data.txt") == "casedir data"

    (tmp_path / "data" / "data.txt").unlink()
    assert "area" in testapi.get_test_data("bootmenu.ref.json")

    attempts = [None, {"found": 1}]
    monkeypatch.setattr(testapi, "check_screen", lambda *args, **kwargs: attempts.pop(0))
    monkeypatch.setattr(testapi, "send_key", lambda *args, **kwargs: None)
    assert testapi.send_key_until_needlematch("tag", "ret", counter=3) == {"found": 1}

    monkeypatch.setattr(testapi, "check_screen", lambda *args, **kwargs: None)
    with pytest.raises(RuntimeError, match="not matched within counter limit"):
        testapi.send_key_until_needlematch("tag", "ret", counter=2)


def test_stash_and_diag(monkeypatch: pytest.MonkeyPatch) -> None:
    testapi.set_var("KEY", "val", reload_needles=False)
    assert testapi.get_var("KEY") == "val"
    testapi.diag("log message")
    assert testapi.query_isotovideo("echo") == {}


def test_remaining_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vars.set_var("TRIM", "a,")
    assert testapi.get_var_array("TRIM") == ["a"]

    calls: list[tuple[Any, Any]] = []
    monkeypatch.setattr(autotest, "query_isotovideo", lambda cmd, payload=None: calls.append((cmd, payload)) or {})
    testapi.send_key("ret", max_interval=10)
    assert calls[-1][1] == {"key": "ret", "do_wait": 1, "max_interval": 10}
    testapi.send_key("spc")
    assert calls[-1][1] == {"key": "spc", "do_wait": 1}
    testapi.last_matched_needle = {"needle": "not-a-needle-object"}
    assert not testapi.match_has_tag("tag")
    monkeypatch.setattr(autotest, "get_current_test", lambda: None)
    testapi.start_audiocapture()
    testapi.assert_recorded_sound("sound")

    with pytest.raises(RuntimeError, match="'single'"):
        testapi.assert_screen("single")

    monkeypatch.setattr(autotest, "get_current_test", lambda: None)
    found = {"needle": {"name": "n"}}
    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {"found": found})
    assert testapi.assert_screen("tag") == found

    monkeypatch.setattr(
        autotest,
        "query_isotovideo",
        lambda *args, **kwargs: {"failed_screens": [{"candidates": [], "frame": 1}, {"candidates": [], "frame": 2}]},
    )
    with pytest.raises(RuntimeError):
        testapi.assert_screen("tag")

    fake_needle = {"needle": {"name": "n1"}, "area": [{"x": 10, "y": 20, "w": 30, "h": 40}]}
    testapi.last_matched_needle = fake_needle
    testapi.click_lastmatch()
    monkeypatch.setattr(testapi, "assert_screen", lambda *args, **kwargs: fake_needle)
    testapi.assert_and_dclick("tag")
    current = MagicMock()
    monkeypatch.setattr(autotest, "get_current_test", lambda: current)
    testapi.save_screenshot()
    assert current.take_screenshot.called

    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {"matched": 1, "string": "out"})
    monkeypatch.setattr(autotest, "get_current_test", lambda: None)
    assert testapi.wait_serial("out", no_regex=1, quiet=1, record_output=1, buffer_size=10) == "out"

    sleeps: list[float] = []
    monkeypatch.setattr(testapi, "time", _Clock(sleeps))
    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: 0)
    assert not testapi.check_shutdown(timeout=0)
    with pytest.raises(RuntimeError, match="Machine didn't shut down!"):
        testapi.assert_shutdown(timeout=0)

    monkeypatch.setattr(testapi, "upload_logs", lambda path, **kwargs: "results.xml")
    (tmp_path / "ulogs").mkdir(exist_ok=True)
    (tmp_path / "ulogs" / "results.xml").write_text(
        '<?xml version="1.0"?><testsuite><testcase classname="t/x.pm" name="x"/></testsuite>',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    testapi.parse_junit_log("results.xml")


def test_log_call_shapes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log_path = tmp_path / "log.txt"
    monkeypatch.setattr(testapi.log.logger, "path", log_path)
    current = MagicMock()
    current.script = "tests/x.pm"
    current.category = None
    current.name = None
    current.test_count = None
    monkeypatch.setattr(autotest, "current_test", current)
    vars.set_var("CASEDIR", str(tmp_path))

    testapi.log.log_call("single", fname="testapi::single")
    testapi.log.log_call("key", "value", "odd", fname="testapi::pair")
    testapi.log.log_call("secret", masked=["secret"], fname="testapi::masked")
    testapi.log.log_call("number", 1, masked=[1], fname="testapi::number")

    logged = log_path.read_text(encoding="utf-8")
    assert "[step:-,-,1]" in logged
    assert "<<< testapi::single('single')" in logged
    assert "secret" not in logged.replace("testapi::masked", "")
    assert "[masked]" in logged
    assert "<<< testapi::pair(" in logged
