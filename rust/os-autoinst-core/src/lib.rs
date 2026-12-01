// Copyright SUSE LLC
// SPDX-License-Identifier: GPL-2.0-or-later
#![allow(clippy::missing_safety_doc)]

//! The tinycv C ABI (`ppmclibs/tinycv.h`) implemented in Rust.
//!
//! The exported names are Itanium-mangled so the unmodified `tinycv.xs` links
//! against this library exactly as it links against the C++ implementation. Every
//! operation is implemented here; the C ABI only marshals.

use libc::{c_char, c_double, c_float, c_int, c_long, c_uchar, c_uint, size_t};
use std::cell::RefCell;

pub mod ast2100;
pub mod codec;
#[cfg(test)]
pub mod corpus;
#[cfg(test)]
pub mod golden;
pub mod image;
pub mod scale;
pub mod search;
pub mod vnc;

pub use image::{Image, Match, Rect, SearchError};
pub use vnc::VncInfo;

/// `std::vector<T>` as laid out by libstdc++.
#[repr(C)]
pub struct CppVector<T> {
    pub start: *mut T,
    pub finish: *mut T,
    pub end_of_storage: *mut T,
}

impl<T> CppVector<T> {
    /// A heap copy owned by the caller: C++ destroys it with `operator delete`,
    /// which frees the `malloc` block below.
    pub fn from_slice(slice: &[T]) -> CppVector<T>
    where
        T: Copy,
    {
        if slice.is_empty() {
            return CppVector {
                start: std::ptr::null_mut(),
                finish: std::ptr::null_mut(),
                end_of_storage: std::ptr::null_mut(),
            };
        }
        let layout = std::alloc::Layout::array::<T>(slice.len()).unwrap();
        unsafe {
            let start = libc::malloc(layout.size()) as *mut T;
            std::ptr::copy_nonoverlapping(slice.as_ptr(), start, slice.len());
            CppVector {
                start,
                finish: start.add(slice.len()),
                end_of_storage: start.add(slice.len()),
            }
        }
    }

    pub fn from_vec(vec: &mut Vec<T>) -> CppVector<T> {
        CppVector {
            start: vec.as_mut_ptr(),
            finish: unsafe { vec.as_mut_ptr().add(vec.len()) },
            end_of_storage: unsafe { vec.as_mut_ptr().add(vec.capacity()) },
        }
    }
}

/// `std::tuple<long, long, long>` as laid out by libstdc++.
#[repr(C)]
pub struct CppTuple3<T1, T2, T3>(pub T1, pub T2, pub T3);

thread_local! {
    static PPM_VECTOR: RefCell<Vec<u8>> = const { RefCell::new(Vec::new()) };
    static PPM_HEADER: RefCell<CppVector<u8>> = const { RefCell::new(CppVector {
        start: std::ptr::null_mut(),
        finish: std::ptr::null_mut(),
        end_of_storage: std::ptr::null_mut(),
    }) };
}

fn ppm_vector(image: &Image) -> *mut CppVector<u8> {
    PPM_VECTOR.with(|slot| {
        *slot.borrow_mut() = image.to_ppm();
        let mut vec = slot.borrow_mut();
        PPM_HEADER.with(|header| {
            *header.borrow_mut() = CppVector::from_vec(&mut vec);
            &mut *header.borrow_mut() as *mut CppVector<u8>
        })
    })
}

fn tuple3(values: [c_long; 3]) -> CppTuple3<c_long, c_long, c_long> {
    CppTuple3(values[0], values[1], values[2])
}

// ---- thread knobs (documented no-ops, the pool dies with OpenCV) -------------

#[export_name = "_Z27opencv_default_thread_countv"]
pub extern "C" fn opencv_default_thread_count() -> c_int {
    // OpenCV used to ask its pool; a single-threaded core is the conservative answer.
    1
}

#[export_name = "_Z21create_opencv_threadsi"]
pub extern "C" fn create_opencv_threads(_thread_count: c_int) {}

// ---- lifecycle --------------------------------------------------------------

#[export_name = "_Z9image_newll"]
pub unsafe extern "C" fn image_new(width: c_long, height: c_long) -> *mut Image {
    Box::into_raw(Box::new(Image::new(
        width.max(0) as usize,
        height.max(0) as usize,
    )))
}

#[export_name = "_Z13image_destroyP5Image"]
pub unsafe extern "C" fn image_destroy(image: *mut Image) {
    drop(Box::from_raw(image));
}

#[export_name = "_Z10image_copyP5Image"]
pub unsafe extern "C" fn image_copy(image: *mut Image) -> *mut Image {
    let copy = Image::from_raw((*image).width, (*image).height, (*image).bgr.clone());
    Box::into_raw(Box::new(copy))
}

#[export_name = "_Z10image_xresP5Image"]
pub unsafe extern "C" fn image_xres(image: *mut Image) -> c_long {
    (*image).width as c_long
}

#[export_name = "_Z10image_yresP5Image"]
pub unsafe extern "C" fn image_yres(image: *mut Image) -> c_long {
    (*image).height as c_long
}

// ---- I/O (PNG, PPM and JPEG through the `image` crate) ---------------------

unsafe fn path_from_c(filename: *const c_char) -> &'static std::path::Path {
    use std::os::unix::ffi::OsStrExt;
    std::path::Path::new(std::ffi::OsStr::from_bytes(
        std::ffi::CStr::from_ptr(filename).to_bytes(),
    ))
}

#[export_name = "_Z10image_readPKc"]
pub unsafe extern "C" fn image_read(filename: *const c_char) -> *mut Image {
    Image::read(path_from_c(filename))
        .map_or(std::ptr::null_mut(), |image| Box::into_raw(Box::new(image)))
}

#[export_name = "_Z11image_writePK5ImagePKc"]
pub unsafe extern "C" fn image_write(image: *const Image, filename: *const c_char) -> bool {
    (*image).write(path_from_c(filename))
}

#[export_name = "_Z9image_ppmP5Image"]
pub unsafe extern "C" fn image_ppm(image: *mut Image) -> *mut CppVector<u8> {
    ppm_vector(&*image)
}

#[export_name = "_Z14image_from_ppmPKhm"]
pub unsafe extern "C" fn image_from_ppm(data: *const c_uchar, len: size_t) -> *mut Image {
    let bytes = std::slice::from_raw_parts(data, len);
    // the C++ variant never returns null: an undecodable stream yields an empty image
    let image = Image::from_ppm(bytes).unwrap_or_else(|| Image::new(0, 0));
    Box::into_raw(Box::new(image))
}

// ---- search and scaling ----------------------------------------------------

#[export_name = "_Z12image_searchP5ImageS0_lllllRd"]
pub unsafe extern "C" fn image_search(
    scene: *mut Image,
    needle: *mut Image,
    x: c_long,
    y: c_long,
    width: c_long,
    height: c_long,
    margin: c_long,
    similarity: &mut c_double,
) -> CppVector<c_int> {
    match (*scene).search(&mut *needle, Rect::new(x, y, width, height), margin) {
        Ok(found) => {
            *similarity = found.similarity;
            CppVector::from_slice(&[found.x as c_int, found.y as c_int])
        }
        Err(SearchError::OutOfRange) => {
            *similarity = 0.0;
            CppVector::from_slice(&[0, 0])
        }
        Err(SearchError::EmptyImages) => {
            *similarity = 0.0;
            CppVector::from_slice(&[])
        }
    }
}

#[export_name = "_Z11image_scaleP5Imageii"]
pub unsafe extern "C" fn image_scale(image: *mut Image, width: c_int, height: c_int) -> *mut Image {
    Box::into_raw(Box::new(
        (*image).scale(width.max(0) as usize, height.max(0) as usize),
    ))
}

#[export_name = "_Z16image_similarityP5ImageS0_"]
pub unsafe extern "C" fn image_similarity(a: *mut Image, b: *mut Image) -> c_double {
    (*a).similarity(&*b)
}

// ---- rectangle and pixel operations (ported) -------------------------------

#[export_name = "_Z17image_replacerectP5Imagellll"]
pub unsafe extern "C" fn image_replacerect(
    image: *mut Image,
    x: c_long,
    y: c_long,
    width: c_long,
    height: c_long,
) {
    let target = &mut *image;
    if x < 0 || y < 0 || y + height > target.height as c_long || x + width > target.width as c_long
    {
        eprintln!("ERROR - replacerect: out of range");
        return;
    }
    target.fill_rect(
        x as usize,
        y as usize,
        width as usize,
        height as usize,
        [0, 255, 0],
    );
}

#[export_name = "_Z14image_copyrectP5Imagellll"]
pub unsafe extern "C" fn image_copyrect(
    image: *mut Image,
    x: c_long,
    y: c_long,
    width: c_long,
    height: c_long,
) -> *mut Image {
    let source = &*image;
    if x < 0 || y < 0 || y + height > source.height as c_long || x + width > source.width as c_long
    {
        eprintln!("ERROR - copyrect: out of range");
        return std::ptr::null_mut();
    }
    Box::into_raw(Box::new(source.copy_rect(
        x as usize,
        y as usize,
        width as usize,
        height as usize,
    )))
}

#[export_name = "_Z15image_thresholdP5Imagei"]
pub unsafe extern "C" fn image_threshold(image: *mut Image, level: c_int) {
    (*image).threshold(level);
}

#[export_name = "_Z15image_get_pixelP5Imagell"]
pub unsafe extern "C" fn image_get_pixel(
    image: *mut Image,
    x: c_long,
    y: c_long,
) -> CppTuple3<c_long, c_long, c_long> {
    let pixel = (*image).get(x as usize, y as usize);
    tuple3([
        i64::from(pixel[0]) as c_long,
        i64::from(pixel[1]) as c_long,
        i64::from(pixel[2]) as c_long,
    ])
}

#[export_name = "_Z14image_avgcolorP5Image"]
pub unsafe extern "C" fn image_avgcolor(image: *mut Image) -> CppVector<c_float> {
    CppVector::from_slice(&(*image).avg_color())
}

#[export_name = "_Z12image_differP5ImageS0_h"]
pub unsafe extern "C" fn image_differ(a: *mut Image, b: *mut Image, maxdiff: c_uchar) -> bool {
    (*a).differs(&*b, maxdiff)
}

#[export_name = "_Z13image_absdiffP5ImageS0_"]
pub unsafe extern "C" fn image_absdiff(a: *mut Image, b: *mut Image) -> *mut Image {
    Box::into_raw(Box::new((*a).abs_diff(&*b)))
}

#[export_name = "_Z17image_blend_imageP5ImageS0_ll"]
pub unsafe extern "C" fn image_blend_image(a: *mut Image, s: *mut Image, x: c_long, y: c_long) {
    (*a).blend(&*s, x as usize, y as usize);
}

// ---- VNC / IPMI pixel mapping (ported) -------------------------------------

#[export_name = "_Z13image_vncinfobbjjjjjjj"]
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
) -> *mut VncInfo {
    Box::into_raw(Box::new(VncInfo::new(
        do_endian_conversion,
        true_color,
        bytes_per_pixel,
        red_mask,
        red_shift,
        green_mask,
        green_shift,
        blue_mask,
        blue_shift,
    )))
}

#[export_name = "_Z19image_get_vnc_colorP7VNCInfoj"]
pub unsafe extern "C" fn image_get_vnc_color(
    info: *mut VncInfo,
    index: c_uint,
) -> CppTuple3<c_long, c_long, c_long> {
    let colour = (*info).colour(index);
    tuple3([
        i64::from(colour[0]) as c_long,
        i64::from(colour[1]) as c_long,
        i64::from(colour[2]) as c_long,
    ])
}

#[export_name = "_Z19image_set_vnc_colorP7VNCInfojjjj"]
pub unsafe extern "C" fn image_set_vnc_color(
    info: *mut VncInfo,
    index: c_uint,
    red: c_uint,
    green: c_uint,
    blue: c_uint,
) {
    (*info).set_colour(index, red, green, blue);
}

#[export_name = "_Z16image_fill_pixelP5ImagePKhP7VNCInfollll"]
pub unsafe extern "C" fn image_fill_pixel(
    image: *mut Image,
    data: *const c_uchar,
    info: *mut VncInfo,
    x: c_long,
    y: c_long,
    width: c_long,
    height: c_long,
) {
    let target = &mut *image;
    if x < 0 || y < 0 || y + height > target.height as c_long || x + width > target.width as c_long
    {
        eprintln!("ERROR - fill_pixel: out of range");
        return;
    }
    let bytes = std::slice::from_raw_parts(data, (*info).bytes_per_pixel() as usize);
    vnc::fill_pixel(
        target,
        bytes,
        &*info,
        x as usize,
        y as usize,
        width as usize,
        height as usize,
    );
}

#[export_name = "_Z18image_map_raw_dataP5ImagePKhjjjjP7VNCInfo"]
pub unsafe extern "C" fn image_map_raw_data(
    image: *mut Image,
    data: *const c_uchar,
    x: c_uint,
    y: c_uint,
    width: c_uint,
    height: c_uint,
    info: *mut VncInfo,
) {
    let bytes =
        std::slice::from_raw_parts(data, (width * height * (*info).bytes_per_pixel()) as usize);
    vnc::map_raw_data(
        &mut *image,
        bytes,
        x as usize,
        y as usize,
        width as usize,
        height as usize,
        &*info,
    );
}

#[export_name = "_Z25image_map_raw_data_rgb555P5ImagePKh"]
pub unsafe extern "C" fn image_map_raw_data_rgb555(image: *mut Image, data: *const c_uchar) {
    let target = &mut *image;
    let bytes = std::slice::from_raw_parts(data, target.pixels() * 2);
    vnc::map_raw_data_rgb555(target, bytes);
}

#[export_name = "_Z23image_map_raw_data_uyvyP5ImagePKh"]
pub unsafe extern "C" fn image_map_raw_data_uyvy(image: *mut Image, data: *const c_uchar) {
    let target = &mut *image;
    let bytes = std::slice::from_raw_parts(data, target.pixels() * 2);
    vnc::map_raw_data_uyvy(target, bytes);
}

#[export_name = "_Z23image_map_raw_data_zrleP5ImagellllP7VNCInfoPhm"]
pub unsafe extern "C" fn image_map_raw_data_zrle(
    image: *mut Image,
    x: c_long,
    y: c_long,
    w: c_long,
    h: c_long,
    info: *mut VncInfo,
    data: *mut c_uchar,
    len: size_t,
) -> c_long {
    let bytes = std::slice::from_raw_parts(data, len);
    vnc::map_raw_data_zrle(&mut *image, x, y, w, h, &*info, bytes)
}

#[export_name = "_Z26image_map_raw_data_ast2100P5ImagePKhm"]
pub unsafe extern "C" fn image_map_raw_data_ast2100(
    image: *mut Image,
    data: *const c_uchar,
    len: size_t,
) {
    let bytes = std::slice::from_raw_parts(data, len);
    ast2100::decode(&mut *image, bytes);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn solid(width: usize, height: usize, pixel: [u8; 3]) -> Image {
        let mut image = Image::new(width, height);
        image.fill_rect(0, 0, width, height, pixel);
        image
    }

    #[test]
    fn image_dimensions_and_pixels() {
        let mut image = Image::new(3, 2);
        assert_eq!(image.pixels(), 6);
        assert_eq!(image.bgr.len(), 18);
        image.set(1, 1, [7, 8, 9]);
        assert_eq!(image.get(1, 1), [7, 8, 9]);
        assert_eq!(image.row(0).len(), 9);
        assert_eq!(image.row_mut(1)[3..6], [7, 8, 9]);
    }

    #[test]
    fn image_copy_rect_and_blend() {
        let mut image = solid(4, 4, [1, 2, 3]);
        let copy = image.copy_rect(1, 1, 2, 2);
        assert_eq!((copy.width, copy.height), (2, 2));
        assert_eq!(copy.get(0, 0), [1, 2, 3]);

        let source = solid(2, 2, [9, 8, 7]);
        image.blend(&source, 2, 2);
        assert_eq!(image.get(2, 2), [9, 8, 7]);
        assert_eq!(image.get(3, 3), [9, 8, 7]);
        assert_eq!(image.get(0, 0), [1, 2, 3]);
    }

    #[test]
    fn image_threshold_splits_on_the_integer_mean() {
        let image = solid(2, 1, [0, 0, 0]);
        let mut bright = solid(2, 1, [10, 20, 30]);
        bright.threshold(19);
        assert_eq!(bright.get(0, 0), [255, 255, 255]);
        let mut dark = solid(2, 1, [10, 20, 30]);
        dark.threshold(20);
        assert_eq!(dark.get(0, 0), [0, 0, 0]);
        let mut untouched = image;
        untouched.threshold(0);
        assert_eq!(untouched.get(0, 0), [0, 0, 0]);
    }

    #[test]
    fn image_avg_color_is_red_green_blue() {
        let image = solid(2, 2, [0, 255, 0]);
        assert_eq!(image.avg_color(), [0.0, 1.0, 0.0]);
    }

    #[test]
    fn differs_compares_size_before_pixels() {
        let tall = solid(2, 2, [0, 0, 0]);
        let short = solid(2, 1, [0, 0, 0]);
        let wide = solid(1, 2, [0, 0, 0]);
        assert!(tall.differs(&short, 255));
        assert!(tall.differs(&wide, 255));
        assert!(!tall.differs(&solid(2, 2, [0, 0, 0]), 0));
    }

    #[test]
    fn zrle_grows_one_dimension() {
        let info = VncInfo::new(false, true, 4, 0xff, 16, 0xff, 8, 0xff, 0);
        let stream = [1u8, 1, 2, 3];
        let mut wider = Image::new(2, 1);
        vnc::map_raw_data_zrle(&mut wider, 0, 0, 4, 1, &info, &stream);
        assert_eq!((wider.width, wider.height), (4, 1));
        let mut taller = Image::new(4, 1);
        vnc::map_raw_data_zrle(&mut taller, 0, 0, 4, 2, &info, &stream);
        assert_eq!((taller.width, taller.height), (4, 2));
    }

    #[test]
    fn zrle_palette_run_stops_short() {
        let info = VncInfo::new(false, true, 4, 0xff, 16, 0xff, 8, 0xff, 0);
        // one pixel from a run, then three single indices
        let stream = [130u8, 1, 2, 3, 4, 5, 6, 0x80, 0x00, 0x01, 0x01, 0x00];
        let mut image = Image::new(2, 2);
        vnc::map_raw_data_zrle(&mut image, 0, 0, 2, 2, &info, &stream);
        assert_eq!(image.get(0, 0), [1, 2, 3]);
        assert_eq!(image.get(2 % 2, 1), image.get(0, 1));
    }

    #[test]
    fn image_abs_diff_and_differs() {
        let a = solid(1, 1, [10, 20, 30]);
        let b = solid(1, 1, [11, 25, 30]);
        assert_eq!(a.abs_diff(&b).get(0, 0), [1, 5, 0]);
        assert!(a.differs(&b, 4));
        assert!(!a.differs(&b, 5));
        assert!(!a.differs(&a, 0));
        assert!(a.differs(&solid(2, 1, [10, 20, 30]), 0));
    }

    #[test]
    fn ppm_round_trip_swaps_to_rgb() {
        let image = solid(2, 1, [1, 2, 3]);
        let encoded = image.to_ppm();
        assert!(encoded.starts_with(b"P6\n2 1\n255\n"));
        assert_eq!(&encoded[encoded.len() - 6..], &[3, 2, 1, 3, 2, 1]);
        let decoded = Image::from_ppm(&encoded).unwrap();
        assert_eq!(decoded.bgr, image.bgr);
    }

    #[test]
    fn ppm_ascii_and_comments() {
        let decoded = Image::from_ppm(b"P3\n# a comment\n1 1\n255\n10 20 30\n").unwrap();
        assert_eq!(decoded.get(0, 0), [30, 20, 10]);
    }

    #[test]
    fn ppm_reports_every_malformed_header() {
        assert!(Image::from_ppm(b"").is_none());
        assert!(Image::from_ppm(b"P6\nwide 1\n255\n").is_none());
        assert!(Image::from_ppm(b"P6\n1 high\n255\n").is_none());
        assert!(Image::from_ppm(b"P6\n1 1\ndeep\n").is_none());
        assert!(Image::from_ppm(b"P6\n\xff 1\n255\nabc").is_none());
        assert!(Image::from_ppm(b"P6 1 1 255").is_none());
        assert!(Image::from_ppm(b"P6 4294967296 4294967296 255\n").is_none());
        assert!(Image::from_ppm(b"P3 1 1 255\n").is_none());
        assert!(Image::from_ppm(b"P3 2 1 255\n1 2 3\n").is_none());
        // a raster that fits only before the channel multiplication, and one whose
        // header offset pushes the slice end past usize::MAX
        assert!(Image::from_ppm(b"P6 4611686018427387904 2 255\n").is_none());
        assert!(Image::from_ppm(b"P6 6148914691236517205 1 255\n").is_none());
        assert!(Image::from_ppm(b"P3 4294967296 4294967296 255\n").is_none());
    }

    #[test]
    fn ppm_ascii_decodes_several_pixels() {
        let decoded = Image::from_ppm(b"P3 2 1 255\n10 20 30 40 50 60\n").unwrap();
        assert_eq!(decoded.get(0, 0), [30, 20, 10]);
        assert_eq!(decoded.get(1, 0), [60, 50, 40]);
    }

    #[test]
    fn ppm_rejects_unsupported_streams() {
        assert!(Image::from_ppm(b"P4\n1 1\n255\n").is_none());
        assert!(Image::from_ppm(b"P6\n1 1\n15\n").is_none());
        assert!(Image::from_ppm(b"P6\n1 1\n255\n").is_none());
        assert!(Image::from_ppm(b"P6\n999999999999 999999999999\n255\n").is_none());
    }

    #[test]
    #[should_panic(expected = "raw buffer does not match the image size")]
    fn from_raw_rejects_a_short_buffer() {
        Image::from_raw(2, 2, vec![0; 3]);
    }

    #[test]
    fn cpp_vector_copies_the_payload() {
        let empty: CppVector<u8> = CppVector::from_slice(&[]);
        assert!(empty.start.is_null());
        let filled = CppVector::from_slice(&[1u8, 2, 3]);
        assert_eq!(unsafe { filled.finish.offset_from(filled.start) }, 3);
        assert_eq!(unsafe { *filled.start }, 1);
        unsafe { libc::free(filled.start as *mut libc::c_void) };
    }

    #[test]
    fn vnc_info_colour_map_and_pixel_widths() {
        // one-byte masks scale by one, like the VNC colour maps real servers send
        let mut info = VncInfo::new(false, true, 4, 0xff, 16, 0xff, 8, 0xff, 0);
        assert_eq!(info.bytes_per_pixel(), 4);
        info.set_colour(3, 10, 20, 30);
        assert_eq!(info.colour(3), [30, 20, 10]);
        let mut offset = 0;
        assert_eq!(
            info.read_pixel(&[0x10, 0x20, 0x30, 0x00], &mut offset),
            [0x10, 0x20, 0x30]
        );
        assert_eq!(offset, 4);

        let palette = VncInfo::new(false, false, 1, 0xff, 16, 0xff, 8, 0xff, 0);
        let mut offset = 0;
        assert_eq!(palette.read_pixel(&[0, 1], &mut offset), [0, 0, 0]);
        assert_eq!(offset, 1);
        assert_eq!(palette.read_cpixel(&[0, 1], &mut offset), [0, 0, 0]);
        assert_eq!(offset, 2);

        let little_endian = VncInfo::new(false, true, 2, 0xf800, 11, 0x07e0, 5, 0x001f, 0);
        let big_endian = VncInfo::new(true, true, 2, 0xf800, 11, 0x07e0, 5, 0x001f, 0);
        let mut offset = 0;
        let plain = little_endian.read_pixel(&[0x1f, 0x00], &mut offset);
        let mut offset = 0;
        let swapped = big_endian.read_pixel(&[0x00, 0x1f], &mut offset);
        assert_eq!(plain, swapped);
        let mut offset = 0;
        let plain = little_endian.read_cpixel(&[0x1f, 0x00], &mut offset);
        let mut offset = 0;
        let swapped = big_endian.read_cpixel(&[0x00, 0x1f], &mut offset);
        assert_eq!(plain, swapped);
        assert_eq!(offset, 2);

        let three = VncInfo::new(false, true, 3, 0xff, 16, 0xff, 8, 0xff, 0);
        let mut offset = 0;
        assert_eq!(three.read_pixel(&[1, 2, 3], &mut offset), [1, 2, 3]);
        let mut offset = 0;
        assert_eq!(three.read_cpixel(&[1, 2, 3], &mut offset), [1, 2, 3]);
    }

    #[test]
    fn zrle_grows_a_small_image() {
        let info = VncInfo::new(false, true, 4, 0xff0000, 16, 0x00ff00, 8, 0x0000ff, 0);
        let mut image = Image::new(1, 1);
        let stream = vec![1u8, 1, 2, 3];
        let used = vnc::map_raw_data_zrle(&mut image, 0, 0, 4, 4, &info, &stream);
        assert_eq!(used, 4);
        assert_eq!((image.width, image.height), (4, 4));
        assert_eq!(image.get(3, 3), [1, 2, 3]);
    }

    #[test]
    fn raw_mappers_cover_their_pixel_formats() {
        let info = VncInfo::new(false, true, 4, 0xff, 16, 0xff, 8, 0xff, 0);
        let mut image = Image::new(2, 2);
        vnc::fill_pixel(&mut image, &[0, 0xff, 0, 0], &info, 0, 0, 2, 2);
        assert_eq!(image.get(1, 1), [0, 0xff, 0]);

        let raw: Vec<u8> = (0..4u8)
            .flat_map(|index| [index, index, index, 0])
            .collect();
        vnc::map_raw_data(&mut image, &raw, 0, 0, 2, 2, &info);
        assert_eq!(image.get(0, 0), [0, 0, 0]);
        assert_eq!(image.get(1, 1), [3, 3, 3]);

        vnc::map_raw_data_rgb555(
            &mut image,
            &[0x1f, 0x00, 0xe0, 0x03, 0x00, 0x7c, 0xff, 0x7f],
        );
        assert_eq!(image.get(0, 0), [0xf8, 0, 0]);
        assert_eq!(image.get(1, 0), [0, 0xf8, 0]);
        assert_eq!(image.get(0, 1), [0, 0, 0xf8]);
        assert_eq!(image.get(1, 1), [0xf8, 0xf8, 0xf8]);

        vnc::map_raw_data_uyvy(&mut image, &[128, 100, 128, 200, 128, 50, 128, 250]);
        assert_ne!(image.get(0, 0), image.get(1, 0));
    }

    #[test]
    fn accessors_and_ppm_vector() {
        unsafe {
            let image = image_new(4, 3);
            assert_eq!(image_xres(image), 4);
            assert_eq!(image_yres(image), 3);
            let ppm = image_ppm(image);
            assert!((*ppm).finish.offset_from((*ppm).start) > 11);
            image_destroy(image);
        }
    }

    #[test]
    fn zrle_runs_and_palette_widths() {
        let info = VncInfo::new(false, true, 4, 0xff, 16, 0xff, 8, 0xff, 0);
        let mut image = Image::new(2, 2);
        let rle = [128u8, 1, 2, 3, 0xff, 1];
        vnc::map_raw_data_zrle(&mut image, 0, 0, 2, 2, &info, &rle);
        assert_eq!(image.get(1, 1), [1, 2, 3]);

        // two short runs: each stops before the tile is full
        let short_runs = [128u8, 1, 2, 3, 1, 4, 5, 6, 1];
        vnc::map_raw_data_zrle(&mut image, 0, 0, 2, 2, &info, &short_runs);
        assert_eq!(image.get(0, 0), [1, 2, 3]);
        assert_eq!(image.get(1, 1), [4, 5, 6]);

        let packed_palette = [130u8, 1, 2, 3, 4, 5, 6, 0x80, 0xff, 1];
        vnc::map_raw_data_zrle(&mut image, 0, 0, 2, 2, &info, &packed_palette);
        assert_eq!(image.get(1, 1), [1, 2, 3]);

        let four_bit_palette = [
            5u8, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 0x10, 0x01,
        ];
        let mut wide = Image::new(2, 2);
        vnc::map_raw_data_zrle(&mut wide, 0, 0, 2, 2, &info, &four_bit_palette);
        assert_eq!(wide.get(0, 0), [4, 5, 6]);
        assert_eq!(wide.get(1, 0), [1, 2, 3]);

        let two_bit_palette = [3u8, 1, 2, 3, 4, 5, 6, 7, 8, 9, 0x1a, 0x00];
        let mut five = Image::new(5, 1);
        vnc::map_raw_data_zrle(&mut five, 0, 0, 5, 1, &info, &two_bit_palette);
        assert_eq!(five.get(0, 0), [1, 2, 3]);
        assert_eq!(five.get(4, 0), [1, 2, 3]);
    }

    #[test]
    fn read_cpixel_of_three_byte_pixels_converts_endianness() {
        let info = VncInfo::new(true, true, 3, 0xff, 16, 0xff, 8, 0xff, 0);
        let mut offset = 0;
        assert_eq!(info.read_cpixel(&[1, 2, 3], &mut offset), [3, 2, 1]);
    }

    #[test]
    fn expect_equal_passes_on_equal_values() {
        corpus::expect_equal("function", "input", 1, 1);
    }

    #[test]
    #[should_panic(expected = "differential mismatch in function on input")]
    fn expect_equal_panics_on_a_difference() {
        corpus::expect_equal("function", "input", 1, 2);
    }

    #[test]
    #[should_panic(expected = "differential mismatch in image_write on mismatch")]
    fn compare_image_panics_on_different_pixels() {
        unsafe {
            let left = image_new(1, 1);
            let right = image_new(1, 1);
            (*right).set(0, 0, [1, 2, 3]);
            corpus::expect_equal(
                "image_write",
                "mismatch",
                corpus::rust_image(left),
                corpus::rust_image(right),
            );
            image_destroy(left);
            image_destroy(right);
        }
    }

    #[test]
    fn corpus_runs() {
        corpus::run_differential_corpus();
    }
}

#[cfg(test)]
mod abi_tests {
    //! Every symbol `tinycv.xs` links against must answer through its mangled name.
    use super::*;
    use std::ffi::CString;

    #[test]
    fn mangled_symbols_answer() {
        unsafe {
            assert_eq!(opencv_default_thread_count(), 1);
            create_opencv_threads(1);

            let image = image_new(8, 8);
            assert_eq!(image_xres(image), 8);
            assert_eq!(image_yres(image), 8);

            let copy = image_copy(image);
            image_destroy(copy);

            image_replacerect(image, -1, 1, 4, 4);
            image_replacerect(image, 0, 8, 4, 4);
            image_replacerect(image, 1, 1, 4, 4);
            assert!(image_copyrect(image, -1, 1, 4, 4).is_null());
            assert!(image_copyrect(image, 1, -1, 4, 4).is_null());
            assert!(image_copyrect(image, 1, 8, 4, 4).is_null());
            let rect = image_copyrect(image, 1, 1, 4, 4);
            image_destroy(rect);

            image_threshold(image, 10);
            let pixel = image_get_pixel(image, 2, 2);
            assert_eq!((pixel.0, pixel.1, pixel.2), (255, 255, 255));

            let average = image_avgcolor(image);
            assert_eq!(average.finish.offset_from(average.start), 3);
            libc::free(average.start as *mut libc::c_void);

            let other = image_new(8, 8);
            image_blend_image(other, image, 0, 0);
            assert!(!image_differ(other, image, 0));
            let diff = image_absdiff(other, image);
            image_destroy(diff);
            image_destroy(other);

            let ppm = image_ppm(image);
            let length = (*ppm).finish.offset_from((*ppm).start) as usize;
            let decoded = image_from_ppm((*ppm).start, length);
            image_destroy(decoded);

            let scaled = image_scale(image, 4, 4);
            assert_eq!(image_xres(scaled), 4);
            assert_eq!(image_similarity(scaled, scaled), 1000000.0);
            image_destroy(scaled);

            let path = CString::new("/tmp/os-autoinst-core-abi-test.png").unwrap();
            assert!(image_write(image, path.as_ptr()));
            let read_back = image_read(path.as_ptr());
            assert!(!read_back.is_null());
            image_destroy(read_back);
            libc::unlink(path.as_ptr());
            image_destroy(image);

            let info = image_vncinfo(false, true, 4, 0xff, 16, 0xff, 8, 0xff, 0);
            image_set_vnc_color(info, 1, 10, 20, 30);
            let colour = image_get_vnc_color(info, 1);
            assert_eq!((colour.0, colour.1, colour.2), (30, 20, 10));

            let target = image_new(8, 8);
            image_fill_pixel(target, [0u8, 0, 0, 0].as_ptr(), info, 0, 0, 2, 2);
            let single_byte = image_vncinfo(false, false, 1, 0xff, 16, 0xff, 8, 0xff, 0);
            image_fill_pixel(target, [7u8].as_ptr(), single_byte, 0, 0, 1, 1);
            drop(Box::from_raw(single_byte));
            image_fill_pixel(target, [0u8, 0, 0, 0].as_ptr(), info, -1, 0, 2, 2);
            image_fill_pixel(target, [0u8, 0, 0, 0].as_ptr(), info, 0, -1, 2, 2);
            image_fill_pixel(target, [0u8, 0, 0, 0].as_ptr(), info, 0, 8, 2, 2);
            let raw = vec![0u8; 8 * 8 * 4];
            image_map_raw_data(target, raw.as_ptr(), 0, 0, 8, 8, info);
            let rgb555 = [0u8; 8 * 8 * 2];
            image_map_raw_data_rgb555(target, rgb555.as_ptr());
            image_map_raw_data_uyvy(target, rgb555.as_ptr());
            let mut zrle = vec![1u8, 0, 0, 0, 0];
            image_map_raw_data_zrle(target, 0, 0, 2, 2, info, zrle.as_mut_ptr(), zrle.len());
            let ast = [0u8, 0, 0, 0];
            image_map_raw_data_ast2100(target, ast.as_ptr(), ast.len());
            image_destroy(target);
            drop(Box::from_raw(info));
        }
    }

    #[test]
    fn mangled_search_returns_a_vector() {
        unsafe {
            let scene = image_new(8, 8);
            let needle = image_copy(scene);
            let mut similarity: c_double = 0.0;
            let found = image_search(scene, needle, 0, 0, 4, 4, 1, &mut similarity);
            assert_eq!(found.finish.offset_from(found.start), 2);
            libc::free(found.start as *mut libc::c_void);
            image_destroy(needle);
            image_destroy(scene);
        }
    }
}
