# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Test variables, credentials, serial device and URL helpers matching testapi.pm."""

from __future__ import annotations

import base64
import hashlib
import re

from os_autoinst import log
from os_autoinst import vars as autoinst_vars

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
_stash: dict[str, object] = {}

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


def _scale_timeout(timeout: float) -> float:
    """Scale a timeout by the TIMEOUT_SCALE variable like bmwqemu::scale_timeout."""
    scale = autoinst_vars.get_var("TIMEOUT_SCALE") or 1
    return float(timeout) * float(scale)  # type: ignore[arg-type]


def diag(*args: object) -> None:
    """Log informational message."""
    log.diag(*args)


def query_isotovideo(cmd_str: str, args: dict[str, object] | None = None) -> object:
    """Send command query to isotovideo over JSON-RPC."""
    from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

    return autotest.query_isotovideo(cmd_str, args)
