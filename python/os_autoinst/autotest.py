# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Test scheduling, execution and result aggregation matching autotest.pm."""

from __future__ import annotations

import importlib
import json
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

from os_autoinst import ipc, log
from os_autoinst import vars as autoinst_vars

if TYPE_CHECKING:
    from os_autoinst.basetest import BaseTest
    from os_autoinst.distribution import Distribution

ERR_ISOTOVIDEO_NOT_INIT = (
    "isotovideo is not initialized. Ensure that you only call test API functions from test modules, not schedule code\n"
)
ERR_NO_TESTS_LOADED = "ERROR: no tests loaded"
ERR_ALWAYS_ROLLBACK = "always_rollback requested but snapshots are not supported by the backend\n"
IMPL_ENV = "OS_AUTOINST_IMPL_AUTOTEST"
IMPL_DEFAULT = "legacy"


def implementation(env: dict[str, str] | None = None, variables: dict[str, object] | None = None) -> str:
    """Return the autotest implementation, legacy unless explicitly switched to python."""
    source_env = os.environ if env is None else env
    source_vars = autoinst_vars.to_dict() if variables is None else variables
    value = source_env.get(IMPL_ENV) or source_vars.get(IMPL_ENV) or IMPL_DEFAULT
    return str(value)


current_test: BaseTest | None = None
distri: Distribution | None = None
tests: dict[str, BaseTest] = {}
testorder: list[BaseTest] = []
scheduled_basenames: dict[str, str] = {}
selected_console: str | None = None
last_milestone: BaseTest | None = None
last_milestone_console: str | None = None
last_milestone_active_consoles: list[str] = []
activated_consoles: list[str] = []
isotovideo: object = None
tests_running: bool = False
_failed_command: str | None = None


def set_current_test(test: BaseTest | None) -> None:
    """Set active test module and inform orchestrator."""
    global current_test  # ruff: ignore[global-statement]
    current_test = test
    try:
        if test:
            query_isotovideo("set_current_test", {"name": test.name, "full_name": test.fullname})
        else:
            query_isotovideo("set_current_test", {})
    except (RuntimeError, OSError):
        pass


def get_current_test() -> BaseTest | None:
    """Return active test module."""
    return current_test


def set_distri(d: Distribution) -> None:
    """Register active distribution instance."""
    global distri  # ruff: ignore[global-statement]
    distri = d


def get_distri() -> Distribution:
    """Return active distribution instance, creating default if unset."""
    global distri  # ruff: ignore[global-statement]
    if distri is None:
        from os_autoinst.distribution import Distribution  # ruff: ignore[import-outside-top-level]

        distri = Distribution()
    return distri


def query_isotovideo(cmd: str, args: dict[str, object] | None = None) -> object:
    """Send command query to isotovideo over JSON-RPC."""
    if isotovideo is None:
        raise RuntimeError(ERR_ISOTOVIDEO_NOT_INIT)

    msg: dict[str, object] = dict(args or {})
    msg["cmd"] = cmd
    token = ipc.send_json(isotovideo, msg)  # type: ignore[arg-type]
    rsp = ipc.read_json(isotovideo, token)  # type: ignore[arg-type]
    return rsp.get("ret") if isinstance(rsp, dict) else None


def pause_on_failure(reason: str, command: str | None = None) -> dict[str, object]:
    """Report failure to orchestrator and pause execution if enabled."""
    global _failed_command  # ruff: ignore[global-statement]
    if command is None and _failed_command:
        _failed_command = None
        return {}
    _failed_command = command

    try:
        rsp = query_isotovideo("pause_test_execution", {"due_to_failure": 1, "reason": reason})
        if isinstance(rsp, dict):
            if rsp.get("ignore_failure"):
                _failed_command = None
            return rsp
    except (RuntimeError, OSError):
        pass
    return {}


def find_script(script: str) -> Path:
    """Find script path in wheels, asset directory or casedir."""
    wheels_dir = autoinst_vars.get_var("WHEELS_DIR") or "."
    for match in Path(wheels_dir).glob(f"*/tests/{script}"):
        return match

    assetdir = autoinst_vars.get_var("ASSETDIR")
    if assetdir:
        override = Path(str(assetdir)) / "other" / script
        if override.is_file():
            log.diag(f"Found override test module for {script}: {override}")
            return override

    casedir = autoinst_vars.get_var("CASEDIR")
    if casedir:
        return Path(str(casedir)) / script
    return Path(script)


def parse_test_path(script_path: str | Path) -> tuple[str, str]:
    """Extract test name and category from script path."""
    p_str = str(script_path)
    match = re.search(r"(\w+)/([^/]+)\.(p[my]|lua)$", p_str)
    if not match:
        msg = f"loadtest: script path '{p_str}' does not match required pattern"
        raise RuntimeError(msg)
    category = match.group(1)
    name = match.group(2)
    if category != "other":
        hier = re.search(r"(tests/[^/]+/)?tests/([\w/]+)/([^/]+)\.(p[my]|lua)$", p_str)
        if hier:
            category = hier.group(2)
    return name, category


def should_schedule(test: BaseTest) -> bool:
    """Evaluate inclusion/exclusion rules and test applicability."""
    cls_name = getattr(test, "class_name", test.name)
    full_name = getattr(test, "fullname", test.name)

    exclude = autoinst_vars.get_var("EXCLUDE_MODULES")
    if exclude:
        blocked = {s.strip() for s in str(exclude).split(",") if s.strip()}
        if cls_name in blocked or full_name in blocked:
            return False

    include = autoinst_vars.get_var("INCLUDE_MODULES")
    if include:
        allowed = {s.strip() for s in str(include).split(",") if s.strip()}
        if cls_name not in allowed and full_name not in allowed:
            return False

    exit_after = autoinst_vars.get_var("EXIT_AFTER_MODULE")
    if exit_after:
        exit_str = str(exit_after).strip()
        for t in testorder:
            if exit_str in {t.class_name, t.fullname}:
                return False

    return test.is_applicable()


def write_test_order() -> None:
    """Write scheduled test order metadata to test_order.json."""
    from os_autoinst.basetest import result_dir  # ruff: ignore[import-outside-top-level]

    records = [
        {
            "name": t.name,
            "category": t.category,
            "flags": t.test_flags(),
            "script": getattr(t, "script", f"tests/{t.name}.py"),
        }
        for t in testorder
    ]
    path = result_dir() / "test_order.json"
    path.write_text(json.dumps(records, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def loadtest(
    script: str,
    name: str | None = None,
    run_args: object = None,
) -> BaseTest | None:
    """Schedule test module from script path."""
    script_path = find_script(script)
    mod_name, category = parse_test_path(script_path)
    abs_path = str(script_path.resolve()) if script_path.exists() else str(script_path)

    if mod_name in scheduled_basenames and scheduled_basenames[mod_name] != abs_path:
        msg = f"The test module basename '{mod_name}' is already used by '{scheduled_basenames[mod_name]}'"
        raise RuntimeError(msg)
    scheduled_basenames[mod_name] = abs_path

    fullname = f"{category}-{mod_name}"
    from os_autoinst.basetest import BaseTest  # ruff: ignore[import-outside-top-level]

    try:
        import_target = f"tests.{mod_name}"
        mod = importlib.import_module(import_target)
        test_cls = getattr(mod, mod_name, BaseTest)
        test: BaseTest = test_cls(category=category)
    except (ImportError, AttributeError):
        test = BaseTest(category=category)

    test.name = mod_name
    test.class_name = mod_name
    test.script = script
    test.fullname = fullname
    if run_args is not None:
        test.run_args = run_args

    nr = 0
    candidate_key = fullname
    candidate_name = mod_name
    while candidate_key in tests:
        nr += 1
        candidate_name = f"{mod_name}#{nr}"
        candidate_key = f"{category}-{mod_name}{nr}"
        test.name = candidate_name
        test.fullname = f"{category}-{candidate_name}"

    if name:
        test.name = name

    tests[candidate_key] = test
    if not should_schedule(test):
        return None

    testorder.append(test)
    if tests_running:
        write_test_order()
    log.diag(f"scheduling {test.name} {script}")
    return test


def make_snapshot(sname: str) -> object:
    """Create VM snapshot in orchestrator."""
    log.diag(f"Creating a VM snapshot {sname}")
    return query_isotovideo("backend_save_snapshot", {"name": sname})


def load_snapshot(sname: str) -> object:
    """Restore VM snapshot in orchestrator."""
    log.diag(f"Loading a VM snapshot {sname}")
    cmd_res = query_isotovideo("backend_load_snapshot", {"name": sname})
    if cmd_res == "vmware_fixup":
        from os_autoinst import testapi  # ruff: ignore[import-outside-top-level]

        testapi.select_console("sut")
        query_isotovideo("backend_stop_serial_grab")
        query_isotovideo("backend_start_serial_grab")
    return cmd_res


def rollback_activated_consoles() -> None:
    """Reset consoles activated after last milestone snapshot."""
    global activated_consoles  # ruff: ignore[global-statement]
    for c in list(activated_consoles):
        if c not in last_milestone_active_consoles:
            query_isotovideo("backend_reset_console", {"testapi_console": c})
    activated_consoles = []
    if last_milestone_console:
        query_isotovideo("backend_select_console", {"testapi_console": last_milestone_console})


def _execute_single_test(
    t: BaseTest,
    testindex: int,
    snapshots_supported: bool,  # ruff: ignore[boolean-type-hint-positional-argument]
    fatal_reason: str | None,
) -> tuple[str | None, BaseTest | None]:
    """Run one scheduled test module and evaluate failure / snapshot actions."""
    global last_milestone, last_milestone_console  # ruff: ignore[global-statement]
    flags = t.test_flags()
    t.start()
    if snapshots_supported and autoinst_vars.get_var("MAKETESTSNAPSHOTS"):
        make_snapshot(t.fullname or t.name)

    error: Exception | None = None
    try:
        t.runtest()
    except Exception as err:  # ruff: ignore[blind-except]
        error = err
    t.save_test_result()
    next_t = testorder[testindex + 1] if testindex + 1 < len(testorder) else None

    if error:
        log.diag(f"test error: {error}")
        if t.fatal_failure or flags.get("fatal") or not snapshots_supported:
            fatal_reason = "after a fatal test failure"
        elif next_t and not flags.get("no_rollback") and last_milestone:
            load_snapshot("lastgood")
            next_t.record_resultfile("Snapshot", f"Loaded snapshot because '{t.name}' failed", result="ok")
            rollback_activated_consoles()
    else:
        if next_t and not flags.get("no_rollback") and last_milestone and flags.get("always_rollback"):
            load_snapshot("lastgood")
            next_t.record_resultfile("Snapshot", f"Loaded snapshot after '{t.name}' (always_rollback)", result="ok")
            rollback_activated_consoles()
        if snapshots_supported and flags.get("milestone"):
            make_snapshot("lastgood")
            last_milestone = t
            last_milestone_console = selected_console

    return fatal_reason, next_t


def runalltests() -> int:
    """Execute all scheduled test modules sequentially."""
    if not testorder:
        raise RuntimeError(ERR_NO_TESTS_LOADED)

    snapshots_supported = bool(query_isotovideo("backend_can_handle", {"function": "snapshots"}))
    log.diag(f"Snapshots are {'supported' if snapshots_supported else 'not supported'}")
    write_test_order()

    fatal_reason: str | None = None
    firsttest = autoinst_vars.get_var("SKIPTO") or (testorder[0].fullname if testorder else "")
    vmloaded = False

    for testindex, t in enumerate(testorder):
        flags = t.test_flags()
        if flags.get("always_rollback") and not snapshots_supported:
            raise RuntimeError(ERR_ALWAYS_ROLLBACK)

        if not vmloaded and (firsttest in {t.fullname, t.name}):
            if autoinst_vars.get_var("SKIPTO"):
                load_snapshot(str(firsttest))
            vmloaded = True

        if not vmloaded or (fatal_reason and not flags.get("always_run")):
            log.diag(f"skipping {t.fullname or t.name}")
            t.skip_if_not_running()
            t.save_test_result()
            continue

        fatal_reason, _ = _execute_single_test(t, testindex, snapshots_supported, fatal_reason)
        if fatal_reason:
            break

    if fatal_reason:
        log.diag(f"stopping overall test execution {fatal_reason}")
        return 0
    return 1


def run_all() -> None:
    """Top-level test runner loop communicating with orchestrator."""
    global tests_running  # ruff: ignore[global-statement]
    tests_running = True
    died = 0
    completed = 0
    try:
        completed = runalltests()
    except Exception as err:  # ruff: ignore[blind-except]
        log.fctwarn(f"runalltests failed: {err}")
        died = 1

    if isotovideo is not None:
        try:
            log.diag("Sending tests_done")
            query_isotovideo("tests_done", {"died": died, "completed": completed})
        except (RuntimeError, OSError):
            pass
