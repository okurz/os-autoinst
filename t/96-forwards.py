# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
# ruff: file-ignore[private-member-access, unused-lambda-argument, pytest-composite-assertion, undocumented-public-class, undocumented-public-method, undocumented-public-init, unused-method-argument]

"""Prove the generated forwarders carry calls and package variables to Python."""

import importlib
import json
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from os_autoinst import autotest, log, needle, perl_forwarders, perl_host, testapi

MAIN_PM = textwrap.dedent(
    """
    use log;
    use needle;
    use osutils;
    use sample;
    use testapi;

    log::fctres('forwarded fctres');
    my ($status, $output) = osutils::runcmd_out('printf', 'from-perl');
    testapi::set_var('RUNC_VERSION', "$status:$output");
    testapi::set_var('QV_WORDS', join(',', osutils::qv(" one\\ttwo\\nthree ")));

    $log::direct_output = 1;
    testapi::set_var('DIRECT_OUTPUT_READ', $log::direct_output ? 1 : 0);

    $needle::tags{probe} = 'value';
    testapi::set_var('TAG_PROBE_EXISTS', exists $needle::tags{probe} ? 1 : 0);
    testapi::set_var('TAG_KEYS', join(',', sort keys %needle::tags));
    delete $needle::tags{probe};
    testapi::set_var('TAG_PROBE_LEFT', exists $needle::tags{probe} ? 1 : 0);

    $needle::cleanuphandler = sub {
        testapi::set_var('NEEDLE_KEYS', scalar keys %needle::needles);
        my @found = @{needle::tags('probe')};
        testapi::set_var('CLEANUP_TAGS', scalar @found);
        $_->unregister('probe') for @found;
        testapi::set_var('CLEANUP_RAN', 1);
        return 'cleaned';
    };
    testapi::set_var('CLEANUP_ROUNDTRIP', needle::get_cleanuphandler() == $needle::cleanuphandler ? 1 : 0);
    1;
    """
).lstrip()

SAMPLE_PM = textwrap.dedent(
    """
    package sample;
    use feature 'signatures';
    use log;
    use osutils;
    sub new ($class) { bless {}, $class }
    sub run ($self) {
        log::fctinfo('from run');
        return {quote => osutils::quote('quoted value')};
    }
    1;
    """
).lstrip()


@pytest.fixture(autouse=True)
def _reset_state() -> None:
    needle.cleanuphandler = None
    needle.tags.clear()
    needle.set_needles_dir(None)
    log.direct_output = False


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> perl_host.PerlHost:
    """Start a Perl child with the generated forwarders and load MAIN_PM.

    Yields:
        The running host, with MAIN_PM already loaded through the forwarders.

    """
    monkeypatch.setattr(log, "fctres", MagicMock())
    monkeypatch.setattr(log, "fctinfo", MagicMock())
    class_dir = tmp_path / "tests"
    class_dir.mkdir()
    (class_dir / "sample.pm").write_text(SAMPLE_PM, encoding="utf-8")
    host = perl_host.PerlHost(casedir=tmp_path, productdir=class_dir)
    host.start()
    main_pm = tmp_path / "main.pm"
    main_pm.write_text(MAIN_PM, encoding="utf-8")
    try:
        assert host.load_main(main_pm)["status"] == "ok"
        yield host
    finally:
        host.close()


def test_module_entries_registered() -> None:
    for module in ("log", "osutils", "needle"):
        assert module in perl_host._DISPATCH_MODULES
        source = perl_forwarders.render(module)
        assert f"package {module};" in source
        assert "our @EXPORT" in source
        assert "main::rpc_call" in source


def test_declared_variables_exist_on_the_python_side() -> None:
    for module, names in perl_forwarders.VARIABLES.items():
        target = importlib.import_module(f"os_autoinst.{module}")
        for name in names:
            assert hasattr(target, name), f"{module}.{name} is declared but missing in Python"


def test_every_generated_forwarder_compiles(tmp_path: Path) -> None:
    for path in perl_forwarders.write_all(tmp_path):
        result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
            ["perl", "-c", str(path)],  # ruff: ignore[start-process-with-partial-path]
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{path.name}: {result.stderr}"


def test_variable_allowlist_is_declared() -> None:
    assert perl_forwarders.VARIABLES["needle"] == ("needles", "tags", "cleanuphandler")
    assert perl_forwarders.VARIABLES["log"] == ("direct_output",)
    assert perl_forwarders.VARIABLES["osutils"] == ()
    source = perl_forwarders.render("needle")
    assert "tie $cleanuphandler, 'needle::Variable'" in source
    assert "tie %tags, 'needle::Variable'" in source
    assert "sub set_cleanuphandler ($value)" in source


def test_forwarded_call_reaches_python(host: perl_host.PerlHost) -> None:
    log.fctres.assert_called_once_with("forwarded fctres")
    result = host.run_module("sample")
    assert result["status"] == "ok"
    assert result["ret"] == {"quote": "'quoted value'"}
    log.fctinfo.assert_called_once_with("from run")


def test_forwarded_subroutines_reach_python(host: perl_host.PerlHost) -> None:
    assert testapi.get_var("RUNC_VERSION") == "0:from-perl"
    assert testapi.get_var("QV_WORDS") == "one,two,three"


def test_scalar_variable_read_and_write(host: perl_host.PerlHost) -> None:
    assert log.direct_output == 1
    assert testapi.get_var("DIRECT_OUTPUT_READ") == 1
    assert "our $direct_output;" in perl_forwarders.render("log")


def test_hash_variable_reads_writes_and_deletes(host: perl_host.PerlHost) -> None:
    assert testapi.get_var("TAG_PROBE_EXISTS") == 1
    assert testapi.get_var("TAG_KEYS") == "probe"
    assert testapi.get_var("TAG_PROBE_LEFT") == 0
    assert "probe" not in needle.tags


def test_coderef_variable_is_called_back_into_perl(host: perl_host.PerlHost, tmp_path: Path) -> None:
    assert isinstance(needle.cleanuphandler, perl_host.PerlCallback)
    assert testapi.get_var("CLEANUP_ROUNDTRIP") == 1

    needles_dir = tmp_path / "needles"
    needles_dir.mkdir()
    (needles_dir / "probe.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (needles_dir / "probe.json").write_text(
        json.dumps({"tags": ["probe"], "area": [{"type": "match"}]}), encoding="utf-8"
    )

    assert needle.init(str(needles_dir)) == str(needles_dir)
    assert testapi.get_var("CLEANUP_RAN") == 1
    assert testapi.get_var("NEEDLE_KEYS") == 1
    assert testapi.get_var("CLEANUP_TAGS") == 1
    assert "probe" in needle.needles
    assert needle.needles["probe"].unregistered == "probe"
    assert "probe" not in needle.tags


def test_unknown_variable_is_refused() -> None:
    host = perl_host.PerlHost()
    with pytest.raises(RuntimeError, match="variable &needle::logger is not forwarded"):
        host._dispatch_call("needle", "get_variable", ["logger"])
    with pytest.raises(RuntimeError, match="variable &log::needles is not forwarded"):
        host._dispatch_call("log", "set_variable", ["needles", 1])
    with pytest.raises(RuntimeError, match="variable &log:: is not forwarded"):
        host._dispatch_call("log", "get_variable", [])


def test_perl_callback_failure_is_reported(host: perl_host.PerlHost) -> None:
    with pytest.raises(RuntimeError, match="perl callback 99 failed"):
        host.call_perl_callback(99)


def test_object_handles_are_guarded() -> None:
    host = perl_host.PerlHost()
    with pytest.raises(RuntimeError, match="object method &needle::init is not forwarded"):
        host._dispatch_call("needle", "object_method", [1, "init"])
    with pytest.raises(RuntimeError, match="unknown &needle object handle 7"):
        host._dispatch_call("needle", "object_method", [7, "unregister", "tag"])


def test_host_surface_helpers(host: perl_host.PerlHost) -> None:
    assert host.test_flags("sample") == {}
    assert host.is_applicable("sample") is True


def test_distribution_variables_are_not_forwarded() -> None:
    host = perl_host.PerlHost()
    distri = MagicMock(spec=["init", "add_console"])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(autotest, "get_distri", MagicMock(return_value=distri))
        assert host._dispatch_call("distribution", "init", []) is None
        distri.init.assert_called_once_with()
        distri.add_console.side_effect = RuntimeError("Can't locate consoles/foo.pm in @INC")
        assert host._dispatch_call("distribution", "add_console", ["foo"]) is None
        distri.add_console.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError, match="boom"):
            host._dispatch_call("distribution", "add_console", ["foo"])
        with pytest.raises(RuntimeError, match="Undefined subroutine &distribution::missing"):
            host._dispatch_call("distribution", "missing", [])
