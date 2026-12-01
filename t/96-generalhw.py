# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

import pytest
from os_autoinst.backend.base import Backend
from os_autoinst.backend.errors import BackendError
from os_autoinst.backend.generalhw import GeneralhwBackend


def test_backend_requires_worker_hostname():
    with pytest.raises(BackendError, match="Need variable WORKER_HOSTNAME"):
        GeneralhwBackend({})
    assert isinstance(GeneralhwBackend({"WORKER_HOSTNAME": ""}), GeneralhwBackend)


def test_backend_selection_returns_the_generalhw_backend():
    assert isinstance(Backend({"BACKEND": "generalhw", "WORKER_HOSTNAME": "worker"}), GeneralhwBackend)


def test_backend_selection_without_a_backend_stays_legacy():
    assert type(Backend({"WORKER_HOSTNAME": "worker"})) is Backend
