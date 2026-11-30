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

my $width = 64;
my $height = 48;
my $frames = 30;
my $frame_size = $width * $height;

sub uses_library ($binary, $library) {
    return $binary && -x $binary && qx{ldd $binary 2>/dev/null} =~ /$library/;
}

my $candidate = path($ENV{OS_AUTOINST_LEGACY_VIDEOENCODER} // 'videoencoder')->to_abs;
my $legacy = uses_library($candidate, 'libtheora') ? $candidate : undef;
my @rust_candidates = (
    ($ENV{OS_AUTOINST_RUST_VIDEOENCODER} ? path($ENV{OS_AUTOINST_RUST_VIDEOENCODER}) : ()),
    ($ENV{OS_AUTOINST_BUILD_DIRECTORY} ? path($ENV{OS_AUTOINST_BUILD_DIRECTORY}, 'rust/release/videoencoder') : ()),
    ($ENV{CARGO_TARGET_DIR}
        ? (path($ENV{CARGO_TARGET_DIR}, 'debug/videoencoder'), path($ENV{CARGO_TARGET_DIR}, 'release/videoencoder'))
        : ()),
    path('rust/target/debug/videoencoder'),
    path('rust/target/release/videoencoder'),
    path('videoencoder'),
);
my ($rust) = grep { -x && !uses_library($_, 'libtheora') } map { $_->to_abs } @rust_candidates;
BAIL_OUT 'rust videoencoder not built, run make' unless $rust;
my ($rust_latency, $legacy_latency) = (0, 0);
diag $legacy ? "comparing against legacy $legacy" : 'no legacy binary present, comparing against recorded legacy numbers';

sub ppm ($index) {
    my $body = '';
    for my $pixel (0 .. $width * $height - 1) {
        my ($x, $y) = ($pixel % $width, int($pixel / $width));
        $body .= pack 'C3', ($x * 4 + $index * 3) % 256, ($y * 5 + $index * 7) % 256, ($x + $y + $index * 11) % 256;
    }
    return "P6\n$width $height\n255\n" . $body;
}

sub sequence ($dir, $name, $held) {
    my @order = $held ? (map { $_ < 10 ? $_ : 9 } 0 .. $frames - 1) : 0 .. $frames - 1;
    my $data = join '', map { my $frame = ppm($_); sprintf("E %d\n", length $frame) . $frame } @order;
    my $file = path($dir, "$name.stdin");
    $file->spew($data . "Q\n");
    return $file->to_abs;
}

sub encode ($binary, $input, $output, $size) {
    my @args = $size ? ('-x', $width, '-y', $height) : ();
    my $start = time;
    my $log = qx{$binary @args $output < $input 2>&1};
    BAIL_OUT "$binary failed: $log" if $?;
    return time - $start;
}

sub duration ($file) {
    my $out = qx{ffprobe -v error -select_streams v:0 -show_entries format=duration -of default=nokey=1:noprint_wrappers=1 $file};
    return $out + 0;
}

sub decoded_frames ($file) {
    my $out = qx{ffprobe -v error -count_frames -select_streams v:0 -show_entries stream=nb_read_frames -of default=nokey=1:noprint_wrappers=1 $file};
    return $out + 0;
}

sub gray_pixels ($file) {
    my $pid = open my $ffmpeg, '-|', 'ffmpeg', '-v', 'error', '-i', $file, '-f', 'rawvideo', '-pix_fmt', 'gray', '-' or BAIL_OUT "cannot decode $file";
    binmode $ffmpeg;
    local $/;
    my $raw = <$ffmpeg>;
    close $ffmpeg or BAIL_OUT "ffmpeg failed on $file";
    return $raw // '';
}

sub mean_abs_diff ($left, $right) {
    my $count = length $left < length $right ? length $left : length $right;
    return 0 unless $count;
    my @left = unpack 'C*', substr $left, 0, $count;
    my @right = unpack 'C*', substr $right, 0, $count;
    my $sum = 0;
    $sum += abs $left[$_] - $right[$_] for 0 .. $#left;
    return $sum / $count;
}

subtest 'changing frames keep frame count, duration and picture' => sub {
    my $dir = tempdir(CLEANUP => 1);
    my $input = sequence($dir, 'changing', 0);
    my $rust_out = path($dir, 'rust.ogv');
    $rust_latency = encode($rust, $input, $rust_out, 0);
    ok -s $rust_out, 'rust binary produced a video';
    is decoded_frames($rust_out), 31, '30 input frames decode to 31 frames (final frame repeated like legacy)';
    ok $rust_latency > 0 && $rust_latency < 60, 'rust encoding stayed below the time limit';

    my $rust_duration = duration($rust_out);
    is $rust_duration, 1.291667, 'rust video lasts 31 frames at 24 fps including the repeated tail';
    my $rust_pixels = gray_pixels($rust_out);
    my $decoded = length $rust_pixels;
    is $decoded / $frame_size, 31, 'decoded pixel stream holds 31 frames';

    return unless $legacy;
    my $legacy_out = path($dir, 'legacy.ogv');
    $legacy_latency = encode($legacy, $input, $legacy_out, 1);
    ok -s $legacy_out, 'legacy binary produced a video';
    is duration($legacy_out), $rust_duration, 'legacy and rust agree on duration';
    my $diff = mean_abs_diff($rust_pixels, gray_pixels($legacy_out));
    ok $diff < 8, "decoded pictures stay within 8 grey levels (mean absolute difference $diff)";
};

subtest 'repeated frames keep the recorded duration' => sub {
    my $dir = tempdir(CLEANUP => 1);
    my $input = sequence($dir, 'held', 1);
    my $rust_out = path($dir, 'rust-held.ogv');
    encode($rust, $input, $rust_out, 0);
    my $rust_duration = duration($rust_out);
    is $rust_duration, 1.291667, 'held frames still advance the clock to the legacy duration';
    my $rust_pixels = gray_pixels($rust_out);
    my $decoded = length $rust_pixels;
    is $decoded / $frame_size, 31, 'held frames are encoded instead of dropped';

    return unless $legacy;
    my $legacy_out = path($dir, 'legacy-held.ogv');
    encode($legacy, $input, $legacy_out, 1);
    is duration($legacy_out), $rust_duration, 'legacy held-frame video has the same duration';
    my $diff = mean_abs_diff($rust_pixels, gray_pixels($legacy_out));
    ok $diff < 8, "held frames stay within 8 grey levels (mean absolute difference $diff)";
};

diag sprintf 'videoencoder latency: rust %.3fs legacy %.3fs', $rust_latency, $legacy_latency;
done_testing();
