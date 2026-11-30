// Copyright SUSE LLC
// SPDX-License-Identifier: GPL-2.0-or-later

//! `image_search`: greyscale preparation, the binomial blur, squared-difference
//! template matching and the C++ similarity mapping.
//!
//! The C++ result matrix comes from OpenCV's DFT correlation and is therefore a
//! `float`; the exact integer squared difference rounded to `f32` is the same
//! number for every window whose error is below half an `f32` ulp, which is the
//! region that decides a match.

use crate::image::{Image, Match, Rect, SearchError, CHANNELS};

const BY: u32 = 3735;
const GY: u32 = 19235;
const RY: u32 = 9798;
const GRAY_SHIFT: u32 = 15;
const MIN_WINDOW: f32 = 10.0;
const VERY_GOOD: f64 = 0.9;

/// OpenCV's BGR to grey for 8-bit images: 15-bit coefficients and one rounding.
pub fn grayscale(image: &Image) -> Vec<u8> {
    image
        .bgr
        .as_chunks::<CHANNELS>()
        .0
        .iter()
        .map(|pixel| {
            let sum =
                u32::from(pixel[0]) * BY + u32::from(pixel[1]) * GY + u32::from(pixel[2]) * RY;
            ((sum + (1 << (GRAY_SHIFT - 1))) >> GRAY_SHIFT) as u8
        })
        .collect()
}

fn reflect101(index: i64, length: i64) -> i64 {
    if length == 1 {
        return 0;
    }
    if index < 0 {
        -index
    } else if index >= length {
        2 * (length - 1) - index
    } else {
        index
    }
}

/// GaussianBlur(3x3, sigma 0) with BORDER_REFLECT_101 over the full parent image;
/// inside `rect` only, as the C++ code blurs a submatrix in place.
fn blur(gray: &mut [u8], width: usize, height: usize, rect: Rect) {
    let source = gray.to_vec();
    let (long_width, long_height) = (width as i64, height as i64);
    for y in rect.y..rect.y + rect.height {
        for x in rect.x..rect.x + rect.width {
            let mut sum = 0u32;
            for dy in -1..=1 {
                let row = reflect101(y + dy, long_height) as usize;
                let row_weight = if dy == 0 { 2 } else { 1 };
                for dx in -1..=1 {
                    let col = reflect101(x + dx, long_width) as usize;
                    let weight = if dx == 0 { 2 } else { 1 };
                    sum += u32::from(source[row * width + col]) * weight * row_weight;
                }
            }
            gray[(y * long_width + x) as usize] = ((sum + 8) >> 4) as u8;
        }
    }
}

/// Refresh the greyscale cache and blur the union of every ROI asked for so far.
pub fn prep(image: &mut Image, roi: Rect) {
    if let (Some(_), Some(prepared)) = (&image.preped, image.prep_roi) {
        if prepared.contains(roi) {
            return;
        }
    }
    let mut prepared = match image.prep_roi {
        Some(previous) => previous.union(roi),
        None => Rect::new(0, 0, 0, 0).union(roi),
    };
    let mut gray = grayscale(image);
    if (image.width * image.height) as f64 * 0.5 <= prepared.area() as f64 {
        prepared = Rect::full(image.width, image.height);
    }
    blur(&mut gray, image.width, image.height, prepared);
    image.preped = Some(gray);
    image.prep_roi = Some(prepared);
}

#[allow(clippy::too_many_arguments)]
fn squared_difference(
    scene: &[u8],
    scene_width: usize,
    scene_x: i64,
    scene_y: i64,
    needle: &[u8],
    needle_width: usize,
    needle_x: i64,
    needle_y: i64,
    width: i64,
    height: i64,
) -> u64 {
    let mut total = 0u64;
    for row in 0..height as usize {
        let scene_row = (scene_y as usize + row) * scene_width + scene_x as usize;
        let needle_row = (needle_y as usize + row) * needle_width + needle_x as usize;
        for col in 0..width as usize {
            let difference =
                i64::from(scene[scene_row + col]) - i64::from(needle[needle_row + col]);
            total += (difference * difference) as u64;
        }
    }
    total
}

#[allow(clippy::too_many_arguments)]
fn mean_squared_error(
    scene: &[u8],
    scene_width: usize,
    needle: &[u8],
    needle_width: usize,
    scene_x: i64,
    scene_y: i64,
    needle_x: i64,
    needle_y: i64,
    width: i64,
    height: i64,
) -> f64 {
    let total = squared_difference(
        scene,
        scene_width,
        scene_x,
        scene_y,
        needle,
        needle_width,
        needle_x,
        needle_y,
        width,
        height,
    );
    total as f64 / (width * height) as f64
}

/// Match the needle ROI in the scene, exactly like `search_TEMPLATE`.
pub fn search(
    scene: &mut Image,
    needle: &mut Image,
    roi: Rect,
    margin: i64,
) -> Result<Match, SearchError> {
    if scene.width == 0 || scene.height == 0 || needle.width == 0 || needle.height == 0 {
        return Err(SearchError::EmptyImages);
    }
    let scene_width = scene.width as i64;
    let scene_height = scene.height as i64;
    let needle_width = needle.width as i64;
    let needle_height = needle.height as i64;
    let (x, y, width, height) = (roi.x, roi.y, roi.width, roi.height);
    if x < 0 || y < 0 || y + height > scene_height || x + width > scene_width {
        return Err(SearchError::OutOfRange);
    }

    let scaled_x = x * scene_width / needle_width;
    let scaled_y = y * scene_height / needle_height;
    let area_x = (scaled_x - margin).max(0);
    let area_y = (scaled_y - margin).max(0);
    let area_width = (scaled_x + width + margin).min(scene_width) - area_x;
    let area_height = (scaled_y + height + margin).min(scene_height) - area_y;

    scene.prep(Rect::new(area_x, area_y, area_width, area_height));
    needle.prep(Rect::new(x, y, width, height));

    let result_width = area_width - width + 1;
    let result_height = area_height - height + 1;
    #[allow(clippy::needless_bitwise_bool)]
    let fits = (result_width > 0) & (result_height > 0);
    if !fits {
        return Err(SearchError::OutOfRange);
    }

    let prepared = scene
        .preped
        .as_ref()
        .expect("prep always installs the greyscale cache");
    let needle_prepared = needle
        .preped
        .as_ref()
        .expect("prep always installs the greyscale cache");
    let to_float = |value: u64| value as f32;

    let centre_x = scaled_x - area_x;
    let centre_y = scaled_y - area_y;
    let centre = to_float(squared_difference(
        prepared,
        scene.width,
        area_x + centre_x,
        area_y + centre_y,
        needle_prepared,
        needle.width,
        x,
        y,
        width,
        height,
    ));
    if centre == 0.0 {
        return Ok(Match {
            x: scaled_x,
            y: scaled_y,
            similarity: 1.0,
        });
    }

    let mut minimum = centre + MIN_WINDOW;
    let mut candidates: Vec<(i64, i64)> = Vec::new();
    for row in 0..result_height {
        for col in 0..result_width {
            let value = to_float(squared_difference(
                prepared,
                scene.width,
                area_x + col,
                area_y + row,
                needle_prepared,
                needle.width,
                x,
                y,
                width,
                height,
            ));
            if value > minimum {
                continue;
            }
            let value_with_window = value + MIN_WINDOW;
            if value_with_window < minimum {
                minimum = value_with_window;
                candidates.clear();
            }
            candidates.push((col, row));
        }
    }

    let origin = (scaled_x, scaled_y);
    candidates.sort_by(|a, b| distance(origin, *a).total_cmp(&distance(origin, *b)));
    let (best_x, best_y) = candidates[0];
    let found_x = best_x + area_x;
    let found_y = best_y + area_y;

    let mse = mean_squared_error(
        prepared,
        scene.width,
        needle_prepared,
        needle.width,
        found_x,
        found_y,
        x,
        y,
        width,
        height,
    );
    let similarity = (VERY_GOOD + (40.0 - mse) / 380.0).clamp(0.0, 1.0);
    Ok(Match {
        x: found_x,
        y: found_y,
        similarity,
    })
}

fn distance(origin: (i64, i64), point: (i64, i64)) -> f64 {
    let dx = (origin.0 - point.0) as f64;
    let dy = (origin.1 - point.1) as f64;
    (dx * dx + dy * dy).sqrt()
}
