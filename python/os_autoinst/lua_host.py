# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Lua host: run Lua test modules through the shim against the Python test API."""

from __future__ import annotations

import json
import os
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import]
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

SHIM_DIR = Path(__file__).resolve().parent
ERR_DISCONNECTED = "lua host disconnected"


class LuaHost:
    """Lua child process that loads the generated shim and forwards the test API."""

    def __init__(self, casedir: str | Path | None = None) -> None:
        """Initialize host paths and process placeholder."""
        self.casedir = Path(casedir) if casedir else None
        self.process: subprocess.Popen[str] | None = None

    def _lua_path(self) -> str:
        """Return LUA_PATH with the generated shim and an optional casedir lib."""
        shim = f"{SHIM_DIR}/?.lua"
        if self.casedir:
            return f"{self.casedir}/lib/?.lua;{shim};;"
        return f"{shim};;"

    def _dispatch_call(self, func: str, args: list[object]) -> object:  # ruff: ignore[no-self-use]
        """Call one Python testapi function named by the Lua shim."""
        from os_autoinst import testapi  # ruff: ignore[import-outside-top-level]

        fn: Callable[..., object] | None = getattr(testapi, func, None)
        if callable(fn):
            return fn(*args)
        return None

    def run_script(self, script_path: str | Path) -> dict[str, object]:
        """Execute a Lua test script and answer its shim calls until it exits."""
        env = dict(os.environ)
        env["LUA_PATH"] = self._lua_path()
        lua = shutil.which("lua") or "lua"
        self.process = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true]
            [lua, "-l", "os_autoinst", str(script_path)],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        output = self._serve()
        retcode = self.process.wait()
        self.process = None
        return {
            "status": "ok" if retcode == 0 else "error",
            "exit_code": retcode,
            "stdout": output,
        }

    def _serve(self) -> str:
        """Answer RPC lines from the shim and collect ordinary output lines."""
        process = self.process
        if process is None:
            msg = ERR_DISCONNECTED
            raise RuntimeError(msg)
        stdout = process.stdout
        stdin = process.stdin
        lines: list[str] = []
        for line in stdout:  # type: ignore[union-attr]
            text = line.strip()
            if text.startswith("RPC:"):
                call = json.loads(text[4:])
                ret = self._dispatch_call(str(call["func"]), list(call.get("args") or []))
                stdin.write(json.dumps({"ret": ret}) + "\n")  # type: ignore[union-attr]
                stdin.flush()  # type: ignore[union-attr]
            else:
                lines.append(text)
        return "\n".join(lines)

    def close(self) -> None:
        """Terminate an active Lua child, escalating to kill when it ignores SIGTERM."""
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.process = None
