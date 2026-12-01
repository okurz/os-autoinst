# Copyright 2009-2013 Bernhard M. Wiedemann
# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

package tinycv;

use Mojo::Base -strict, -signatures;

use bmwqemu 'fctwarn';
use File::Basename;
use Math::Complex 'sqrt';
use FFI::Platypus::Buffer ();
use cv ();

cv::ffi();

sub _image ($pointer) { bless \$pointer, 'tinycv::Image' }
sub _vncinfo ($pointer) { bless \$pointer, 'tinycv::VNCInfo' }
sub _pointer ($self) { $$self }

sub default_thread_count () { cv::tinycv_default_thread_count() }

sub create_threads ($thread_count = -1) { cv::tinycv_create_threads($thread_count) }

# The XS wrappers used Perl's T_SYSRET typemap: -1 becomes undef and leaves
# $!, everything else is the plain return value.
sub _sysret ($value) { $value == -1 ? undef : $value }

sub send_with_fd ($handle, $buffer, $fd) {
    my $length = index $buffer, "\0";
    $length = length $buffer if $length < 0;
    return _sysret(cv::tinycv_send_with_fd(fileno $handle, FFI::Platypus::Buffer::scalar_to_pointer($buffer), $length, $fd));
}

sub set_socket_timeout ($socket, $seconds) {
    return _sysret(cv::tinycv_set_socket_timeout($socket, $seconds));
}

sub new ($width, $height) { _image(cv::tinycv_image_new($width, $height)) }

sub read ($file) {
    my $pointer = cv::tinycv_image_read($file);
    return $pointer ? _image($pointer) : undef;
}

sub from_ppm ($data) {
    return _image(cv::tinycv_image_from_ppm(FFI::Platypus::Buffer::scalar_to_pointer($data), length $data));
}

sub new_vncinfo ($do_endian_conversion, $true_color, $bytes_per_pixel, $red_mask, $red_shift, $green_mask, $green_shift, $blue_mask, $blue_shift) { ## no critic (Subroutines::ProhibitManyArgs)
    return _vncinfo(
        cv::tinycv_vncinfo_new(
            $do_endian_conversion ? 1 : 0, $true_color ? 1 : 0, $bytes_per_pixel,
            $red_mask, $red_shift, $green_mask, $green_shift, $blue_mask, $blue_shift
        ));
}

sub get_colour ($info, $index) {
    my $blue = pack 'l', 0;
    my $green = pack 'l', 0;
    my $red = pack 'l', 0;
    cv::tinycv_vncinfo_get_color(
        $$info, $index,
        FFI::Platypus::Buffer::scalar_to_pointer($blue),
        FFI::Platypus::Buffer::scalar_to_pointer($green),
        FFI::Platypus::Buffer::scalar_to_pointer($red));
    return map { unpack 'l', $_ } $blue, $green, $red;
}

sub set_colour ($info, $index, $red, $green, $blue) {
    cv::tinycv_vncinfo_set_color($$info, $index, $red, $green, $blue);
}

package tinycv::VNCInfo;

use Mojo::Base -strict, -signatures;

sub DESTROY ($self) {
    my $pointer = $$self or return;
    $$self = 0;
    cv::tinycv_vncinfo_destroy($pointer);
}

package tinycv::Image;

use Mojo::Base -strict, -signatures;

# returns hash with match hinformation
# {
#   ok => INT(1,0), # 1 if all areas matched
#   area = [
#     { x => INT, y => INT, w => INT, h => INT,
#       similarity => FLOAT,
#       result = STRING('ok', 'fail'),
#     }
#   ]
# }
## no critic (Subroutines::ProhibitExcessComplexity)
sub search_ ($self, $needle, $threshold, $search_ratio, $stopwatch = undef) {
    $threshold ||= 0.0;
    $search_ratio ||= 0.0;
    my ($sim, $xmatch, $ymatch);
    my (@exclude, @match, @ocr);

    return undef unless $needle;

    my $needle_image = $needle->get_image;
    unless ($needle_image) {
        bmwqemu::fctwarn("skipping $needle->{name}: missing PNG");
        return undef;
    }
    $stopwatch->lap('**++ search__: get image') if $stopwatch;

    my $img = $self;
    for my $area (@{$needle->{area}}) {
        push @exclude, $area if $area->{type} eq 'exclude';
        push @match, $area if $area->{type} eq 'match';
        push @ocr, $area if $area->{type} eq 'ocr';
    }

    if (@exclude) {
        $img = $self->copy;
        for my $exclude_area (@exclude) {
            $img->replacerect(@{$exclude_area}{qw(xpos ypos width height)});
            $stopwatch->lap('**++-- search__: rectangle replacement') if $stopwatch;
        }
        $stopwatch->lap('**++ search__: areas exclusion') if $stopwatch;
    }
    my $ret = {ok => 1, needle => $needle, area => []};
    for my $area (@match) {
        my $margin = int($area->{margin} + $search_ratio * (1024 - $area->{margin}));

        ($sim, $xmatch, $ymatch) = $img->search_needle($needle_image, $area->{xpos}, $area->{ypos}, $area->{width}, $area->{height}, $margin);

        $stopwatch->lap("**++ tinycv::search_needle $area->{width}x$area->{height} + $margin @ $area->{xpos}x$area->{ypos}") if $stopwatch;
        my $ma = {
            similarity => $sim,
            x => $xmatch,
            y => $ymatch,
            w => $area->{width},
            h => $area->{height},
            result => 'ok',
        };
        if (my $click_point = $area->{click_point}) {
            $ma->{click_point} = $click_point;
        }

        # A 96% match is ok for console tests. Please, if you
        # change this number consider change also the test
        # 01-test_needle and the console tests (for example, using
        # more smaller areas)

        my $m = ($area->{match} || 96) / 100;
        if ($sim < $m - $threshold) {
            $ma->{result} = 'fail';
            $ret->{ok} = 0;
        }
        push @{$ret->{area}}, $ma;
    }

    $ret->{error} = mean_square_error($ret->{area});
    if ($ret->{ok}) {
        for my $ocr_area (@ocr) {
            $ret->{ocr} ||= [];
            my $ocr = ocr::tesseract($img, $ocr_area);
            push @{$ret->{ocr}}, $ocr;
        }
        $stopwatch->lap("**++ ocr::tesseract: $needle->{name}") if $stopwatch;
    }
    return $ret;
}

sub mean_square_error ($areas) {
    my $mse = 0.0;
    my $err;

    for my $area (@$areas) {
        $err = 1 - $area->{similarity};
        $mse += $err * $err;
    }
    return $mse / scalar @$areas;
}

# bigger OK is better (0/1)
# smaller error is better if not OK (0 perfect, 1 totally off)
# if match is equal quality prefer workaround needle to non-workaround
# the name doesn't matter, but we prefer alphabetic order
sub cmp_by_error_type_ {    # no:style:signatures
    ## no critic (Community::DollarAB)
    my $okay = $b->{ok} <=> $a->{ok};
    return $okay if $okay;
    my $error = $a->{error} <=> $b->{error};
    return $error if $error;
    return -1 if ($a->{needle}->has_property('workaround') && !$b->{needle}->has_property('workaround'));
    return 1 if ($b->{needle}->has_property('workaround') && !$a->{needle}->has_property('workaround'));
    return $a->{needle}->{name} cmp $b->{needle}->{name};

    ## use critic

}


# in scalar context return found info or undef
# in array context returns array with two elements. First element is best match
# or undefined, second element are candidates that did not match.
sub search ($self, $needle, $threshold = undef, $search_ratio = undef, $stopwatch = undef) {
    return undef unless $needle;

    $stopwatch->lap('Searching for needles') if $stopwatch;

    if (ref($needle) eq 'ARRAY') {
        my @candidates;
        # try to match all needles and return the one with the highest similarity
        for my $n (@$needle) {
            my $found = $self->search_($n, $threshold, $search_ratio, $stopwatch);
            push @candidates, $found if $found;
            $stopwatch->lap("** search_: $n->{name}") if $stopwatch;
        }

        @candidates = sort cmp_by_error_type_ @candidates;
        my $best;

        if (@candidates && $candidates[0]->{ok}) {
            $best = shift @candidates;
        }
        if (wantarray) {    ## no critic (Community::Wantarray)
            return ($best, \@candidates);
        }
        else {
            return $best;
        }
    }

    else {
        my $found = $self->search_($needle, $threshold, $search_ratio, $stopwatch);
        $stopwatch->lap("** search_: single needle: $needle->{name}") if $stopwatch;
        return undef unless $found;
        if (wantarray) {    ## no critic (Community::Wantarray)
            return ($found, undef) if ($found->{ok});
            return (undef, [$found]);
        }
        return undef unless $found->{ok};
        return $found;
    }
}

sub write_with_thumbnail ($self, $filename) {
    $self->write($filename) or die "Unable to write '$filename'\n";

    my $thumb = $self->scale($self->xres() * 45 / $self->yres(), 45);
    my $dir = File::Basename::dirname($filename) . '/.thumbs';
    my $base = File::Basename::basename($filename);

    mkdir $dir;
    $thumb->write("$dir/$base") or die "Unable to write '$dir/$base'\n";
}

sub write ($self, $file) {
    my $status = cv::tinycv_image_write($$self, $file);
    Carp::croak "Could not write image '$file': unsupported file format" if $status < 0;
    return $status ? 1 : 0;
}

sub ppm_data ($self) {
    my $length = pack 'L!', 0;
    my $pointer = cv::tinycv_image_ppm($$self, FFI::Platypus::Buffer::scalar_to_pointer($length));
    my $bytes = FFI::Platypus::Buffer::buffer_to_scalar($pointer, unpack 'L!', $length);
    cv::tinycv_free($pointer);
    return $bytes;
}

sub copy ($self) { tinycv::_image(cv::tinycv_image_copy($$self)) }

sub xres ($self) { cv::tinycv_image_xres($$self) }

sub yres ($self) { cv::tinycv_image_yres($$self) }

sub replacerect ($self, $x, $y, $width, $height) {
    cv::tinycv_image_replacerect($$self, $x, $y, $width, $height);
}

sub copyrect ($self, $x, $y, $width, $height) {
    my $pointer = cv::tinycv_image_copyrect($$self, $x, $y, $width, $height);
    return $pointer ? tinycv::_image($pointer) : undef;
}

sub map_raw_data ($self, $data, $x, $y, $width, $height, $info) {    ## no critic (Subroutines::ProhibitManyArgs)
    cv::tinycv_image_map_raw_data($$self, FFI::Platypus::Buffer::scalar_to_pointer($data), $x, $y, $width, $height, $$info);
}

sub map_raw_data_rgb555 ($self, $data) {
    cv::tinycv_image_map_raw_data_rgb555($$self, FFI::Platypus::Buffer::scalar_to_pointer($data));
}

sub map_raw_data_ast2100 ($self, $data, $length) {
    cv::tinycv_image_map_raw_data_ast2100($$self, FFI::Platypus::Buffer::scalar_to_pointer($data), $length);
}

sub map_raw_data_zrle ($self, $x, $y, $width, $height, $info, $data, $length) {    ## no critic (Subroutines::ProhibitManyArgs)
    return cv::tinycv_image_map_raw_data_zrle($$self, $x, $y, $width, $height, $$info, FFI::Platypus::Buffer::scalar_to_pointer($data), $length);
}

sub fill_pixel ($self, $data, $info, $x, $y, $width, $height) {    ## no critic (Subroutines::ProhibitManyArgs)
    cv::tinycv_image_fill_pixel($$self, FFI::Platypus::Buffer::scalar_to_pointer($data), $$info, $x, $y, $width, $height);
}

sub map_raw_data_uyvy ($self, $data) {
    cv::tinycv_image_map_raw_data_uyvy($$self, FFI::Platypus::Buffer::scalar_to_pointer($data));
}

sub blend ($self, $source, $x, $y) {
    cv::tinycv_image_blend($$self, $$source, $x, $y);
}

sub threshold ($self, $level) { cv::tinycv_image_threshold($$self, $level); }

sub get_pixel ($self, $x, $y) {
    my $blue = pack 'l', 0;
    my $green = pack 'l', 0;
    my $red = pack 'l', 0;
    cv::tinycv_image_get_pixel(
        $$self, $x, $y,
        FFI::Platypus::Buffer::scalar_to_pointer($blue),
        FFI::Platypus::Buffer::scalar_to_pointer($green),
        FFI::Platypus::Buffer::scalar_to_pointer($red));
    return map { unpack 'l', $_ } $blue, $green, $red;
}

sub avgcolor ($self) {
    my $average = pack 'f3', 0, 0, 0;
    cv::tinycv_image_avgcolor($$self, FFI::Platypus::Buffer::scalar_to_pointer($average));
    return unpack 'f3', $average;
}

sub search_needle ($self, $needle, $x, $y, $width, $height, $margin) {    ## no critic (Subroutines::ProhibitManyArgs)
    my $similarity = pack 'd', 0;
    my $found = pack 'l2', 0, 0;
    my $count = pack 'L!', 0;
    cv::tinycv_image_search(
        $$self, $$needle, $x, $y, $width, $height, $margin,
        FFI::Platypus::Buffer::scalar_to_pointer($similarity), FFI::Platypus::Buffer::scalar_to_pointer($found), FFI::Platypus::Buffer::scalar_to_pointer($count)
    );
    my $value = unpack 'd', $similarity;
    my $found_count = unpack 'L!', $count;
    return ($value) if $found_count < 2;
    my @coordinates = unpack 'l2', $found;
    return ($value, @coordinates);
}

sub scale ($self, $width, $height) { tinycv::_image(cv::tinycv_image_scale($$self, $width, $height)) }

sub similarity ($self, $other) { cv::tinycv_image_similarity($$self, $$other) }

sub absdiff ($self, $other) { tinycv::_image(cv::tinycv_image_absdiff($$self, $$other)) }

sub DESTROY ($self) {
    my $pointer = $$self or return;
    $$self = 0;
    cv::tinycv_image_destroy($pointer);
}

1;
