// Copyright SUSE LLC
// SPDX-License-Identifier: GPL-2.0-or-later

#ifndef TINYCV_LEGACY_H
#define TINYCV_LEGACY_H

#include <stddef.h>
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif
#define LEGACY_API __attribute__((visibility("default")))

typedef struct Image LegacyImage;
typedef struct VNCInfo LegacyVNCInfo;

LEGACY_API int legacy_opencv_default_thread_count(void);
LEGACY_API void legacy_create_opencv_threads(int thread_count);

LEGACY_API void legacy_image_destroy(LegacyImage* s);
LEGACY_API LegacyImage* legacy_image_new(long width, long height);
LEGACY_API LegacyImage* legacy_image_read(const char* filename);
LEGACY_API bool legacy_image_write(const LegacyImage* s, const char* filename);

LEGACY_API LegacyImage* legacy_image_from_ppm(const unsigned char* data, size_t len);
LEGACY_API const unsigned char* legacy_image_ppm_bytes(LegacyImage* s, size_t* out_len);

LEGACY_API void legacy_image_search(LegacyImage* s, LegacyImage* needle,
                         long x, long y, long width, long height, long margin,
                         double* similarity, int* out_x, int* out_y, size_t* out_count);

LEGACY_API LegacyImage* legacy_image_copy(LegacyImage* s);
LEGACY_API long legacy_image_xres(LegacyImage* s);
LEGACY_API long legacy_image_yres(LegacyImage* s);

LEGACY_API void legacy_image_replacerect(LegacyImage* s, long x, long y, long width, long height);
LEGACY_API LegacyImage* legacy_image_copyrect(LegacyImage* s, long x, long y, long width, long height);
LEGACY_API void legacy_image_threshold(LegacyImage* s, int level);
LEGACY_API void legacy_image_get_pixel(LegacyImage* a, long x, long y, long* b, long* g, long* r);
LEGACY_API void legacy_image_avgcolor(LegacyImage* s, float* r, float* g, float* b);
LEGACY_API bool legacy_image_differ(LegacyImage* a, LegacyImage* b, unsigned char maxdiff);

LEGACY_API LegacyImage* legacy_image_scale(LegacyImage* a, int width, int height);
LEGACY_API double legacy_image_similarity(LegacyImage* a, LegacyImage* b);
LEGACY_API LegacyImage* legacy_image_absdiff(LegacyImage* a, LegacyImage* b);

LEGACY_API LegacyVNCInfo* legacy_image_vncinfo(bool do_endian_conversion,
                                    bool true_color,
                                    unsigned int bytes_per_pixel,
                                    unsigned int red_mask, unsigned int red_shift,
                                    unsigned int green_mask, unsigned int green_shift,
                                    unsigned int blue_mask, unsigned int blue_shift);
LEGACY_API void legacy_vncinfo_destroy(LegacyVNCInfo* info);
LEGACY_API void legacy_image_get_vnc_color(LegacyVNCInfo* info, unsigned int index, long* b, long* g, long* r);
LEGACY_API void legacy_image_set_vnc_color(LegacyVNCInfo* info, unsigned int index,
                                unsigned int red, unsigned int green, unsigned int blue);

LEGACY_API void legacy_image_fill_pixel(LegacyImage* a, const unsigned char* data, LegacyVNCInfo* info,
                             long x, long y, long width, long height);
LEGACY_API void legacy_image_map_raw_data(LegacyImage* a, const unsigned char* data,
                               unsigned int x, unsigned int y, unsigned int width, unsigned int height,
                               LegacyVNCInfo* info);
LEGACY_API void legacy_image_map_raw_data_rgb555(LegacyImage* a, const unsigned char* data);
LEGACY_API void legacy_image_map_raw_data_ast2100(LegacyImage* a, const unsigned char* data, size_t len);
LEGACY_API long legacy_image_map_raw_data_zrle(LegacyImage* a, long x, long y, long w, long h,
                                    LegacyVNCInfo* info, unsigned char* data, size_t len);
LEGACY_API void legacy_image_map_raw_data_uyvy(LegacyImage* a, const unsigned char* data);
LEGACY_API void legacy_image_blend_image(LegacyImage* a, LegacyImage* s, long x, long y);

LEGACY_API const unsigned char* legacy_image_raw_pixels(LegacyImage* s, long* width, long* height, size_t* total_bytes);
LEGACY_API void legacy_image_set_raw(LegacyImage* s, const unsigned char* data, size_t len);

#ifdef __cplusplus
}
#endif

#endif // TINYCV_LEGACY_H
