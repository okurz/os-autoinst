// Copyright SUSE LLC
// SPDX-License-Identifier: GPL-2.0-or-later

//! Thin adapters for the operations that still need OpenCV (image decoding and
//! encoding, template matching, resizing, PSNR). They convert between the Rust
//! image layout and the C++ one; the removal stage drops them together with the
//! C++ implementation.

use crate::image::Image;
use crate::legacy::{
    legacy_image_destroy, legacy_image_new, legacy_image_raw_pixels, legacy_image_read,
    legacy_image_scale, legacy_image_search, legacy_image_set_raw, legacy_image_similarity,
    legacy_image_write, LegacyImage,
};
use libc::{c_double, c_int, c_long, size_t};

/// Copy a Rust image into a freshly allocated C++ image.
pub fn to_legacy(image: &Image) -> *mut LegacyImage {
    unsafe {
        let legacy = legacy_image_new(image.width as c_long, image.height as c_long);
        legacy_image_set_raw(legacy, image.bgr.as_ptr(), image.bgr.len());
        legacy
    }
}

/// Copy a C++ image back into a Rust image and free the C++ one.
pub unsafe fn from_legacy(legacy: *mut LegacyImage) -> Image {
    {
        let mut width: c_long = 0;
        let mut height: c_long = 0;
        let mut len: size_t = 0;
        let pixels = legacy_image_raw_pixels(legacy, &mut width, &mut height, &mut len);
        let bgr = std::slice::from_raw_parts(pixels, len).to_vec();
        let image = Image::from_raw(width as usize, height as usize, bgr);
        legacy_image_destroy(legacy);
        image
    }
}

pub fn with_legacy<R>(image: &Image, run: impl FnOnce(*mut LegacyImage) -> R) -> R {
    let legacy = to_legacy(image);
    let result = run(legacy);
    unsafe { legacy_image_destroy(legacy) };
    result
}

/// Read an image through OpenCV's imgcodecs (PNG, JPEG, PPM, ...).
pub fn read(filename: &std::ffi::CStr) -> Option<Image> {
    let legacy = unsafe { legacy_image_read(filename.as_ptr()) };
    (!legacy.is_null()).then(|| unsafe { from_legacy(legacy) })
}

pub fn write(image: &Image, filename: &std::ffi::CStr) -> bool {
    with_legacy(image, |legacy| unsafe {
        legacy_image_write(legacy, filename.as_ptr())
    })
}

/// `TM_SQDIFF` template matching with the ROI/margin semantics of `Search_`.
pub fn search(
    scene: &Image,
    needle: &Image,
    x: c_long,
    y: c_long,
    width: c_long,
    height: c_long,
    margin: c_long,
) -> (Vec<c_int>, c_double) {
    with_legacy(scene, |scene_legacy| {
        with_legacy(needle, |needle_legacy| unsafe {
            let mut similarity: c_double = 0.0;
            let mut out_x: c_int = 0;
            let mut out_y: c_int = 0;
            let mut count: size_t = 0;
            legacy_image_search(
                scene_legacy,
                needle_legacy,
                x,
                y,
                width,
                height,
                margin,
                &mut similarity,
                &mut out_x,
                &mut out_y,
                &mut count,
            );
            // the C++ search always answers with two coordinates; truncate to the
            // reported size so a swallowed exception still yields an empty vector
            let mut found = vec![out_x, out_y];
            found.truncate(count);
            (found, similarity)
        })
    })
}

pub fn scale(image: &Image, width: c_int, height: c_int) -> Image {
    with_legacy(image, |legacy| unsafe {
        let scaled = legacy_image_scale(legacy, width, height);
        from_legacy(scaled)
    })
}

pub fn similarity(a: &Image, b: &Image) -> c_double {
    with_legacy(a, |a_legacy| {
        with_legacy(b, |b_legacy| unsafe {
            legacy_image_similarity(a_legacy, b_legacy)
        })
    })
}

pub fn decode_ast2100(image: &mut Image, data: &[u8]) {
    let legacy = to_legacy(image);
    unsafe {
        crate::legacy::legacy_image_map_raw_data_ast2100(legacy, data.as_ptr(), data.len());
    }
    image.bgr = unsafe { from_legacy(legacy) }.bgr;
}
