# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
# ruff: file-ignore[private-member-access, unused-lambda-argument, pytest-composite-assertion, suspicious-url-open-usage, builtin-import-shadowing, undocumented-public-class, undocumented-public-method, undocumented-public-init, unused-method-argument, unused-variable]

import sys
from typing import Any
from unittest.mock import MagicMock

import pytest
from os_autoinst import lockapi, mmapi


@pytest.fixture(autouse=True)
def _setup_lockapi_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OS_AUTOINST_LOCKAPI_RETRY_COUNT", "2")
    monkeypatch.setenv("OS_AUTOINST_LOCKAPI_RETRY_INTERVAL", "0.001")
    monkeypatch.setenv("OS_AUTOINST_LOCKAPI_POLL_INTERVAL", "0.001")
    monkeypatch.setattr(mmapi, "get_job_info", lambda where: None)


def test_lockapi_env_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OS_AUTOINST_LOCKAPI_RETRY_COUNT", raising=False)
    monkeypatch.delenv("OS_AUTOINST_LOCKAPI_RETRY_INTERVAL", raising=False)
    monkeypatch.delenv("OS_AUTOINST_LOCKAPI_POLL_INTERVAL", raising=False)
    assert lockapi.get_retry_count() == 7
    assert abs(lockapi.get_retry_interval() - 10.0) < 1e-6
    assert abs(lockapi.get_poll_interval() - 5.0) < 1e-6


def test_try_lock_retries_and_exhaustion(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def fake_api_call_2(*_args: Any, **_kwargs: Any) -> mmapi.Transaction:
        nonlocal calls
        calls += 1
        req = mmapi.Request("http://test")
        res = mmapi.Response(410, b"owner finished")
        return mmapi.Transaction(req, res, None)

    monkeypatch.setattr(mmapi, "api_call_2", fake_api_call_2)
    with pytest.raises(RuntimeError, match="lock owner already finished"):
        lockapi._try_lock("mutex", "lock1", {})
    assert calls == 2


def test_try_lock_error_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_call_conn_err(*_args: Any, **_kwargs: Any) -> mmapi.Transaction:
        req = mmapi.Request("http://test")
        res = mmapi.Response(0, b"")
        return mmapi.Transaction(req, res, {"code": 0, "message": "connection refused"})

    monkeypatch.setattr(mmapi, "api_call_2", fake_call_conn_err)
    assert lockapi._try_lock("mutex", "lock1", {}) is None

    def fake_call_http_err(*_args: Any, **_kwargs: Any) -> mmapi.Transaction:
        req = mmapi.Request("http://test")
        res = mmapi.Response(500, b"")
        return mmapi.Transaction(req, res, {"code": 500, "message": "server error"})

    monkeypatch.setattr(mmapi, "api_call_2", fake_call_http_err)
    assert lockapi._try_lock("mutex", "lock1", {}) is False


def test_try_lock_success_and_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_call_200(*_args: Any, **_kwargs: Any) -> mmapi.Transaction:
        req = mmapi.Request("http://test")
        res = mmapi.Response(200, b"")
        return mmapi.Transaction(req, res, None)

    monkeypatch.setattr(mmapi, "api_call_2", fake_call_200)
    assert lockapi._try_lock("mutex", "lock1", {}) is True

    def fake_call_409(*_args: Any, **_kwargs: Any) -> mmapi.Transaction:
        req = mmapi.Request("http://test")
        res = mmapi.Response(409, b"")
        return mmapi.Transaction(req, res, {"code": 409, "message": "conflict"})

    monkeypatch.setattr(mmapi, "api_call_2", fake_call_409)
    assert lockapi._try_lock("mutex", "lock1", {}) is False


def test_real_lock_action_and_wait_action(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_call_200(*_args: Any, **_kwargs: Any) -> mmapi.Transaction:
        req = mmapi.Request("http://test")
        res = mmapi.Response(200, b"")
        return mmapi.Transaction(req, res, None)

    monkeypatch.setattr(mmapi, "api_call_2", fake_call_200)
    assert lockapi._lock_action("m1", where="parent") is True
    assert lockapi._lock_action("m1", where=None) is True
    assert lockapi._wait_action("b1", where="parent", check_dead_job=1) is True
    assert lockapi._wait_action("b1", where=None, check_dead_job=None) is True
    assert lockapi.barrier_destroy("b1", where=None) is True


def test_mutex_create_unlock(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="missing lock name"):
        lockapi.mutex_create("")
    with pytest.raises(RuntimeError, match="missing lock name"):
        lockapi.mutex_unlock("")

    def fake_api_call_2(method: str, action: str, params: Any = None, *_args: Any) -> mmapi.Transaction:
        req = mmapi.Request("http://test")
        res = mmapi.Response(200, b"")
        return mmapi.Transaction(req, res, None)

    monkeypatch.setattr(mmapi, "api_call_2", fake_api_call_2)
    assert lockapi.mutex_create("my_mutex")
    assert lockapi.mutex_unlock("my_mutex", where=10)
    assert lockapi.mutex_unlock("my_mutex", where=None)

    def fake_api_call_err(*_args: Any, **_kwargs: Any) -> mmapi.Transaction:
        req = mmapi.Request("http://test")
        res = mmapi.Response(500, b"")
        return mmapi.Transaction(req, res, {"code": 500, "message": "error"})

    monkeypatch.setattr(mmapi, "api_call_2", fake_api_call_err)
    assert not lockapi.mutex_create("fail_mutex")


def test_mutex_lock_and_try_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="missing lock name"):
        lockapi.mutex_lock("")
    with pytest.raises(RuntimeError, match="missing lock name"):
        lockapi.mutex_try_lock("")

    attempts = [False, True]

    def fake_lock_action(name: str, where: Any = None) -> bool | None:
        return attempts.pop(0)

    monkeypatch.setattr(lockapi, "_lock_action", fake_lock_action)
    assert lockapi.mutex_lock("m1")

    monkeypatch.setattr(lockapi, "_lock_action", lambda name, where=None: None)
    with pytest.raises(RuntimeError, match="failed due to connection error"):
        lockapi.mutex_lock("m1")

    monkeypatch.setattr(lockapi, "_lock_action", lambda name, where=None: True)
    assert lockapi.mutex_try_lock("m1")
    monkeypatch.setattr(lockapi, "_lock_action", lambda name, where=None: None)
    assert not lockapi.mutex_try_lock("m1")


def test_mutex_wait_and_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lockapi, "mutex_lock", lambda name, where=None: True)
    monkeypatch.setattr(lockapi, "mutex_unlock", lambda name, where=None: True)

    fake_autotest = MagicMock()
    fake_current_test = MagicMock()
    fake_autotest.current_test = fake_current_test
    monkeypatch.setitem(sys.modules, "os_autoinst.autotest", fake_autotest)

    fake_testapi = MagicMock()
    monkeypatch.setitem(sys.modules, "os_autoinst.testapi", fake_testapi)

    monkeypatch.setattr(mmapi, "get_job_info", lambda where: {"settings": {"TEST": "my_job"}})
    lockapi.mutex_wait("m1", where=12, info="sync point")
    assert fake_testapi.record_info.call_count >= 2
    assert fake_current_test.remove_last_result.called

    lockapi.mutex_wait("m1", where=None, info=None)

    monkeypatch.setattr(mmapi, "get_job_info", lambda where: {})
    lockapi._log("m2", where=13)

    monkeypatch.delitem(sys.modules, "os_autoinst.testapi", raising=False)
    monkeypatch.setattr(mmapi, "get_job_info", lambda where: None)
    lockapi._log("m3", where=None)


def test_barrier_create_destroy(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="missing barrier name"):
        lockapi.barrier_create("")
    with pytest.raises(RuntimeError, match="missing number of barrier task"):
        lockapi.barrier_create("b1", tasks=None)
    with pytest.raises(RuntimeError, match="missing barrier name"):
        lockapi.barrier_destroy("")

    def fake_api_call_2(*_args: Any, **_kwargs: Any) -> mmapi.Transaction:
        req = mmapi.Request("http://test")
        res = mmapi.Response(200, b"")
        return mmapi.Transaction(req, res, None)

    monkeypatch.setattr(mmapi, "api_call_2", fake_api_call_2)
    assert lockapi.barrier_create("b1", tasks=2)
    assert lockapi.barrier_destroy("b1", where=5)


def test_barrier_try_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="missing barrier name"):
        lockapi.barrier_try_wait("")

    monkeypatch.setattr(lockapi, "_wait_action", lambda name, where=None: True)
    assert lockapi.barrier_try_wait("b1")

    monkeypatch.setattr(lockapi, "_wait_action", lambda name, where=None: None)
    assert not lockapi.barrier_try_wait("b1")


def test_barrier_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="missing barrier name"):
        lockapi.barrier_wait({"name": ""})

    attempts = [False, True, True]
    monkeypatch.setattr(lockapi, "_wait_action", lambda *args: attempts.pop(0))
    assert lockapi.barrier_wait({"name": "b1", "where": 1, "check_dead_job": 1, "timeout": 10})

    assert lockapi.barrier_wait("b2", 1, 0, 5)

    monkeypatch.setattr(lockapi, "_wait_action", lambda *args: None)
    with pytest.raises(RuntimeError, match="failed due to connection error"):
        lockapi.barrier_wait("b1")

    poll_attempts = [False, True, False, True]
    monkeypatch.setattr(lockapi, "_wait_action", lambda *args: poll_attempts.pop(0))
    assert lockapi.barrier_wait("b3", None, 0, 10.0)
    assert lockapi.barrier_wait("b4", None, None, None)

    monkeypatch.setattr(lockapi, "_wait_action", lambda *args: False)
    with pytest.raises(RuntimeError, match="timeout after"):
        lockapi.barrier_wait("b1", None, None, 0.001)
