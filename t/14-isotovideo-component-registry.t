#!/usr/bin/perl
#
# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

use Test::Most;
use Mojo::Base -signatures;
use FindBin '$Bin';
use lib "$Bin/..";
use lib "$Bin/../external/os-autoinst-common/lib";
use OpenQA::Test::TimeLimit '10';
use Test::Warnings qw(warnings :report_warnings);

my $script = "$Bin/../script/isotovideo";

subtest 'invalid component implementation fails loudly' => sub {
    local $ENV{OS_AUTOINST_IMPL_BACKEND} = 'bogus';
    my $out = qx{$^X -Ilib -I. $script 2>&1};
    my $rc = $? >> 8;
    isnt $rc, 0, 'isotovideo exits with non-zero status on invalid implementation';
    like $out, qr/FATAL: Invalid implementation for OS_AUTOINST_IMPL_BACKEND: 'bogus'/, 'error message names variable and invalid value';
};

subtest 'valid component implementation resolution' => sub {
    local $ENV{OS_AUTOINST_IMPL_BACKEND} = 'python';
    local $ENV{OS_AUTOINST_IMPL_COMMANDS} = 'rust';
    my $out = qx{$^X -Ilib -I. -e '
        require "./script/isotovideo";
    ' 2>&1};
    # Test through require in isolated subprocess
    my $code = '
        use strict;
        use warnings;
        delete $ENV{OS_AUTOINST_IMPL_BACKEND};
        delete $ENV{OS_AUTOINST_IMPL_COMMANDS};
        $ENV{OS_AUTOINST_IMPL_BACKEND} = "python";
        $ENV{OS_AUTOINST_IMPL_COMMANDS} = "rust";
        require "$ARGV[0]";
        my $backend = main::get_component_impl("backend");
        my $commands = main::get_component_impl("commands");
        my $autotest = main::get_component_impl("autotest");
        print "BACKEND=$backend\n";
        print "COMMANDS=$commands\n";
        print "AUTOTEST=$autotest\n";
    ';
    my $sub_out = qx{$^X -Ilib -I. -e '$code' "$script" 2>&1};
    like $sub_out, qr/BACKEND=python/, 'backend resolves to python';
    like $sub_out, qr/COMMANDS=rust/, 'commands resolves to rust';
    like $sub_out, qr/AUTOTEST=legacy/, 'autotest defaults to legacy';
};

done_testing;
