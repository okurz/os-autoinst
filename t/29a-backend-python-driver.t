#!/usr/bin/perl

# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

use Test::Most;
use Mojo::Base -signatures;
use Mojo::File qw(tempdir path);
use Mojo::Util qw(scope_guard);
use FindBin '$Bin';
use lib "$Bin/..";
use lib "$Bin/../external/os-autoinst-common/lib";
use OpenQA::Test::TimeLimit '20';
use Test::MockModule;
use Test::Output qw(combined_from);
use Test::Warnings qw(:all :report_warnings);
use Cwd qw(abs_path);
use bmwqemu;
use backend::python_driver;
use OpenQA::Isotovideo::Backend;

my $dir = tempdir("$FindBin::Script-XXXX", TMPDIR => 1);
chdir $dir;
my $cleanup = scope_guard sub { chdir $Bin; undef $dir };
$bmwqemu::topdir = abs_path("$Bin/..");

subtest 'the implementation comes from the frozen registry variable' => sub {
    is OpenQA::Isotovideo::Backend::backend_implementation({}, {}), 'legacy', 'defaults to legacy';
    is OpenQA::Isotovideo::Backend::backend_implementation({OS_AUTOINST_IMPL_BACKEND => 'python'}, {}), 'python',
      'the environment wins';
    is OpenQA::Isotovideo::Backend::backend_implementation({}, {OS_AUTOINST_IMPL_BACKEND => 'rust'}), 'rust',
      'vars.json is used without an environment override';
    is OpenQA::Isotovideo::Backend::backend_implementation({}, {}), 'legacy', 'unknown stays on the default';
};

subtest 'the old variable name still selects python and warns' => sub {
    my $implementation;
    my $output = combined_from {
        $implementation = OpenQA::Isotovideo::Backend::backend_implementation({OS_AUTOINST_PYTHON_BACKEND => 1}, {});
    };
    is $implementation, 'python', 'deprecated alias selects the python backend';
    like $output, qr/OS_AUTOINST_PYTHON_BACKEND is deprecated/, 'the deprecation is logged';
};

subtest 'the python implementation spawns the framework and writes the artifacts' => sub {
    my $stub = <<'PYTHON';
import os
from os_autoinst import ipc
command_pipe = int(os.environ["OS_AUTOINST_BACKEND_CMDPIPE"])
response_pipe = int(os.environ["OS_AUTOINST_BACKEND_RSPPIPE"])
try:
    while True:
        command = ipc.read_json(command_pipe)
        if command is None:
            break
        ipc.send_json(response_pipe, {"rsp": 1, "json_cmd_token": command.get("json_cmd_token")})
except (OSError, ConnectionError):
    pass
PYTHON
    my $mock = Test::MockModule->new('backend::python_driver');
    $mock->redefine(_python_code => sub { $stub });
    local $ENV{OS_AUTOINST_IMPL_BACKEND} = 'python';
    local $ENV{OS_AUTOINST_PYTHON_BACKEND};
    local $bmwqemu::vars{BACKEND} = 'null';

    my $isotovideo;
    combined_from { $isotovideo = OpenQA::Isotovideo::Backend->new };
    ok $isotovideo, 'the backend wrapper is created';
    is path('os-autoinst.pid')->slurp, "$$", 'the pid file names this process';
    like path('backend.run')->slurp, qr/"backend"\s*:\s*"null"/, 'backend.run names the backend';
    ok $isotovideo->process->is_running, 'the python framework process is running';

    combined_from { $isotovideo->stop };
    ok !$isotovideo->process->is_running, 'stopping terminates the python framework process';
};

done_testing;
