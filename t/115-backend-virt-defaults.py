# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""QEMURAM/QEMUCPUS defaults: backend/virt.py against backend/virt.pm."""

from __future__ import annotations

import json
import subprocess  # ruff: ignore[suspicious-subprocess-import]
from pathlib import Path
from typing import Any

import pytest
from os_autoinst import vars as vars_module
from os_autoinst.backend.base import Backend
from os_autoinst.backend.virt import (
    DEFAULT_QEMUCPUS,
    DEFAULT_QEMURAM,
    VirtBackend,
    apply_virt_defaults,
)

REPO = Path(__file__).resolve().parent.parent
PERL = "/usr/bin/perl"
PERL_PROBE = """
    use strict;
    use warnings;
    use bmwqemu;
    use backend::virt;

    bmwqemu::load_vars();
    backend::virt->new();
    my %result = map { $_ => $bmwqemu::vars{$_} } qw(QEMURAM QEMUCPUS);
    open my $fh, '>', $ARGV[0] or die "cannot write result: $!";
    print {$fh} Cpanel::JSON::XS->new->canonical->encode(\\%result);
"""

CASES = (
    pytest.param({}, {"QEMURAM": DEFAULT_QEMURAM, "QEMUCPUS": DEFAULT_QEMUCPUS}, id="unset"),
    pytest.param({"QEMURAM": 2048}, {"QEMURAM": 2048, "QEMUCPUS": DEFAULT_QEMUCPUS}, id="ram-set"),
    pytest.param({"QEMUCPUS": 4}, {"QEMURAM": DEFAULT_QEMURAM, "QEMUCPUS": 4}, id="cpus-set"),
    pytest.param({"QEMURAM": 2048, "QEMUCPUS": 4}, {"QEMURAM": 2048, "QEMUCPUS": 4}, id="both-set"),
    pytest.param({"QEMURAM": 0, "QEMUCPUS": 0}, {"QEMURAM": 0, "QEMUCPUS": 0}, id="zero"),
    pytest.param(
        {"QEMURAM": None, "QEMUCPUS": None}, {"QEMURAM": DEFAULT_QEMURAM, "QEMUCPUS": DEFAULT_QEMUCPUS}, id="null"
    ),
    pytest.param({"QEMURAM": "2048", "QEMUCPUS": "4"}, {"QEMURAM": "2048", "QEMUCPUS": "4"}, id="numeric-strings"),
    pytest.param({"QEMURAM": "", "QEMUCPUS": ""}, {"QEMURAM": "", "QEMUCPUS": ""}, id="empty-strings"),
    pytest.param({"QEMURAM": "lots", "QEMUCPUS": "many"}, {"QEMURAM": "lots", "QEMUCPUS": "many"}, id="non-numeric"),
)


def perl_defaults(tmp_path: Path, variables: dict[str, object]) -> tuple[dict[str, object], str, str]:
    """Run backend/virt.pm over a vars.json file and return its values and diagnostics."""
    (tmp_path / "vars.json").write_text(json.dumps(variables), encoding="utf-8")
    (tmp_path / "probe.pl").write_text(PERL_PROBE, encoding="utf-8")
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
        [PERL, "-I", str(REPO), "-I", str(REPO / "ppmclibs"), "probe.pl", "result.json"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    values: dict[str, object] = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    return values, completed.stdout, completed.stderr


def python_defaults(tmp_path: Path, variables: dict[str, object]) -> dict[str, object]:
    """Run backend/virt.py over the same vars.json file and return its values."""
    path = tmp_path / "vars.json"
    path.write_text(json.dumps(variables), encoding="utf-8")
    backend = VirtBackend(vars_module.load_relaxed_json(path))
    return {name: backend.variables[name] for name in ("QEMURAM", "QEMUCPUS")}


@pytest.mark.parametrize(("variables", "expected"), CASES)
def test_virt_defaults_match_perl(
    variables: dict[str, object],
    expected: dict[str, object],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    perl_values, perl_stdout, perl_stderr = perl_defaults(tmp_path, dict(variables))
    python_values = python_defaults(tmp_path, dict(variables))
    python_output = capsys.readouterr()

    assert python_values == perl_values
    assert perl_values == expected
    assert not perl_stdout
    assert not perl_stderr
    assert not python_output.out
    assert not python_output.err


def test_apply_virt_defaults_fills_null_and_absent_values() -> None:
    variables: dict[str, Any] = {"QEMURAM": None}
    apply_virt_defaults(variables)
    assert variables == {"QEMURAM": DEFAULT_QEMURAM, "QEMUCPUS": DEFAULT_QEMUCPUS}


def test_virt_backend_applies_defaults_to_its_variables() -> None:
    backend = VirtBackend({})
    assert backend.variables["QEMURAM"] == DEFAULT_QEMURAM
    assert backend.variables["QEMUCPUS"] == DEFAULT_QEMUCPUS


def test_registry_selects_virt_backend_for_backend_name() -> None:
    backend = Backend({"BACKEND": "virt", "QEMURAM": 4096})
    assert isinstance(backend, VirtBackend)
    assert backend.variables["QEMURAM"] == 4096
    assert backend.variables["QEMUCPUS"] == DEFAULT_QEMUCPUS
