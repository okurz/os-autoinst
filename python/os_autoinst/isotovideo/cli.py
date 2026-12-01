# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Command line entry point for the Python isotovideo orchestrator."""

from __future__ import annotations

import contextlib
import os
import re
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from os_autoinst import autotest, basetest, log, state
from os_autoinst import vars as runtime_vars
from os_autoinst.commands_protocol import INTERFACE_VERSION
from os_autoinst.isotovideo import llm_analysis, utils
from os_autoinst.isotovideo import runner as runner_module

if TYPE_CHECKING:
    from os_autoinst.isotovideo.runner import Runner

EXIT_STATUS_OK = 0
EXIT_STATUS_ERR = 1
USAGE = """Usage: isotovideo [OPTIONS] [TEST PARAMETERS]

Options:
  -d, --debug                       Enable direct output to STDERR instead of autoinst-log.txt
  --workdir=DIR                     Change to DIR on startup
  --color=[yes|no]                  Enable or disable color output explicitly
  -v, --version                     Show the current program and test API version
  -e, -?, --exit-status-from-test-results
                                    Exit with the status derived from test results
  -h, -?, --help                    Show this help
"""
PARAM_RE = re.compile(r"^([A-Za-z0-9_\[\]\.]+)=(.+)$")
FLAG_OPTIONS = {
    "-d": "debug",
    "--debug": "debug",
    "-h": "help",
    "-?": "help",
    "--help": "help",
    "-v": "version",
    "--version": "version",
    "-e": "exit_status",
    "--exit-status-from-test-results": "exit_status",
}
VALID_IMPLS = {"legacy", "rust", "python"}
COMPONENT_VALUES = {
    "VIDEOENCODER": {"legacy", "rust"},
    "SND2PNG": {"legacy", "rust"},
    "DEBUGVIEWER": {"legacy", "python"},
}
BASE_COMPONENTS = {"AUTOTEST", "BACKEND", "COMMANDS", "ISOTOVIDEO", "VIDEOENCODER", "SND2PNG", "DEBUGVIEWER"}


class ComponentRegistryError(RuntimeError):
    """Raised when the component registry names an unsupported implementation."""


def _root() -> Path:
    return Path(__file__).resolve().parents[3]


def _version_string(root: Path | None = None) -> str:
    return f"Current version is {utils.git_rev_parse(root or _root())} [interface v{INTERFACE_VERSION}]"


def _print_exit(code: int) -> None:
    sys.stdout.write(f"{os.getpid()}: EXIT {code}\n")


def _take_value(argv: list[str], index: int, arg: str) -> tuple[str | None, int, str | None]:
    if index + 1 >= len(argv):
        return None, index, f"Missing value for {arg}"
    return argv[index + 1], index + 1, None


def _parse_args(argv: list[str]) -> tuple[dict[str, object], list[str], str | None]:
    options: dict[str, object] = {
        "debug": False,
        "workdir": None,
        "color": None,
        "help": False,
        "version": False,
        "exit_status": False,
    }
    params: list[str] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        flag = FLAG_OPTIONS.get(arg)
        if flag:
            options[flag] = True
        elif arg.startswith("--workdir="):
            options["workdir"] = arg.split("=", 1)[1]
        elif arg.startswith("--color="):
            options["color"] = arg.split("=", 1)[1]
        elif arg in {"--workdir", "--color"}:
            value, index, error = _take_value(argv, index, arg)
            if error:
                return options, params, error
            options[arg.removeprefix("--")] = value
        elif arg.startswith("-") and arg != "-":
            return options, params, f"Unknown option: {arg}"
        else:
            params.append(arg)
        index += 1
    return options, params, None


def _apply_environment(options: dict[str, object]) -> None:
    color = str(options["color"] or "yes")
    if color == "yes":
        os.environ.pop("NO_COLOR", None)
    elif color == "no":
        os.environ["ANSI_COLORS_DISABLED"] = "1"
    workdir = options["workdir"]
    if workdir:
        os.chdir(str(workdir))
    os.environ["LC_ALL"] = "en_US.UTF-8"
    os.environ["LANG"] = "en_US.UTF-8"


def resolve_component_registry(
    args: list[str] | None = None,
    *,
    env: dict[str, str] | None = None,
    variables: dict[str, object] | None = None,
) -> dict[str, str]:
    """Validate and return the implementation selected for every component."""
    source_env = os.environ if env is None else env
    source_vars = runtime_vars.to_dict() if variables is None else variables
    for arg in args or []:
        match = PARAM_RE.match(arg)
        if match:
            source_vars[match.group(1).upper()] = match.group(2)
    components = set(BASE_COMPONENTS)
    for name in list(source_env) + list(source_vars):
        match = re.match(r"^OS_AUTOINST_IMPL_([A-Z0-9_]+)$", name)
        if match:
            components.add(match.group(1))
    result: dict[str, str] = {}
    for component in sorted(components):
        variable = f"OS_AUTOINST_IMPL_{component}"
        value = str(source_env[variable] if variable in source_env else source_vars.get(variable, "legacy"))
        allowed = COMPONENT_VALUES.get(component, VALID_IMPLS)
        if value not in allowed:
            msg = f"FATAL: Invalid implementation for {variable}: '{value}'. Must be one of: "
            msg += ", ".join(sorted(allowed))
            raise ComponentRegistryError(msg)
        result[component] = value
    return result


def _python_stack_selected(registry: dict[str, str]) -> bool:
    return registry.get("AUTOTEST") == "python" and registry.get("BACKEND") == "python"


def _exec_legacy(argv: list[str]) -> int:
    candidates: list[Path] = []
    override = os.environ.get("OS_AUTOINST_LEGACY_ISOTOVIDEO")
    if override:
        candidates.append(Path(override))
    candidates.append(_root() / "script" / "isotovideo")
    for candidate in candidates:
        if candidate.is_file():
            perl = os.environ.get("PERL", "/usr/bin/perl")
            return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
                [perl, str(candidate), *argv], check=False
            ).returncode
    msg = "legacy isotovideo script not found; set OS_AUTOINST_LEGACY_ISOTOVIDEO"
    raise RuntimeError(msg)


def _load_vars_and_params(params: list[str]) -> None:
    runtime_vars.load_vars()
    for param in params:
        match = PARAM_RE.match(param)
        if match:
            key = match.group(1).upper()
            runtime_vars.set_var(key, match.group(2))
            log.diag(f"Setting forced test parameter {key} -> {match.group(2)}")


def _apply_registry(registry: dict[str, str]) -> None:
    for component, value in registry.items():
        runtime_vars.set_var(f"OS_AUTOINST_IMPL_{component}", value)


def _handle_shutdown(runner: Runner, code: int) -> int:
    log.diag("isotovideo starting handle_shutdown")
    runner.stop_commands("test execution ended")
    if runner.testfd is not None:
        code = EXIT_STATUS_ERR
        with contextlib.suppress(AttributeError, OSError):
            runner.testfd.close()  # type: ignore[union-attr]
        runner.stop_autotest()
    return_code = [code]
    clean_shutdown = runner.handle_shutdown(return_code)
    code = return_code[0]
    runtime_vars.load_vars()
    if not code:
        code = utils.handle_generated_assets(runner.command_handler, clean_shutdown)
    if runtime_vars.get_var("LLM_FAILURE_ANALYSIS"):
        llm_analysis.run(basetest.result_dir())
    log.diag(f"isotovideo completed handle_shutdown: {'failed' if code else 'done'}")
    return code


def _cleanup_runner(runner: Runner) -> None:
    try:
        if runner.backend is not None:
            runner.backend.stop()
    except Exception as err:  # ruff: ignore[blind-except]
        log.fctwarn(f"unable to stop backend: {err}")
    runner.stop_commands("test execution ended through exception")
    runner.stop_autotest()


def _run(
    options: dict[str, object],
    params: list[str],
    error: str | None,
    arguments: list[str],
    holder: list[Runner | None],
) -> tuple[int, bool]:
    _apply_environment(options)
    if error:
        sys.stderr.write(USAGE)
        sys.stderr.write(error + "\n")
        return EXIT_STATUS_ERR, False
    if options["help"]:
        sys.stdout.write(USAGE)
        return EXIT_STATUS_OK, False
    if options["version"]:
        sys.stdout.write(_version_string() + "\n")
        return EXIT_STATUS_OK, False
    _load_vars_and_params(params)
    registry = resolve_component_registry(params)
    if not _python_stack_selected(registry):
        return _exec_legacy(arguments), True
    _apply_registry(registry)
    if runtime_vars.get_var("CASEDIR"):
        autotest.ensure_perl_host()
    log.diag(_version_string())
    log.direct_output = bool(options["debug"])
    if not log.direct_output:
        log.init_logger()
    runner = runner_module.Runner()
    holder[0] = runner
    runner.prepare()
    runner.start_autotest()
    runner.create_backend()
    runner.handle_commands()
    runner.run()
    code = runner.exit_code_from_test_results() if options["exit_status"] else EXIT_STATUS_OK
    return _handle_shutdown(runner, code), False


def main(argv: list[str] | None = None) -> int:
    """Run the orchestrator CLI and return the process exit code."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    holder: list[Runner | None] = [None]
    code = EXIT_STATUS_ERR
    handed_off = False
    try:
        options, params, error = _parse_args(arguments)
        code, handed_off = _run(options, params, error, arguments, holder)
    except SystemExit as err:
        code = int(err.code or 0) if isinstance(err.code, int) else EXIT_STATUS_ERR
    except Exception as err:  # ruff: ignore[blind-except]
        log.fctwarn(err, "main")
        state.serialize_state("isotovideo", str(err))
        code = EXIT_STATUS_ERR
    finally:
        if holder[0] is not None:
            _cleanup_runner(holder[0])
        autotest.close_perl_host()
        if not handed_off:
            _print_exit(code)
    return code
