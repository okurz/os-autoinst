#!/usr/bin/perl
# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

use Test::Most;
use Test::Warnings ':report_warnings';
use Mojo::Base -signatures;
use Mojo::File qw(path tempdir);
use FindBin '$Bin';
use lib "$Bin/../external/os-autoinst-common/lib";
use OpenQA::Test::TimeLimit '60';
use Time::HiRes qw(time);

chdir "$Bin/..";

sub uses_library ($binary, $library) {
    return $binary && -x $binary && qx{ldd $binary 2>/dev/null} =~ /$library/;
}

my $candidate = path($ENV{OS_AUTOINST_LEGACY_SND2PNG} // 'snd2png/snd2png')->to_abs;
my $legacy = uses_library($candidate, 'libsndfile') ? $candidate : undef;
my @rust_candidates = (
    ($ENV{OS_AUTOINST_RUST_SND2PNG} ? path($ENV{OS_AUTOINST_RUST_SND2PNG}) : ()),
    ($ENV{OS_AUTOINST_BUILD_DIRECTORY} ? path($ENV{OS_AUTOINST_BUILD_DIRECTORY}, 'rust/release/snd2png') : ()),
    ($ENV{CARGO_TARGET_DIR}
        ? (path($ENV{CARGO_TARGET_DIR}, 'debug/snd2png'), path($ENV{CARGO_TARGET_DIR}, 'release/snd2png'))
        : ()),
    path('rust/target/debug/snd2png'),
    path('rust/target/release/snd2png'),
    path('snd2png/snd2png'),
);
my ($rust) = grep { -x && !uses_library($_, 'libsndfile') } map { $_->to_abs } @rust_candidates;
BAIL_OUT 'rust snd2png not built, run make' unless $rust;
my ($rust_latency, $legacy_latency) = (0, 0);
diag $legacy ? "comparing against legacy $legacy" : 'no legacy binary present, comparing against the golden file';

my $wav = path('snd2png/aplay-captured.wav');
my ($golden) = path('snd2png/test.png.md5.original')->slurp =~ /^([0-9a-f]+)/;

sub render ($binary, $output) {
    my $start = time;
    my $out = qx{$binary $wav $output 2>&1};
    is $?, 0, "$binary exited successfully" or diag $out;
    return time - $start;
}

sub md5 ($file) {
    my ($sum) = qx{md5sum $file} =~ /^([0-9a-f]+)/;
    return $sum;
}

subtest 'rust spectrogram matches the golden file' => sub {
    my $dir = tempdir(CLEANUP => 1);
    my $out = path($dir, 'rust.pnm');
    $rust_latency = render($rust, $out);
    ok -s $out, 'rust snd2png wrote a spectrogram';
    is md5($out), $golden, 'rust output matches the checked-in legacy md5';
    ok $rust_latency < 60, 'rendering stayed below the time limit';

    my $png = path($dir, 'rust.png');
    render($rust, $png);
    my $size = qx{ffprobe -v error -show_entries stream=width,height -of csv=p=0 $png};
    is $size, "1024,768\n", 'png output keeps the legacy dimensions';
};

subtest 'legacy binary produces the same spectrogram' => sub {
    plan skip_all => 'legacy snd2png binary not present' unless $legacy;
    my $dir = tempdir(CLEANUP => 1);
    my $rust_out = path($dir, 'rust.pnm');
    my $legacy_out = path($dir, 'legacy.pnm');
    $rust_latency = render($rust, $rust_out);
    $legacy_latency = render($legacy, $legacy_out);
    is md5($legacy_out), md5($rust_out), 'legacy and rust spectrograms are byte identical';
};

diag sprintf 'snd2png latency: rust %.3fs legacy %.3fs', $rust_latency, $legacy_latency;
done_testing();
