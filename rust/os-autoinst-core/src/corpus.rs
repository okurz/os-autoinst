// Copyright SUSE LLC
// SPDX-License-Identifier: GPL-2.0-or-later

use crate::*;
use libc::{c_double, c_int, c_long, size_t};
use std::ffi::CString;
use std::path::Path;

pub fn assert_images_equal(
    func_name: &str,
    input_name: &str,
    legacy: *mut Image,
    rust: *mut Image,
) {
    unsafe {
        let lx = legacy_image_xres(legacy);
        let rx = image_xres(rust);
        if lx != rx {
            eprintln!(
                "MISMATCH in {} on {}: width legacy={} != rust={}",
                func_name, input_name, lx, rx
            );
            std::process::exit(1);
        }

        let ly = legacy_image_yres(legacy);
        let ry = image_yres(rust);
        if ly != ry {
            eprintln!(
                "MISMATCH in {} on {}: height legacy={} != rust={}",
                func_name, input_name, ly, ry
            );
            std::process::exit(1);
        }

        let mut lw: c_long = 0;
        let mut lh: c_long = 0;
        let mut lbytes: size_t = 0;
        let lpix = legacy_image_raw_pixels(legacy, &mut lw, &mut lh, &mut lbytes);

        let mut rw: c_long = 0;
        let mut rh: c_long = 0;
        let mut rbytes: size_t = 0;
        let rpix = legacy_image_raw_pixels(rust, &mut rw, &mut rh, &mut rbytes);

        if lbytes != rbytes {
            eprintln!(
                "MISMATCH in {} on {}: byte size legacy={} != rust={}",
                func_name, input_name, lbytes, rbytes
            );
            std::process::exit(1);
        }

        if !lpix.is_null() && !rpix.is_null() {
            let lslice = std::slice::from_raw_parts(lpix, lbytes);
            let rslice = std::slice::from_raw_parts(rpix, rbytes);
            if lslice != rslice {
                eprintln!(
                    "MISMATCH in {} on {}: pixel data mismatch (first difference at byte {})",
                    func_name,
                    input_name,
                    lslice
                        .iter()
                        .zip(rslice.iter())
                        .position(|(a, b)| a != b)
                        .unwrap_or(0)
                );
                std::process::exit(1);
            }
        }
    }
}

pub fn run_differential_corpus() {
    println!("Running tinycv differential corpus...");
    let mut total_checks = 0;

    unsafe {
        // 1. Thread controls
        total_checks += 1;
        assert!(legacy_opencv_default_thread_count() >= 1);
        assert!(opencv_default_thread_count() >= 1);
        assert!(cpp_opencv_default_thread_count() >= 1);

        let mut sigset = std::mem::MaybeUninit::<libc::sigset_t>::uninit();
        libc::sigemptyset(sigset.as_mut_ptr());
        libc::sigaddset(sigset.as_mut_ptr(), libc::SIGCHLD);
        libc::sigaddset(sigset.as_mut_ptr(), libc::SIGTERM);
        libc::pthread_sigmask(libc::SIG_BLOCK, sigset.as_ptr(), std::ptr::null_mut());

        legacy_create_opencv_threads(2);
        create_opencv_threads(2);
        cpp_create_opencv_threads(2);

        // 2. image_new on various sizes: 1x1, 1xN, Nx1, odd size, 1024x768
        let test_sizes = [(1, 1), (1, 10), (17, 1), (37, 41), (1024, 768)];
        for (w, h) in test_sizes {
            total_checks += 1;
            let tag = format!("{}x{}", w, h);
            let l = legacy_image_new(w, h);
            let r = image_new(w, h);
            assert_images_equal("image_new", &tag, l, r);

            let r2 = cpp_image_new(w, h);
            assert_images_equal("cpp_image_new", &tag, l, r2);

            legacy_image_destroy(l);
            image_destroy(r);
            cpp_image_destroy(r2);
        }

        // 3. image_copy
        for (w, h) in [(10, 10), (33, 44)] {
            total_checks += 1;
            let tag = format!("{}x{}", w, h);
            let l_orig = legacy_image_new(w, h);
            let r_orig = image_new(w, h);
            legacy_image_replacerect(l_orig, 2, 2, 5, 5);
            image_replacerect(r_orig, 2, 2, 5, 5);

            let l_cp = legacy_image_copy(l_orig);
            let r_cp = image_copy(r_orig);
            assert_images_equal("image_copy", &tag, l_cp, r_cp);

            let r_cp2 = cpp_image_copy(r_orig);
            assert_images_equal("cpp_image_copy", &tag, l_cp, r_cp2);

            legacy_image_destroy(l_orig);
            legacy_image_destroy(l_cp);
            image_destroy(r_orig);
            image_destroy(r_cp);
            image_destroy(r_cp2);
        }

        // 4. image_replacerect and image_copyrect
        for (w, h) in [(50, 50), (100, 100)] {
            total_checks += 1;
            let tag = format!("{}x{}", w, h);
            let l = legacy_image_new(w, h);
            let r = image_new(w, h);

            legacy_image_replacerect(l, 5, 5, 20, 20);
            image_replacerect(r, 5, 5, 20, 20);
            assert_images_equal("image_replacerect", &tag, l, r);

            cpp_image_replacerect(r, 25, 25, 10, 10);
            legacy_image_replacerect(l, 25, 25, 10, 10);
            assert_images_equal("cpp_image_replacerect", &tag, l, r);

            let l_rect = legacy_image_copyrect(l, 5, 5, 20, 20);
            let r_rect = image_copyrect(r, 5, 5, 20, 20);
            assert_images_equal("image_copyrect", &tag, l_rect, r_rect);

            let r_rect2 = cpp_image_copyrect(r, 5, 5, 20, 20);
            assert_images_equal("cpp_image_copyrect", &tag, l_rect, r_rect2);

            legacy_image_destroy(l_rect);
            image_destroy(r_rect);
            image_destroy(r_rect2);
            legacy_image_destroy(l);
            image_destroy(r);
        }

        // 5. image_threshold
        for level in [0, 50, 128, 200, 255] {
            total_checks += 1;
            let tag = format!("level_{}", level);
            let l = legacy_image_new(40, 40);
            let r = image_new(40, 40);
            legacy_image_replacerect(l, 0, 0, 20, 40);
            image_replacerect(r, 0, 0, 20, 40);

            legacy_image_threshold(l, level);
            image_threshold(r, level);
            assert_images_equal("image_threshold", &tag, l, r);

            cpp_image_threshold(r, level);
            legacy_image_threshold(l, level);
            assert_images_equal("cpp_image_threshold", &tag, l, r);

            legacy_image_destroy(l);
            image_destroy(r);
        }

        // 6. image_get_pixel
        {
            total_checks += 1;
            let l = legacy_image_new(20, 20);
            let r = image_new(20, 20);
            legacy_image_replacerect(l, 5, 5, 10, 10);
            image_replacerect(r, 5, 5, 10, 10);

            for (x, y) in [(0, 0), (5, 5), (10, 10), (19, 19)] {
                let mut lb = 0;
                let mut lg = 0;
                let mut lr = 0;
                legacy_image_get_pixel(l, x, y, &mut lb, &mut lg, &mut lr);
                let rpix = image_get_pixel(r, x, y);
                let rpix2 = cpp_image_get_pixel(r, x, y);
                if lb != rpix.0 || lg != rpix.1 || lr != rpix.2 {
                    eprintln!(
                        "MISMATCH in image_get_pixel at ({},{}): legacy=({},{},{}) != rust=({},{},{})",
                        x, y, lb, lg, lr, rpix.0, rpix.1, rpix.2
                    );
                    std::process::exit(1);
                }
                assert_eq!(rpix.0, rpix2.0);
                assert_eq!(rpix.1, rpix2.1);
                assert_eq!(rpix.2, rpix2.2);
            }
            legacy_image_destroy(l);
            image_destroy(r);
        }

        // 7. image_avgcolor
        {
            total_checks += 1;
            let l = legacy_image_new(30, 30);
            let r = image_new(30, 30);
            legacy_image_replacerect(l, 0, 0, 15, 30);
            image_replacerect(r, 0, 0, 15, 30);

            let mut lr = 0.0f32;
            let mut lg = 0.0f32;
            let mut lb = 0.0f32;
            legacy_image_avgcolor(l, &mut lr, &mut lg, &mut lb);
            let ravg = image_avgcolor(r);
            let ravg2 = cpp_image_avgcolor(r);
            let rslice = std::slice::from_raw_parts(ravg.start, 3);
            let rslice2 = std::slice::from_raw_parts(ravg2.start, 3);
            if lr != rslice[0] || lg != rslice[1] || lb != rslice[2] {
                eprintln!(
                    "MISMATCH in image_avgcolor: legacy=({},{},{}) != rust=({},{},{})",
                    lr, lg, lb, rslice[0], rslice[1], rslice[2]
                );
                std::process::exit(1);
            }
            assert_eq!(rslice[0], rslice2[0]);
            assert_eq!(rslice[1], rslice2[1]);
            assert_eq!(rslice[2], rslice2[2]);
            legacy_image_destroy(l);
            image_destroy(r);
        }

        // 8. image_differ
        {
            total_checks += 1;
            let l1 = legacy_image_new(20, 20);
            let l2 = legacy_image_new(20, 20);
            let r1 = image_new(20, 20);
            let r2 = image_new(20, 20);

            assert_eq!(
                legacy_image_differ(l1, l2, 0),
                image_differ(r1, r2, 0),
                "image_differ identical mismatch"
            );
            assert_eq!(
                legacy_image_differ(l1, l2, 0),
                cpp_image_differ(r1, r2, 0),
                "cpp_image_differ identical mismatch"
            );

            legacy_image_replacerect(l2, 0, 0, 5, 5);
            image_replacerect(r2, 0, 0, 5, 5);

            assert_eq!(
                legacy_image_differ(l1, l2, 10),
                image_differ(r1, r2, 10),
                "image_differ modified mismatch"
            );

            legacy_image_destroy(l1);
            legacy_image_destroy(l2);
            image_destroy(r1);
            image_destroy(r2);
        }

        // 9. image_scale
        for (src_w, src_h, dst_w, dst_h) in [
            (60, 60, 30, 30), // downscale
            (30, 30, 60, 60), // upscale / pad
            (40, 40, 40, 40), // same size
        ] {
            total_checks += 1;
            let tag = format!("{}x{}->{}x{}", src_w, src_h, dst_w, dst_h);
            let l = legacy_image_new(src_w, src_h);
            let r = image_new(src_w, src_h);
            legacy_image_replacerect(l, 5, 5, 20, 20);
            image_replacerect(r, 5, 5, 20, 20);

            let l_sc = legacy_image_scale(l, dst_w, dst_h);
            let r_sc = image_scale(r, dst_w, dst_h);
            let r_sc2 = cpp_image_scale(r, dst_w, dst_h);
            assert_images_equal("image_scale", &tag, l_sc, r_sc);
            assert_images_equal("cpp_image_scale", &tag, l_sc, r_sc2);

            legacy_image_destroy(l_sc);
            image_destroy(r_sc);
            image_destroy(r_sc2);
            legacy_image_destroy(l);
            image_destroy(r);
        }

        // 10. image_similarity
        {
            total_checks += 1;
            let l1 = legacy_image_new(32, 32);
            let l2 = legacy_image_new(32, 32);
            let r1 = image_new(32, 32);
            let r2 = image_new(32, 32);

            let l_sim = legacy_image_similarity(l1, l2);
            let r_sim = image_similarity(r1, r2);
            let r_sim2 = cpp_image_similarity(r1, r2);
            if l_sim != r_sim {
                eprintln!(
                    "MISMATCH in image_similarity (identical): legacy={} != rust={}",
                    l_sim, r_sim
                );
                std::process::exit(1);
            }
            assert_eq!(r_sim, r_sim2);

            legacy_image_replacerect(l2, 0, 0, 10, 10);
            image_replacerect(r2, 0, 0, 10, 10);

            let l_sim_diff = legacy_image_similarity(l1, l2);
            let r_sim_diff = image_similarity(r1, r2);
            if l_sim_diff != r_sim_diff {
                eprintln!(
                    "MISMATCH in image_similarity (different): legacy={} != rust={}",
                    l_sim_diff, r_sim_diff
                );
                std::process::exit(1);
            }

            legacy_image_destroy(l1);
            legacy_image_destroy(l2);
            image_destroy(r1);
            image_destroy(r2);
        }

        // 11. image_absdiff
        {
            total_checks += 1;
            let l1 = legacy_image_new(30, 30);
            let l2 = legacy_image_new(30, 30);
            let r1 = image_new(30, 30);
            let r2 = image_new(30, 30);

            legacy_image_replacerect(l2, 5, 5, 10, 10);
            image_replacerect(r2, 5, 5, 10, 10);

            let l_diff = legacy_image_absdiff(l1, l2);
            let r_diff = image_absdiff(r1, r2);
            let r_diff2 = cpp_image_absdiff(r1, r2);
            assert_images_equal("image_absdiff", "rect_diff", l_diff, r_diff);
            assert_images_equal("cpp_image_absdiff", "rect_diff", l_diff, r_diff2);

            legacy_image_destroy(l_diff);
            image_destroy(r_diff);
            image_destroy(r_diff2);
            legacy_image_destroy(l1);
            legacy_image_destroy(l2);
            image_destroy(r1);
            image_destroy(r2);
        }

        // 12. image_blend_image
        {
            total_checks += 1;
            let l1 = legacy_image_new(50, 50);
            let l2 = legacy_image_new(20, 20);
            let r1 = image_new(50, 50);
            let r2 = image_new(20, 20);

            legacy_image_replacerect(l2, 0, 0, 20, 20);
            image_replacerect(r2, 0, 0, 20, 20);

            legacy_image_blend_image(l1, l2, 10, 10);
            image_blend_image(r1, r2, 10, 10);
            assert_images_equal("image_blend_image", "offset_10_10", l1, r1);

            cpp_image_blend_image(r1, r2, 20, 20);
            legacy_image_blend_image(l1, l2, 20, 20);
            assert_images_equal("cpp_image_blend_image", "offset_20_20", l1, r1);

            legacy_image_destroy(l1);
            legacy_image_destroy(l2);
            image_destroy(r1);
            image_destroy(r2);
        }

        // 13. image_ppm & image_from_ppm
        {
            total_checks += 1;
            let l = legacy_image_new(24, 24);
            let r = image_new(24, 24);
            legacy_image_replacerect(l, 4, 4, 16, 16);
            image_replacerect(r, 4, 4, 16, 16);

            let mut l_len: size_t = 0;
            let l_ppm = legacy_image_ppm_bytes(l, &mut l_len);
            let r_vec = image_ppm(r);
            let r_len = (*r_vec).finish.offset_from((*r_vec).start) as size_t;

            assert_eq!(l_len, r_len, "image_ppm length mismatch");
            let l_slice = std::slice::from_raw_parts(l_ppm, l_len);
            let r_slice = std::slice::from_raw_parts((*r_vec).start, r_len);
            assert_eq!(l_slice, r_slice, "image_ppm bytes mismatch");

            let r_vec2 = cpp_image_ppm(r);
            let r_len2 = (*r_vec2).finish.offset_from((*r_vec2).start) as size_t;
            assert_eq!(r_len, r_len2);

            let l_dec = legacy_image_from_ppm(l_ppm, l_len);
            let r_dec = image_from_ppm((*r_vec).start, r_len);
            let r_dec2 = cpp_image_from_ppm((*r_vec).start, r_len);
            assert_images_equal("image_from_ppm", "ppm_roundtrip", l_dec, r_dec);
            assert_images_equal("cpp_image_from_ppm", "ppm_roundtrip", l_dec, r_dec2);

            legacy_image_destroy(l_dec);
            image_destroy(r_dec);
            image_destroy(r_dec2);
            legacy_image_destroy(l);
            image_destroy(r);
        }

        // 14. Real image files from t/data
        let real_images = [
            "t/data/bootmenu.test.png",
            "t/data/xterm-started-20141204.png",
            "t/imgsearch/kde-logo.png",
        ];
        for img_path in real_images {
            if Path::new(img_path).exists() {
                total_checks += 1;
                let c_path = CString::new(img_path).unwrap();
                let l = legacy_image_read(c_path.as_ptr());
                let r = image_read(c_path.as_ptr());
                let r2 = cpp_image_read(c_path.as_ptr());
                if l.is_null() || r.is_null() || r2.is_null() {
                    eprintln!("Failed to read real image {}", img_path);
                    std::process::exit(1);
                }
                assert_images_equal("image_read", img_path, l, r);
                assert_images_equal("cpp_image_read", img_path, l, r2);

                // Test image_write roundtrip
                let tmp_out = CString::new("/tmp/test_diff_out.png").unwrap();
                let ok_l = legacy_image_write(l, tmp_out.as_ptr());
                let ok_r = image_write(r, tmp_out.as_ptr());
                let ok_r2 = cpp_image_write(r2, tmp_out.as_ptr());
                assert_eq!(ok_l, ok_r);
                assert_eq!(ok_l, ok_r2);

                legacy_image_destroy(l);
                image_destroy(r);
                image_destroy(r2);
                libc::unlink(tmp_out.as_ptr());
            }
        }

        // 15. image_search with needle
        {
            let scene_path = "t/data/bootmenu.test.png";
            let needle_path = "t/imgsearch/kde-logo.png";
            if Path::new(scene_path).exists() && Path::new(needle_path).exists() {
                total_checks += 1;
                let c_scene = CString::new(scene_path).unwrap();
                let c_needle = CString::new(needle_path).unwrap();
                let l_scene = legacy_image_read(c_scene.as_ptr());
                let l_needle = legacy_image_read(c_needle.as_ptr());
                let r_scene = image_read(c_scene.as_ptr());
                let r_needle = image_read(c_needle.as_ptr());

                let mut l_sim: c_double = 0.0;
                let mut l_x: c_int = 0;
                let mut l_y: c_int = 0;
                let mut l_cnt: size_t = 0;
                legacy_image_search(
                    l_scene, l_needle, 0, 0, 50, 50, 10, &mut l_sim, &mut l_x, &mut l_y, &mut l_cnt,
                );

                let mut r_sim: c_double = 0.0;
                let r_res = image_search(r_scene, r_needle, 0, 0, 50, 50, 10, &mut r_sim);
                let r_cnt = r_res.finish.offset_from(r_res.start) as size_t;

                let mut r_sim2: c_double = 0.0;
                let r_res2 = cpp_image_search(r_scene, r_needle, 0, 0, 50, 50, 10, &mut r_sim2);

                assert_eq!(l_cnt, r_cnt, "image_search count mismatch");
                if l_cnt >= 2 {
                    let rx = *r_res.start;
                    let ry = *r_res.start.add(1);
                    assert_eq!(l_x, rx, "image_search x mismatch");
                    assert_eq!(l_y, ry, "image_search y mismatch");

                    let rx2 = *r_res2.start;
                    let ry2 = *r_res2.start.add(1);
                    assert_eq!(rx, rx2);
                    assert_eq!(ry, ry2);
                }
                assert_eq!(l_sim, r_sim, "image_search similarity mismatch");
                assert_eq!(r_sim, r_sim2);

                legacy_image_destroy(l_scene);
                legacy_image_destroy(l_needle);
                image_destroy(r_scene);
                image_destroy(r_needle);
            }
        }

        // 16. VNCInfo, image_get_vnc_color, image_set_vnc_color
        {
            total_checks += 1;
            let l_info =
                legacy_image_vncinfo(false, true, 4, 0xff0000, 16, 0x00ff00, 8, 0x0000ff, 0);
            let r_info = image_vncinfo(false, true, 4, 0xff0000, 16, 0x00ff00, 8, 0x0000ff, 0);
            let r_info2 = cpp_image_vncinfo(false, true, 4, 0xff0000, 16, 0x00ff00, 8, 0x0000ff, 0);

            legacy_image_set_vnc_color(l_info, 5, 120, 130, 140);
            image_set_vnc_color(r_info, 5, 120, 130, 140);
            cpp_image_set_vnc_color(r_info2, 5, 120, 130, 140);

            let mut lb = 0;
            let mut lg = 0;
            let mut lr = 0;
            legacy_image_get_vnc_color(l_info, 5, &mut lb, &mut lg, &mut lr);
            let r_col = image_get_vnc_color(r_info, 5);
            let r_col2 = cpp_image_get_vnc_color(r_info2, 5);

            assert_eq!(lb, r_col.0);
            assert_eq!(lg, r_col.1);
            assert_eq!(lr, r_col.2);
            assert_eq!(r_col.0, r_col2.0);
            assert_eq!(r_col.1, r_col2.1);
            assert_eq!(r_col.2, r_col2.2);

            // 17. image_fill_pixel
            let l_img = legacy_image_new(30, 30);
            let r_img = image_new(30, 30);
            let pix_bytes: [u8; 4] = [255, 0, 128, 0];
            legacy_image_fill_pixel(l_img, pix_bytes.as_ptr(), l_info, 5, 5, 15, 15);
            image_fill_pixel(r_img, pix_bytes.as_ptr(), r_info, 5, 5, 15, 15);
            assert_images_equal("image_fill_pixel", "rect_15x15", l_img, r_img);

            cpp_image_fill_pixel(r_img, pix_bytes.as_ptr(), r_info2, 10, 10, 5, 5);
            legacy_image_fill_pixel(l_img, pix_bytes.as_ptr(), l_info, 10, 10, 5, 5);
            assert_images_equal("cpp_image_fill_pixel", "rect_5x5", l_img, r_img);

            // 18. image_map_raw_data
            let raw_data = vec![42u8; 30 * 30 * 4];
            legacy_image_map_raw_data(l_img, raw_data.as_ptr(), 0, 0, 30, 30, l_info);
            image_map_raw_data(r_img, raw_data.as_ptr(), 0, 0, 30, 30, r_info);
            assert_images_equal("image_map_raw_data", "30x30", l_img, r_img);

            cpp_image_map_raw_data(r_img, raw_data.as_ptr(), 0, 0, 15, 15, r_info2);
            legacy_image_map_raw_data(l_img, raw_data.as_ptr(), 0, 0, 15, 15, l_info);
            assert_images_equal("cpp_image_map_raw_data", "15x15", l_img, r_img);

            // 19. image_map_raw_data_zrle
            let mut zrle_stream = vec![1u8, 200, 100, 50];
            legacy_image_map_raw_data_zrle(
                l_img,
                0,
                0,
                30,
                30,
                l_info,
                zrle_stream.as_mut_ptr(),
                zrle_stream.len(),
            );
            image_map_raw_data_zrle(
                r_img,
                0,
                0,
                30,
                30,
                r_info,
                zrle_stream.as_mut_ptr(),
                zrle_stream.len(),
            );
            assert_images_equal("image_map_raw_data_zrle", "subenc_1", l_img, r_img);

            cpp_image_map_raw_data_zrle(
                r_img,
                0,
                0,
                30,
                30,
                r_info2,
                zrle_stream.as_mut_ptr(),
                zrle_stream.len(),
            );
            legacy_image_map_raw_data_zrle(
                l_img,
                0,
                0,
                30,
                30,
                l_info,
                zrle_stream.as_mut_ptr(),
                zrle_stream.len(),
            );
            assert_images_equal("cpp_image_map_raw_data_zrle", "subenc_1", l_img, r_img);

            legacy_vncinfo_destroy(l_info);
            legacy_vncinfo_destroy(r_info);
            legacy_vncinfo_destroy(r_info2);
            legacy_image_destroy(l_img);
            image_destroy(r_img);
        }

        // 20. image_map_raw_data_rgb555
        {
            total_checks += 1;
            let l_img = legacy_image_new(20, 20);
            let r_img = image_new(20, 20);
            let mut rgb555_bytes = Vec::with_capacity(20 * 20 * 2);
            for i in 0..(20 * 20) {
                rgb555_bytes.push((i & 0xff) as u8);
                rgb555_bytes.push(((i >> 8) & 0x7f) as u8);
            }
            legacy_image_map_raw_data_rgb555(l_img, rgb555_bytes.as_ptr());
            image_map_raw_data_rgb555(r_img, rgb555_bytes.as_ptr());
            assert_images_equal("image_map_raw_data_rgb555", "gradient_rgb555", l_img, r_img);

            cpp_image_map_raw_data_rgb555(r_img, rgb555_bytes.as_ptr());
            legacy_image_map_raw_data_rgb555(l_img, rgb555_bytes.as_ptr());
            assert_images_equal(
                "cpp_image_map_raw_data_rgb555",
                "gradient_rgb555",
                l_img,
                r_img,
            );

            legacy_image_destroy(l_img);
            image_destroy(r_img);
        }

        // 21. image_map_raw_data_uyvy
        {
            total_checks += 1;
            let l_img = legacy_image_new(20, 20);
            let r_img = image_new(20, 20);
            let mut uyvy_bytes = Vec::with_capacity(20 * 20 * 2);
            for i in 0..(20 * 20 * 2) {
                uyvy_bytes.push(((i * 7 + 13) % 256) as u8);
            }
            legacy_image_map_raw_data_uyvy(l_img, uyvy_bytes.as_ptr());
            image_map_raw_data_uyvy(r_img, uyvy_bytes.as_ptr());
            assert_images_equal("image_map_raw_data_uyvy", "synth_uyvy", l_img, r_img);

            cpp_image_map_raw_data_uyvy(r_img, uyvy_bytes.as_ptr());
            legacy_image_map_raw_data_uyvy(l_img, uyvy_bytes.as_ptr());
            assert_images_equal("cpp_image_map_raw_data_uyvy", "synth_uyvy", l_img, r_img);

            legacy_image_destroy(l_img);
            image_destroy(r_img);
        }

        // 22. image_map_raw_data_ast2100 with bad and dummy data
        {
            total_checks += 1;
            let l_img = legacy_image_new(16, 16);
            let r_img = image_new(16, 16);
            // AST2100 with bad settings (header != 11, 11, 444) gracefully exits in both
            let ast_bad: [u8; 4] = [0, 0, 0, 0];
            legacy_image_map_raw_data_ast2100(l_img, ast_bad.as_ptr(), ast_bad.len());
            image_map_raw_data_ast2100(r_img, ast_bad.as_ptr(), ast_bad.len());
            assert_images_equal("image_map_raw_data_ast2100", "bad_header", l_img, r_img);

            cpp_image_map_raw_data_ast2100(r_img, ast_bad.as_ptr(), ast_bad.len());
            legacy_image_map_raw_data_ast2100(l_img, ast_bad.as_ptr(), ast_bad.len());
            assert_images_equal("cpp_image_map_raw_data_ast2100", "bad_header", l_img, r_img);

            legacy_image_destroy(l_img);
            image_destroy(r_img);
        }
    }

    println!("ALL {} DIFFERENTIAL CHECKS PASSED!", total_checks);
}
