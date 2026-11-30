// Copyright SUSE LLC
// SPDX-License-Identifier: GPL-2.0-or-later

//! PNG, PNM and JPEG decoding plus PNG/PPM encoding through the `image` crate.
//!
//! The C++ implementation asked OpenCV's imgcodecs. PNG and PNM are lossless,
//! so the decoded BGR rasters are identical; JPEG decoding is not bit-exact
//! between libjpeg-turbo and `zune-jpeg` and is compared by the corpus.

use crate::image::{Image, CHANNELS};
use image_crate::{DynamicImage, ImageFormat, ImageReader};
use std::path::Path;

fn to_bgr(rgb: &mut [u8]) {
    for pixel in rgb.as_chunks_mut::<CHANNELS>().0 {
        pixel.swap(0, 2);
    }
}

fn to_rgb(image: &Image) -> Vec<u8> {
    let mut rgb = image.bgr.clone();
    to_bgr(&mut rgb);
    rgb
}

/// Decode a file the way `imread(filename, IMREAD_COLOR)` does: three channels,
/// eight bits, alpha discarded.
pub fn read(path: &Path) -> Option<Image> {
    let reader = ImageReader::open(path).ok()?.with_guessed_format().ok()?;
    let decoded: DynamicImage = reader.decode().ok()?;
    let rgb = decoded.to_rgb8();
    let (width, height) = (rgb.width() as usize, rgb.height() as usize);
    let mut bytes = rgb.into_raw();
    to_bgr(&mut bytes);
    Some(Image::from_raw(width, height, bytes))
}

/// Encode based on the extension, as `imwrite` does. Only the formats the
/// migration keeps are supported.
pub fn write(image: &Image, path: &Path) -> bool {
    if image.width == 0 || image.height == 0 {
        return false;
    }
    let extension = path
        .extension()
        .and_then(|extension| extension.to_str())
        .map(str::to_ascii_lowercase);
    match extension.as_deref() {
        Some("png") => {
            let rgb = to_rgb(image);
            let buffer =
                image_crate::RgbImage::from_raw(image.width as u32, image.height as u32, rgb)
                    .expect("buffer length matches the image size");
            buffer.save_with_format(path, ImageFormat::Png).is_ok()
        }
        Some("ppm" | "pnm") => std::fs::write(path, image.to_ppm()).is_ok(),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn write_rejects_empty_images_and_unknown_extensions() {
        let directory = std::env::temp_dir();
        let empty = Image::new(0, 0);
        assert!(!write(&empty, &directory.join("tinycv-empty.png")));
        let flat = Image::new(1, 0);
        assert!(!write(&flat, &directory.join("tinycv-flat.png")));
        let image = Image::from_raw(1, 1, vec![1, 2, 3]);
        assert!(!write(&image, &directory.join("tinycv-unknown.bmp")));
    }
}
