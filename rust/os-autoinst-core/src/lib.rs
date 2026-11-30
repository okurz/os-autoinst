// Copyright SUSE LLC
// SPDX-License-Identifier: GPL-2.0-or-later
#![allow(clippy::missing_safety_doc)]

use libc::{c_char, c_double, c_float, c_int, c_long, c_uchar, c_uint, size_t};
use std::cell::RefCell;

#[repr(C)]
pub struct Image {
    _unused: [u8; 0],
}

#[repr(C)]
pub struct VNCInfo {
    _unused: [u8; 0],
}

#[repr(C)]
pub struct CppVector<T> {
    pub start: *mut T,
    pub finish: *mut T,
    pub end_of_storage: *mut T,
}

impl<T> CppVector<T> {
    pub fn empty() -> Self {
        CppVector {
            start: std::ptr::null_mut(),
            finish: std::ptr::null_mut(),
            end_of_storage: std::ptr::null_mut(),
        }
    }

    pub fn from_slice(slice: &[T]) -> Self
    where
        T: Copy,
    {
        if slice.is_empty() {
            Self::empty()
        } else {
            let layout = std::alloc::Layout::array::<T>(slice.len()).unwrap();
            unsafe {
                let ptr = libc::malloc(layout.size()) as *mut T;
                if ptr.is_null() {
                    return Self::empty();
                }
                std::ptr::copy_nonoverlapping(slice.as_ptr(), ptr, slice.len());
                CppVector {
                    start: ptr,
                    finish: ptr.add(slice.len()),
                    end_of_storage: ptr.add(slice.len()),
                }
            }
        }
    }
}

#[repr(C)]
pub struct CppTuple3<T1, T2, T3>(pub T1, pub T2, pub T3);

extern "C" {
    pub fn legacy_opencv_default_thread_count() -> c_int;
    pub fn legacy_create_opencv_threads(thread_count: c_int);
    pub fn legacy_image_destroy(s: *mut Image);
    pub fn legacy_image_new(width: c_long, height: c_long) -> *mut Image;
    pub fn legacy_image_read(filename: *const c_char) -> *mut Image;
    pub fn legacy_image_write(s: *const Image, filename: *const c_char) -> bool;
    pub fn legacy_image_from_ppm(data: *const c_uchar, len: size_t) -> *mut Image;
    pub fn legacy_image_ppm_bytes(s: *mut Image, out_len: *mut size_t) -> *const c_uchar;
    pub fn legacy_image_search(
        s: *mut Image,
        needle: *mut Image,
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
    pub fn legacy_image_copy(s: *mut Image) -> *mut Image;
    pub fn legacy_image_xres(s: *mut Image) -> c_long;
    pub fn legacy_image_yres(s: *mut Image) -> c_long;
    pub fn legacy_image_replacerect(
        s: *mut Image,
        x: c_long,
        y: c_long,
        width: c_long,
        height: c_long,
    );
    pub fn legacy_image_copyrect(
        s: *mut Image,
        x: c_long,
        y: c_long,
        width: c_long,
        height: c_long,
    ) -> *mut Image;
    pub fn legacy_image_threshold(s: *mut Image, level: c_int);
    pub fn legacy_image_get_pixel(
        a: *mut Image,
        x: c_long,
        y: c_long,
        b: *mut c_long,
        g: *mut c_long,
        r: *mut c_long,
    );
    pub fn legacy_image_avgcolor(s: *mut Image, r: *mut c_float, g: *mut c_float, b: *mut c_float);
    pub fn legacy_image_differ(a: *mut Image, b: *mut Image, maxdiff: c_uchar) -> bool;
    pub fn legacy_image_scale(a: *mut Image, width: c_int, height: c_int) -> *mut Image;
    pub fn legacy_image_similarity(a: *mut Image, b: *mut Image) -> c_double;
    pub fn legacy_image_absdiff(a: *mut Image, b: *mut Image) -> *mut Image;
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
    ) -> *mut VNCInfo;
    pub fn legacy_vncinfo_destroy(info: *mut VNCInfo);
    pub fn legacy_image_get_vnc_color(
        info: *mut VNCInfo,
        index: c_uint,
        b: *mut c_long,
        g: *mut c_long,
        r: *mut c_long,
    );
    pub fn legacy_image_set_vnc_color(
        info: *mut VNCInfo,
        index: c_uint,
        red: c_uint,
        green: c_uint,
        blue: c_uint,
    );
    pub fn legacy_image_fill_pixel(
        a: *mut Image,
        data: *const c_uchar,
        info: *mut VNCInfo,
        x: c_long,
        y: c_long,
        width: c_long,
        height: c_long,
    );
    pub fn legacy_image_map_raw_data(
        a: *mut Image,
        data: *const c_uchar,
        x: c_uint,
        y: c_uint,
        width: c_uint,
        height: c_uint,
        info: *mut VNCInfo,
    );
    pub fn legacy_image_map_raw_data_rgb555(a: *mut Image, data: *const c_uchar);
    pub fn legacy_image_map_raw_data_ast2100(a: *mut Image, data: *const c_uchar, len: size_t);
    pub fn legacy_image_map_raw_data_zrle(
        a: *mut Image,
        x: c_long,
        y: c_long,
        w: c_long,
        h: c_long,
        info: *mut VNCInfo,
        data: *mut c_uchar,
        len: size_t,
    ) -> c_long;
    pub fn legacy_image_map_raw_data_uyvy(a: *mut Image, data: *const c_uchar);
    pub fn legacy_image_blend_image(a: *mut Image, s: *mut Image, x: c_long, y: c_long);
    pub fn legacy_image_raw_pixels(
        s: *mut Image,
        width: *mut c_long,
        height: *mut c_long,
        total_bytes: *mut size_t,
    ) -> *const c_uchar;
}

thread_local! {
    static PPM_BUFFER: RefCell<Vec<u8>> = const { RefCell::new(Vec::new()) };
    static PPM_VEC: RefCell<CppVector<u8>> = const { RefCell::new(CppVector {
        start: std::ptr::null_mut(),
        finish: std::ptr::null_mut(),
        end_of_storage: std::ptr::null_mut(),
    }) };
}

// 1. Thread controls
#[no_mangle]
pub extern "C" fn opencv_default_thread_count() -> c_int {
    1
}

#[export_name = "_Z27opencv_default_thread_countv"]
pub extern "C" fn cpp_opencv_default_thread_count() -> c_int {
    opencv_default_thread_count()
}

#[no_mangle]
pub extern "C" fn create_opencv_threads(_thread_count: c_int) {}

#[export_name = "_Z21create_opencv_threadsi"]
pub extern "C" fn cpp_create_opencv_threads(thread_count: c_int) {
    create_opencv_threads(thread_count);
}

// 2. image_new
#[no_mangle]
pub unsafe extern "C" fn image_new(width: c_long, height: c_long) -> *mut Image {
    legacy_image_new(width, height)
}

#[export_name = "_Z9image_newll"]
pub unsafe extern "C" fn cpp_image_new(width: c_long, height: c_long) -> *mut Image {
    image_new(width, height)
}

// 3. image_destroy
#[no_mangle]
pub unsafe extern "C" fn image_destroy(s: *mut Image) {
    legacy_image_destroy(s);
}

#[export_name = "_Z13image_destroyP5Image"]
pub unsafe extern "C" fn cpp_image_destroy(s: *mut Image) {
    image_destroy(s);
}

// 4. image_read
#[no_mangle]
pub unsafe extern "C" fn image_read(filename: *const c_char) -> *mut Image {
    legacy_image_read(filename)
}

#[export_name = "_Z10image_readPKc"]
pub unsafe extern "C" fn cpp_image_read(filename: *const c_char) -> *mut Image {
    image_read(filename)
}

// 5. image_write
#[no_mangle]
pub unsafe extern "C" fn image_write(s: *const Image, filename: *const c_char) -> bool {
    legacy_image_write(s, filename)
}

#[export_name = "_Z11image_writePK5ImagePKc"]
pub unsafe extern "C" fn cpp_image_write(s: *const Image, filename: *const c_char) -> bool {
    image_write(s, filename)
}

// 6. image_ppm
#[no_mangle]
pub unsafe extern "C" fn image_ppm(s: *mut Image) -> *mut CppVector<u8> {
    let mut len: size_t = 0;
    let bytes = legacy_image_ppm_bytes(s, &mut len);
    PPM_BUFFER.with(|buf| {
        let mut b = buf.borrow_mut();
        b.clear();
        if !bytes.is_null() && len > 0 {
            b.extend_from_slice(std::slice::from_raw_parts(bytes, len));
        }
        PPM_VEC.with(|vec| {
            let mut v = vec.borrow_mut();
            if b.is_empty() {
                v.start = std::ptr::null_mut();
                v.finish = std::ptr::null_mut();
                v.end_of_storage = std::ptr::null_mut();
            } else {
                v.start = b.as_mut_ptr();
                v.finish = b.as_mut_ptr().add(b.len());
                v.end_of_storage = b.as_mut_ptr().add(b.capacity());
            }
            &mut *v as *mut CppVector<u8>
        })
    })
}

#[export_name = "_Z9image_ppmP5Image"]
pub unsafe extern "C" fn cpp_image_ppm(s: *mut Image) -> *mut CppVector<u8> {
    image_ppm(s)
}

// 7. image_from_ppm
#[no_mangle]
pub unsafe extern "C" fn image_from_ppm(data: *const c_uchar, len: size_t) -> *mut Image {
    legacy_image_from_ppm(data, len)
}

#[export_name = "_Z14image_from_ppmPKhm"]
pub unsafe extern "C" fn cpp_image_from_ppm(data: *const c_uchar, len: size_t) -> *mut Image {
    image_from_ppm(data, len)
}

// 8. image_search
#[no_mangle]
pub unsafe extern "C" fn image_search(
    s: *mut Image,
    needle: *mut Image,
    x: c_long,
    y: c_long,
    width: c_long,
    height: c_long,
    margin: c_long,
    similarity: &mut c_double,
) -> CppVector<c_int> {
    let mut sim: c_double = 0.0;
    let mut ox: c_int = 0;
    let mut oy: c_int = 0;
    let mut count: size_t = 0;
    legacy_image_search(
        s, needle, x, y, width, height, margin, &mut sim, &mut ox, &mut oy, &mut count,
    );
    *similarity = sim;
    if count >= 2 {
        CppVector::from_slice(&[ox, oy])
    } else {
        CppVector::empty()
    }
}

#[export_name = "_Z12image_searchP5ImageS0_lllllRd"]
pub unsafe extern "C" fn cpp_image_search(
    s: *mut Image,
    needle: *mut Image,
    x: c_long,
    y: c_long,
    width: c_long,
    height: c_long,
    margin: c_long,
    similarity: &mut c_double,
) -> CppVector<c_int> {
    image_search(s, needle, x, y, width, height, margin, similarity)
}

// 9. image_copy
#[no_mangle]
pub unsafe extern "C" fn image_copy(s: *mut Image) -> *mut Image {
    legacy_image_copy(s)
}

#[export_name = "_Z10image_copyP5Image"]
pub unsafe extern "C" fn cpp_image_copy(s: *mut Image) -> *mut Image {
    image_copy(s)
}

// 10. image_xres
#[no_mangle]
pub unsafe extern "C" fn image_xres(s: *mut Image) -> c_long {
    legacy_image_xres(s)
}

#[export_name = "_Z10image_xresP5Image"]
pub unsafe extern "C" fn cpp_image_xres(s: *mut Image) -> c_long {
    image_xres(s)
}

// 11. image_yres
#[no_mangle]
pub unsafe extern "C" fn image_yres(s: *mut Image) -> c_long {
    legacy_image_yres(s)
}

#[export_name = "_Z10image_yresP5Image"]
pub unsafe extern "C" fn cpp_image_yres(s: *mut Image) -> c_long {
    image_yres(s)
}

// 12. image_replacerect
#[no_mangle]
pub unsafe extern "C" fn image_replacerect(
    s: *mut Image,
    x: c_long,
    y: c_long,
    width: c_long,
    height: c_long,
) {
    legacy_image_replacerect(s, x, y, width, height);
}

#[export_name = "_Z17image_replacerectP5Imagellll"]
pub unsafe extern "C" fn cpp_image_replacerect(
    s: *mut Image,
    x: c_long,
    y: c_long,
    width: c_long,
    height: c_long,
) {
    image_replacerect(s, x, y, width, height);
}

// 13. image_copyrect
#[no_mangle]
pub unsafe extern "C" fn image_copyrect(
    s: *mut Image,
    x: c_long,
    y: c_long,
    width: c_long,
    height: c_long,
) -> *mut Image {
    legacy_image_copyrect(s, x, y, width, height)
}

#[export_name = "_Z14image_copyrectP5Imagellll"]
pub unsafe extern "C" fn cpp_image_copyrect(
    s: *mut Image,
    x: c_long,
    y: c_long,
    width: c_long,
    height: c_long,
) -> *mut Image {
    image_copyrect(s, x, y, width, height)
}

// 14. image_threshold
#[no_mangle]
pub unsafe extern "C" fn image_threshold(s: *mut Image, level: c_int) {
    legacy_image_threshold(s, level);
}

#[export_name = "_Z15image_thresholdP5Imagei"]
pub unsafe extern "C" fn cpp_image_threshold(s: *mut Image, level: c_int) {
    image_threshold(s, level);
}

// 15. image_get_pixel
#[no_mangle]
pub unsafe extern "C" fn image_get_pixel(
    a: *mut Image,
    x: c_long,
    y: c_long,
) -> CppTuple3<c_long, c_long, c_long> {
    let mut b: c_long = 0;
    let mut g: c_long = 0;
    let mut r: c_long = 0;
    legacy_image_get_pixel(a, x, y, &mut b, &mut g, &mut r);
    CppTuple3(b, g, r)
}

#[export_name = "_Z15image_get_pixelP5Imagell"]
pub unsafe extern "C" fn cpp_image_get_pixel(
    a: *mut Image,
    x: c_long,
    y: c_long,
) -> CppTuple3<c_long, c_long, c_long> {
    image_get_pixel(a, x, y)
}

// 16. image_avgcolor
#[no_mangle]
pub unsafe extern "C" fn image_avgcolor(s: *mut Image) -> CppVector<c_float> {
    let mut r: c_float = 0.0;
    let mut g: c_float = 0.0;
    let mut b: c_float = 0.0;
    legacy_image_avgcolor(s, &mut r, &mut g, &mut b);
    CppVector::from_slice(&[r, g, b])
}

#[export_name = "_Z14image_avgcolorP5Image"]
pub unsafe extern "C" fn cpp_image_avgcolor(s: *mut Image) -> CppVector<c_float> {
    image_avgcolor(s)
}

// 17. image_differ
#[no_mangle]
pub unsafe extern "C" fn image_differ(a: *mut Image, b: *mut Image, maxdiff: c_uchar) -> bool {
    legacy_image_differ(a, b, maxdiff)
}

#[export_name = "_Z12image_differP5ImageS0_h"]
pub unsafe extern "C" fn cpp_image_differ(a: *mut Image, b: *mut Image, maxdiff: c_uchar) -> bool {
    image_differ(a, b, maxdiff)
}

// 18. image_scale
#[no_mangle]
pub unsafe extern "C" fn image_scale(a: *mut Image, width: c_int, height: c_int) -> *mut Image {
    legacy_image_scale(a, width, height)
}

#[export_name = "_Z11image_scaleP5Imageii"]
pub unsafe extern "C" fn cpp_image_scale(a: *mut Image, width: c_int, height: c_int) -> *mut Image {
    image_scale(a, width, height)
}

// 19. image_similarity
#[no_mangle]
pub unsafe extern "C" fn image_similarity(a: *mut Image, b: *mut Image) -> c_double {
    legacy_image_similarity(a, b)
}

#[export_name = "_Z16image_similarityP5ImageS0_"]
pub unsafe extern "C" fn cpp_image_similarity(a: *mut Image, b: *mut Image) -> c_double {
    image_similarity(a, b)
}

// 20. image_absdiff
#[no_mangle]
pub unsafe extern "C" fn image_absdiff(a: *mut Image, b: *mut Image) -> *mut Image {
    legacy_image_absdiff(a, b)
}

#[export_name = "_Z13image_absdiffP5ImageS0_"]
pub unsafe extern "C" fn cpp_image_absdiff(a: *mut Image, b: *mut Image) -> *mut Image {
    image_absdiff(a, b)
}

// 21. image_vncinfo
#[no_mangle]
pub unsafe extern "C" fn image_vncinfo(
    do_endian_conversion: bool,
    true_color: bool,
    bytes_per_pixel: c_uint,
    red_mask: c_uint,
    red_shift: c_uint,
    green_mask: c_uint,
    green_shift: c_uint,
    blue_mask: c_uint,
    blue_shift: c_uint,
) -> *mut VNCInfo {
    legacy_image_vncinfo(
        do_endian_conversion,
        true_color,
        bytes_per_pixel,
        red_mask,
        red_shift,
        green_mask,
        green_shift,
        blue_mask,
        blue_shift,
    )
}

#[export_name = "_Z13image_vncinfobbjjjjjjj"]
pub unsafe extern "C" fn cpp_image_vncinfo(
    do_endian_conversion: bool,
    true_color: bool,
    bytes_per_pixel: c_uint,
    red_mask: c_uint,
    red_shift: c_uint,
    green_mask: c_uint,
    green_shift: c_uint,
    blue_mask: c_uint,
    blue_shift: c_uint,
) -> *mut VNCInfo {
    image_vncinfo(
        do_endian_conversion,
        true_color,
        bytes_per_pixel,
        red_mask,
        red_shift,
        green_mask,
        green_shift,
        blue_mask,
        blue_shift,
    )
}

// 22. image_get_vnc_color
#[no_mangle]
pub unsafe extern "C" fn image_get_vnc_color(
    info: *mut VNCInfo,
    index: c_uint,
) -> CppTuple3<c_long, c_long, c_long> {
    let mut b: c_long = 0;
    let mut g: c_long = 0;
    let mut r: c_long = 0;
    legacy_image_get_vnc_color(info, index, &mut b, &mut g, &mut r);
    CppTuple3(b, g, r)
}

#[export_name = "_Z19image_get_vnc_colorP7VNCInfoj"]
pub unsafe extern "C" fn cpp_image_get_vnc_color(
    info: *mut VNCInfo,
    index: c_uint,
) -> CppTuple3<c_long, c_long, c_long> {
    image_get_vnc_color(info, index)
}

// 23. image_set_vnc_color
#[no_mangle]
pub unsafe extern "C" fn image_set_vnc_color(
    info: *mut VNCInfo,
    index: c_uint,
    red: c_uint,
    green: c_uint,
    blue: c_uint,
) {
    legacy_image_set_vnc_color(info, index, red, green, blue);
}

#[export_name = "_Z19image_set_vnc_colorP7VNCInfojjjj"]
pub unsafe extern "C" fn cpp_image_set_vnc_color(
    info: *mut VNCInfo,
    index: c_uint,
    red: c_uint,
    green: c_uint,
    blue: c_uint,
) {
    image_set_vnc_color(info, index, red, green, blue);
}

// 24. image_fill_pixel
#[no_mangle]
pub unsafe extern "C" fn image_fill_pixel(
    a: *mut Image,
    data: *const c_uchar,
    info: *mut VNCInfo,
    x: c_long,
    y: c_long,
    width: c_long,
    height: c_long,
) {
    legacy_image_fill_pixel(a, data, info, x, y, width, height);
}

#[export_name = "_Z16image_fill_pixelP5ImagePKhP7VNCInfollll"]
pub unsafe extern "C" fn cpp_image_fill_pixel(
    a: *mut Image,
    data: *const c_uchar,
    info: *mut VNCInfo,
    x: c_long,
    y: c_long,
    width: c_long,
    height: c_long,
) {
    image_fill_pixel(a, data, info, x, y, width, height);
}

// 25. image_map_raw_data
#[no_mangle]
pub unsafe extern "C" fn image_map_raw_data(
    a: *mut Image,
    data: *const c_uchar,
    x: c_uint,
    y: c_uint,
    width: c_uint,
    height: c_uint,
    info: *mut VNCInfo,
) {
    legacy_image_map_raw_data(a, data, x, y, width, height, info);
}

#[export_name = "_Z18image_map_raw_dataP5ImagePKhjjjjP7VNCInfo"]
pub unsafe extern "C" fn cpp_image_map_raw_data(
    a: *mut Image,
    data: *const c_uchar,
    x: c_uint,
    y: c_uint,
    width: c_uint,
    height: c_uint,
    info: *mut VNCInfo,
) {
    image_map_raw_data(a, data, x, y, width, height, info);
}

// 26. image_map_raw_data_rgb555
#[no_mangle]
pub unsafe extern "C" fn image_map_raw_data_rgb555(a: *mut Image, data: *const c_uchar) {
    legacy_image_map_raw_data_rgb555(a, data);
}

#[export_name = "_Z25image_map_raw_data_rgb555P5ImagePKh"]
pub unsafe extern "C" fn cpp_image_map_raw_data_rgb555(a: *mut Image, data: *const c_uchar) {
    image_map_raw_data_rgb555(a, data);
}

// 27. image_map_raw_data_ast2100
#[no_mangle]
pub unsafe extern "C" fn image_map_raw_data_ast2100(
    a: *mut Image,
    data: *const c_uchar,
    len: size_t,
) {
    legacy_image_map_raw_data_ast2100(a, data, len);
}

#[export_name = "_Z26image_map_raw_data_ast2100P5ImagePKhm"]
pub unsafe extern "C" fn cpp_image_map_raw_data_ast2100(
    a: *mut Image,
    data: *const c_uchar,
    len: size_t,
) {
    image_map_raw_data_ast2100(a, data, len);
}

// 28. image_map_raw_data_zrle
#[no_mangle]
pub unsafe extern "C" fn image_map_raw_data_zrle(
    a: *mut Image,
    x: c_long,
    y: c_long,
    w: c_long,
    h: c_long,
    info: *mut VNCInfo,
    data: *mut c_uchar,
    len: size_t,
) -> c_long {
    legacy_image_map_raw_data_zrle(a, x, y, w, h, info, data, len)
}

#[export_name = "_Z23image_map_raw_data_zrleP5ImagellllP7VNCInfoPhm"]
pub unsafe extern "C" fn cpp_image_map_raw_data_zrle(
    a: *mut Image,
    x: c_long,
    y: c_long,
    w: c_long,
    h: c_long,
    info: *mut VNCInfo,
    data: *mut c_uchar,
    len: size_t,
) -> c_long {
    image_map_raw_data_zrle(a, x, y, w, h, info, data, len)
}

// 29. image_map_raw_data_uyvy
#[no_mangle]
pub unsafe extern "C" fn image_map_raw_data_uyvy(a: *mut Image, data: *const c_uchar) {
    legacy_image_map_raw_data_uyvy(a, data);
}

#[export_name = "_Z23image_map_raw_data_uyvyP5ImagePKh"]
pub unsafe extern "C" fn cpp_image_map_raw_data_uyvy(a: *mut Image, data: *const c_uchar) {
    image_map_raw_data_uyvy(a, data);
}

// 30. image_blend_image
#[no_mangle]
pub unsafe extern "C" fn image_blend_image(a: *mut Image, s: *mut Image, x: c_long, y: c_long) {
    legacy_image_blend_image(a, s, x, y);
}

#[export_name = "_Z17image_blend_imageP5ImageS0_ll"]
pub unsafe extern "C" fn cpp_image_blend_image(a: *mut Image, s: *mut Image, x: c_long, y: c_long) {
    image_blend_image(a, s, x, y);
}

pub mod corpus;

#[cfg(test)]
mod tests {
    use super::*;
    use std::ffi::CString;

    #[test]
    fn test_thread_controls() {
        assert!(opencv_default_thread_count() >= 1);
        assert_eq!(
            cpp_opencv_default_thread_count(),
            opencv_default_thread_count()
        );
        unsafe {
            let mut sigset = std::mem::MaybeUninit::<libc::sigset_t>::uninit();
            libc::sigemptyset(sigset.as_mut_ptr());
            libc::sigaddset(sigset.as_mut_ptr(), libc::SIGCHLD);
            libc::sigaddset(sigset.as_mut_ptr(), libc::SIGTERM);
            libc::pthread_sigmask(libc::SIG_BLOCK, sigset.as_ptr(), std::ptr::null_mut());
        }
        create_opencv_threads(2);
        cpp_create_opencv_threads(2);
    }

    #[test]
    fn test_image_lifecycle_and_properties() {
        unsafe {
            let img = image_new(64, 48);
            assert!(!img.is_null());
            assert_eq!(image_xres(img), 64);
            assert_eq!(image_yres(img), 48);
            assert_eq!(cpp_image_xres(img), 64);
            assert_eq!(cpp_image_yres(img), 48);

            let cp = image_copy(img);
            assert!(!cp.is_null());
            let cp2 = cpp_image_copy(img);
            assert!(!cp2.is_null());

            image_destroy(cp2);
            image_destroy(cp);
            cpp_image_destroy(img);

            let img2 = cpp_image_new(32, 32);
            assert!(!img2.is_null());
            image_destroy(img2);
        }
    }

    #[test]
    fn test_rect_and_pixel_ops() {
        unsafe {
            let img = image_new(100, 100);
            image_replacerect(img, 10, 10, 20, 20);
            cpp_image_replacerect(img, 50, 50, 10, 10);

            let pix = image_get_pixel(img, 15, 15);
            assert_eq!(pix.0, 0); // B
            assert_eq!(pix.1, 255); // G
            assert_eq!(pix.2, 0); // R

            let pix2 = cpp_image_get_pixel(img, 15, 15);
            assert_eq!(pix2.0, 0);
            assert_eq!(pix2.1, 255);
            assert_eq!(pix2.2, 0);

            let cr = image_copyrect(img, 10, 10, 20, 20);
            assert!(!cr.is_null());
            assert_eq!(image_xres(cr), 20);
            assert_eq!(image_yres(cr), 20);
            image_destroy(cr);

            let cr2 = cpp_image_copyrect(img, 10, 10, 20, 20);
            assert!(!cr2.is_null());
            image_destroy(cr2);

            image_threshold(img, 50);
            cpp_image_threshold(img, 60);

            let avg = image_avgcolor(img);
            assert_eq!(avg.finish.offset_from(avg.start), 3);

            let avg2 = cpp_image_avgcolor(img);
            assert_eq!(avg2.finish.offset_from(avg2.start), 3);

            let diff = image_differ(img, img, 0);
            assert!(!diff);
            assert!(!cpp_image_differ(img, img, 0));

            let sc = image_scale(img, 50, 50);
            assert_eq!(image_xres(sc), 50);
            assert_eq!(image_yres(sc), 50);
            image_destroy(sc);

            let sc2 = cpp_image_scale(img, 50, 50);
            image_destroy(sc2);

            let sim = image_similarity(img, img);
            assert_eq!(sim, 1000000.0);
            assert_eq!(cpp_image_similarity(img, img), 1000000.0);

            let abs = image_absdiff(img, img);
            assert_eq!(image_xres(abs), 100);
            image_destroy(abs);

            let abs2 = cpp_image_absdiff(img, img);
            image_destroy(abs2);

            let bl = image_new(10, 10);
            image_blend_image(img, bl, 0, 0);
            cpp_image_blend_image(img, bl, 0, 0);
            image_destroy(bl);

            image_destroy(img);
        }
    }

    #[test]
    fn test_ppm_roundtrip() {
        unsafe {
            let img = image_new(16, 16);
            let ppm = image_ppm(img);
            let len = (*ppm).finish.offset_from((*ppm).start) as usize;
            assert!(len > 0);
            let slice = std::slice::from_raw_parts((*ppm).start, len);

            let img2 = image_from_ppm(slice.as_ptr(), len);
            assert!(!img2.is_null());
            assert_eq!(image_xres(img2), 16);
            assert_eq!(image_yres(img2), 16);

            let ppm2 = cpp_image_ppm(img);
            let len2 = (*ppm2).finish.offset_from((*ppm2).start) as usize;
            let img3 = cpp_image_from_ppm((*ppm2).start, len2);
            image_destroy(img3);

            image_destroy(img2);
            image_destroy(img);
        }
    }

    #[test]
    fn test_vnc_and_raw_data() {
        unsafe {
            let info = image_vncinfo(false, true, 4, 0xff0000, 16, 0x00ff00, 8, 0x0000ff, 0);
            assert!(!info.is_null());
            let info2 = cpp_image_vncinfo(false, true, 4, 0xff0000, 16, 0x00ff00, 8, 0x0000ff, 0);
            assert!(!info2.is_null());

            image_set_vnc_color(info, 1, 100, 150, 200);
            cpp_image_set_vnc_color(info2, 1, 100, 150, 200);

            let col = image_get_vnc_color(info, 1);
            assert_eq!(col.0, 200);
            assert_eq!(col.1, 150);
            assert_eq!(col.2, 100);

            let col2 = cpp_image_get_vnc_color(info2, 1);
            assert_eq!(col2.0, 200);
            assert_eq!(col2.1, 150);
            assert_eq!(col2.2, 100);

            let img = image_new(64, 64);
            let pix_data: [u8; 4] = [0, 255, 0, 0];
            image_fill_pixel(img, pix_data.as_ptr(), info, 0, 0, 10, 10);
            cpp_image_fill_pixel(img, pix_data.as_ptr(), info, 0, 0, 10, 10);

            let raw_data = vec![0u8; 64 * 64 * 4];
            image_map_raw_data(img, raw_data.as_ptr(), 0, 0, 64, 64, info);
            cpp_image_map_raw_data(img, raw_data.as_ptr(), 0, 0, 64, 64, info);

            let rgb555_data = vec![0u8; 64 * 64 * 2];
            image_map_raw_data_rgb555(img, rgb555_data.as_ptr());
            cpp_image_map_raw_data_rgb555(img, rgb555_data.as_ptr());

            let uyvy_data = vec![0u8; 64 * 64 * 2];
            image_map_raw_data_uyvy(img, uyvy_data.as_ptr());
            cpp_image_map_raw_data_uyvy(img, uyvy_data.as_ptr());

            let mut zrle_data = vec![1u8, 0, 255, 0];
            image_map_raw_data_zrle(
                img,
                0,
                0,
                64,
                64,
                info,
                zrle_data.as_mut_ptr(),
                zrle_data.len(),
            );
            cpp_image_map_raw_data_zrle(
                img,
                0,
                0,
                64,
                64,
                info,
                zrle_data.as_mut_ptr(),
                zrle_data.len(),
            );

            let dummy_ast = [0u8; 4];
            image_map_raw_data_ast2100(img, dummy_ast.as_ptr(), dummy_ast.len());
            cpp_image_map_raw_data_ast2100(img, dummy_ast.as_ptr(), dummy_ast.len());

            legacy_vncinfo_destroy(info);
            legacy_vncinfo_destroy(info2);
            image_destroy(img);
        }
    }

    #[test]
    fn test_search() {
        unsafe {
            let scene = image_new(64, 64);
            let needle = image_new(16, 16);
            let mut sim: c_double = 0.0;
            let ret = image_search(scene, needle, 0, 0, 16, 16, 5, &mut sim);
            assert_eq!(ret.finish.offset_from(ret.start), 2);

            let mut sim2: c_double = 0.0;
            let ret2 = cpp_image_search(scene, needle, 0, 0, 16, 16, 5, &mut sim2);
            assert_eq!(ret2.finish.offset_from(ret2.start), 2);

            image_destroy(needle);
            image_destroy(scene);
        }
    }

    #[test]
    fn test_file_io() {
        unsafe {
            let img = image_new(32, 32);
            let tmp_path = CString::new("/tmp/test_os_autoinst_io.png").unwrap();
            let ok = image_write(img, tmp_path.as_ptr());
            assert!(ok);

            let read_img = image_read(tmp_path.as_ptr());
            assert!(!read_img.is_null());
            assert_eq!(image_xres(read_img), 32);
            assert_eq!(image_yres(read_img), 32);

            let ok2 = cpp_image_write(img, tmp_path.as_ptr());
            assert!(ok2);
            let read_img2 = cpp_image_read(tmp_path.as_ptr());
            assert!(!read_img2.is_null());
            image_destroy(read_img2);

            image_destroy(read_img);
            image_destroy(img);
            libc::unlink(tmp_path.as_ptr());
        }
    }

    #[test]
    fn test_cpp_vector_empty() {
        let v: CppVector<i32> = CppVector::from_slice(&[]);
        assert!(v.start.is_null());
    }

    #[test]
    fn test_corpus_execution() {
        corpus::run_differential_corpus();
    }
}
