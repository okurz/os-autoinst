# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Test API functions matching testapi.pm."""

from __future__ import annotations

import base64
import hashlib
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING

from os_autoinst import log
from os_autoinst import vars as autoinst_vars

if TYPE_CHECKING:
    from collections.abc import Callable

DEFAULT_MAX_INTERVAL = 250
DEFAULT_ASSERT_TIMEOUT = 30
DEFAULT_TIMEOUT = 90
DEFAULT_WAIT_TIMEOUT = 90
DEFAULT_SERIAL_TIMEOUT = 90
TIMEOUT_INCREASE = 10
ONE_MINUTE = 60

_realname: str = "Bernhard M. Wiedemann"
_username: str | None = None
_password: str | None = None
_serialdev: str | None = None
_current_console: str | None = None
_stash: dict[str, object] = {}
last_matched_needle: dict[str, object] | None = None

cmd: dict[str, str] = {
    "ret": "\n",
    "spc": " ",
    "esc": "\x1b",
    "tab": "\t",
    "backspace": "\x08",
}


def get_realname() -> str:
    """Return configured realname credential."""
    return _realname


def set_realname(val: str) -> None:
    """Update configured realname credential."""
    global _realname  # ruff: ignore[global-statement]
    _realname = val


def get_username() -> str | None:
    """Return configured username credential."""
    return _username


def set_username(val: str | None) -> None:
    """Update configured username credential."""
    global _username  # ruff: ignore[global-statement]
    _username = val


def get_password() -> str | None:
    """Return configured password credential."""
    return _password


def set_password(val: str | None) -> None:
    """Update configured password credential."""
    global _password  # ruff: ignore[global-statement]
    _password = val


def _serialdev_default() -> str:
    """Derive the serial device name from the architecture variables."""
    if autoinst_vars.get_var("OFW") or re.search(r"s390x|pvm_hmc", str(autoinst_vars.get_var("BACKEND") or "")):
        return "hvc0"
    if check_var("ARCH", "s390x") and check_var("BACKEND", "qemu"):
        return "ttysclp0"
    return str(autoinst_vars.get_var("SERIALDEV") or "ttyS0")


def init() -> None:
    """Initialize the serial device from the job variables."""
    global _serialdev  # ruff: ignore[global-statement]
    _serialdev = _serialdev_default()


def get_serialdev() -> str | None:
    """Return configured serial device name."""
    return _serialdev


def set_serialdev(val: str | None) -> None:
    """Update configured serial device name."""
    global _serialdev  # ruff: ignore[global-statement]
    _serialdev = val


def get_var(key: str, default: object = None) -> object:
    """Retrieve test variable value."""
    return autoinst_vars.get_var(key, default)


def get_required_var(key: str) -> object:
    """Retrieve test variable, raising when unset."""
    val = autoinst_vars.get_var(key)
    if val is None:
        msg = f"Variable {key} is required but not set"
        raise RuntimeError(msg)
    return val


def check_var(key: str, value: object) -> bool:
    """Return True if variable equals value."""
    cur = autoinst_vars.get_var(key)
    return str(cur) == str(value) if cur is not None else False


def set_var(
    key: str,
    value: object,
    reload_needles: bool = False,  # ruff: ignore[boolean-type-hint-positional-argument,boolean-default-value-positional-argument]
) -> None:
    """Set test variable and optionally request backend needle reload."""
    autoinst_vars.set_var(key, value)
    if reload_needles:
        from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

        autotest.query_isotovideo("backend_reload_needles", {})


def _split_list(value: object) -> list[str]:
    """Split a variable on commas and semicolons, dropping trailing empties."""
    if not value:
        return []
    parts = re.split(r"[,;]", str(value))
    while parts and not parts[-1]:
        parts.pop()
    return parts


def get_var_array(key: str, default: object = None) -> list[str]:
    """Return the variable split on commas or semicolons, or the default list."""
    items = _split_list(autoinst_vars.get_var(key))
    return items or _split_list(default)


def check_var_array(key: str, value: object) -> bool:
    """Check if value is present in array variable."""
    items = get_var_array(key)
    return str(value) in items


def autoinst_url(path: str = "") -> str:
    """Return URL for worker HTTP asset server."""
    host = autoinst_vars.get_var("WORKER_HOSTNAME") or "localhost"
    instance = autoinst_vars.get_var("WORKER_INSTANCE") or "1"
    port = int(instance) * 10 + 20002 + 1
    token = autoinst_vars.get_var("JOBTOKEN") or ""
    clean_path = path.lstrip("/")
    return f"http://{host}:{port}/{token}/{clean_path}" if clean_path else f"http://{host}:{port}/{token}"


def data_url(path: str = "") -> str:
    """Return URL for test data directory."""
    return autoinst_url(f"data/{path.lstrip('/')}")


def stash(key: str | None = None, value: object = None) -> object:
    """Store or retrieve data in session stash."""
    if key is None:
        return dict(_stash)
    if value is not None:
        _stash[key] = value
    return _stash.get(key)


def delete_stash(key: str) -> object:
    """Remove key from session stash."""
    return _stash.pop(key, None)


def debug_stash() -> dict[str, object]:
    """Return copy of session stash."""
    return dict(_stash)


def hashed_string(string: str, count: int | None = None) -> str:
    """Return the truncated MD5 base64 digest with regex-safe characters."""
    digest = hashlib.md5(string.encode("utf-8"), usedforsecurity=False).digest()
    encoded = base64.b64encode(digest).decode("ascii").rstrip("=")
    encoded = encoded.replace("+", "_").replace("/", "~")
    return encoded[: count if count is not None else 5]


def is_serial_terminal() -> bool:
    """Return True if active console is a serial terminal."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    try:
        rsp = autotest.query_isotovideo("backend_is_serial_terminal")
        return bool(isinstance(rsp, dict) and rsp.get("yesorno"))
    except (RuntimeError, OSError):
        return False


def send_key(
    key: str,
    do_wait: bool = True,  # ruff: ignore[boolean-type-hint-positional-argument,boolean-default-value-positional-argument]
    max_interval: int | None = None,
) -> None:
    """Send key sequence to SUT."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    payload: dict[str, object] = {"key": key, "do_wait": int(do_wait)}
    if max_interval is not None:
        payload["max_interval"] = max_interval
    autotest.query_isotovideo("backend_send_key", payload)


def hold_key(key: str) -> None:
    """Press and hold key down."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_hold_key", {"key": key})


def release_key(key: str) -> None:
    """Release held key."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_release_key", {"key": key})


def type_string(  # ruff: ignore[too-many-arguments,too-many-positional-arguments]
    string: str,
    max_interval: int | None = None,
    wait_screen_change: bool = False,  # ruff: ignore[boolean-type-hint-positional-argument,boolean-default-value-positional-argument]
    wait_still_screen: float | None = None,
    timeout: float | None = None,
    similarity_level: float | None = None,
    secret: bool = False,  # ruff: ignore[boolean-type-hint-positional-argument,boolean-default-value-positional-argument]
    lf: bool = False,  # ruff: ignore[boolean-type-hint-positional-argument,boolean-default-value-positional-argument]
) -> None:
    """Type string characters into SUT console, masking secrets in the log."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    text = f"{string}\n" if lf else string
    interval = max_interval if max_interval is not None else DEFAULT_MAX_INTERVAL
    log.log_call(
        "string",
        text,
        "max_interval",
        interval,
        "wait_screen_change",
        int(wait_screen_change),
        "wait_still_screen",
        wait_still_screen or 0,
        "timeout",
        timeout or 30,
        "similarity_level",
        similarity_level or 47,
        masked=[text] if secret else None,
    )
    autotest.query_isotovideo("backend_type_string", {"text": text, "max_interval": interval})


def type_password(password: str | None = None, max_interval: int | None = None) -> None:
    """Type the password into the SUT without logging the string."""
    value = password if password is not None else (get_password() or "")
    type_string(value, max_interval=max_interval if max_interval is not None else 100, secret=True)


def enter_cmd(cmd_str: str, max_interval: int | None = None) -> None:
    """Type a command and finish it with a line feed."""
    type_string(cmd_str, max_interval=max_interval, lf=True)


def _calculate_clickpoint(
    matched_needle: dict[str, object],
    point_id: str | None = None,
) -> tuple[int, int]:
    """Calculate absolute screen coordinates for needle click point."""
    areas = matched_needle.get("area") or []
    area_to_use: dict[str, object] | None = None
    if isinstance(areas, list):
        for a in reversed(areas):
            if isinstance(a, dict):
                cp = a.get("click_point")
                if point_id and isinstance(cp, dict) and cp.get("id") == point_id:
                    area_to_use = a
                    break
                if not point_id and cp:
                    area_to_use = a
                    break
        if not area_to_use and areas:
            last_a = areas[-1]
            if isinstance(last_a, dict):
                area_to_use = last_a

    if not area_to_use:
        return 0, 0

    x = int(area_to_use.get("x", 0))  # type: ignore[arg-type]
    y = int(area_to_use.get("y", 0))  # type: ignore[arg-type]
    w = int(area_to_use.get("w", 0))  # type: ignore[arg-type]
    h = int(area_to_use.get("h", 0))  # type: ignore[arg-type]
    cp = area_to_use.get("click_point")
    if isinstance(cp, dict) and cp.get("xpos") and cp.get("ypos"):
        return x + int(cp["xpos"]), y + int(cp["ypos"])  # type: ignore[arg-type]
    return x + w // 2, y + h // 2


def _tags_text(mustmatch: object) -> str:
    """Join needle tags for a log or error message."""
    if isinstance(mustmatch, list):
        return ", ".join(map(str, mustmatch))
    return str(mustmatch)


def _check_or_assert(mustmatch: object, check: int, timeout: float, no_wait: int) -> dict[str, object] | None:
    """Send the check_screen command and turn the backend answer into results."""
    global last_matched_needle  # ruff: ignore[global-statement]
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    if not mustmatch or (isinstance(mustmatch, list) and not mustmatch):
        msg = "no tags specified"
        raise RuntimeError(msg)
    cur = autotest.get_current_test()
    scaled = _scale_timeout(timeout)
    log.log_call("mustmatch", mustmatch, "timeout", scaled, "check", check, "no_wait", no_wait)
    rsp = autotest.query_isotovideo(
        "check_screen",
        {"mustmatch": mustmatch, "check": check, "timeout": scaled, "no_wait": no_wait},
    )
    if not isinstance(rsp, dict):
        msg = f"unexpected response {rsp}"
        raise RuntimeError(msg)  # ruff: ignore[type-check-without-type-error]

    found = rsp.get("found")
    if found:
        tags = rsp.get("tags") or ([mustmatch] if isinstance(mustmatch, str) else mustmatch)
        if cur:
            cur.record_screenmatch(None, found, tags, rsp.get("candidates"))  # type: ignore[arg-type]
        last_matched_needle = found  # type: ignore[assignment]
        return found  # type: ignore[return-value]

    tags = rsp.get("tags") or []
    failed = rsp.get("failed_screens") or []
    if cur:
        for screen in failed:
            failure = screen if isinstance(screen, dict) else {}
            cur.record_screenfail(
                needles=failure.get("candidates"),  # type: ignore[arg-type]
                tags=tags,  # type: ignore[arg-type]
                result="unk" if check or screen is not failed[-1] else "fail",
                overall=None if check else "fail",
                frame=failure.get("frame"),  # type: ignore[arg-type]
            )
    if check:
        return None
    msg = f"no candidate needle with tag(s) '{_tags_text(mustmatch)}' matched"
    raise RuntimeError(msg)


def assert_screen(
    mustmatch: object,
    timeout: float | None = None,
    no_wait: int = 0,
) -> dict[str, object]:
    """Assert needle with specified tag matches before timeout."""
    result = _check_or_assert(mustmatch, 0, timeout if timeout is not None else DEFAULT_ASSERT_TIMEOUT, no_wait)
    return result or {}


def check_screen(
    mustmatch: object = None,
    timeout: float | None = None,
    no_wait: int = 0,
) -> dict[str, object] | None:
    """Check screen for a needle match without raising on timeout."""
    return _check_or_assert(mustmatch, 1, timeout if timeout is not None else 0, no_wait)


def match_has_tag(tag: str) -> bool:
    """Return True if last matched needle contains specified tag."""
    if not last_matched_needle:
        return False
    needle_val = last_matched_needle.get("needle")
    if hasattr(needle_val, "has_tag"):
        return bool(needle_val.has_tag(tag))  # type: ignore[union-attr]
    if isinstance(needle_val, dict):
        return tag in (needle_val.get("tags") or [])
    return False


def click_lastmatch(button: str = "left", **kwargs: object) -> None:
    """Click at click point of last matched needle."""
    if not last_matched_needle:
        return
    x, y = _calculate_clickpoint(last_matched_needle, kwargs.get("point_id"))  # type: ignore[arg-type]
    mouse_set(x, y)
    mouse_click(button)


def assert_and_click(
    mustmatch: object,
    button: str = "left",
    timeout: float | None = None,
    **kwargs: object,
) -> dict[str, object]:
    """Assert needle matches screen then click its designated point."""
    matched = assert_screen(mustmatch, timeout=timeout, **kwargs)
    click_lastmatch(button, **kwargs)
    return matched


def assert_and_dclick(
    mustmatch: object,
    button: str = "left",
    timeout: float | None = None,
    **kwargs: object,
) -> dict[str, object]:
    """Assert needle matches screen then double-click its designated point."""
    matched = assert_screen(mustmatch, timeout=timeout, **kwargs)
    if not last_matched_needle:
        return matched
    x, y = _calculate_clickpoint(last_matched_needle, kwargs.get("point_id"))  # type: ignore[arg-type]
    mouse_set(x, y)
    mouse_dclick(button)
    return matched


def save_screenshot() -> None:
    """Capture and record screenshot in active test module."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    cur = autotest.get_current_test()
    if cur:
        cur.take_screenshot()


def wait_still_screen(
    stilltime: float | None = None,
    timeout: float | None = None,
    similarity_level: float | None = None,
    no_wait: bool = False,  # ruff: ignore[boolean-type-hint-positional-argument,boolean-default-value-positional-argument]
) -> dict[str, object]:
    """Wait until screen contents stop changing."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    payload: dict[str, object] = {
        "stilltime": stilltime or 7,
        "timeout": timeout or DEFAULT_WAIT_TIMEOUT,
        "similarity_level": similarity_level or 42,
        "no_wait": int(no_wait),
    }
    rsp = autotest.query_isotovideo("backend_wait_still_screen", payload)
    return rsp if isinstance(rsp, dict) else {}


def assert_still_screen(
    stilltime: float | None = None,
    timeout: float | None = None,
    similarity_level: float | None = None,
) -> None:
    """Assert that screen stops changing before timeout."""
    res = wait_still_screen(stilltime, timeout, similarity_level)
    if res.get("timed_out"):
        msg = "Screen did not become still before timeout"
        raise RuntimeError(msg)


def wait_screen_change(
    callback: Callable[[], None] | None = None,
    timeout: float | None = None,
    similarity_level: float | None = None,
) -> dict[str, object]:
    """Wait until screen contents change."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    if callback:
        callback()
    payload: dict[str, object] = {
        "timeout": timeout or DEFAULT_WAIT_TIMEOUT,
        "similarity_level": similarity_level or 42,
    }
    rsp = autotest.query_isotovideo("backend_wait_screen_change", payload)
    return rsp if isinstance(rsp, dict) else {}


def assert_screen_change(
    callback: Callable[[], None] | None = None,
    timeout: float | None = None,
    similarity_level: float | None = None,
) -> None:
    """Assert that screen contents change before timeout."""
    res = wait_screen_change(callback, timeout, similarity_level)
    if res.get("timed_out"):
        msg = "Screen did not change before timeout"
        raise RuntimeError(msg)


def mouse_hide(
    do_wait: bool = True,  # ruff: ignore[boolean-type-hint-positional-argument,boolean-default-value-positional-argument]
) -> None:
    """Move cursor outside visible screen area."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_mouse_hide", {"do_wait": int(do_wait)})


def mouse_set(x: int, y: int) -> None:
    """Move mouse pointer to target screen coordinates."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_mouse_set", {"x": x, "y": y})


def mouse_click(button: str = "left", timeout: float | None = None) -> None:
    """Send mouse click with specified button."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_mouse_button", {"button": button, "action": "click", "timeout": timeout})


def mouse_dclick(button: str = "left", timeout: float | None = None) -> None:
    """Send mouse double-click with specified button."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_mouse_button", {"button": button, "action": "dclick", "timeout": timeout})


def mouse_tclick(button: str = "left", timeout: float | None = None) -> None:
    """Send mouse triple-click with specified button."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_mouse_button", {"button": button, "action": "tclick", "timeout": timeout})


def mouse_drag(  # ruff: ignore[too-many-arguments,too-many-positional-arguments]
    startmatch: object = None,
    endmatch: object = None,
    startx: int | None = None,
    starty: int | None = None,
    endx: int | None = None,
    endy: int | None = None,
    timeout: float | None = None,
) -> None:
    """Perform drag and drop between coordinates or needle matches."""
    sx, sy = startx, starty
    if sx is None or sy is None:
        if not startmatch:
            msg = "Missing drag start point coordinates or needle"
            raise RuntimeError(msg)
        s_needle = assert_screen(startmatch, timeout=timeout)
        sx, sy = _calculate_clickpoint(s_needle)

    ex, ey = endx, endy
    if ex is None or ey is None:
        if not endmatch:
            msg = "Missing drag end point coordinates or needle"
            raise RuntimeError(msg)
        e_needle = assert_screen(endmatch, timeout=timeout)
        ex, ey = _calculate_clickpoint(e_needle)

    mouse_set(sx, sy)
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_mouse_button", {"button": "left", "action": "down"})
    mouse_set(ex, ey)
    autotest.query_isotovideo("backend_mouse_button", {"button": "left", "action": "up"})


def script_run(cmd_str: str, *args: object, **kwargs: object) -> object:
    """Delegate script execution to active distribution."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    distri = autotest.get_distri()
    return distri.script_run(cmd_str, *args, **kwargs)


def assert_script_run(cmd_str: str, *args: object, **kwargs: object) -> object:
    """Delegate asserted script execution to active distribution."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    distri = autotest.get_distri()
    return distri.assert_script_run(cmd_str, *args, **kwargs)


def script_sudo(prog: str, wait: int = 10) -> object:
    """Delegate sudo execution to active distribution."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    distri = autotest.get_distri()
    return distri.script_sudo(prog, wait=wait)


def assert_script_sudo(prog: str, wait: int = 10) -> object:
    """Delegate asserted sudo execution to active distribution."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    distri = autotest.get_distri()
    return distri.assert_script_sudo(prog, wait=wait)


def background_script_run(cmd_str: str, **kwargs: object) -> str:
    """Delegate background script execution to active distribution."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    distri = autotest.get_distri()
    return distri.background_script_run(cmd_str, **kwargs)


def script_output(script_str: str, *args: object, **kwargs: object) -> str:
    """Delegate script stdout capture to active distribution."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    distri = autotest.get_distri()
    return distri.script_output(script_str, *args, **kwargs)


def validate_script_output(script_str: str, verify: object, *args: object, **kwargs: object) -> str:
    """Delegate validated script stdout capture to active distribution."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    distri = autotest.get_distri()
    return distri.validate_script_output(script_str, verify, *args, **kwargs)


def start_audiocapture() -> None:
    """Start audio recording in backend."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    cur = autotest.get_current_test()
    if cur:
        fn = cur.capture_filename()
        autotest.query_isotovideo("backend_start_audiocapture", {"filename": fn})


def assert_recorded_sound(mustmatch: object, _timeout: float | None = None) -> None:
    """Assert audio capture matches needle."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    cur = autotest.get_current_test()
    if cur:
        res = cur.stop_audiocapture()
        cur.verify_sound_image(str(res.get("audio")), mustmatch, check=False)


def check_recorded_sound(mustmatch: object, _timeout: float | None = None) -> object:
    """Check audio capture for needle match without fatal failure."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    cur = autotest.get_current_test()
    if cur:
        res = cur.stop_audiocapture()
        return cur.verify_sound_image(str(res.get("audio")), mustmatch, check=True)
    return None


def select_console(
    console_name: str,
    *_args: object,
    **_kwargs: object,
) -> None:
    """Select active console."""
    global _current_console  # ruff: ignore[global-statement]
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    _current_console = console_name
    autotest.selected_console = console_name
    response = autotest.query_isotovideo("backend_select_console", {"testapi_console": console_name})
    if isinstance(response, dict) and response.get("error"):
        raise RuntimeError(str(response["error"]))


def console(name: str | None = None) -> object:
    """Return console object from distribution."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    target = name or _current_console or "sut"
    return autotest.get_distri().get_console(target)


def reset_consoles() -> None:
    """Reset all registered consoles."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_reset_consoles")


def current_console() -> str | None:
    """Return active console name."""
    return _current_console


def wait_serial(regexp: object = None, *_args: object, **kwargs: object) -> object:
    """Wait for serial console output matching regular expression."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    payload: dict[str, object] = {
        "regexp": str(regexp) if regexp else "",
        "timeout": kwargs.get("timeout", DEFAULT_SERIAL_TIMEOUT),
    }
    for k in ("no_regex", "quiet", "record_output", "buffer_size"):
        if k in kwargs:
            payload[k] = kwargs[k]
    rsp = autotest.query_isotovideo("backend_wait_serial", payload)
    if isinstance(rsp, dict) and rsp.get("matched"):
        string = str(rsp.get("string", ""))
        cur = autotest.get_current_test()
        if cur:
            cur.record_serialresult(str(regexp), "ok", string, **kwargs)
        return string
    return None


def record_soft_failure(reason: str | None = None) -> None:
    """Record soft failure in active test module."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    log.log_call("reason", reason)
    cur = autotest.get_current_test()
    if cur:
        cur.record_soft_failure_result(reason)


def force_soft_failure(reason: str | None = None) -> None:
    """Record forced soft failure overriding prior fail state."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    log.log_call("reason", reason)
    cur = autotest.get_current_test()
    if cur:
        cur.record_soft_failure_result(reason, force_status=True)


def record_info(title: str, text: str | None = None, result: str | None = None) -> None:
    """Record informational result file in active test module."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    status = result or "ok"
    if status not in {"ok", "fail", "softfail"}:
        msg = f"unsupported $result '{status}'"
        raise RuntimeError(msg)
    log.log_call("title", title, "output", text or "", "result", status)
    cur = autotest.get_current_test()
    if cur:
        cur.record_resultfile(title, text or "", result=status)


def become_root() -> None:
    """Delegate root elevation to active distribution."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.get_distri().become_root()


def become_user(user: str) -> None:
    """Delegate user switch to active distribution."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.get_distri().become_user(user)


def x11_start_program(*args: object, **kwargs: object) -> None:
    """Delegate GUI program startup to active distribution."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.get_distri().x11_start_program(*args, **kwargs)


def ensure_installed(*args: str) -> None:
    """Delegate package installation to active distribution."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.get_distri().ensure_installed(*args)


def _scale_timeout(timeout: float) -> float:
    """Scale a timeout by the TIMEOUT_SCALE variable like bmwqemu::scale_timeout."""
    scale = autoinst_vars.get_var("TIMEOUT_SCALE") or 1
    return float(timeout) * float(scale)  # type: ignore[arg-type]


def check_shutdown(timeout: float | None = None) -> bool:
    """Poll the backend until it reports shutdown or the timeout expires."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    remaining = ONE_MINUTE if timeout is None else timeout
    log.log_call("timeout", remaining)
    remaining = _scale_timeout(remaining)
    while remaining >= 0:
        is_shutdown = int(autotest.query_isotovideo("backend_is_shutdown") or 0)  # type: ignore[call-overload]
        if is_shutdown < 0:
            log.diag("Backend does not implement is_shutdown - just sleeping")
            time.sleep(remaining)
        if is_shutdown:
            return True
        time.sleep(1)
        remaining -= 1
    return False


def assert_shutdown(timeout: float | None = None) -> None:
    """Assert that the SUT powers off, recording a screenshot either way."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    cur = autotest.get_current_test()
    if check_shutdown(timeout):
        if cur:
            cur.take_screenshot("ok")
        return
    if cur:
        cur.take_screenshot("fail")
    msg = "Machine didn't shut down!"
    raise RuntimeError(msg)


def power(action: str) -> None:
    """Control SUT power state."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_power", {"action": action})


def eject_cd() -> None:
    """Eject CD-ROM medium."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_eject_cd")


def disconnect_usb() -> None:
    """Disconnect attached USB device."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_disconnect_usb")


def switch_network() -> None:
    """Toggle VM network device state."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_switch_network")


def save_memory_dump() -> None:
    """Save guest VM memory dump."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_save_memory_dump")


def freeze_vm() -> None:
    """Pause guest VM CPU execution."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_freeze_vm")


def resume_vm() -> None:
    """Resume guest VM CPU execution."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_resume_vm")


def save_storage() -> None:
    """Commit guest VM disks snapshot."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    autotest.query_isotovideo("backend_save_storage")


def save_tmp_file(filename: str, content: str) -> str:
    """Save temporary file under worker testresults folder."""
    from os_autoinst.basetest import result_dir  # ruff: ignore[import-outside-top-level]

    path = result_dir() / filename
    path.write_text(content, encoding="utf-8")
    return str(path)


def get_test_data(filename: str) -> str:
    """Read content from CASEDIR or test data file."""
    casedir = autoinst_vars.get_var("CASEDIR") or ""
    path = Path(str(casedir)) / "data" / filename
    if not path.is_file():
        path = Path("t/data") / filename
    return path.read_text(encoding="utf-8")


def _show_curl_progress_meter() -> str:
    """Return the curl option that meters progress onto the serial device."""
    if get_var("UPLOAD_METER"):
        return f"-o /dev/{get_serialdev()} "
    return ""


def upload_logs(file: str | Path, **args: object) -> str | None:
    """Upload a log file from the SUT and return the upload name."""
    failok = args.get("failok") or 0
    timeout = args.get("timeout") or DEFAULT_TIMEOUT
    if get_var("OFFLINE_SUT"):
        record_info("upload skipped", f"Skipped uploading log file '{file}' as we are offline")
        return None
    log.log_call("file", str(file), "failok", failok, "timeout", timeout)
    basename = Path(str(file)).name
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    current = autotest.get_current_test()
    upname = str(args.get("log_name") or f"{getattr(current, 'name', '')}-{basename}")
    command = f"curl --form upload=@{file} --form upname={upname} "
    if failok:
        command += f"--max-time {timeout} "
        timeout = float(timeout) + TIMEOUT_INCREASE  # type: ignore[arg-type]
    command += _show_curl_progress_meter()
    command += autoinst_url(f"/uploadlog/{basename}")
    if failok:
        script_run(command, timeout)
    else:
        assert_script_run(command, timeout)
    return upname


def upload_asset(file: str | Path, public: object = None, nocheck: object = None) -> object:
    """Upload an asset from the SUT, optionally public and without a check."""
    if get_var("OFFLINE_SUT"):
        record_info("upload skipped", f"Skipped uploading asset '{file}' as we are offline")
        return None
    log.log_call("file", str(file), "public", public, "nocheck", nocheck)
    command = f"curl --form upload=@{file} "
    if public:
        command += "--form target=assets_public "
    command += _show_curl_progress_meter()
    command += autoinst_url(f"/upload_asset/{Path(str(file)).name}")
    if nocheck:
        type_string(f"{command}\n")
        return None
    return assert_script_run(command)


def _parse_junit(path: Path) -> list[dict[str, object]]:
    """Parse a JUnit XML file into openQA extra test results."""
    from xml.etree import ElementTree as ET  # ruff: ignore[import-outside-top-level,suspicious-xml-etree-import]

    try:
        root = ET.parse(path).getroot()  # ruff: ignore[suspicious-xml-element-tree-usage]
    except (ET.ParseError, OSError) as err:
        msg = f"Could not parse {path}: {err}"
        raise RuntimeError(msg) from err
    results: list[dict[str, object]] = []
    for case in root.iter("testcase"):
        tags = {child.tag for child in case}
        result = "fail" if tags & {"failure", "error"} else "skipped" if "skipped" in tags else "ok"
        entry: dict[str, object] = {
            "name": case.get("name") or "",
            "script": case.get("classname") or case.get("file") or path.name,
            "result": result,
        }
        if case.get("time") is not None:
            entry["run_time"] = case.get("time")
        results.append(entry)
    return results


def parse_junit_log(path: str | Path) -> None:
    """Upload a JUnit log and register the per-suite results."""
    parse_extra_log("JUnit", path)


def parse_extra_log(format_name: str, file: str | Path, **args: object) -> None:
    """Upload a result log and register its per-suite results."""
    if format_name not in {"JUnit", "XUnit"}:
        msg = f"unsupported log format {format_name}"
        raise RuntimeError(msg)
    upname = upload_logs(file, **args)
    if upname is None:
        return
    uploaded = Path("ulogs") / upname
    path = uploaded if uploaded.is_file() else Path(str(file))
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    current = autotest.get_current_test()
    if current:
        current.register_extra_test_results(_parse_junit(path))


def send_key_until_needlematch(
    tag: str,
    key: str,
    counter: int | None = None,
    timeout: float | None = None,
) -> dict[str, object]:
    """Repeatedly send key until target needle matches."""
    count = counter or 10
    for _ in range(count):
        send_key(key)
        matched = check_screen(tag, timeout=timeout or 3)
        if matched:
            return matched
    msg = f"needle with tag '{tag}' not matched within counter limit"
    raise RuntimeError(msg)


def diag(*args: object) -> None:
    """Log informational message."""
    log.diag(*args)


def query_isotovideo(cmd_str: str, args: dict[str, object] | None = None) -> object:
    """Send command query to isotovideo over JSON-RPC."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    return autotest.query_isotovideo(cmd_str, args)
