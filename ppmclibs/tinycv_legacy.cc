// Copyright SUSE LLC
// SPDX-License-Identifier: GPL-2.0-or-later

#include "tinycv_impl.cc"
#include "tinycv_legacy.h"

extern "C" {

int legacy_opencv_default_thread_count(void)
{
    return opencv_default_thread_count();
}

void legacy_create_opencv_threads(int thread_count)
{
    create_opencv_threads(thread_count);
}

void legacy_image_destroy(LegacyImage* s)
{
    image_destroy(reinterpret_cast<Image*>(s));
}

LegacyImage* legacy_image_new(long width, long height)
{
    return reinterpret_cast<LegacyImage*>(image_new(width, height));
}

LegacyImage* legacy_image_read(const char* filename)
{
    return reinterpret_cast<LegacyImage*>(image_read(filename));
}

bool legacy_image_write(const LegacyImage* s, const char* filename)
{
    return image_write(reinterpret_cast<const Image*>(s), filename);
}

LegacyImage* legacy_image_from_ppm(const unsigned char* data, size_t len)
{
    return reinterpret_cast<LegacyImage*>(image_from_ppm(data, len));
}

const unsigned char* legacy_image_ppm_bytes(LegacyImage* s, size_t* out_len)
{
    std::vector<unsigned char>* vec = image_ppm(reinterpret_cast<Image*>(s));
    if (!vec) {
        *out_len = 0;
        return nullptr;
    }
    *out_len = vec->size();
    return vec->data();
}

void legacy_image_search(LegacyImage* s, LegacyImage* needle,
                         long x, long y, long width, long height, long margin,
                         double* similarity, int* out_x, int* out_y, size_t* out_count)
{
    double sim = 0.0;
    std::vector<int> res = image_search(reinterpret_cast<Image*>(s),
                                        reinterpret_cast<Image*>(needle),
                                        x, y, width, height, margin, sim);
    *similarity = sim;
    *out_count = res.size();
    if (res.size() >= 2) {
        *out_x = res[0];
        *out_y = res[1];
    } else {
        *out_x = 0;
        *out_y = 0;
    }
}

LegacyImage* legacy_image_copy(LegacyImage* s)
{
    return reinterpret_cast<LegacyImage*>(image_copy(reinterpret_cast<Image*>(s)));
}

long legacy_image_xres(LegacyImage* s)
{
    return image_xres(reinterpret_cast<Image*>(s));
}

long legacy_image_yres(LegacyImage* s)
{
    return image_yres(reinterpret_cast<Image*>(s));
}

void legacy_image_replacerect(LegacyImage* s, long x, long y, long width, long height)
{
    image_replacerect(reinterpret_cast<Image*>(s), x, y, width, height);
}

LegacyImage* legacy_image_copyrect(LegacyImage* s, long x, long y, long width, long height)
{
    return reinterpret_cast<LegacyImage*>(image_copyrect(reinterpret_cast<Image*>(s), x, y, width, height));
}

void legacy_image_threshold(LegacyImage* s, int level)
{
    image_threshold(reinterpret_cast<Image*>(s), level);
}

void legacy_image_get_pixel(LegacyImage* a, long x, long y, long* b, long* g, long* r)
{
    auto pix = image_get_pixel(reinterpret_cast<Image*>(a), x, y);
    *b = std::get<0>(pix);
    *g = std::get<1>(pix);
    *r = std::get<2>(pix);
}

void legacy_image_avgcolor(LegacyImage* s, float* r, float* g, float* b)
{
    auto avg = image_avgcolor(reinterpret_cast<Image*>(s));
    *r = avg.size() > 0 ? avg[0] : 0.0f;
    *g = avg.size() > 1 ? avg[1] : 0.0f;
    *b = avg.size() > 2 ? avg[2] : 0.0f;
}

bool legacy_image_differ(LegacyImage* a, LegacyImage* b, unsigned char maxdiff)
{
    auto img_a = reinterpret_cast<Image*>(a);
    auto img_b = reinterpret_cast<Image*>(b);
    if (img_a->img.rows != img_b->img.rows || img_a->img.cols != img_b->img.cols)
        return true;
    cv::Mat diff;
    cv::absdiff(img_a->img, img_b->img, diff);
    for (int y = 0; y < diff.rows; ++y) {
        const unsigned char* row = diff.ptr<const unsigned char>(y);
        for (int x = 0; x < diff.cols * 3; ++x) {
            if (row[x] > maxdiff)
                return true;
        }
    }
    return false;
}

LegacyImage* legacy_image_scale(LegacyImage* a, int width, int height)
{
    return reinterpret_cast<LegacyImage*>(image_scale(reinterpret_cast<Image*>(a), width, height));
}

double legacy_image_similarity(LegacyImage* a, LegacyImage* b)
{
    return image_similarity(reinterpret_cast<Image*>(a), reinterpret_cast<Image*>(b));
}

LegacyImage* legacy_image_absdiff(LegacyImage* a, LegacyImage* b)
{
    return reinterpret_cast<LegacyImage*>(image_absdiff(reinterpret_cast<Image*>(a), reinterpret_cast<Image*>(b)));
}

LegacyVNCInfo* legacy_image_vncinfo(bool do_endian_conversion,
                                    bool true_color,
                                    unsigned int bytes_per_pixel,
                                    unsigned int red_mask, unsigned int red_shift,
                                    unsigned int green_mask, unsigned int green_shift,
                                    unsigned int blue_mask, unsigned int blue_shift)
{
    return reinterpret_cast<LegacyVNCInfo*>(image_vncinfo(do_endian_conversion, true_color,
                                                          bytes_per_pixel,
                                                          red_mask, red_shift,
                                                          green_mask, green_shift,
                                                          blue_mask, blue_shift));
}

void legacy_vncinfo_destroy(LegacyVNCInfo* info)
{
    delete reinterpret_cast<VNCInfo*>(info);
}

void legacy_image_get_vnc_color(LegacyVNCInfo* info, unsigned int index, long* b, long* g, long* r)
{
    auto col = image_get_vnc_color(reinterpret_cast<VNCInfo*>(info), index);
    *b = std::get<0>(col);
    *g = std::get<1>(col);
    *r = std::get<2>(col);
}

void legacy_image_set_vnc_color(LegacyVNCInfo* info, unsigned int index,
                                unsigned int red, unsigned int green, unsigned int blue)
{
    image_set_vnc_color(reinterpret_cast<VNCInfo*>(info), index, red, green, blue);
}

void legacy_image_fill_pixel(LegacyImage* a, const unsigned char* data, LegacyVNCInfo* info,
                             long x, long y, long width, long height)
{
    image_fill_pixel(reinterpret_cast<Image*>(a), data, reinterpret_cast<VNCInfo*>(info),
                     x, y, width, height);
}

void legacy_image_map_raw_data(LegacyImage* a, const unsigned char* data,
                               unsigned int x, unsigned int y, unsigned int width, unsigned int height,
                               LegacyVNCInfo* info)
{
    image_map_raw_data(reinterpret_cast<Image*>(a), data, x, y, width, height,
                       reinterpret_cast<VNCInfo*>(info));
}

void legacy_image_map_raw_data_rgb555(LegacyImage* a, const unsigned char* data)
{
    image_map_raw_data_rgb555(reinterpret_cast<Image*>(a), data);
}

void legacy_image_map_raw_data_ast2100(LegacyImage* a, const unsigned char* data, size_t len)
{
    image_map_raw_data_ast2100(reinterpret_cast<Image*>(a), data, len);
}

long legacy_image_map_raw_data_zrle(LegacyImage* a, long x, long y, long w, long h,
                                    LegacyVNCInfo* info, unsigned char* data, size_t len)
{
    return image_map_raw_data_zrle(reinterpret_cast<Image*>(a), x, y, w, h,
                                   reinterpret_cast<VNCInfo*>(info), data, len);
}

void legacy_image_map_raw_data_uyvy(LegacyImage* a, const unsigned char* data)
{
    image_map_raw_data_uyvy(reinterpret_cast<Image*>(a), data);
}

void legacy_image_blend_image(LegacyImage* a, LegacyImage* s, long x, long y)
{
    image_blend_image(reinterpret_cast<Image*>(a), reinterpret_cast<Image*>(s), x, y);
}

const unsigned char* legacy_image_raw_pixels(LegacyImage* s, long* width, long* height, size_t* total_bytes)
{
    auto img_s = reinterpret_cast<Image*>(s);
    *width = img_s->img.cols;
    *height = img_s->img.rows;
    *total_bytes = static_cast<size_t>(img_s->img.cols) * static_cast<size_t>(img_s->img.rows) * 3;
    return img_s->img.data;
}

} // extern "C"
