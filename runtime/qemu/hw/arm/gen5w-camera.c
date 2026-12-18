/* SPDX-License-Identifier: GPL-2.0-or-later */
#include "qemu/osdep.h"
#include "qemu/units.h"
#include "qapi/error.h"
#include "qemu/error-report.h"
#include "qemu/thread.h"
#include "qemu/timer.h"
#include "system/address-spaces.h"
#include "system/dma.h"
#include <libavcodec/avcodec.h>
#include <libavutil/imgutils.h>
#include <libswscale/swscale.h>
#ifdef CONFIG_LINUX
#include <libavdevice/avdevice.h>
#include <libavformat/avformat.h>
#endif
#include "gen5w-camera.h"

enum {
    CAMERA_WIDTH = 720,
    CAMERA_HEIGHT = 480,
    CAMERA_STRIDE = CAMERA_WIDTH * 4,
    CAMERA_BYTES = CAMERA_STRIDE * CAMERA_HEIGHT,
};

struct Gen5WCamera {
    uint8_t *still;
    uint8_t *live;
    QemuMutex frame_lock;
    int64_t last_frame_ns;
    uint64_t live_generation, output_generation;
    unsigned output_code;
    bool output_valid;
    struct SwsContext *input_scale;
    struct SwsContext *output_scale;
    AVFrame *output;
#ifdef CONFIG_DARWIN
    void *capture;
#endif
#ifdef CONFIG_LINUX
    QemuThread thread;
    char *device;
    bool stopping;
#endif
};

static bool camera_scale_input(Gen5WCamera *camera, const uint8_t *const data[],
                               const int stride[], enum AVPixelFormat format,
                               int width, int height, uint8_t *destination)
{
    camera->input_scale = sws_getCachedContext(camera->input_scale,
        width, height, format, CAMERA_WIDTH, CAMERA_HEIGHT, AV_PIX_FMT_BGRA,
        SWS_BILINEAR, NULL, NULL, NULL);
    uint8_t *pixels[4] = { destination };
    int lines[4] = { CAMERA_STRIDE };
    return camera->input_scale &&
           sws_scale(camera->input_scale, data, stride, 0, height,
                     pixels, lines) == CAMERA_HEIGHT;
}

static void camera_submit(Gen5WCamera *camera, const uint8_t *const data[],
                          const int stride[], enum AVPixelFormat format,
                          int width, int height)
{
    WITH_QEMU_LOCK_GUARD(&camera->frame_lock) {
        if (camera_scale_input(camera, data, stride, format, width, height,
                               camera->live)) {
            camera->last_frame_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
            camera->live_generation++;
        }
    }
}

#ifdef CONFIG_DARWIN
void gen5w_camera_submit_bgra(Gen5WCamera *camera, const uint8_t *data,
                              int width, int height, int stride)
{
    const uint8_t *planes[4] = { data };
    int lines[4] = { stride };
    camera_submit(camera, planes, lines, AV_PIX_FMT_BGRA, width, height);
}
#endif

static void camera_default_image(uint8_t *pixels)
{
    /* Built-in color bars provide a local, deterministic video source. */
    static const uint8_t bars[][3] = {
        { 191, 191, 191 }, { 0, 191, 191 }, { 191, 191, 0 },
        { 0, 191, 0 }, { 191, 0, 191 }, { 0, 0, 191 }, { 191, 0, 0 },
    };
    for (unsigned y = 0; y < CAMERA_HEIGHT; y++) {
        for (unsigned x = 0; x < CAMERA_WIDTH; x++, pixels += 4) {
            const uint8_t *color = bars[x * ARRAY_SIZE(bars) / CAMERA_WIDTH];
            memcpy(pixels, color, 3);
            pixels[3] = 255;
        }
    }
}

static bool camera_load_image(Gen5WCamera *camera, const char *path,
                              Error **errp)
{
    struct stat st;
    if (stat(path, &st) < 0 || !S_ISREG(st.st_mode) ||
        st.st_size < 8 || st.st_size > 32 * MiB) {
        error_setg(errp, "Rear camera image must be a local PNG or JPEG "
                   "(up to 32 MiB): %s", path);
        return false;
    }
    g_autoptr(GMappedFile) file = g_mapped_file_new(path, false, NULL);
    if (!file || g_mapped_file_get_length(file) != st.st_size) {
        error_setg(errp, "Cannot read rear camera image: %s", path);
        return false;
    }
    const uint8_t *data = (const uint8_t *)g_mapped_file_get_contents(file);
    enum AVCodecID id = AV_CODEC_ID_NONE;
    if (!memcmp(data, "\x89PNG\r\n\x1a\n", 8)) {
        id = AV_CODEC_ID_PNG;
    } else if (data[0] == 0xff && data[1] == 0xd8) {
        id = AV_CODEC_ID_MJPEG;
    }
    const AVCodec *codec = avcodec_find_decoder(id);
    AVCodecContext *decoder = codec ? avcodec_alloc_context3(codec) : NULL;
    AVFrame *frame = av_frame_alloc();
    AVPacket *packet = av_packet_alloc();
    bool ok = false;

    if (decoder && frame && packet) {
        decoder->max_pixels = 8192LL * 8192;
        if (avcodec_open2(decoder, codec, NULL) >= 0 &&
            av_new_packet(packet, st.st_size) >= 0) {
            memcpy(packet->data, data, st.st_size);
            ok = avcodec_send_packet(decoder, packet) >= 0 &&
                 avcodec_receive_frame(decoder, frame) >= 0 &&
                 camera_scale_input(camera, (const uint8_t *const *)frame->data,
                                    frame->linesize, frame->format,
                                    frame->width, frame->height, camera->still);
        }
    }
    av_packet_free(&packet);
    av_frame_free(&frame);
    avcodec_free_context(&decoder);
    if (!ok) {
        error_setg(errp, "Cannot decode rear camera image as PNG or JPEG: %s",
                   path);
    }
    return ok;
}

#ifdef CONFIG_LINUX
static int camera_interrupted(void *opaque)
{
    Gen5WCamera *camera = opaque;
    return qatomic_read(&camera->stopping);
}

static void *camera_capture_linux(void *opaque)
{
    Gen5WCamera *camera = opaque;
    AVFormatContext *input = avformat_alloc_context();
    AVCodecContext *decoder = NULL;
    AVFrame *frame = av_frame_alloc();
    AVPacket *packet = av_packet_alloc();
    int ret = AVERROR(ENOMEM);
    struct stat st;
    const AVInputFormat *format = av_find_input_format("video4linux2");

    if (!input || !frame || !packet) {
        goto done;
    }
    ret = AVERROR(ENODEV);
    if (!format || stat(camera->device, &st) < 0 || !S_ISCHR(st.st_mode)) {
        goto done;
    }
    input->interrupt_callback = (AVIOInterruptCB) {
        .callback = camera_interrupted,
        .opaque = camera,
    };
    input->flags |= AVFMT_FLAG_NONBLOCK;
    ret = avformat_open_input(&input, camera->device, format, NULL);
    if (ret < 0) {
        goto done;
    }
    /* The V4L2 demuxer supplies the codec and dimensions at open. */
    AVCodecParameters *params = input->streams[0]->codecpar;
    const AVCodec *codec = avcodec_find_decoder(params->codec_id);
    if (!codec) {
        ret = AVERROR_DECODER_NOT_FOUND;
        goto done;
    }
    decoder = avcodec_alloc_context3(codec);
    if (!decoder) {
        ret = AVERROR(ENOMEM);
        goto done;
    }
    ret = avcodec_parameters_to_context(decoder, params);
    if (ret >= 0) {
        ret = avcodec_open2(decoder, codec, NULL);
    }
    if (ret < 0) {
        goto done;
    }
    while (!camera_interrupted(camera)) {
        ret = av_read_frame(input, packet);
        if (ret == AVERROR(EAGAIN)) {
            g_usleep(10000);
            continue;
        }
        if (ret < 0) {
            break;
        }
        if (avcodec_send_packet(decoder, packet) >= 0) {
            while (avcodec_receive_frame(decoder, frame) >= 0) {
                camera_submit(camera, (const uint8_t *const *)frame->data,
                              frame->linesize, frame->format,
                              frame->width, frame->height);
            }
        }
        av_packet_unref(packet);
    }

done:
    if (ret < 0 && !camera_interrupted(camera)) {
        warn_report("Rear camera %s: %s. Using the default image.",
                    camera->device, av_err2str(ret));
    }
    av_packet_free(&packet);
    av_frame_free(&frame);
    avcodec_free_context(&decoder);
    avformat_close_input(&input);
    return NULL;
}
#endif

Gen5WCamera *gen5w_camera_new(const char *image, const char *device,
                              Error **errp)
{
    Gen5WCamera *camera = g_new0(Gen5WCamera, 1);
    qemu_mutex_init(&camera->frame_lock);
    camera->still = g_malloc0(CAMERA_BYTES + AV_INPUT_BUFFER_PADDING_SIZE);
    if (image) {
        if (!camera_load_image(camera, image, errp)) {
            gen5w_camera_free(camera);
            return NULL;
        }
    } else {
        camera_default_image(camera->still);
    }
    if (device) {
        camera->live = g_malloc0(CAMERA_BYTES + AV_INPUT_BUFFER_PADDING_SIZE);
#ifdef CONFIG_DARWIN
        camera->capture = gen5w_camera_macos_start(camera, device);
#elif defined(CONFIG_LINUX)
        avdevice_register_all();
        camera->device = g_strdup(*device ? device : "/dev/video0");
        qemu_thread_create(&camera->thread, "gen5w-camera",
                           camera_capture_linux, camera, QEMU_THREAD_JOINABLE);
#else
        warn_report("Host rear camera is unavailable. "
                    "Using the default image.");
#endif
    }
    return camera;
}

void gen5w_camera_free(Gen5WCamera *camera)
{
    if (!camera) {
        return;
    }
#ifdef CONFIG_DARWIN
    gen5w_camera_macos_stop(camera->capture);
#elif defined(CONFIG_LINUX)
    if (camera->device) {
        qatomic_set(&camera->stopping, true);
        qemu_thread_join(&camera->thread);
        g_free(camera->device);
    }
#endif
    sws_freeContext(camera->input_scale);
    sws_freeContext(camera->output_scale);
    av_frame_free(&camera->output);
    qemu_mutex_destroy(&camera->frame_lock);
    g_free(camera->live);
    g_free(camera->still);
    g_free(camera);
}

static bool camera_ram_plane(hwaddr base, unsigned stride, unsigned bytes,
                             unsigned height)
{
    uint64_t len = (uint64_t)stride * (height - 1) + bytes;

    if (!base || stride < bytes || base + len > (1ULL << 32)) {
        return false;
    }
    MemoryRegionSection region = memory_region_find(get_system_memory(),
                                                    base, len);
    bool ok = region.mr && memory_region_is_ram(region.mr) &&
              !memory_region_is_rom(region.mr) &&
              int128_get64(region.size) == len;
    memory_region_unref(region.mr);
    return ok;
}

static bool camera_render(Gen5WCamera *camera, AVFrame *out, unsigned code)
{
    QEMU_LOCK_GUARD(&camera->frame_lock);
    int64_t age = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - camera->last_frame_ns;
    bool fresh = camera->last_frame_ns && age < 2 * NANOSECONDS_PER_SECOND;
    uint64_t generation = fresh ? camera->live_generation : 0;
    if (camera->output_valid && camera->output_generation == generation &&
        camera->output_code == code) {
        return true;
    }

    camera->output_valid = false;
    camera->output_scale = sws_getCachedContext(camera->output_scale,
        CAMERA_WIDTH, CAMERA_HEIGHT, AV_PIX_FMT_BGRA,
        out->width, out->height, out->format, SWS_BILINEAR, NULL, NULL, NULL);
    if (!camera->output_scale) {
        return false;
    }

    const uint8_t *pixels[4] = { fresh ? camera->live : camera->still };
    int lines[4] = { CAMERA_STRIDE };
    if (sws_scale(camera->output_scale, pixels, lines, 0, CAMERA_HEIGHT,
                  out->data, out->linesize) != out->height) {
        return false;
    }
    if (code == 23) { /* UYVY -> VYUY, once per converted frame. */
        for (unsigned y = 0; y < out->height; y++) {
            uint8_t *row = out->data[0] + y * out->linesize[0];
            for (unsigned x = 0; x < out->width * 2; x += 4) {
                uint8_t u = row[x];
                row[x] = row[x + 2];
                row[x + 2] = u;
            }
        }
    }
    camera->output_generation = generation;
    camera->output_code = code;
    camera->output_valid = true;
    return true;
}

static bool camera_write_plane(hwaddr base, unsigned stride, unsigned bytes,
                               unsigned rows, const uint8_t *pixels,
                               unsigned linesize)
{
    dma_addr_t span = (uint64_t)stride * (rows - 1) + bytes;
    dma_addr_t size = span;
    void *mapping = dma_memory_map(&address_space_memory, base, &size,
                                  DMA_DIRECTION_FROM_DEVICE,
                                  MEMTXATTRS_UNSPECIFIED);
    if (mapping && size == span) {
        /* The entire plane was validated as RAM before rendering. Mark it
         * dirty once, and keep any padding between guest scan lines intact. */
        dma_barrier(&address_space_memory, DMA_DIRECTION_FROM_DEVICE);
        if (stride == bytes && linesize == bytes) {
            memcpy(mapping, pixels, span);
        } else {
            for (unsigned y = 0; y < rows; y++) {
                memcpy((uint8_t *)mapping + y * stride,
                       pixels + y * linesize, bytes);
            }
        }
        dma_memory_unmap(&address_space_memory, mapping, size,
                         DMA_DIRECTION_FROM_DEVICE, span);
        return true;
    }
    if (mapping) {
        dma_memory_unmap(&address_space_memory, mapping, size,
                         DMA_DIRECTION_FROM_DEVICE, 0);
    }
    for (unsigned y = 0; y < rows; y++) {
        if (dma_memory_write(&address_space_memory, base + y * stride,
                             pixels + y * linesize, bytes,
                             MEMTXATTRS_UNSPECIFIED) != MEMTX_OK) {
            return false;
        }
    }
    return true;
}

bool gen5w_camera_dma(Gen5WCamera *camera, const uint32_t *wdma)
{
    static const enum AVPixelFormat formats[] = {
        [10] = AV_PIX_FMT_RGB565LE, [12] = AV_PIX_FMT_BGRA,
        [14] = AV_PIX_FMT_BGR24, [22] = AV_PIX_FMT_UYVY422,
        [23] = AV_PIX_FMT_UYVY422, [24] = AV_PIX_FMT_YUV420P,
        [25] = AV_PIX_FMT_YUV422P, [26] = AV_PIX_FMT_YUYV422,
        [27] = AV_PIX_FMT_YVYU422, [28] = AV_PIX_FMT_NV12,
        [29] = AV_PIX_FMT_NV21, [30] = AV_PIX_FMT_NV16,
    };
    unsigned code = wdma[0] & 31;
    unsigned width = wdma[2] & 0x1fff, height = (wdma[2] >> 16) & 0x1fff;
    const hwaddr bases[] = { wdma[3], wdma[5], wdma[6] };
    unsigned strides[] = { wdma[7] & 0xffff, wdma[7] >> 16, wdma[7] >> 16 };
    unsigned rows[] = { height, height, height };
    int bytes[4];

    if ((code != 10 && code != 12 && code != 14 &&
         (code < 22 || code >= ARRAY_SIZE(formats))) ||
        !width || !height || width > 2048 || height > 1200 ||
        (code >= 22 && width % 2)) {
        return false;
    }
    enum AVPixelFormat format = formats[code];
    if (code == 24 || code == 28 || code == 29) {
        rows[1] = rows[2] = (height + 1) / 2;
    }
    if (av_image_fill_linesizes(bytes, format, width) < 0) {
        return false;
    }
    for (unsigned i = 0; i < ARRAY_SIZE(bases) && bytes[i]; i++) {
        if (!camera_ram_plane(bases[i], strides[i], bytes[i], rows[i])) {
            return false;
        }
    }
    AVFrame *out = camera->output;
    if (!out || out->width != width || out->height != height ||
        out->format != format) {
        camera->output_valid = false;
        av_frame_free(&camera->output);
        out = camera->output = av_frame_alloc();
        if (!out) {
            return false;
        }
        out->width = width;
        out->height = height;
        out->format = format;
        if (av_frame_get_buffer(out, 32) < 0) {
            av_frame_free(&camera->output);
            return false;
        }
    }
    if (!camera_render(camera, out, code)) {
        return false;
    }
    for (unsigned i = 0; i < ARRAY_SIZE(bases) && bytes[i]; i++) {
        if (!camera_write_plane(bases[i], strides[i], bytes[i], rows[i],
                                out->data[i], out->linesize[i])) {
            return false;
        }
    }
    return true;
}
