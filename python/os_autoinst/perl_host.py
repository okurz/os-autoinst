# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later
"""Perl host: run Perl test modules over JSON-RPC against the Python test API."""

from __future__ import annotations

import json
import os
import socket
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import tempfile
import textwrap
from pathlib import Path
from typing import TYPE_CHECKING

from os_autoinst import perl_forwarders

if TYPE_CHECKING:
    from collections.abc import Callable

ERR_NOT_STARTED = "host not started"
ERR_DISCONNECTED = "perl host disconnected"

RUNNER = textwrap.dedent(
    r"""
    use feature 'signatures';
    use strict;
    use warnings;
    use IO::Handle;
    use JSON::PP;

    open(my $sock, "+<&=$ENV{OS_AUTOINST_PERL_HOST_FD}") or die "open socket: $!";
    $sock->autoflush(1);
    my $coder = JSON::PP->new->allow_blessed;

    my %NAMED = map { $_ => 1 } qw(
      timeout no_wait max_interval wait_screen_change wait_still_screen similarity_level secret
      lf failok log_name public nocheck quiet output type_command proceed_on_failure check
      check_typing_cmd buffer_size no_regex record_output record_command capture_name
      internal_marker marker_pattern hold_duration button clicktime dclick mousehide point_id
      stilltime interval allow_regex name run_args reload_needles);

    sub _split_args (@args) {
        my $count = scalar @args;
        for my $offset (0 .. $count) {
            next if ($count - $offset) % 2;
            my $named_ok = 1;
            for (my $i = $offset; $i < $count; $i += 2) {
                $named_ok = 0 unless $NAMED{$args[$i]};
            }
            next unless $named_ok;
            my @positional = $offset ? @args[0 .. $offset - 1] : ();
            my %named = $offset < $count ? @args[$offset .. $count - 1] : ();
            return (\@positional, \%named);
        }
        return (\@args, {});
    }

    sub _roundtrip ($payload) {
        print $sock $coder->encode($payload) . "\n";
        while (my $line = <$sock>) {
            my $msg = JSON::PP->new->decode($line);
            if ($msg->{cmd}) {
                my ($status, $message, $ret) = _handle_cmd($msg);
                print $sock $coder->encode(
                    {status => $status, message => $message, (defined $ret ? (ret => $ret) : ())}) . "\n";
                next;
            }
            return $msg;
        }
        die "os-autoinst host disconnected\n";
    }

    sub rpc_call ($module, $func, $args) {
        my ($positional, $named) = _split_args(@$args);
        my $payload = {cmd => 'call', module => $module, func => $func, args => $positional, named => $named};
        if ($module eq 'testapi') {
            no warnings 'once';
            $payload->{scalars} = {
                realname => $testapi::realname,
                username => $testapi::username,
                password => $testapi::password,
                serialdev => $testapi::serialdev,
            };
        }
        return _roundtrip($payload);
    }

    sub loadtest ($script, @args) {
        my ($positional, $named) = _split_args(@args);
        return _roundtrip({cmd => 'loadtest', script => $script, args => $positional, named => $named});
    }

    my %loaded_modules;

    sub _load_perl_module ($script) {
        return unless $script =~ m{\.pm$};
        my $path;
        for my $inc (@INC) {
            my $candidate = "$inc/$script";
            if (-e $candidate) {
                $path = $candidate;
                last;
            }
        }
        die "Can't locate $script in \@INC\n" unless $path;
        return if $loaded_modules{$path}++;
        $script =~ m{(\w+)/([^/]+)\.pm$} or die "loadtest: script path '$script' does not match required pattern\n";
        my $name = $2;
        my $dir = $path;
        $dir =~ s{/[^/]+$}{};
        open my $fh, '<', $path or die "Unable to open $path: $!";
        my $module = do { local $/; <$fh> };
        close $fh;
        my $vars = main::rpc_call('testapi', 'get_var', ['ENABLE_MODERN_PERL_FEATURES']);
        my $strict = $vars->{ret} ? 'use Mojo::Base -strict, -signatures;' : '';
        my $code = "package $name;\nuse lib '$dir';\n$strict\n# line 1 $path\n$module";
        my $ok = eval $code;
        die $@ unless $ok;
        return 1;
    }

    package bmwqemu;
    sub diag (@args) { main::rpc_call('testapi', 'diag', [@args]) }
    package autotest;
    sub loadtest ($script, @args) {
        my ($positional, $named) = main::_split_args(@args);
        main::_load_perl_module($script);
        return main::_roundtrip({cmd => 'loadtest', script => $script, args => $positional, named => $named});
    }
    package main;

    my $run_args;

    sub _handle_cmd ($req) {
        my $status = 'ok';
        my $message;
        my $ret;
        $run_args = $req->{run_args} if exists $req->{run_args};
        my $ok = eval {
            if ($req->{cmd} ne 'load_main' && $req->{script}) {
                my $name = $req->{class};
                my $loaded = eval "package $name; require '$req->{script}'; 1";
                die $@ unless $loaded;
            }
            if ($req->{cmd} eq 'load_main') {
                require $req->{path};
                $ret = 1;
            }
            elsif ($req->{cmd} eq 'load_module') {
                _load_perl_module($req->{script});
                $ret = 1;
            }
            elsif ($req->{cmd} eq 'run_module') {
                my $class = $req->{class};
                my $test = $class->can('new') ? $class->new() : bless {}, $class;
                $ret = defined $run_args ? $test->run($run_args) : $test->run();
            }
            elsif ($req->{cmd} eq 'test_flags') {
                my $class = $req->{class};
                my $test = $class->can('new') ? $class->new() : bless {}, $class;
                $ret = $test->can('test_flags') ? $test->test_flags() : {};
            }
            elsif ($req->{cmd} eq 'is_applicable') {
                my $class = $req->{class};
                my $test = $class->can('new') ? $class->new() : bless {}, $class;
                $ret = $test->can('is_applicable') ? $test->is_applicable() : 1;
            }
            elsif ($req->{cmd} eq 'post_fail_hook') {
                my $class = $req->{class};
                my $test = $class->can('new') ? $class->new() : bless {}, $class;
                $ret = $test->can('post_fail_hook') ? $test->post_fail_hook() : 1;
            }
            else {
                $status = 'unknown command';
                $message = $req->{cmd};
            }
            1;
        };
        if (!$ok) {
            $status = 'error';
            $message = "$@";
        }
        return ($status, $message, $ret);
    }

    while (my $line = <$sock>) {
        my $req = JSON::PP->new->decode($line);
        my ($status, $message, $ret) = _handle_cmd($req);
        print $sock $coder->encode(
            {status => $status, message => $message, (defined $ret ? (ret => $ret) : ())}) . "\n";
    }
    """
).lstrip()

_DISPATCH_MODULES: dict[str, str] = {
    "testapi": "testapi",
    "autotest": "autotest",
    "lockapi": "lockapi",
    "mmapi": "mmapi",
    "basetest": "basetest",
    "distribution": "distribution",
}


def _json_safe(value: object) -> object:
    """Convert host return values to JSON, dropping objects Perl cannot use."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    return None


class PerlHost:
    """Perl child process that loads test modules and forwards the test API."""

    def __init__(self, casedir: str | Path | None = None, productdir: str | Path | None = None) -> None:
        """Initialize host paths, socket and process placeholders."""
        self.casedir = Path(casedir) if casedir else None
        self.productdir = Path(productdir) if productdir else None
        self.process: subprocess.Popen[bytes] | None = None
        self.sock: socket.socket | None = None
        self.forwarder_dir: tempfile.TemporaryDirectory[str] | None = None
        self._buffer = ""

    def _include_paths(self, forwarder_dir: str) -> list[str]:
        """Return @INC entries, forwarders first so they shadow the Perl bodies."""
        module_dir = Path(__file__).resolve()
        paths = [forwarder_dir, str(module_dir.parents[1]), str(module_dir.parents[2])]
        if self.casedir:
            paths.insert(1, str(self.casedir))
            paths.insert(2, str(self.casedir / "lib"))
        if self.productdir:
            paths.insert(3, str(self.productdir))
        return paths

    def start(self) -> None:
        """Generate forwarders and spawn the Perl child with an inherited socket."""
        host_sock, child_sock = socket.socketpair()
        os.set_inheritable(child_sock.fileno(), True)  # ruff: ignore[boolean-positional-value-in-call]

        self.forwarder_dir = tempfile.TemporaryDirectory(prefix="os-autoinst-perl-host-")
        perl_forwarders.write_all(self.forwarder_dir.name)

        cmd = ["perl"]
        for path in self._include_paths(self.forwarder_dir.name):
            cmd.extend(["-I", path])
        cmd.extend(["-e", RUNNER])

        env = dict(os.environ)
        env["OS_AUTOINST_PERL_HOST_FD"] = str(child_sock.fileno())
        self.process = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true]
            cmd,
            env=env,
            pass_fds=(child_sock.fileno(),),
        )
        child_sock.close()
        self.sock = host_sock

    def _dispatch_call(  # ruff: ignore[no-self-use]
        self,
        module: str,
        func: str,
        args: list[object],
        named: dict[str, object] | None = None,
    ) -> object:
        """Call one Python test API function named by the Perl side."""
        import importlib  # ruff: ignore[import-outside-top-level]

        target = _DISPATCH_MODULES.get(module)
        if target is None:
            msg = f"Can't locate {module}.pm in @INC"
            raise RuntimeError(msg)
        if module == "distribution":
            from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

            target_object = autotest.get_distri()
            fn = getattr(target_object, func, None)
            if not callable(fn):
                msg = f"Undefined subroutine &{module}::{func} called"
                raise RuntimeError(msg)
            try:
                fn(*args, **(named or {}))
            except RuntimeError as err:
                if func == "add_console" and "Can't locate consoles/" in str(err):
                    return None
                raise
            return None
        mod = importlib.import_module(f"os_autoinst.{target}")
        fn: Callable[..., object] | None = getattr(mod, func, None)
        if not callable(fn):
            msg = f"Undefined subroutine &{module}::{func} called"
            raise RuntimeError(msg)  # ruff: ignore[type-check-without-type-error]
        return fn(*args, **(named or {}))

    def _dispatch_loadtest(  # ruff: ignore[no-self-use]
        self,
        script: str,
        args: list[object],
        named: dict[str, object],
    ) -> object:
        """Register a test module with the Python scheduler."""
        from os_autoinst import autotest  # ruff: ignore[import-outside-top-level]

        test = autotest.loadtest(script, *args, **named)
        return test.name if test is not None else None

    def _reply(self, payload: dict[str, object]) -> None:
        """Send one JSON line back to the Perl child."""
        if self.sock is None:
            message = ERR_NOT_STARTED
            raise RuntimeError(message)
        self.sock.sendall((json.dumps(_json_safe(payload)) + "\n").encode())

    def request(self, command: dict[str, object]) -> dict[str, object]:
        """Send one command and service interleaved RPC calls until it is answered."""
        if self.sock is None:
            return {"status": "error", "message": ERR_NOT_STARTED}
        try:
            self.sock.sendall((json.dumps(command) + "\n").encode())
        except (BrokenPipeError, ConnectionResetError):
            return {"status": "error", "message": ERR_DISCONNECTED}
        while True:
            try:
                chunk = self.sock.recv(4096)
            except (ConnectionResetError, BrokenPipeError):
                return {"status": "error", "message": ERR_DISCONNECTED}
            if not chunk:
                return {"status": "error", "message": ERR_DISCONNECTED}
            self._buffer += chunk.decode(errors="replace")
            while "\n" in self._buffer:
                line, self._buffer = self._buffer.split("\n", 1)
                if not line.strip():
                    continue
                message = json.loads(line)
                response = self._handle_message(message)
                if response is not None:
                    return response

    def _apply_scalars(self, scalars: object) -> None:  # ruff: ignore[no-self-use]
        """Copy the Perl package scalars the test handed to `testapi` into Python."""
        if not isinstance(scalars, dict):
            return
        from os_autoinst import testapi_vars  # ruff: ignore[import-outside-top-level]

        setters = {
            "realname": testapi_vars.set_realname,
            "username": testapi_vars.set_username,
            "password": testapi_vars.set_password,
            "serialdev": testapi_vars.set_serialdev,
        }
        for name, setter in setters.items():
            value = scalars.get(name)
            if value is not None:
                setter(str(value))

    def _handle_message(self, message: dict[str, object]) -> dict[str, object] | None:
        """Answer one RPC message; a command result is returned, a reply is sent."""
        if message.get("cmd") == "call":
            self._apply_scalars(message.get("scalars"))
            self._reply(self._call_reply(message))
        elif message.get("cmd") == "loadtest":
            self._reply(self._loadtest_reply(message))
        else:
            return message
        return None

    def _call_reply(self, message: dict[str, object]) -> dict[str, object]:
        """Dispatch one test API call and build the reply payload."""
        try:
            ret = self._dispatch_call(
                str(message["module"]),
                str(message["func"]),
                list(message.get("args") or []),  # type: ignore[arg-type]
                dict(message.get("named") or {}),  # type: ignore[arg-type]
            )
        except Exception as err:  # ruff: ignore[blind-except]
            return {"ret": None, "error": f"{type(err).__name__}: {err}"}
        return {"ret": ret}

    def _loadtest_reply(self, message: dict[str, object]) -> dict[str, object]:
        """Register one test module and build the reply payload."""
        args = list(message.get("args") or [])  # type: ignore[arg-type]
        named = dict(message.get("named") or {})  # type: ignore[arg-type]
        try:
            ret = self._dispatch_loadtest(str(message["script"]), args, named)
        except Exception as err:  # ruff: ignore[blind-except]
            return {"ret": None, "error": f"{type(err).__name__}: {err}"}
        return {"ret": ret}

    def load_main(self, main_path: str | Path) -> dict[str, object]:
        """Load main.pm in the Perl child, running its loadtest calls over RPC."""
        return self.request({"cmd": "load_main", "path": str(main_path)})

    def load_module(self, script: str) -> dict[str, object]:
        """Load and compile one Perl test module in the child."""
        return self.request({"cmd": "load_module", "script": script})

    def run_module(self, class_name: str, run_args: object = None, script: str | None = None) -> dict[str, object]:
        """Instantiate and run one test module class in the Perl child."""
        return self.request({"cmd": "run_module", "class": class_name, "run_args": run_args, "script": script})

    def post_fail_hook(self, class_name: str, script: str | None = None) -> dict[str, object]:
        """Run post_fail_hook of one test module class in the Perl child."""
        return self.request({"cmd": "post_fail_hook", "class": class_name, "script": script})

    def test_flags(self, class_name: str, script: str | None = None) -> dict[str, object]:
        """Return the test flags of one Perl test module."""
        response = self.request({"cmd": "test_flags", "class": class_name, "script": script})
        flags = response.get("ret")
        return flags if isinstance(flags, dict) else {}

    def is_applicable(self, class_name: str, script: str | None = None) -> bool:
        """Ask one Perl test module whether it applies to this job."""
        return bool(self.request({"cmd": "is_applicable", "class": class_name, "script": script}).get("ret"))

    def close(self) -> None:
        """Close the socket, stop the child and remove the generated forwarders."""
        if self.sock is not None:
            self.sock.close()
            self.sock = None
        if self.process is not None:
            self.process.terminate()
            self.process.wait(timeout=5)
            self.process = None
        if self.forwarder_dir is not None:
            self.forwarder_dir.cleanup()
            self.forwarder_dir = None
