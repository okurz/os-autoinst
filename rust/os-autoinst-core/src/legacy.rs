// Copyright SUSE LLC
// SPDX-License-Identifier: GPL-2.0-or-later

//! The C API of the C++ implementation, used by the differential corpus and by
//! the operations that still delegate to OpenCV.

use libc::{c_char, c_double, c_float, c_int, c_long, c_uchar, c_uint, size_t};

#[repr(C)]
pub struct LegacyImage {
    _unused: [u8; 0],
}

#[repr(C)]
pub struct LegacyVncInfo {
    _unused: [u8; 0],
}

extern "C" {
    pub fn legacy_opencv_default_thread_count() -> c_int;
    pub fn legacy_create_opencv_threads(thread_count: c_int);
    pub fn legacy_image_destroy(s: *mut LegacyImage);
    pub fn legacy_image_new(width: c_long, height: c_long) -> *mut LegacyImage;
    pub fn legacy_image_read(filename: *const c_char) -> *mut LegacyImage;
    pub fn legacy_image_write(s: *const LegacyImage, filename: *const c_char) -> bool;
    pub fn legacy_image_from_ppm(data: *const c_uchar, len: size_t) -> *mut LegacyImage;
    pub fn legacy_image_ppm_bytes(s: *mut LegacyImage, out_len: *mut size_t) -> *const c_uchar;
    pub fn legacy_image_set_raw(s: *mut LegacyImage, data: *const c_uchar, len: size_t);
    pub fn legacy_image_raw_pixels(
        s: *mut LegacyImage,
        width: *mut c_long,
        height: *mut c_long,
        total_bytes: *mut size_t,
    ) -> *const c_uchar;
    #[allow(clippy::too_many_arguments)]
    pub fn legacy_image_search(
        s: *mut LegacyImage,
        needle: *mut LegacyImage,
        x: c_long,
        y: c_long,
        width: c_long,
        height: c_long,
        margin: c_long,
        similarity: *mut c_double,
        out_x: *mut c_int,
        out_y: *mut c_int,
        out_count: *mut size_t,
    );
    pub fn legacy_image_copy(s: *mut LegacyImage) -> *mut LegacyImage;
    pub fn legacy_image_xres(s: *mut LegacyImage) -> c_long;
    pub fn legacy_image_yres(s: *mut LegacyImage) -> c_long;
    pub fn legacy_image_replacerect(
        s: *mut LegacyImage,
        x: c_long,
        y: c_long,
        width: c_long,
        height: c_long,
    );
    pub fn legacy_image_copyrect(
        s: *mut LegacyImage,
        x: c_long,
        y: c_long,
        width: c_long,
        height: c_long,
    ) -> *mut LegacyImage;
    pub fn legacy_image_threshold(s: *mut LegacyImage, level: c_int);
    pub fn legacy_image_get_pixel(
        a: *mut LegacyImage,
        x: c_long,
        y: c_long,
        b: *mut c_long,
        g: *mut c_long,
        r: *mut c_long,
    );
    pub fn legacy_image_avgcolor(
        s: *mut LegacyImage,
        r: *mut c_float,
        g: *mut c_float,
        b: *mut c_float,
    );
    pub fn legacy_image_differ(a: *mut LegacyImage, b: *mut LegacyImage, maxdiff: c_uchar) -> bool;
    pub fn legacy_image_scale(a: *mut LegacyImage, width: c_int, height: c_int)
        -> *mut LegacyImage;
    pub fn legacy_image_similarity(a: *mut LegacyImage, b: *mut LegacyImage) -> c_double;
    pub fn legacy_image_absdiff(a: *mut LegacyImage, b: *mut LegacyImage) -> *mut LegacyImage;
    #[allow(clippy::too_many_arguments)]
    pub fn legacy_image_vncinfo(
        do_endian_conversion: bool,
        true_color: bool,
        bytes_per_pixel: c_uint,
        red_mask: c_uint,
        red_shift: c_uint,
        green_mask: c_uint,
        green_shift: c_uint,
        blue_mask: c_uint,
        blue_shift: c_uint,
    ) -> *mut LegacyVncInfo;
    pub fn legacy_vncinfo_destroy(info: *mut LegacyVncInfo);
    pub fn legacy_image_get_vnc_color(
        info: *mut LegacyVncInfo,
        index: c_uint,
        b: *mut c_long,
        g: *mut c_long,
        r: *mut c_long,
    );
    pub fn legacy_image_set_vnc_color(
        info: *mut LegacyVncInfo,
        index: c_uint,
        red: c_uint,
        green: c_uint,
        blue: c_uint,
    );
    #[allow(clippy::too_many_arguments)]
    pub fn legacy_image_fill_pixel(
        a: *mut LegacyImage,
        data: *const c_uchar,
        info: *mut LegacyVncInfo,
        x: c_long,
        y: c_long,
        width: c_long,
        height: c_long,
    );
    #[allow(clippy::too_many_arguments)]
    pub fn legacy_image_map_raw_data(
        a: *mut LegacyImage,
        data: *const c_uchar,
        x: c_uint,
        y: c_uint,
        width: c_uint,
        height: c_uint,
        info: *mut LegacyVncInfo,
    );
    pub fn legacy_image_map_raw_data_rgb555(a: *mut LegacyImage, data: *const c_uchar);
    pub fn legacy_image_map_raw_data_ast2100(
        a: *mut LegacyImage,
        data: *const c_uchar,
        len: size_t,
    );
    #[allow(clippy::too_many_arguments)]
    pub fn legacy_image_map_raw_data_zrle(
        a: *mut LegacyImage,
        x: c_long,
        y: c_long,
        w: c_long,
        h: c_long,
        info: *mut LegacyVncInfo,
        data: *mut c_uchar,
        len: size_t,
    ) -> c_long;
    pub fn legacy_image_map_raw_data_uyvy(a: *mut LegacyImage, data: *const c_uchar);
    pub fn legacy_image_blend_image(a: *mut LegacyImage, s: *mut LegacyImage, x: c_long, y: c_long);
}
