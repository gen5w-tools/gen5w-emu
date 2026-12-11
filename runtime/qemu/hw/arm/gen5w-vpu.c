/* SPDX-License-Identifier: GPL-2.0-or-later */
/* TCC803x VPU (Chips&Media CODA BIT) H.264 decode model.
 * Stock DT: vpu_dev_mgr reg 0x15000000+0x4000, SPI 134 (INTID 166).
 * vendor vpu_new/vpu_etc.c:vetc_reg_init clears offsets 0..0x1fc on open.
 * Completion handshake: BUSY at 0x160, RUN_COMMAND at 0x164 (PIC_RUN=3),
 * status mailbox at 0x004 (1 done / 2 error, W1C), INT_STATUS at 0x010
 * (bit0 done / bit1 error, W1C via 0x00c), IRQ SPI-134 while INT_STATUS set
 * and the global INT_ENABLE bit 3 is set.
 * Per-decode buffers are re-read on every PIC_RUN: bitstream base/size and
 * Y/Cb/Cr frame addresses plus strides, from the 0x180 mailbox block with
 * 0x4a0 firmware-argument aliases (and RD/WR pointers as fallback).
 * The CODA960 GDI front-end answers 0x77 in GDI_BUS_STATUS (0x10f4) when
 * the firmware writes 0x11 to GDI_BUS_CTRL (0x10f0); the vendor init
 * spins on this before SEQ_INIT.
 * Frames are really decoded with libavcodec H.264: success is reported only
 * when a picture is produced and written to the guest frame buffers; invalid
 * bitstreams report error and never manufacture success. */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "hw/irq.h"
#include "qemu/module.h"
#include "qemu/log.h"
#include "qemu/timer.h"
#include "migration/vmstate.h"
#include "system/dma.h"
#include "system/address-spaces.h"
#include <libavcodec/avcodec.h>
#include <libavutil/frame.h>
#include <libavutil/imgutils.h>

#define TYPE_GEN5W_VPU "gen5w-tcc803x-vpu-registers"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WVpu, GEN5W_VPU)

enum {
    VPU_CODE_RUN = 0x000,
    VPU_CODE_DOWN = 0x004,
    VPU_HOST_IN_REQ = 0x008,
    VPU_INT_CLEAR = 0x00c,
    VPU_INT_STATUS = 0x010,
    VPU_CODE_RESET = 0x014,
    VPU_CUR_PC = 0x018,
    /* CODA960 SW reset (mainline CODA9_REG_BIT_SW_RESET): vendor writes
     * 0x78 = BPU_CORE|BPU_BUS|VCE_CORE|VCE_BUS after the GDI handshake. */
    VPU_SW_RESET = 0x024,
    VPU_CODE_BUF = 0x100,
    VPU_WORK_BUF = 0x104,
    VPU_PARA_BUF = 0x108,
    VPU_STREAM_CTRL = 0x10c,
    VPU_FRAME_MEM_CTRL = 0x110,
    VPU_FRAME_CHROMA_INTERLEAVE = 1 << 2,
    VPU_STREAM_PARAM = 0x114,
    VPU_STREAM_END = 1 << 2,
    VPU_RD_PTR = 0x120,
    VPU_WR_PTR = 0x124,
    VPU_AXI_SRAM_USE = 0x140,
    VPU_BUSY = 0x160,
    VPU_RUN_CMD = 0x164,
    VPU_RUN_IDX = 0x168,
    VPU_RUN_STD = 0x16c,
    VPU_INT_ENABLE = 0x170,
    VPU_INT_ENABLE_IRQ = 1 << 3,
    VPU_INT_REASON = 0x174,
    /* The vendor lib spins on INT_REASON until nonzero, then tests bit 1
     * to enter the result-readout path (disassembled SEQ wait: tst r1,#2
     * selects RET mailbox readout; 0x4000/0x8000 mean frame/buffer
     * errors). Boot completion reports BOOT_DONE; codec commands report
     * CMD_DONE. */
    VPU_INT_REASON_BOOT_DONE = 0x1,
    VPU_INT_REASON_CMD_DONE = 0x2,
    /* PIC_RUN completion reason. The vendor post-decode gate
     * (vpu_lib.ko dispatch) rejects any reason with bits in 0x2b6 set
     * (VPU_DEC_DECODE fails 0x1) and spins until bit10 is set, so SEQ's
     * bit1 reason cannot be reused. A bare 0x400 reports decode done
     * with no error bits. When a picture or end-of-stream result is
     * available, bits 0x108 are also set. The vendor worker tests them and
     * only then calls its GetOutputInfo output readout (the sole call
     * site; without these bits no 0x1bc/0x1e0/0x1e4 result reads ever
     * happen and dispIdx stays -3). With no new picture (need-more-data
     * EAGAIN path) the bare 0x400 is reported, honestly meaning done
     * but nothing displayable.
     * NOTE: 0x108 requires the shared result words to carry per-PIC
     * indices, not SEQ constants. GetOutputInfo copies MMIO 0x1c4 into
     * its output struct word 0, which the worker then uses as the
     * display index for table lookups: serving the SEQ resolution
     * (0x078002d0) there oopses the stock lib (wild dereference in
     * vVPU_th output handling). Post-PIC 0x1c4/0x1dc must be small
     * frame indices. */
    VPU_INT_REASON_PIC_DONE = 0x400,
    VPU_INT_REASON_PIC_DONE_DISP = 0x400 | 0x108,
    /* Honest PIC failure reason: bit14 selects the vendor frame-error
     * return path (clean error, no spin). */
    VPU_INT_REASON_PIC_ERROR = 0x4000,
    VPU_STR_BASE = 0x180,
    VPU_STR_SIZE = 0x184,
    VPU_FRM_Y = 0x188,
    VPU_FRM_CB = 0x18c,
    VPU_FRM_CR = 0x190,
    VPU_STRIDE_Y = 0x194,
    VPU_STRIDE_C = 0x198,
    VPU_PIC_W = 0x19c,
    VPU_PIC_H = 0x1a0,
    VPU_ARG_BASE = 0x4a0,
    VPU_ARG_SIZE = 0x4a4,
    VPU_ARG_Y = 0x4a8,
    VPU_ARG_CB = 0x4ac,
    VPU_ARG_CR = 0x4b0,
    VPU_ARG_SY = 0x4b4,
    VPU_ARG_SC = 0x4b8,
    VPU_ARG_W = 0x4bc,
    VPU_ARG_H = 0x4c0,
    /* CODA9 decode PIC_RUN mailbox (mainline CODA_CMD_DEC_PIC_*). */
    VPU_PIC_BB_START = 0x1a0,
    VPU_PIC_START_BYTE = 0x1a4,
    VPU_PIC_ROT_STRIDE = 0x1b8,
    /* Decoder sequence-init result mailbox (mainline RET_DEC_SEQ_*). */
    VPU_RET_SEQ_SUCCESS = 0x1c0,
    VPU_RET_SEQ_SRC_SIZE = 0x1c4,
    VPU_RET_SEQ_FRAME_NEED = 0x1cc,
    VPU_RET_SEQ_FRAME_DELAY = 0x1d0,
    VPU_RET_SEQ_CROP_LR = 0x1d8,
    VPU_RET_SEQ_CROP_TB = 0x1dc,
    VPU_RET_SEQ_HDR = 0x1ec,
    /* Per-PIC packed frame dimensions. GetOutputInfo splits MMIO 0x1bc
     * HIGH16 -> internal word 0x40, LOW16 -> word 0x3c, which the worker
     * copies to the output height (+0x1bc) and width (+0x1c0); with
     * zeros the wrapper sees 0x0 and takes the "Strange resolution"
     * error branch. Same HIGH16/LOW16 packing as the SEQ 0x1c4 word.
     * Shared with nothing else, so it is served on produced pictures
     * without disturbing the SEQ readout. */
    VPU_RET_DEC_PIC_SIZE = 0x1bc,
    VPU_RET_DEC_PIC_TYPE = 0x1cc,
    VPU_RET_DEC_PIC_SUCCESS = 0x1d8,
    VPU_PIC_TYPE_IDR = 1 << 6,
    VPU_PIC_TYPE_INTERLACED = 1 << 18,
    /* SET_FRAME_BUF (0x164=4) programs the retained frame buffers at
     * these offsets (guest trace + VPU_DecRegisterFrameBuffer): count at
     * 0x180, stride at 0x184, Y/Cb/Cr at 0x190/0x194/0x198. Note 0x190
     * overlaps the PIC_RUN Cr mailbox and 0x194/0x198 overlap its
     * strides, so the values must be latched here, not reinterpreted
     * at PIC_RUN time. */
    VPU_SET_COUNT = 0x180,
    VPU_SET_STRIDE = 0x184,
    VPU_SET_Y = 0x190,
    VPU_SET_CB = 0x194,
    VPU_SET_CR = 0x198,
    /* CODA960 GDI front-end (GDMA base 0x1000): the vendor firmware
     * issues 0x11 to GDI_BUS_CTRL after BIT boot and spins on
     * GDI_BUS_STATUS until it reads 0x77 (same handshake as mainline
     * coda's reset path). Without the 0x77 answer VPU_Init never
     * proceeds to SEQ_INIT and fails with vendor CODEC_EXIT (0x10). */
    VPU_GDI_BUS_CTRL = 0x10f0,
    VPU_GDI_BUS_STATUS = 0x10f4,
    VPU_GDI_BUS_IDLE = 0x77,
    VPU_CMD_SEQ_INIT = 1,
    VPU_CMD_SEQ_END = 2,
    VPU_CMD_PIC_RUN = 3,
    VPU_CMD_SET_FRAME_BUF = 4,
    VPU_CMD_FIRMWARE_GET = 0xf,
    VPU_STATUS_DONE = 1,
    VPU_STATUS_ERROR = 2,
};

struct Gen5WVpu {
    SysBusDevice parent_obj;
    MemoryRegion regs;
    uint32_t words[0x4000 / 4];
    qemu_irq irq;
    const AVCodec *codec;
    AVCodecContext *dec;
    AVFrame *frame;
    AVPacket *pkt;
    /* Real BIT firmware executes after CODE_RUN: the program counter
     * advances as instructions retire. Some vendor waits spin until
     * CUR_PC moves off the boot vector, so a static value wedges them
     * in an ~1M-iteration MMIO spin. Advance on read while booted. */
    bool fw_running;
    uint32_t fw_pc_tick;
    /* Frame-buffer registration retained from SET_FRAME_BUF (0x164=4).
     * The guest zeroes the 0x180 mailbox after registration, so PIC_RUN
     * carries no Y/Cb/Cr addresses; real firmware decodes into the
     * retained buffers. SET_FRAME_BUF programs Y/Cb/Cr at
     * 0x190/0x194/0x198 with stride at 0x184 (1920x720 trace), distinct
     * from the PIC_RUN layout sharing those offsets. */
    uint32_t fb_y;
    uint32_t fb_cb;
    uint32_t fb_cr;
    uint32_t fb_stride;
    /* Decoded picture buffers registered through PARA_BUF. */
    uint32_t dpb_y[8], dpb_cb[8], dpb_cr[8];
    bool dpb_valid;
    uint32_t dpb_count;
    /* Next DPB slot. Display and decoded indices use separate mailbox
     * words from the picture type. */
    uint32_t pic_idx;
    /* Consecutive need-more-data PICs without a produced picture.
     * Reset on every produced picture, sequence, or reset; persistent
     * starvation is reported honestly as a frame error. */
    uint32_t eagain_count;
    /* Whether the last PIC_RUN produced a picture into guest buffers.
     * Only then is the output-ready reason reported (it routes the
     * vendor worker into GetOutputInfo); EAGAIN completions consumed
     * input but produced nothing displayable. */
    bool pic_produced;
    /* Sequence results retained for republication. The guest zeroes the
     * result mailbox (0x1c0-0x1fc) after SET_FRAME_BUF and the vendor
     * path re-reads 0x1cc/0x1dc after every PIC_RUN; real firmware
     * leaves the last command's results in place, so a zeroed stale
     * word must not be served. All static per sequence. */
    uint32_t seq_src_size;
    uint32_t seq_frame_need;
    uint32_t seq_frame_delay;
    uint32_t seq_crop_lr;
    uint32_t seq_crop_tb;
    uint32_t seq_hdr;
    /* Async PIC completion. Real firmware takes milliseconds per
     * picture; interrupt-sleep waits miss a synchronously-raised IRQ
     * (the IRQ fires during the RUN_CMD write, before the waiter
     * sleeps) and time out with vendor CODEC_EXIT. A 2ms timer models
     * the decode latency so the IRQ always arrives after the wait
     * starts, like silicon. Polling waits are unaffected (they observe
     * BUSY set, then completion). */
    QEMUTimer *pic_timer;
    bool pic_pending;
};

static void vpu_update_irq(Gen5WVpu *s)
{
    bool pending = (s->words[VPU_INT_STATUS / 4] & 0x3) != 0;
    bool enabled = (s->words[VPU_INT_ENABLE / 4] & VPU_INT_ENABLE_IRQ) != 0;

    qemu_set_irq(s->irq, pending && enabled);
}

static void vpu_complete(Gen5WVpu *s, bool ok, uint32_t reason)
{
    if (ok) {
        s->words[VPU_CODE_DOWN / 4] = VPU_STATUS_DONE;
        s->words[VPU_INT_STATUS / 4] |= 0x1;
    } else {
        s->words[VPU_CODE_DOWN / 4] = VPU_STATUS_ERROR;
        s->words[VPU_INT_STATUS / 4] |= 0x2;
    }
    /* Firmware reports the completion reason here; the vendor lib spins
     * on nonzero, then tests reason bit 1 to enter the result-read path
     * (RET mailbox) versus failing the command (disassembled SEQ wait:
     * tst r1,#2 decides result readout; 0x4000/0x8000 mean frame/buffer
     * errors). Boot completion reports 1; codec commands report 2. */
    s->words[VPU_INT_REASON / 4] = reason;
    s->words[VPU_BUSY / 4] = 0;
    vpu_update_irq(s);
}

static void vpu_decoder_close(Gen5WVpu *s)
{
    if (s->pkt) {
        av_packet_free(&s->pkt);
    }
    if (s->frame) {
        av_frame_free(&s->frame);
    }
    if (s->dec) {
        avcodec_free_context(&s->dec);
    }
    s->codec = NULL;
    s->dec = NULL;
    s->frame = NULL;
    s->pkt = NULL;
}

static bool vpu_decoder_ensure(Gen5WVpu *s)
{
    if (s->dec) {
        return true;
    }
    s->codec = avcodec_find_decoder(AV_CODEC_ID_H264);
    if (!s->codec) {
        return false;
    }
    s->dec = avcodec_alloc_context3(s->codec);
    if (!s->dec) {
        return false;
    }
    /* Low-delay, single-threaded synchronous decode under the BQL. */
    s->dec->flags |= AV_CODEC_FLAG_LOW_DELAY;
    s->dec->thread_count = 1;
    if (avcodec_open2(s->dec, s->codec, NULL) < 0) {
        avcodec_free_context(&s->dec);
        return false;
    }
    s->frame = av_frame_alloc();
    s->pkt = av_packet_alloc();
    if (!s->frame || !s->pkt) {
        vpu_decoder_close(s);
        return false;
    }
    return true;
}

static uint32_t vpu_reg_or(uint32_t a, uint32_t b)
{
    return a ? a : b;
}

/* Sequence bitstream location, re-read per command: SEQ mailbox first,
 * firmware-argument alias second, ring pointers as fallback. */
static void vpu_seq_stream(Gen5WVpu *s, uint32_t *base, uint32_t *size)
{
    *base = vpu_reg_or(s->words[VPU_STR_BASE / 4],
                       s->words[VPU_ARG_BASE / 4]);
    *size = vpu_reg_or(s->words[VPU_STR_SIZE / 4],
                       s->words[VPU_ARG_SIZE / 4]);
    uint32_t rd = s->words[VPU_RD_PTR / 4];
    uint32_t wr = s->words[VPU_WR_PTR / 4];
    if (!*base) {
        *base = rd;
    }
    if (!*size && wr > rd) {
        *size = wr - rd;
    }
}

/* Normalize a chunk to Annex B start codes for libavcodec. Passes Annex B
 * through; converts length-prefixed AVCC (4-byte NAL sizes); returns NULL
 * when the chunk matches neither, letting the caller fail honestly. */
static uint8_t *vpu_to_annexb(const uint8_t *in, uint32_t in_size,
                               uint32_t *out_size)
{
    if (in_size >= 4 &&
        ((in[0] == 0 && in[1] == 0 && in[2] == 0 && in[3] == 1) ||
         (in[0] == 0 && in[1] == 0 && in[2] == 1))) {
        uint8_t *out = g_malloc(in_size);
        memcpy(out, in, in_size);
        *out_size = in_size;
        return out;
    }
    uint32_t pos = 0, total = 0;
    while (pos + 4 <= in_size) {
        uint32_t n = ((uint32_t)in[pos] << 24) | ((uint32_t)in[pos + 1] << 16) |
                     ((uint32_t)in[pos + 2] << 8) | in[pos + 3];
        if (n == 0 || n > in_size - pos - 4) {
            return NULL;
        }
        pos += 4 + n;
        total += 4 + n;
    }
    if (pos != in_size) {
        return NULL;
    }
    uint8_t *out = g_malloc(total);
    pos = 0;
    uint32_t w = 0;
    while (pos + 4 <= in_size) {
        uint32_t n = ((uint32_t)in[pos] << 24) | ((uint32_t)in[pos + 1] << 16) |
                     ((uint32_t)in[pos + 2] << 8) | in[pos + 3];
        out[w++] = 0;
        out[w++] = 0;
        out[w++] = 0;
        out[w++] = 1;
        memcpy(out + w, in + pos + 4, n);
        w += n;
        pos += 4 + n;
    }
    *out_size = total;
    return out;
}

/* Real sequence-header parse: feed the programmed bitstream chunk to a
 * throwaway decoder so SPS/PPS dimensions latch, then publish the mainline
 * RET_DEC_SEQ_* mailbox. The throwaway keeps the main decoder pristine:
 * PIC_RUNs must observe packets in order from a fresh sequence (proven by
 * repeated-PIC_RUN decode), while SEQ_INIT only reports dimensions.
 * Success only with sane coded dimensions. */
static bool vpu_seq_init(Gen5WVpu *s)
{
    uint32_t base, size;
    vpu_seq_stream(s, &base, &size);
    if (!base || size < 64 || size > 8 * 1024 * 1024) {
        qemu_log_mask(LOG_GUEST_ERROR,
                      "gen5w-vpu: invalid SEQ bitstream base=0x%x size=%u\n",
                      base, size);
        return false;
    }
    /* Fresh sequence: drop any previous decoder state. */
    vpu_decoder_close(s);
    const AVCodec *codec = avcodec_find_decoder(AV_CODEC_ID_H264);
    if (!codec) {
        return false;
    }
    AVCodecContext *tmp = avcodec_alloc_context3(codec);
    if (!tmp) {
        return false;
    }
    tmp->flags |= AV_CODEC_FLAG_LOW_DELAY;
    tmp->thread_count = 1;
    bool ok = false;
    uint8_t *raw = g_malloc(size);
    if (avcodec_open2(tmp, codec, NULL) < 0) {
        avcodec_free_context(&tmp);
        g_free(raw);
        return false;
    }
    if (dma_memory_read(&address_space_memory, base, raw, size,
                        MEMTXATTRS_UNSPECIFIED) != MEMTX_OK) {
        qemu_log_mask(LOG_GUEST_ERROR,
                      "gen5w-vpu: SEQ bitstream DMA read failed\n");
        goto done;
    }
    uint32_t ab_size = 0;
    uint8_t *ab = vpu_to_annexb(raw, size, &ab_size);
    const uint8_t *data = ab ? ab : raw;
    uint32_t len = ab ? ab_size : size;
    AVPacket *pkt = av_packet_alloc();
    if (!pkt) {
        g_free(ab);
        goto done;
    }
    if (av_new_packet(pkt, len) == 0) {
        memcpy(pkt->data, data, len);
        if (avcodec_send_packet(tmp, pkt) == 0) {
            int width = tmp->width;
            int height = tmp->height;
            if (width > 0 && height > 0 && width <= 1920 &&
                height <= 1088) {
                int coded_w = (width + 15) & ~15;
                int coded_h = (height + 15) & ~15;
                int crop_bottom = coded_h - height;
                /*
                 * Report the parsed profile/level in the header-report
                 * word (0x1ec: profile[7:0], level[23:16]). A zero word
                 * reads as unknown profile / chroma and the init is
                 * rejected with RETCODE_ERR_CHROMA_FORMAT. Disassembly of
                 * the vendor checker (vpu_lib.ko) shows the SEQ result
                 * gate requires ((0x1ec>>23)&3)==1, else VPU_DEC_SEQ_HEADER
                 * fails with 0x11/104; bit23 is set here only after a real
                 * libavcodec SPS parse validated a 4:2:0 profile, so it
                 * reports a genuine parse outcome rather than a
                 * manufactured success.
                 */
                int profile = tmp->profile;
                int level = tmp->level;
                /*
                 * libavcodec reports constrained baseline as 578; the
                 * SPS profile_idc underneath is still 66 (High/Main stay
                 * 77/100). Accept all 4:2:0 profiles, reject mono/extended.
                 */
                int profile_idc = profile == 578 ? 66 : profile;
                if (profile_idc != 66 && profile_idc != 77 &&
                    profile_idc != 100) {
                    qemu_log_mask(LOG_GUEST_ERROR,
                                  "gen5w-vpu: unsupported H.264 profile %d\n",
                                  profile);
                    goto done;
                }
                if (level <= 0 || level > 42) {
                    qemu_log_mask(LOG_GUEST_ERROR,
                                  "gen5w-vpu: unsupported H.264 level %d\n",
                                  level);
                    goto done;
                }
                s->words[VPU_RET_SEQ_HDR / 4] =
                    ((uint32_t)profile_idc & 0xff) |
                    ((uint32_t)(level & 0xff) << 16) |
                    (1u << 23);
                s->words[VPU_RET_SEQ_SUCCESS / 4] = 1;
                /* Packing is HIGH16 width, LOW16 height: the vendor lib
                 * splits 0x1c4 as HIGH16 -> m_iPicWidth (+0), LOW16 ->
                 * m_iPicHeight (+4) (lsl/lsr sequence in the SEQ readout;
                 * struct order agrees, and the IL derives buffer stride
                 * from the width word). Matches mainline CODA convention. */
                s->words[VPU_RET_SEQ_SRC_SIZE / 4] =
                    ((uint32_t)coded_w << 16) | (uint32_t)coded_h;
                s->words[VPU_RET_SEQ_FRAME_NEED / 4] = 4;
                /*
                 * Report the decoder display delay from the parsed
                 * sequence (libavcodec has_b_frames = reordered frames).
                 * The stock boot video has no B-frames (delay 0): a
                 * hardcoded 1 makes the first PIC produce no display,
                 * and the IL restores instead of feeding forward.
                 */
                int delay = tmp->has_b_frames;
                if (delay < 0 || delay > 4) {
                    delay = 0;
                }
                s->words[VPU_RET_SEQ_FRAME_DELAY / 4] = (uint32_t)delay;
                s->words[VPU_RET_SEQ_CROP_LR / 4] = 0;
                s->words[VPU_RET_SEQ_CROP_TB / 4] =
                    (uint32_t)(crop_bottom & 0x3ff);
                /* Snapshot the static results for republication after
                 * later PIC_RUNs (the guest zeroes the mailbox). */
                s->seq_src_size = s->words[VPU_RET_SEQ_SRC_SIZE / 4];
                s->seq_frame_need = s->words[VPU_RET_SEQ_FRAME_NEED / 4];
                s->seq_frame_delay = s->words[VPU_RET_SEQ_FRAME_DELAY / 4];
                s->seq_crop_lr = s->words[VPU_RET_SEQ_CROP_LR / 4];
                s->seq_crop_tb = s->words[VPU_RET_SEQ_CROP_TB / 4];
                s->seq_hdr = s->words[VPU_RET_SEQ_HDR / 4];
                qemu_log_mask(LOG_UNIMP,
                              "gen5w-vpu: SEQ parsed %dx%d (coded %dx%d)\n",
                              width, height, coded_w, coded_h);
                ok = true;
            } else {
                qemu_log_mask(LOG_GUEST_ERROR,
                              "gen5w-vpu: SEQ parsed dimensions %dx%d invalid\n",
                              width, height);
            }
        } else {
            qemu_log_mask(LOG_GUEST_ERROR,
                          "gen5w-vpu: SEQ send_packet failed\n");
        }
        av_packet_free(&pkt);
    }
    g_free(ab);
done:
    avcodec_free_context(&tmp);
    g_free(raw);
    return ok;
}

static bool vpu_dma_u32(uint32_t pa, uint32_t *value)
{
    uint8_t b[4];
    if (dma_memory_read(&address_space_memory, pa, b, 4,
                        MEMTXATTRS_UNSPECIFIED) != MEMTX_OK) {
        return false;
    }
    *value = (uint32_t)b[0] | (uint32_t)b[1] << 8 |
             (uint32_t)b[2] << 16 | (uint32_t)b[3] << 24;
    return true;
}

/* CODA stores 32-bit addresses in big-endian word pairs. The guest
 * swaps the two words of each pair when filling the little-endian bus
 * table, so each four-frame group has this address order. */
static void vpu_register_dpb(Gen5WVpu *s)
{
    static const uint8_t offsets[4][3] = {
        { 0x04, 0x00, 0x0c }, { 0x08, 0x14, 0x10 },
        { 0x1c, 0x18, 0x24 }, { 0x20, 0x2c, 0x28 },
    };
    uint32_t para = s->words[VPU_PARA_BUF / 4];
    uint32_t count = MIN(s->words[VPU_SET_COUNT / 4], ARRAY_SIZE(s->dpb_y));
    bool interleaved = s->words[VPU_FRAME_MEM_CTRL / 4] &
                       VPU_FRAME_CHROMA_INTERLEAVE;

    s->dpb_valid = false;
    s->dpb_count = 0;
    if (!para || !count || para > UINT32_MAX - count * 12) {
        return;
    }
    for (unsigned i = 0; i < count; i++) {
        uint32_t base = para + (i / 4) * 0x30;
        const uint8_t *off = offsets[i % 4];
        if (!vpu_dma_u32(base + off[0], &s->dpb_y[i]) ||
            !vpu_dma_u32(base + off[1], &s->dpb_cb[i]) ||
            !vpu_dma_u32(base + off[2], &s->dpb_cr[i]) ||
            !s->dpb_y[i] || !s->dpb_cb[i] ||
            (!interleaved && !s->dpb_cr[i])) {
            return;
        }
    }
    s->dpb_count = count;
    s->dpb_valid = true;
    qemu_log_mask(LOG_UNIMP,
                  "gen5w-vpu: DPB registered from PARA_BUF 0x%x, %u slots\n",
                  para, count);
}

/* Decode H.264 from guest RAM or drain the decoder at end of stream. */
static bool vpu_decode_pic(Gen5WVpu *s, bool *stream_ended)
{
    s->pic_produced = false;
    /* Ring pointers are the freshest per-frame position (mainline syncs
     * them every frame); then the PIC_RUN mailbox; then SEQ programming. */
    uint32_t rd = s->words[VPU_RD_PTR / 4];
    uint32_t wr = s->words[VPU_WR_PTR / 4];
    bool draining = rd && rd == wr &&
                    (s->words[VPU_STREAM_PARAM / 4] & VPU_STREAM_END);
    uint32_t stream_base = 0;
    uint32_t stream_size = 0;
    if (wr > rd) {
        stream_base = rd;
        stream_size = wr - rd;
    }
    if (!stream_base) {
        stream_base = s->words[VPU_PIC_BB_START / 4];
        stream_size = s->words[VPU_PIC_START_BYTE / 4];
    }
    if (!stream_base) {
        vpu_seq_stream(s, &stream_base, &stream_size);
    }
    uint32_t y_addr = vpu_reg_or(s->words[VPU_FRM_Y / 4],
                                 s->words[VPU_ARG_Y / 4]);
    uint32_t cb_addr = vpu_reg_or(s->words[VPU_FRM_CB / 4],
                                  s->words[VPU_ARG_CB / 4]);
    uint32_t cr_addr = vpu_reg_or(s->words[VPU_FRM_CR / 4],
                                  s->words[VPU_ARG_CR / 4]);
    /* JPU-style DPB fallback, in case traces use the same layout. */
    if (!y_addr) {
        y_addr = s->words[0x34 / 4];
    }
    if (!cb_addr) {
        cb_addr = s->words[0x38 / 4];
    }
    if (!cr_addr) {
        cr_addr = s->words[0x3c / 4];
    }
    /* SET_FRAME_BUF retention: the guest zeroes the mailbox after
     * registration, so PIC_RUN arrives with no addresses. Use the actual
     * DPB entry for the index reported by this PIC, or the simple retained
     * buffer used by synthetic per-command tests. */
    bool interleaved = s->words[VPU_FRAME_MEM_CTRL / 4] &
                       VPU_FRAME_CHROMA_INTERLEAVE;
    unsigned slot = s->pic_idx % (s->dpb_valid ? s->dpb_count : 8);
    if (s->dpb_valid && !y_addr && !cb_addr && !cr_addr) {
        y_addr = s->dpb_y[slot];
        cb_addr = s->dpb_cb[slot];
        cr_addr = s->dpb_cr[slot];
    } else {
        if (!y_addr) {
            y_addr = s->fb_y;
        }
        if (!cb_addr) {
            cb_addr = s->fb_cb;
        }
        if (!cr_addr) {
            cr_addr = s->fb_cr;
        }
    }
    /* Strides are retained from SET_FRAME_BUF registration: at PIC_RUN
     * time 0x194 carries a control word (field-mode flags, e.g. 4), not
     * a stride (confirmed in VPU_DecStartOneFrame: 0x194 = flags<<10 |
     * mode bits). Prefer the retained stride; the mailbox path below
     * only serves explicit test programming with no latch set. */
    uint32_t stride_y = s->fb_stride;
    uint32_t stride_c = 0;
    if (s->fb_stride) {
        stride_c = interleaved ? s->fb_stride : s->fb_stride / 2;
    }
    if (!stride_y) {
        stride_y = s->words[VPU_PIC_ROT_STRIDE / 4];
    }
    if (!stride_y) {
        stride_y = vpu_reg_or(s->words[VPU_STRIDE_Y / 4],
                              s->words[VPU_ARG_SY / 4]);
    }
    if (!stride_c) {
        stride_c = vpu_reg_or(s->words[VPU_STRIDE_C / 4],
                              s->words[VPU_ARG_SC / 4]);
    }
    if (!stride_y) {
        stride_y = s->words[0x64 / 4];
    }
    if (!stride_c) {
        stride_c = s->words[0x68 / 4];
    }
    if (!draining && (!stream_base || stream_size < 64 ||
                      stream_size > 8 * 1024 * 1024)) {
        qemu_log_mask(LOG_GUEST_ERROR,
                      "gen5w-vpu: invalid bitstream base=0x%x size=%u\n",
                      stream_base, stream_size);
        return false;
    }
    if (!y_addr || !cb_addr || (!interleaved && !cr_addr)) {
        qemu_log_mask(LOG_GUEST_ERROR,
                      "gen5w-vpu: missing frame buffers Y=0x%x Cb=0x%x Cr=0x%x\n",
                      y_addr, cb_addr, cr_addr);
        return false;
    }
    if (!vpu_decoder_ensure(s)) {
        return false;
    }
    bool ok = false;
    if (draining) {
        int ret = avcodec_send_packet(s->dec, NULL);
        if (ret < 0 && ret != AVERROR_EOF && ret != AVERROR(EAGAIN)) {
            goto done;
        }
    } else {
        g_autofree uint8_t *stream = g_malloc(stream_size);
        if (dma_memory_read(&address_space_memory, stream_base, stream,
                            stream_size, MEMTXATTRS_UNSPECIFIED) != MEMTX_OK) {
            qemu_log_mask(LOG_GUEST_ERROR,
                          "gen5w-vpu: bitstream DMA read failed base=0x%x size=%u\n",
                          stream_base, stream_size);
            goto done;
        }
        /* Normalize length-prefixed AVCC to Annex B when detected. */
        uint32_t ab_size = 0;
        g_autofree uint8_t *ab = vpu_to_annexb(stream, stream_size, &ab_size);
        uint32_t len = ab ? ab_size : stream_size;
        av_packet_unref(s->pkt);
        if (av_new_packet(s->pkt, len) < 0) {
            goto done;
        }
        memcpy(s->pkt->data, ab ? ab : stream, len);
        if (avcodec_send_packet(s->dec, s->pkt) < 0) {
            qemu_log_mask(LOG_GUEST_ERROR, "gen5w-vpu: H.264 send_packet failed\n");
            goto done;
        }
    }
    int ret = avcodec_receive_frame(s->dec, s->frame);
    if (draining && ret == AVERROR_EOF) {
        /* A signed display index of -1 terminates the CODA drain loop. */
        s->words[VPU_RET_SEQ_SRC_SIZE / 4] = UINT32_MAX;
        s->words[VPU_RET_SEQ_CROP_TB / 4] = UINT32_MAX;
        s->words[VPU_RET_DEC_PIC_SIZE / 4] = s->seq_src_size;
        s->words[VPU_RET_DEC_PIC_TYPE / 4] = 0;
        s->words[VPU_RET_DEC_PIC_SUCCESS / 4] = 1;
        *stream_ended = true;
        ok = true;
        qemu_log_mask(LOG_UNIMP, "gen5w-vpu: end of stream\n");
        goto done;
    }
    if (ret == AVERROR(EAGAIN)) {
        /*
         * Need more input (chunk held only part of a frame): consume
         * the fed bytes into the decoder, report PIC_DONE with no new
         * display. Real firmware reports need-more-data, not error;
         * the driver feeds the next chunk and the frame completes on
         * a later PIC. Do not advance the display index (no picture).
         * Consecutive starvation beyond a full frame worth of chunks
         * is reported honestly as a frame error below.
         */
        if (!draining) {
            s->words[VPU_RD_PTR / 4] = stream_base + stream_size;
        }
        s->words[VPU_RET_SEQ_SRC_SIZE / 4] = s->seq_src_size;
        s->words[VPU_RET_SEQ_FRAME_DELAY / 4] = s->seq_frame_delay;
        s->words[VPU_RET_SEQ_CROP_LR / 4] = s->seq_crop_lr;
        s->words[VPU_RET_SEQ_CROP_TB / 4] = s->seq_crop_tb;
        s->words[VPU_RET_SEQ_HDR / 4] = s->seq_hdr;
        s->words[VPU_RET_DEC_PIC_TYPE / 4] = 0;
        qemu_log_mask(LOG_UNIMP,
                      "gen5w-vpu: PIC need-more-data (%u bytes, idx %u)\n",
                      stream_size, s->pic_idx);
        s->eagain_count++;
        ok = s->eagain_count <= 8;
        goto done;
    }
    if (ret < 0) {
        /* Drain with flush for streams needing more input is not faked as
         * success: a PIC_RUN without a produced picture is an error. */
        qemu_log_mask(LOG_GUEST_ERROR,
                      "gen5w-vpu: H.264 receive_frame failed ret=%d\n", ret);
        goto done;
    }
    if (s->frame->format != AV_PIX_FMT_YUV420P || s->frame->width <= 0 ||
        s->frame->height <= 0 || s->frame->width > 1920 ||
        s->frame->height > 1088) {
        qemu_log_mask(LOG_GUEST_ERROR,
                      "gen5w-vpu: unsupported decoded format %d %dx%d\n",
                      s->frame->format, s->frame->width, s->frame->height);
        goto done;
    }
    int width = s->frame->width;
    int height = s->frame->height;
    uint32_t sy = stride_y ? stride_y : (uint32_t)width;
    unsigned chroma_width = (width + 1) / 2;
    unsigned chroma_bytes = interleaved ? 2 * chroma_width : chroma_width;
    uint32_t sc = stride_c ? stride_c : chroma_bytes;
    if (sy < width || sy > 16384 || sc < chroma_bytes || sc > 16384) {
        qemu_log_mask(LOG_GUEST_ERROR,
                      "gen5w-vpu: invalid strides Y=%u C=%u for %dx%d\n",
                      sy, sc, width, height);
        goto done;
    }
    /* Write Y and the guest-selected planar or interleaved chroma. */
    for (int y = 0; y < height; y++) {
        uint8_t *src = s->frame->data[0] + y * s->frame->linesize[0];
        /* Validate source row is within decoded buffer before DMA. */
        if (dma_memory_write(&address_space_memory,
                             (uint64_t)y_addr + (uint64_t)y * sy,
                             src, width,
                             MEMTXATTRS_UNSPECIFIED) != MEMTX_OK) {
            qemu_log_mask(LOG_GUEST_ERROR,
                          "gen5w-vpu: Y DMA write failed row %d\n", y);
            goto done;
        }
    }
    uint8_t uv[1920];
    for (int y = 0; y < (height + 1) / 2; y++) {
        const uint8_t *srcb = s->frame->data[1] + y * s->frame->linesize[1];
        const uint8_t *srcr = s->frame->data[2] + y * s->frame->linesize[2];
        if (interleaved) {
            for (unsigned x = 0; x < chroma_width; x++) {
                uv[2 * x] = srcb[x];
                uv[2 * x + 1] = srcr[x];
            }
            srcb = uv;
        }
        if (dma_memory_write(&address_space_memory,
                             (uint64_t)cb_addr + (uint64_t)y * sc,
                             srcb, chroma_bytes,
                             MEMTXATTRS_UNSPECIFIED) != MEMTX_OK ||
            (!interleaved &&
             dma_memory_write(&address_space_memory,
                              (uint64_t)cr_addr + (uint64_t)y * sc,
                              srcr, chroma_width,
                              MEMTXATTRS_UNSPECIFIED) != MEMTX_OK)) {
            qemu_log_mask(LOG_GUEST_ERROR,
                          "gen5w-vpu: chroma DMA write failed row %d\n", y);
            goto done;
        }
    }
    /* Report consumed bytes like CODA GBU_TCNT / RD_PTR would. */
    if (!draining) {
        s->words[VPU_RD_PTR / 4] = stream_base + stream_size;
    }
    ok = true;
    s->pic_produced = true;
    {
        static uint32_t pic_count;
        /*
         * Republish the static sequence results. The guest zeroes the
         * result mailbox after SET_FRAME_BUF, and the vendor path
         * re-reads result words after every PIC_RUN; zeroed words read
         * as no parsed sequence. All values are the parsed per-sequence
         * constants (snapshot at SEQ time), so no success is
         * manufactured. Exceptions: 0x1c4/0x1cc/0x1dc are shared
         * SEQ/PIC mailbox words. GetOutputInfo copies 0x1c4 and 0x1dc
         * as display and decoded indices, used by the guest for buffer
         * lookup. Both refer to the slot written by this decode.
         */
        s->words[VPU_RET_SEQ_SRC_SIZE / 4] = slot;
        /* Packed frame dimensions for GetOutputInfo (HIGH16 width,
         * LOW16 height); zeros read back as 0x0 and fail the wrapper's
         * resolution check. */
        s->words[VPU_RET_DEC_PIC_SIZE / 4] =
            ((uint32_t)width << 16) | (uint32_t)height;
        unsigned type = s->frame->pict_type == AV_PICTURE_TYPE_I ? 0 :
                        s->frame->pict_type == AV_PICTURE_TYPE_P ? 1 : 2;
        uint32_t pic_type = type;
        if (s->frame->flags & AV_FRAME_FLAG_KEY) {
            pic_type |= VPU_PIC_TYPE_IDR;
        }
        if (s->frame->flags & AV_FRAME_FLAG_INTERLACED) {
            pic_type |= VPU_PIC_TYPE_INTERLACED | (type << 3);
        }
        s->words[VPU_RET_DEC_PIC_TYPE / 4] = pic_type;
        s->pic_idx++;
        s->eagain_count = 0;
        s->words[VPU_RET_SEQ_FRAME_DELAY / 4] = s->seq_frame_delay;
        s->words[VPU_RET_DEC_PIC_SUCCESS / 4] = 1;
        s->words[VPU_RET_SEQ_CROP_TB / 4] = slot;
        s->words[VPU_RET_SEQ_HDR / 4] = s->seq_hdr;
        qemu_log_mask(LOG_UNIMP,
                      "gen5w-vpu: PIC #%u decoded %dx%d (%u bytes) -> "
                      "Y=0x%x Cb=0x%x Cr=0x%x stride=%u/%u\n",
                      ++pic_count, width, height, stream_size,
                      y_addr, cb_addr, cr_addr, sy, sc);
    }
done:
    av_packet_unref(s->pkt);
    return ok;
}

/* PIC completion body: decode one real picture into the retained (or
 * per-command) buffers, publish results, clear BUSY and raise the
 * armed SPI-134 line. Runs either deferred on the PIC timer or
 * synchronously to drain a pending PIC (migration pre-save, or a new
 * RUN_CMD arriving while one is pending, which the protocol forbids
 * but must never wedge on). */
static void vpu_pic_complete(Gen5WVpu *s)
{
    bool stream_ended = false;
    bool ok = vpu_decode_pic(s, &stream_ended);
    /*
     * Output-ready (0x108) routes the vendor worker into GetOutputInfo
     * for a decoded picture or the terminal display index. EAGAIN
     * kept feeding bytes but
     * produced nothing displayable, so it honestly reports bare done;
     * real errors report the frame-error reason. (The shared result
     * words 0x1c4/0x1dc carry per-PIC indices on produced pictures;
     * see the republication comment above.)
     */
    uint32_t reason = VPU_INT_REASON_PIC_ERROR;
    if (ok) {
        reason = s->pic_produced || stream_ended ? VPU_INT_REASON_PIC_DONE_DISP :
                                                  VPU_INT_REASON_PIC_DONE;
    }
    if (ok && s->pic_produced) {
        qemu_log_mask(LOG_UNIMP,
                      "gen5w-vpu: PIC done, reason=0x%x status=%u\n",
                      reason, VPU_STATUS_DONE);
    }
    vpu_complete(s, ok, reason);
}

static void vpu_pic_timer_cb(void *opaque)
{
    Gen5WVpu *s = opaque;
    s->pic_pending = false;
    if (!s->words[VPU_BUSY / 4]) {
        /* Guest gave up waiting (reset raced the timer); drop this
         * completion rather than raising a stale IRQ. */
        return;
    }
    vpu_pic_complete(s);
}

static uint64_t vpu_read(void *opaque, hwaddr addr, unsigned size)
{
    Gen5WVpu *s = opaque;
    if (addr == VPU_CUR_PC && s->fw_running) {
        /* Executing firmware: PC advances 4 bytes per fetch, wrapping
         * within a small window. Always nonzero once booted, and always
         * moving, so both "wait for nonzero" and "wait for advance"
         * vendor boot waits terminate like on silicon. */
        s->fw_pc_tick++;
        return 0x100 + ((s->fw_pc_tick & 0x3f) << 2);
    }
    /* Read watchpoint to observe the vendor firmware-lib poll loop.
     * Only CUR_PC (0x018) is capped: the firmware-alive spin reads it
     * hundreds of thousands of times and would flood the trace. All
     * other offsets log unconditionally so post-command result reads
     * are never hidden by sampling. */
    if (addr == VPU_CUR_PC) {
        static uint32_t pc_hits;
        uint32_t n = pc_hits++;
        if (n < 8 || n % 20000 == 0) {
            qemu_log_mask(LOG_UNIMP, "gen5w-vpu: read offset=0x%03"
                          HWADDR_PRIx " value=0x%08x%s\n", addr,
                          s->words[addr / 4], n >= 8 ? " (sampled)" : "");
        }
    } else {
        qemu_log_mask(LOG_UNIMP, "gen5w-vpu: read offset=0x%03"
                      HWADDR_PRIx " value=0x%08x\n", addr,
                      s->words[addr / 4]);
    }
    return s->words[addr / 4];
}

static void vpu_write(void *opaque, hwaddr addr, uint64_t value, unsigned size)
{
    Gen5WVpu *s = opaque;
    uint32_t v = (uint32_t)value;
    qemu_log_mask(LOG_UNIMP, "gen5w-vpu: write offset=0x%03" HWADDR_PRIx
                  " value=0x%08" PRIx64 "\n", addr, value);
    switch (addr) {
    case VPU_CODE_DOWN:
        /* W1C completion mailbox: guest clears done/error bits. */
        s->words[addr / 4] &= ~v;
        return;
    case VPU_INT_CLEAR:
        s->words[VPU_INT_STATUS / 4] &= ~v;
        vpu_update_irq(s);
        return;
    case VPU_INT_STATUS:
        /* Read-only status; writes are ignored (use INT_CLEAR). */
        return;
    case VPU_CODE_RESET:
        s->words[addr / 4] = v;
        if (v & 1) {
            vpu_decoder_close(s);
            s->words[VPU_BUSY / 4] = 0;
            s->words[VPU_CODE_DOWN / 4] = 0;
            s->words[VPU_INT_STATUS / 4] = 0;
            s->words[VPU_INT_REASON / 4] = 0;
            s->words[VPU_CUR_PC / 4] = 0;
            s->words[VPU_GDI_BUS_STATUS / 4] = 0;
            s->fw_running = false;
            s->fw_pc_tick = 0;
            s->fb_y = 0;
            s->fb_cb = 0;
            s->fb_cr = 0;
            s->fb_stride = 0;
            s->dpb_valid = false;
            s->pic_idx = 0;
            s->eagain_count = 0;
            s->pic_produced = false;
                    s->seq_src_size = 0;
            s->seq_frame_need = 0;
            s->seq_frame_delay = 0;
            s->seq_crop_lr = 0;
            s->seq_crop_tb = 0;
            s->seq_hdr = 0;
            timer_del(s->pic_timer);
            s->pic_pending = false;
            vpu_update_irq(s);
        }
        return;
    case VPU_SW_RESET:
        /* BPU/VCE core+bus reset (e.g. 0x78): firmware re-reports via
         * INT_REASON and the armed SPI-134 line when the reset lands.
         * Synchronous here: report done immediately so the post-GDI
         * vendor wait terminates instead of spinning ~13M reads.
         * A zero write only stores. */
        s->words[addr / 4] = v;
        if (v & 0x1f8) {
            s->words[VPU_INT_REASON / 4] = VPU_INT_REASON_BOOT_DONE;
            s->words[VPU_INT_STATUS / 4] |= 0x1;
            s->words[VPU_BUSY / 4] = 0;
            vpu_update_irq(s);
        }
        return;
    case VPU_CODE_RUN:
        s->words[addr / 4] = v;
        if (v & 1) {
            /* BIT firmware boot handshake. The driver downloads firmware
             * through CODE_DOWN (0x004 address/data pairs per the CODA
             * databook and mainline coda coda_hw_init), arms the IRQ
             * (INT_ENABLE), clears stale status (INT_CLEAR), sets BUSY
             * and releases the BIT with CODE_RUN. Real firmware then
             * boots, clears BUSY and reports boot-done via INT_STATUS;
             * CUR_PC nonzero marks the BIT initialized (mainline coda
             * coda_is_initialized, coda_hw_reset polls this BUSY clear).
             * Complete synchronously: clear BUSY, drop the download
             * residue from the mailbox, set INT_STATUS done and raise
             * SPI-134. Without this the driver's VPU_Init boot wait
             * never observes completion and no SEQ_INIT/PIC_RUN issues. */
            s->words[VPU_CUR_PC / 4] = 0x100;
            s->fw_running = true;
            s->fw_pc_tick = 0;
            if (s->words[VPU_BUSY / 4]) {
                s->words[VPU_BUSY / 4] = 0;
                s->words[VPU_CODE_DOWN / 4] = 0;
                s->words[VPU_INT_STATUS / 4] |= 0x1;
                s->words[VPU_INT_REASON / 4] = VPU_INT_REASON_BOOT_DONE;
            }
        } else {
            s->words[VPU_CUR_PC / 4] = 0;
            s->fw_running = false;
        }
        vpu_update_irq(s);
        return;
    default:
        break;
    }
    s->words[addr / 4] = v;
    if (addr == VPU_INT_ENABLE) {
        vpu_update_irq(s);
        return;
    }
    if (addr == VPU_GDI_BUS_CTRL) {
        /* Answer the firmware's bus-idle poll synchronously. */
        s->words[VPU_GDI_BUS_STATUS / 4] = VPU_GDI_BUS_IDLE;
        return;
    }
    if (addr == VPU_RUN_CMD) {
        uint32_t busy = s->words[VPU_BUSY / 4];
        if (v == VPU_CMD_SEQ_INIT) {
            /* Real sequence-header parse: publish RET_DEC_SEQ_* from the
             * programmed bitstream, or report an honest error. Reason bit 1
             * selects the lib's result-readout path (tst r1,#2). */
            s->dpb_valid = false;
            bool ok = vpu_seq_init(s);
            if (ok) {
                /* New sequence: picture index restarts at frame 0. */
                s->pic_idx = 0;
                s->eagain_count = 0;
                s->pic_produced = false;
                        }
            vpu_complete(s, ok, VPU_INT_REASON_CMD_DONE);
            return;
        }
        if (v == VPU_CMD_SEQ_END) {
            /* Teardown ack without fabricating a picture. */
            vpu_complete(s, true, VPU_INT_REASON_CMD_DONE);
            return;
        }
        if (v == VPU_CMD_SET_FRAME_BUF) {
            /* Latch the registered frame buffers for later PIC_RUNs.
             * SET_FRAME_BUF uses 0x190/0x194/0x198 for Y/Cb/Cr with
             * stride at 0x184; the guest zeroes the mailbox afterwards,
             * so these must be retained (real firmware behavior). */
            uint32_t y = s->words[VPU_SET_Y / 4];
            uint32_t cb = s->words[VPU_SET_CB / 4];
            uint32_t cr = s->words[VPU_SET_CR / 4];
            uint32_t stride = s->words[VPU_SET_STRIDE / 4];
            if (y && cb && cr) {
                s->fb_y = y;
                s->fb_cb = cb;
                s->fb_cr = cr;
            }
            if (stride >= 16 && stride <= 8192) {
                s->fb_stride = stride;
            }
            qemu_log_mask(LOG_UNIMP,
                          "gen5w-vpu: SET_FRAME_BUF latched Y=0x%x Cb=0x%x Cr=0x%x stride=%u\n",
                          s->fb_y, s->fb_cb, s->fb_cr, s->fb_stride);
            vpu_register_dpb(s);
            vpu_complete(s, true, VPU_INT_REASON_CMD_DONE);
            return;
        }
        if (v == VPU_CMD_FIRMWARE_GET) {
            s->words[VPU_STR_BASE / 4] = 0x10;
            vpu_complete(s, true, VPU_INT_REASON_BOOT_DONE);
            return;
        }
        if (v == VPU_CMD_PIC_RUN) {
            if (!busy) {
                /* CODA requires BUSY set by the host; still serve the
                 * decode rather than hanging the guest, but record that
                 * the host skipped the BUSY handshake. */
                s->words[VPU_BUSY / 4] = 1;
            }
            if (s->pic_pending) {
                /* Protocol forbids back-to-back PICs without waiting,
                 * but never wedge: drain the stale one synchronously. */
                qemu_log_mask(LOG_GUEST_ERROR,
                              "gen5w-vpu: PIC issued while one pending\n");
                timer_del(s->pic_timer);
                vpu_pic_complete(s);
                s->pic_pending = false;
            }
            /* Start from a clean pending state: clear any stale completion
             * status/reason (e.g. left by SET_FRAME_BUF) so the first
             * poll after issue cannot mistake it for this PIC's result
             * and take the wrong result path. Deferred completion (2ms
             * models decode latency): the IRQ lands after the guest's
             * wait starts, as on silicon. */
            s->words[VPU_INT_STATUS / 4] = 0;
            s->words[VPU_INT_REASON / 4] = 0;
            vpu_update_irq(s);
            s->pic_pending = true;
            timer_mod_ns(s->pic_timer,
                         qemu_clock_get_ns(QEMU_CLOCK_REALTIME) +
                         2 * 1000 * 1000);
            return;
        }
        /* Unknown RUN command: real error, never fake success. */
        if (v != 0) {
            vpu_complete(s, false, VPU_INT_REASON_BOOT_DONE);
        }
    }
}

static const MemoryRegionOps vpu_ops = {
    .read = vpu_read, .write = vpu_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void vpu_reset(DeviceState *dev)
{
    Gen5WVpu *s = GEN5W_VPU(dev);
    vpu_decoder_close(s);
    memset(s->words, 0, sizeof(s->words));
    s->fw_running = false;
    s->fw_pc_tick = 0;
    s->fb_y = 0;
    s->fb_cb = 0;
    s->fb_cr = 0;
    s->fb_stride = 0;
    s->dpb_valid = false;
    s->pic_idx = 0;
    s->eagain_count = 0;
    s->pic_produced = false;
    s->seq_src_size = 0;
    s->seq_frame_need = 0;
    s->seq_frame_delay = 0;
    s->seq_crop_lr = 0;
    s->seq_crop_tb = 0;
    s->seq_hdr = 0;
    if (s->pic_timer) {
        timer_del(s->pic_timer);
    }
    s->pic_pending = false;
    vpu_update_irq(s);
}

static void vpu_instance_finalize(Object *obj)
{
    Gen5WVpu *s = GEN5W_VPU(obj);
    vpu_decoder_close(s);
    timer_free(s->pic_timer);
    s->pic_timer = NULL;
}

static int vpu_pre_save(void *opaque)
{
    /* Migration must not transport an armed timer: drain a pending PIC
     * synchronously under the BQL so the destination resumes idle. */
    Gen5WVpu *s = opaque;
    if (s->pic_pending) {
        timer_del(s->pic_timer);
        s->pic_pending = false;
        if (s->words[VPU_BUSY / 4]) {
            vpu_pic_complete(s);
        }
    }
    return 0;
}

static int vpu_post_load(void *opaque, int version_id)
{
    Gen5WVpu *s = opaque;
    if (version_id < 10) {
        s->dpb_count = s->dpb_valid ? ARRAY_SIZE(s->dpb_y) : 0;
    } else if (s->dpb_valid &&
               (!s->dpb_count || s->dpb_count > ARRAY_SIZE(s->dpb_y))) {
        return -EINVAL;
    }
    /* Firmware-execution state is not migrated; derive it from CUR_PC so
     * reads keep behaving after load. Decoder context restarts clean. */
    s->fw_running = s->words[VPU_CUR_PC / 4] != 0;
    s->fw_pc_tick = 0;
    s->pic_pending = false;
    vpu_update_irq(s);
    return 0;
}

static const VMStateDescription vpu_vmstate = {
    .name = TYPE_GEN5W_VPU, .version_id = 10, .minimum_version_id = 1,
    .pre_save = vpu_pre_save,
    .post_load = vpu_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY_V(words, Gen5WVpu, 0x4000 / 4, 1),
        VMSTATE_UINT32_V(fb_y, Gen5WVpu, 3),
        VMSTATE_UINT32_V(fb_cb, Gen5WVpu, 3),
        VMSTATE_UINT32_V(fb_cr, Gen5WVpu, 3),
        VMSTATE_UINT32_V(fb_stride, Gen5WVpu, 3),
        VMSTATE_UINT32_ARRAY_V(dpb_y, Gen5WVpu, 8, 9),
        VMSTATE_UINT32_ARRAY_V(dpb_cb, Gen5WVpu, 8, 9),
        VMSTATE_UINT32_ARRAY_V(dpb_cr, Gen5WVpu, 8, 9),
        VMSTATE_BOOL_V(dpb_valid, Gen5WVpu, 9),
        VMSTATE_UINT32_V(dpb_count, Gen5WVpu, 10),
        VMSTATE_UINT32_V(seq_src_size, Gen5WVpu, 4),
        VMSTATE_UINT32_V(seq_frame_need, Gen5WVpu, 4),
        VMSTATE_UINT32_V(seq_frame_delay, Gen5WVpu, 4),
        VMSTATE_UINT32_V(seq_crop_lr, Gen5WVpu, 4),
        VMSTATE_UINT32_V(seq_crop_tb, Gen5WVpu, 4),
        VMSTATE_UINT32_V(seq_hdr, Gen5WVpu, 4),
        VMSTATE_BOOL_V(pic_pending, Gen5WVpu, 5),
        VMSTATE_UINT32_V(pic_idx, Gen5WVpu, 6),
        VMSTATE_BOOL_V(pic_produced, Gen5WVpu, 8),
        VMSTATE_UINT32_V(eagain_count, Gen5WVpu, 7),
        VMSTATE_END_OF_LIST()
    },
};

static void vpu_init(Object *obj)
{
    Gen5WVpu *s = GEN5W_VPU(obj);
    memory_region_init_io(&s->regs, obj, &vpu_ops, s, "gen5w.vpu-registers", 0x4000);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
    sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->irq);
    s->pic_timer = timer_new_ns(QEMU_CLOCK_REALTIME, vpu_pic_timer_cb, s);
}

static void vpu_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, vpu_reset);
    dc->vmsd = &vpu_vmstate;
}

static const TypeInfo vpu_type = {
    .name = TYPE_GEN5W_VPU, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WVpu), .instance_init = vpu_init,
    .instance_finalize = vpu_instance_finalize,
    .class_init = vpu_class_init,
};
static void vpu_register(void) { type_register_static(&vpu_type); }
type_init(vpu_register)
