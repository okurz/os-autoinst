# Copyright 2009-2013 Bernhard M. Wiedemann
# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

# wrapper around the Rust tinycv image core
package cv;
use Mojo::Base -strict, -signatures;
use constant BPP => 3;
use ExtUtils::testlib;

use File::Basename;
use Cwd qw(realpath);

my $library;

# The Rust core is a cdylib with a plain C ABI; FFI::Platypus binds it directly,
# so no C or C++ wrapper is compiled into the Perl module any more.
sub core_library () {
    return $ENV{OS_AUTOINST_CORE_LIB} if $ENV{OS_AUTOINST_CORE_LIB};
    my $libdir = realpath(dirname(__FILE__));
    my $built = "$libdir/rust/target/release/libos_autoinst_core.so";
    return $built if -e $built;
    for my $inc (@INC) {
        next if ref $inc;
        my $installed = "$inc/auto/tinycv/libos_autoinst_core.so";
        return $installed if -e $installed;
    }
    return undef;
}

sub ffi () {
    return $library if $library;
    require FFI::Platypus;
    my $library = core_library();
    die "### Unable to find the tinycv Rust core (see os-autoinst's README)\n" unless $library;
    my $platypus = FFI::Platypus->new(api => 2);
    $platypus->lib($library);

    $platypus->attach('tinycv_default_thread_count' => [] => 'int');
    $platypus->attach('tinycv_create_threads' => ['int'] => 'void');
    $platypus->attach('tinycv_send_with_fd' => [qw(int opaque size_t int)] => 'int');
    $platypus->attach('tinycv_set_socket_timeout' => [qw(int long)] => 'int');
    $platypus->attach('tinycv_free' => ['opaque'] => 'void');

    $platypus->attach('tinycv_image_new' => [qw(long long)] => 'opaque');
    $platypus->attach('tinycv_image_read' => ['string'] => 'opaque');
    $platypus->attach('tinycv_image_from_ppm' => [qw(opaque size_t)] => 'opaque');
    $platypus->attach('tinycv_image_ppm' => [qw(opaque opaque)] => 'opaque');
    $platypus->attach('tinycv_image_write' => [qw(opaque string)] => 'sint8');
    $platypus->attach('tinycv_image_copy' => ['opaque'] => 'opaque');
    $platypus->attach('tinycv_image_destroy' => ['opaque'] => 'void');
    $platypus->attach('tinycv_image_xres' => ['opaque'] => 'long');
    $platypus->attach('tinycv_image_yres' => ['opaque'] => 'long');
    $platypus->attach('tinycv_image_replacerect' => [qw(opaque long long long long)] => 'void');
    $platypus->attach('tinycv_image_copyrect' => [qw(opaque long long long long)] => 'opaque');
    $platypus->attach('tinycv_image_threshold' => [qw(opaque int)] => 'void');
    $platypus->attach('tinycv_image_get_pixel' => [qw(opaque long long opaque opaque opaque)] => 'void');
    $platypus->attach('tinycv_image_avgcolor' => [qw(opaque opaque)] => 'void');
    $platypus->attach('tinycv_image_differ' => [qw(opaque opaque uint8)] => 'sint8');
    $platypus->attach('tinycv_image_absdiff' => [qw(opaque opaque)] => 'opaque');
    $platypus->attach('tinycv_image_scale' => [qw(opaque int int)] => 'opaque');
    $platypus->attach('tinycv_image_similarity' => [qw(opaque opaque)] => 'double');
    $platypus->attach('tinycv_image_search' => [qw(opaque opaque long long long long long opaque opaque opaque)] => 'void');
    $platypus->attach('tinycv_image_blend' => [qw(opaque opaque long long)] => 'void');

    $platypus->attach('tinycv_vncinfo_new' => [qw(sint8 sint8 uint uint uint uint uint uint uint uint)] => 'opaque');
    $platypus->attach('tinycv_vncinfo_destroy' => ['opaque'] => 'void');
    $platypus->attach('tinycv_vncinfo_get_color' => [qw(opaque uint opaque opaque opaque)] => 'void');
    $platypus->attach('tinycv_vncinfo_set_color' => [qw(opaque uint uint uint uint)] => 'void');

    $platypus->attach('tinycv_image_fill_pixel' => [qw(opaque opaque opaque long long long long)] => 'void');
    $platypus->attach('tinycv_image_map_raw_data' => [qw(opaque opaque uint uint uint uint opaque)] => 'void');
    $platypus->attach('tinycv_image_map_raw_data_rgb555' => [qw(opaque opaque)] => 'void');
    $platypus->attach('tinycv_image_map_raw_data_uyvy' => [qw(opaque opaque)] => 'void');
    $platypus->attach('tinycv_image_map_raw_data_zrle' => [qw(opaque long long long long opaque opaque size_t)] => 'long');
    $platypus->attach('tinycv_image_map_raw_data_ast2100' => [qw(opaque opaque size_t)] => 'void');

    return $library = $platypus;
}

sub init () {
    use Config;
    my $vendorlib = $Config{installvendorlib};
    my $libdir = realpath(dirname(__FILE__));
    # undef is substituted at install time, see CMakeLists.txt
    my $sysdir = undef;
    return if ($sysdir && $libdir eq $sysdir);
    my @s = stat "$libdir/ppmclibs/blib/lib/tinycv.pm";
    unless (@s && -e "$libdir/ppmclibs/tinycv.pm" && $s[7] == (stat _)[7]) {
        $| = 1;    # uncoverable statement
        print STDERR "### Please build the tinycv bindings first (see os-autoinst's README)\n";    # uncoverable statement
        die 'tinycv outdated';    # uncoverable statement
    }

    unshift @INC, "$libdir/ppmclibs/blib/lib";
}

1;
