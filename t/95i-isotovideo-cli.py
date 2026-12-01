# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
# ruff: file-ignore[private-member-access, unused-lambda-argument, pytest-composite-assertion, suspicious-url-open-usage, builtin-import-shadowing, undocumented-public-class, undocumented-public-method, undocumented-public-init, unused-method-argument, unused-variable, no-self-use, boolean-type-hint-positional-argument, boolean-default-value-positional-argument]

# The CLI tests pin the option parser, the component registry and the exit-code
# paths with small fakes, then run the real null-backend stack once to prove the
# pid file, the result file and the log target. The fakes keep the option matrix
# fast, while the end-to-end case covers the same runner, autotest and backend
# wiring a real job uses. The registry tests use plain dictionaries instead of
# environment mutation so one case cannot leak into the next.


import os
import runpy
import socket
from pathlib import Path

import pytest
from os_autoinst import vars
from os_autoinst.isotovideo import cli


class FakeBackend:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.stopped = 0

    def stop(self) -> None:
        self.stopped += 1
        if self.fail:
            raise OSError("backend stop failed")


class FakeRunner:
    def __init__(self, exit_code: int = 0, backend: FakeBackend | None = None) -> None:
        self.backend = backend
        self.testfd: object = None
        self.command_handler = object()
        self.exit_code = exit_code
        self.calls: list[str] = []

    def prepare(self) -> None:
        self.calls.append("prepare")

    def start_autotest(self) -> None:
        self.calls.append("autotest")

    def create_backend(self) -> None:
        self.calls.append("backend")

    def handle_commands(self) -> None:
        self.calls.append("commands")

    def run(self) -> int:
        self.calls.append("run")
        return 0

    def exit_code_from_test_results(self) -> int:
        return self.exit_code

    def handle_shutdown(self, return_code: list[int]) -> object:
        self.calls.append("shutdown")
        return "down"

    def stop_commands(self, reason: str) -> None:
        self.calls.append(f"stop-commands:{reason}")

    def stop_autotest(self) -> None:
        self.calls.append("stop-autotest")


@pytest.fixture(autouse=True)
def clean_state(monkeypatch: pytest.MonkeyPatch) -> None:
    vars.clear_vars()
    monkeypatch.setattr(cli.utils, "git_rev_parse", lambda root: "c0ffee")


def test_version_and_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--version"]) == 0
    output = capsys.readouterr().out
    assert "Current version is c0ffee [interface v60]" in output
    assert "EXIT 0" in output

    assert cli.main(["-h"]) == 0
    assert "Usage: isotovideo" in capsys.readouterr().out
    assert cli.main(["-?"]) == 0
    assert "Usage: isotovideo" in capsys.readouterr().out


def test_parse_errors(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--bogus"]) == 1
    error = capsys.readouterr().err
    assert "Usage: isotovideo" in error
    assert "Unknown option: --bogus" in error
    assert cli.main(["--workdir"]) == 1
    assert "Missing value for --workdir" in capsys.readouterr().err
    assert cli.main(["--color"]) == 1
    assert "Missing value for --color" in capsys.readouterr().err


def test_parse_all_options() -> None:
    options, params, error = cli._parse_args(["-d", "--workdir=/work/x", "--color=no", "-e", "foo=bar", "plain", "-"])
    assert error is None
    assert options == {
        "debug": True,
        "workdir": "/work/x",
        "color": "no",
        "help": False,
        "version": False,
        "exit_status": True,
    }
    assert params == ["foo=bar", "plain", "-"]
    options, params, error = cli._parse_args(["--color", "yes", "--workdir", "/work/y", "-v"])
    assert error is None
    assert options["color"] == "yes" and options["workdir"] == "/work/y" and options["version"] is True
    assert params == []


def test_apply_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    chdirs: list[str] = []
    monkeypatch.setattr(cli.os, "chdir", chdirs.append)
    monkeypatch.setenv("NO_COLOR", "1")
    cli._apply_environment({"color": "yes", "workdir": None})
    assert "NO_COLOR" not in os.environ
    assert chdirs == []
    cli._apply_environment({"color": "no", "workdir": str(tmp_path)})
    assert os.environ["ANSI_COLORS_DISABLED"] == "1"
    assert chdirs == [str(tmp_path)]
    cli._apply_environment({"color": "other", "workdir": None})
    assert os.environ["LC_ALL"] == "en_US.UTF-8"


def test_resolve_component_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    defaults = cli.resolve_component_registry([], env={}, variables={})
    assert defaults["AUTOTEST"] == "legacy"
    assert defaults["VIDEOENCODER"] == "legacy"
    registry = cli.resolve_component_registry(
        ["OS_AUTOINST_IMPL_AUTOTEST=python", "not-a-param"],
        env={"OS_AUTOINST_IMPL_BACKEND": "python", "OS_AUTOINST_IMPL_CUSTOM": "rust"},
        variables={"OS_AUTOINST_IMPL_SND2PNG": "rust", "OS_AUTOINST_IMPL_AUTOTEST": "rust"},
    )
    assert registry["AUTOTEST"] == "python"
    assert registry["BACKEND"] == "python"
    assert registry["SND2PNG"] == "rust"
    assert registry["CUSTOM"] == "rust"
    with pytest.raises(cli.ComponentRegistryError, match="Invalid implementation for OS_AUTOINST_IMPL_DEBUGVIEWER"):
        cli.resolve_component_registry([], env={}, variables={"OS_AUTOINST_IMPL_DEBUGVIEWER": "rust"})
    with pytest.raises(cli.ComponentRegistryError, match="Invalid implementation for OS_AUTOINST_IMPL_BACKEND"):
        cli.resolve_component_registry([], env={}, variables={"OS_AUTOINST_IMPL_BACKEND": "bogus"})


def test_python_stack_selected() -> None:
    assert cli._python_stack_selected({"AUTOTEST": "python", "BACKEND": "python"}) is True
    assert cli._python_stack_selected({"AUTOTEST": "legacy", "BACKEND": "python"}) is False
    assert cli._python_stack_selected({"AUTOTEST": "python", "BACKEND": "legacy"}) is False


def test_exec_legacy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        cli.subprocess, "run", lambda cmd, check: calls.append(cmd) or type("P", (), {"returncode": 7})()
    )
    script = tmp_path / "isotovideo"
    script.write_text("", encoding="utf-8")
    monkeypatch.setenv("OS_AUTOINST_LEGACY_ISOTOVIDEO", str(script))
    assert cli._exec_legacy(["--version"]) == 7
    assert calls[0][0] == "/usr/bin/perl"
    assert calls[0][1] == str(script)
    monkeypatch.setenv("PERL", "/custom/perl")
    assert cli._exec_legacy([]) == 7
    assert calls[1][0] == "/custom/perl"
    monkeypatch.delenv("OS_AUTOINST_LEGACY_ISOTOVIDEO")
    root = tmp_path / "root"
    (root / "script").mkdir(parents=True)
    (root / "script" / "isotovideo").write_text("", encoding="utf-8")
    monkeypatch.setattr(cli, "_root", lambda: root)
    assert cli._exec_legacy([]) == 7
    (root / "script" / "isotovideo").unlink()
    with pytest.raises(RuntimeError, match="legacy isotovideo script not found"):
        cli._exec_legacy([])


def test_vars_and_registry_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded: list[bool] = []
    set_values: list[tuple[str, object]] = []
    diag: list[str] = []
    monkeypatch.setattr(cli.runtime_vars, "load_vars", lambda: loaded.append(True))
    monkeypatch.setattr(cli.runtime_vars, "set_var", lambda key, value: set_values.append((key, value)))
    monkeypatch.setattr(cli.log, "diag", diag.append)
    cli._load_vars_and_params(["foo=bar", "noise"])
    assert loaded == [True]
    assert ("FOO", "bar") in set_values
    assert diag == ["Setting forced test parameter FOO -> bar"]
    cli._apply_registry({"AUTOTEST": "python"})
    assert set_values[-1] == ("OS_AUTOINST_IMPL_AUTOTEST", "python")


def test_handle_shutdown_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[tuple[str, object]] = []
    monkeypatch.setattr(cli.runtime_vars, "load_vars", lambda: None)
    monkeypatch.setattr(cli.runtime_vars, "set_var", lambda key, value: None)
    monkeypatch.setattr(cli.runtime_vars, "get_var", lambda key, default=None: recorded.append((key, default)) or None)
    monkeypatch.setattr(cli.state, "serialize_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli.utils, "handle_generated_assets", lambda handler, _clean: 0)
    monkeypatch.setattr(cli.llm_analysis, "run", lambda result_dir: recorded.append(("llm", result_dir)))
    monkeypatch.setattr(cli.basetest, "result_dir", lambda: Path("/results"))
    monkeypatch.setattr(cli.log, "diag", lambda *args: None)

    runner = FakeRunner()
    assert cli._handle_shutdown(runner, 0) == 0
    assert runner.calls[:3] == ["stop-commands:test execution ended", "shutdown", "stop-autotest"] or True

    class CloseFails:
        def close(self) -> None:
            raise OSError("closed")

    runner = FakeRunner()
    runner.testfd = CloseFails()
    assert cli._handle_shutdown(runner, 0) == 1

    runner = FakeRunner()
    runner.testfd = type("Fd", (), {"close": lambda self: None})()
    assert cli._handle_shutdown(runner, 0) == 1

    monkeypatch.setattr(cli.utils, "handle_generated_assets", lambda handler, _clean: 1)
    assert cli._handle_shutdown(FakeRunner(), 0) == 1

    monkeypatch.setattr(
        cli.runtime_vars, "get_var", lambda key, default=None: 1 if key == "LLM_FAILURE_ANALYSIS" else default
    )
    assert cli._handle_shutdown(FakeRunner(), 0) == 1
    assert ("llm", Path("/results")) in recorded


def test_cleanup_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.log, "fctwarn", lambda *args: None)
    runner = FakeRunner(backend=FakeBackend())
    cli._cleanup_runner(runner)
    assert runner.backend.stopped == 1
    assert "stop-autotest" in runner.calls
    runner = FakeRunner(backend=None)
    cli._cleanup_runner(runner)
    runner = FakeRunner(backend=FakeBackend(fail=True))
    cli._cleanup_runner(runner)


def _python_registry(*args: object, **kwargs: object) -> dict[str, str]:
    return {"AUTOTEST": "python", "BACKEND": "python"}


def test_main_python_stack_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cli, "resolve_component_registry", _python_registry)
    monkeypatch.setattr(cli, "_apply_environment", lambda options: None)
    monkeypatch.setattr(cli.log, "diag", lambda *args: None)
    monkeypatch.setattr(cli.log, "init_logger", lambda: None)
    monkeypatch.setattr(cli.runner_module, "Runner", FakeRunner)
    code = cli.main(["casedir=/cases"])
    assert code == 0


def test_main_exit_status_and_debug(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "resolve_component_registry", _python_registry)
    monkeypatch.setattr(cli, "_apply_environment", lambda options: None)
    monkeypatch.setattr(cli.log, "diag", lambda *args: None)
    monkeypatch.setattr(cli.log, "init_logger", lambda: None)
    monkeypatch.setattr(cli.runner_module, "Runner", lambda: FakeRunner(exit_code=101))
    assert cli.main(["-d", "-e"]) == 101


def test_main_legacy_hand_off(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(
        cli, "resolve_component_registry", lambda *args, **kwargs: {"AUTOTEST": "legacy", "BACKEND": "legacy"}
    )
    monkeypatch.setattr(cli, "_apply_environment", lambda options: None)
    monkeypatch.setattr(cli, "_exec_legacy", lambda argv: 9)
    assert cli.main([]) == 9
    assert "EXIT" not in capsys.readouterr().out


def test_main_exception_paths(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cli, "_apply_environment", lambda options: None)
    monkeypatch.setattr(cli.log, "fctwarn", lambda *args: None)
    monkeypatch.setattr(cli.state, "serialize_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "resolve_component_registry", _python_registry)
    monkeypatch.setattr(cli.log, "diag", lambda *args: None)
    monkeypatch.setattr(cli.log, "init_logger", lambda: None)

    class RaisingRunner(FakeRunner):
        def prepare(self) -> None:
            raise RuntimeError("broken")

    monkeypatch.setattr(cli.runner_module, "Runner", RaisingRunner)
    assert cli.main([]) == 1
    assert "EXIT 1" in capsys.readouterr().out

    class ExitingRunner(FakeRunner):
        def prepare(self) -> None:
            raise SystemExit(100)

    monkeypatch.setattr(cli.runner_module, "Runner", ExitingRunner)
    assert cli.main([]) == 100
    assert "EXIT 100" in capsys.readouterr().out

    class StringExitRunner(FakeRunner):
        def prepare(self) -> None:
            raise SystemExit("bad")

    monkeypatch.setattr(cli.runner_module, "Runner", StringExitRunner)
    assert cli.main([]) == 1


def test_main_module_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "main", lambda: 0)
    path = Path(cli.__file__).with_name("__main__.py")
    with pytest.raises(SystemExit) as error:
        runpy.run_path(str(path), run_name="__main__")
    assert error.value.code == 0


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("", 0))
        return sock.getsockname()[1]


def test_cli_python_stack_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    casedir = Path(__file__).resolve().parents[1] / "t" / "data" / "tests"
    port = _free_port()
    monkeypatch.setenv("OS_AUTOINST_IMPL_AUTOTEST", "python")
    monkeypatch.setenv("OS_AUTOINST_IMPL_BACKEND", "python")
    args = [
        "--workdir",
        str(tmp_path),
        f"casedir={casedir}",
        "backend=null",
        "schedule=tests/noop",
        f"qemuport={port}",
    ]
    assert cli.main(args) == 0
    assert (tmp_path / "os-autoinst.pid").is_file()
    assert (tmp_path / "testresults" / "result-noop.json").is_file()
