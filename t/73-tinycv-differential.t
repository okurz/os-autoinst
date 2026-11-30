#!/usr/bin/perl
use Test::Most;
use Mojo::Base -signatures;
use FindBin '$Bin';
use lib "$Bin/../external/os-autoinst-common/lib";
use OpenQA::Test::TimeLimit '30';
use Test::Warnings ':report_warnings';
use IPC::Run qw(run);

my $root_dir = "$Bin/..";
my $cargo_bin = "$root_dir/rust/target/debug/tinycv-differential";

if (!-x $cargo_bin) {
    # Build it if not yet compiled
    my @cmd = ('cargo', 'build', '--manifest-path', "$root_dir/rust/Cargo.toml", '--bin', 'tinycv-differential');
    my $in = '';
    my ($out, $err);
    my $ok = run \@cmd, \$in, \$out, \$err;
    ok $ok, 'compiled tinycv-differential binary' or diag "cargo build failed:\n$out\n$err";
}

ok -x $cargo_bin, 'tinycv-differential binary exists';

my @run_cmd = ($cargo_bin);
my $in = '';
my ($out, $err);
my $ok = run \@run_cmd, \$in, \$out, \$err;
ok $ok, 'tinycv-differential corpus completed successfully' or diag "Corpus failed:\n$out\n$err";
like $out, qr/ALL \d+ DIFFERENTIAL CHECKS PASSED/, 'differential checks passed';

done_testing();
