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
    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {})


def test_credentials_and_device() -> None:
    testapi.set_realname("Custom Name")
    assert testapi.get_realname() == "Custom Name"
    testapi.set_username("custom_user")
    assert testapi.get_username() == "custom_user"
    testapi.set_password("custom_pass")
    assert testapi.get_password() == "custom_pass"
    testapi.set_serialdev("ttyS1")
    assert testapi.get_serialdev() == "ttyS1"


def test_variables_and_stash(monkeypatch: pytest.MonkeyPatch) -> None:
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

    vars.set_var("LIST", "a, b; c d")
    assert testapi.get_var_array("LIST") == ["a", "b", "c", "d"]
    assert testapi.check_var_array("LIST", "b")
    assert not testapi.check_var_array("LIST", "z")
    assert testapi.get_var_array("NONEXIST") == []

    assert "http://" in testapi.autoinst_url("path/to/asset")
    assert "data/sample" in testapi.data_url("sample")

    testapi.stash("key1", "val1")
    assert testapi.stash("key1") == "val1"
    assert testapi.debug_stash() == {"key1": "val1"}
    assert testapi.stash() == {"key1": "val1"}
    assert testapi.delete_stash("key1") == "val1"
    assert testapi.delete_stash("key1") is None

    assert len(testapi.hashed_string("test")) == 8


def test_input_and_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, Any]] = []
    monkeypatch.setattr(autotest, "query_isotovideo", lambda cmd, payload=None: calls.append((cmd, payload)))

    testapi.send_key("ret", do_wait=True, max_interval=100)
    testapi.hold_key("ctrl")
    testapi.release_key("ctrl")
    testapi.type_string("hello", max_interval=50, wait_screen_change=True)
    testapi.type_password("secret")
    testapi.type_password()
    testapi.enter_cmd("ls")
    assert len(calls) >= 7

    assert not testapi.is_serial_terminal()
    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {"yesorno": 1})
    assert testapi.is_serial_terminal()
    monkeypatch.setattr(autotest, "query_isotovideo", MagicMock(side_effect=RuntimeError("err")))
    assert not testapi.is_serial_terminal()


def test_clickpoint_and_screen(monkeypatch: pytest.MonkeyPatch) -> None:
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

    # assert_screen success
    fake_found: dict[str, object] = {
        "needle": {"name": "n1", "tags": ["tag1"]},
        "area": [{"x": 1, "y": 2, "w": 3, "h": 4}],
    }
    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {"found": fake_found})
    fake_cur = MagicMock()
    monkeypatch.setattr(autotest, "get_current_test", lambda: fake_cur)

    res = testapi.assert_screen("tag1")
    assert res == fake_found
    assert testapi.last_matched_needle == fake_found
    assert testapi.match_has_tag("tag1")
    assert not testapi.match_has_tag("other")

    mock_obj = MagicMock()
    mock_obj.has_tag.return_value = True
    testapi.last_matched_needle = {"needle": mock_obj}
    assert testapi.match_has_tag("tag1")

    testapi.last_matched_needle = None
    assert not testapi.match_has_tag("tag1")

    # check_screen
    assert testapi.check_screen("tag1") is not None
    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {})
    assert testapi.check_screen("missing") is None

    with pytest.raises(RuntimeError, match="no candidate needle"):
        testapi.assert_screen("missing")


def test_mouse_and_drag(monkeypatch: pytest.MonkeyPatch) -> None:
    mouse_calls: list[tuple[Any, Any]] = []
    monkeypatch.setattr(autotest, "query_isotovideo", lambda cmd, payload=None: mouse_calls.append((cmd, payload)))

    testapi.mouse_hide()
    testapi.mouse_set(100, 200)
    testapi.mouse_click("left")
    testapi.mouse_dclick("left")
    testapi.mouse_tclick("left")

    fake_needle = {"needle": {"name": "n1"}, "area": [{"x": 10, "y": 20, "w": 30, "h": 40}]}
    monkeypatch.setattr(testapi, "assert_screen", lambda *args, **kwargs: fake_needle)
    testapi.click_lastmatch()
    testapi.last_matched_needle = fake_needle
    testapi.click_lastmatch()

    testapi.assert_and_click("tag1")
    testapi.assert_and_dclick("tag1")
    testapi.save_screenshot()

    testapi.mouse_drag(startx=10, starty=20, endx=30, endy=40)
    testapi.mouse_drag(startmatch="start_tag", endmatch="end_tag")

    with pytest.raises(RuntimeError, match="Missing drag start point"):
        testapi.mouse_drag(startmatch=None, endmatch="end_tag")

    with pytest.raises(RuntimeError, match="Missing drag end point"):
        testapi.mouse_drag(startx=1, starty=1, endmatch=None)


def test_still_and_screen_change(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(autotest, "query_isotovideo", lambda cmd, payload=None: {"sim": 42, "timed_out": 0})
    testapi.assert_still_screen(7, 90)

    cb_called = False

    def on_change() -> None:
        nonlocal cb_called
        cb_called = True

    testapi.assert_screen_change(on_change, 90)
    assert cb_called

    monkeypatch.setattr(autotest, "query_isotovideo", lambda cmd, payload=None: {"timed_out": 1})
    with pytest.raises(RuntimeError, match="Screen did not become still"):
        testapi.assert_still_screen()
    with pytest.raises(RuntimeError, match="Screen did not change"):
        testapi.assert_screen_change()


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
    autotest.get_distri().add_console("sut", "tty-console")
    assert testapi.console() is not None
    testapi.reset_consoles()


def test_serial_and_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    cur = MagicMock()
    monkeypatch.setattr(autotest, "get_current_test", lambda: cur)

    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {"matched": 1, "string": "OK:0:"})
    assert testapi.wait_serial("OK:(.*):") == "OK:0:"
    assert cur.record_serialresult.called

    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {"matched": 0})
    assert testapi.wait_serial("FAIL") is None

    testapi.record_soft_failure("soft reason")
    testapi.force_soft_failure("forced reason")
    testapi.record_info("Info Title", "info body")
    assert cur.record_soft_failure_result.call_count == 2
    assert cur.record_resultfile.called

    testapi.parse_junit_log("junit.xml")
    testapi.parse_extra_log("format1", "log.txt")
    testapi.upload_asset("file.txt")
    testapi.upload_logs("log.txt")


def test_vm_lifecycle_and_power(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {"shutdown": 1})
    assert testapi.check_shutdown()
    testapi.assert_shutdown()

    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {"shutdown": 0})
    assert not testapi.check_shutdown()
    with pytest.raises(RuntimeError, match="Machine did not shut down"):
        testapi.assert_shutdown()

    testapi.poweroff()
    testapi.power("reset")
    testapi.eject_cd()
    testapi.disconnect_usb()
    testapi.switch_network()
    testapi.save_memory_dump()
    testapi.freeze_vm()
    testapi.resume_vm()
    testapi.save_storage()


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
    p = testapi.save_tmp_file("sample.txt", "content")
    assert Path(p).is_file()

    vars.set_var("CASEDIR", str(tmp_path))
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "data.txt").write_text("casedir data", encoding="utf-8")
    assert testapi.get_test_data("data.txt") == "casedir data"

    (tmp_path / "data" / "data.txt").unlink()
    # fallback to t/data
    assert "area" in testapi.get_test_data("bootmenu.ref.json")

    # send_key_until_needlematch success
    attempts = [None, {"found": 1}]
    monkeypatch.setattr(testapi, "check_screen", lambda *args, **kwargs: attempts.pop(0))
    monkeypatch.setattr(testapi, "send_key", lambda *args, **kwargs: None)
    assert testapi.send_key_until_needlematch("tag", "ret", counter=3) == {"found": 1}

    # send_key_until_needlematch failure
    monkeypatch.setattr(testapi, "check_screen", lambda *args, **kwargs: None)
    with pytest.raises(RuntimeError, match="not matched within counter limit"):
        testapi.send_key_until_needlematch("tag", "ret", counter=2)


def test_testapi_edge_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    # set_var without reload_needles
    testapi.set_var("KEY", "val", reload_needles=False)

    # send_key without max_interval
    testapi.send_key("ret")

    # _calculate_clickpoint with non-matching point_id and non-list areas
    assert testapi._calculate_clickpoint({"area": "not_a_list"}) == (0, 0)
    assert testapi._calculate_clickpoint({"area": ["not_a_dict"]}) == (0, 0)
    assert testapi._calculate_clickpoint({"area": [{"x": 1, "y": 2, "w": 3, "h": 4}]}, "unknown_id") == (2, 4)

    # save_screenshot when cur is present
    fake_cur = MagicMock()
    monkeypatch.setattr(autotest, "get_current_test", lambda: fake_cur)
    testapi.save_screenshot()
    assert fake_cur.take_screenshot.called

    # assert_screen when cur is None
    monkeypatch.setattr(autotest, "get_current_test", lambda: None)
    fake_found: dict[str, object] = {"needle": "plain_string", "area": []}
    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {"found": fake_found})
    assert testapi.assert_screen("t1") == fake_found
    assert not testapi.match_has_tag("t1")

    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {})
    with pytest.raises(RuntimeError):
        testapi.assert_screen("t1")

    # assert_and_dclick when last_matched_needle is None
    testapi.last_matched_needle = None
    monkeypatch.setattr(testapi, "assert_screen", lambda *args, **kwargs: {})
    testapi.assert_and_dclick("t1")

    # save_screenshot, start_audiocapture, assert_recorded_sound, record_*, parse_* when cur is None
    testapi.save_screenshot()
    testapi.start_audiocapture()
    testapi.assert_recorded_sound("s1")
    testapi.record_soft_failure("r")
    testapi.force_soft_failure("r")
    testapi.record_info("t")
    testapi.parse_junit_log("f")
    testapi.parse_extra_log("fmt", "f")

    # wait_serial with extra kwargs and cur is None
    monkeypatch.setattr(autotest, "query_isotovideo", lambda *args, **kwargs: {"matched": 1, "string": "OK"})
    assert testapi.wait_serial("OK", no_regex=1, quiet=1, record_output=1, buffer_size=100) == "OK"

    testapi.diag("log message")
    assert testapi.query_isotovideo("echo") is not None
