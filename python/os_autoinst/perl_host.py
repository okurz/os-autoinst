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

    my %NAMED = map { $_ => 1 } qw(
      timeout no_wait max_interval wait_screen_change wait_still_screen similarity_level secret
      lf failok log_name public nocheck quiet output type_command proceed_on_failure check
      check_typing_cmd buffer_size no_regex record_output record_command capture_name
      internal_marker marker_pattern hold_duration button clicktime dclick mousehide point_id
      stilltime interval allow_regex name run_args);

    sub _split_args (@args) {
        my $count = scalar @args;
        for my $offset ($count % 2, 0) {
            next if $offset > $count;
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
        print $sock JSON::PP->new->encode($payload) . "\n";
        my $line = <$sock>;
        die "os-autoinst host disconnected\n" unless defined $line;
        return JSON::PP->new->decode($line);
    }

    sub rpc_call ($module, $func, $args) {
        my ($positional, $named) = _split_args(@$args);
        return _roundtrip({cmd => 'call', module => $module, func => $func, args => $positional, named => $named});
    }

    sub loadtest ($script, @args) {
        my ($positional, $named) = _split_args(@args);
        return _roundtrip({cmd => 'loadtest', script => $script, args => $positional, named => $named});
    }

    my $run_args;
    while (my $line = <$sock>) {
        my $req = JSON::PP->new->decode($line);
        my $status = 'ok';
        my $message;
        $run_args = $req->{run_args} if exists $req->{run_args};
        my $ok = eval {
            if ($req->{cmd} eq 'load_main') {
                require $req->{path};
            }
            elsif ($req->{cmd} eq 'run_module') {
                my $class = $req->{class};
                my $test = $class->new();
                $test->run($run_args);
            }
            elsif ($req->{cmd} eq 'post_fail_hook') {
                my $class = $req->{class};
                my $test = $class->new();
                $test->post_fail_hook();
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
        print $sock JSON::PP->new->encode({status => $status, message => $message}) . "\n";
    }
    """
).lstrip()

_DISPATCH_MODULES: dict[str, str] = {
    "testapi": "testapi",
    "lockapi": "lockapi",
    "mmapi": "mmapi",
    "basetest": "basetest",
    "distribution": "distribution",
}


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
        paths = [forwarder_dir, str(Path(__file__).resolve().parents[1])]
        if self.casedir:
            paths.insert(1, str(self.casedir))
        if self.productdir:
            paths.insert(2, str(self.productdir))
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
        self.sock.sendall((json.dumps(payload) + "\n").encode())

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

    def _handle_message(self, message: dict[str, object]) -> dict[str, object] | None:
        """Answer one RPC message; a command result is returned, a reply is sent."""
        if message.get("cmd") == "call":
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

    def run_module(self, class_name: str, run_args: object = None) -> dict[str, object]:
        """Instantiate and run one test module class in the Perl child."""
        return self.request({"cmd": "run_module", "class": class_name, "run_args": run_args})

    def post_fail_hook(self, class_name: str) -> dict[str, object]:
        """Run post_fail_hook of one test module class in the Perl child."""
        return self.request({"cmd": "post_fail_hook", "class": class_name})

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
