/* SPDX-License-Identifier: GPL-2.0-or-later */
/* TCC803x VIOC register model, fixed offline conversion and RGB scanout.
 * Progressive display timing uses an explicit 88.2 MHz virtual-board input. */
#ifdef GEN5W_VIOC_STANDALONE
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#else
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "hw/irq.h"
#include "migration/vmstate.h"
#include "qemu/log.h"
#include "system/address-spaces.h"
#include "system/dma.h"
#include "ui/console.h"
#include "qemu/bswap.h"
#include "qemu/seqlock.h"
#include "qemu/timer.h"
#endif

#include "gen5w-vioc-map.h"

typedef struct Gen5WVIOCRegisters {
    /* Group 0 retains its original migration fields. Groups 1-3 are indexed
     * by group - 1 and have independent select/mask maps. */
    uint32_t mask[3], select[3];
    uint32_t mask_123[3][3], select_123[3][3];
    uint32_t disp_mask[3], disp_status[3];
    uint32_t wdma_mask[9], wdma_status[9];
    uint32_t wdma_high_mask[3], wdma_high_status[3];
    uint32_t vin[4];
    uint32_t rdma_words[0x1200 / 4];
    uint32_t disp_words[0x300 / 4];
    uint32_t wdma_words[0x900 / 4];
    uint32_t wdma_high_words[0x300 / 4];
    uint32_t vin_words[0x4000 / 4];
    /* Display LUT at 0x9000 (DT vioc_lut@12009000, 0x800 bytes). The video
     * IE stack programs gamma/brightness tables here in
     * tcc_set_lut_table/init_tcc_video_ie; plain RW round-trips, scanout
     * keeps showing the uncorrected framebuffer. */
    uint32_t lut_words[0x800 / 4];
    uint32_t wmix_words[7][0x6c / 4];
    uint32_t wmix_mpat[7][3];
    uint32_t sc_words[8][0x20 / 4];
    uint32_t sc_path[9];
    uint32_t cfg_words[0x100 / 4 + 0x300 / 4 + 0x100 / 4];
    uint32_t outcfg;
    uint32_t cfg_misc[2];
    /* VIOC_CFG per-RDMA mixer-connect word (0xA03C). The video stack
     * reads it in tca_get_MC_Connect_to_RDMA to route an RDMA channel;
     * no DT-described reset or update semantics attach to it, so plain
     * RW round-trips (initial 0 = default routing). */
    uint32_t cfg_03c;
    /* VIOC_CFG MISC0/MISC1 scratch (0xA040/0xA084). The video stack
     * RMWs MISC1 bit 23 in vioc_config_stop_req (config-update stop
     * latch); the model applies CFG writes immediately, so the latch
     * is functionally a no-op and plain RW round-trips correctly. */
    /* VIOC soft-reset banks, indexed by (addr - 0xA0D4) / 4 for the
     * 0xA0D4/0xA0D8/0xA0DC triple plus storage for 0xA12C (SC reset)
     * and 0xA1A0 (PWDN3). Bank assignment is DT ground truth (guest
     * dtb: RDMA nodes -> rst 0xA0D8, WDMA0-8/WMIX nodes -> rst 0xA0DC,
     * SC nodes -> rst 0xA12C): 0xA0D8 resets the 18 RDMA channels,
     * 0xA0DC resets 9 WDMA + 7 WMIX, and 0xA12C resets the eight scaler
     * banks. 0xA0D4 has no DT user; it keeps the legacy RDMA-bank
     * behavior (harmless). */
    uint32_t softreset[5];
    /* SWR4 at 0xA1A4 resets WDMA9-11 through bits 0-2. */
    uint32_t swr4;
    /* One outstanding scanout-RDMA disable completion per channel (0-11). */
    uint32_t rdma_disable_pending;
} Gen5WVIOCRegisters;

#define VIOC_RDMA_IEN (1u << 28)
#define VIOC_RDMA_SDEOF (1u << 19)
#define VIOC_RDMA_UPD (1u << 16)
#define VIOC_RDMA_UPDD (1u << 3)

static void vioc_rdma_reset(Gen5WVIOCRegisters *s, unsigned channel)
{
    uint32_t *rdma = &s->rdma_words[channel * 0x40];
    s->rdma_disable_pending &= ~(1u << channel);
    memset(rdma, 0, 0x100);
    /* Consumers that use DISP vsync can leave local RDMA IRQs masked. */
    rdma[0x2c / 4] = 0x7f;
}

/* CFG source bits are local interrupt outputs, before global masking. */
static uint32_t vioc_sources(const Gen5WVIOCRegisters *s, unsigned bank)
{
    uint32_t pending = 0;
    if (bank == 0) {
        for (unsigned i = 0; i < 3; i++) {
            if (s->disp_status[i] & ~s->disp_mask[i] & 0x3f) {
                pending |= 1u << i;
            }
        }
        /* RDMA0-17 use CFG IDs 4-21. STAT is W1C and IRQMSK is active
         * low. Display boundaries latch EOFR and EOFF. */
        for (unsigned i = 0; i < 18; i++) {
            uint32_t stat = s->rdma_words[i * 0x40 + 0x28 / 4] & 0x7f;
            uint32_t msk = s->rdma_words[i * 0x40 + 0x2c / 4] & 0x7f;
            if (stat & ~msk) {
                pending |= 1u << (4 + i);
            }
        }
    }
    if (bank == 1) {
        for (unsigned i = 0; i < 9; i++) {
            if (s->wdma_status[i] & ~s->wdma_mask[i] & 0x1ff) {
                pending |= 1u << i;
            }
        }
    }
    return pending;
}

static uint32_t vioc_group_select(const Gen5WVIOCRegisters *s,
                                  unsigned group, unsigned bank)
{
    return group ? s->select_123[group - 1][bank] : s->select[bank];
}

static uint32_t vioc_selected_sources(const Gen5WVIOCRegisters *s,
                                      unsigned group, unsigned bank)
{
    uint32_t raw = vioc_sources(s, bank);
    /* Latched event status is visible through both selector modes; no analog
     * synchronization pipeline is modeled. */
    uint32_t synchronized = raw;
    uint32_t select = vioc_group_select(s, group, bank);
    return (raw & ~select) | (synchronized & select);
}

/* stLTIMING encodes each progressive timing component as count - 1.
 * DCLKDIV zero leaves the input unscaled; otherwise the DRM driver divides
 * by 2 * DCLKDIV. Use exact total pixel clocks and round only the final ns. */
#define VIOC_INPUT_CLOCK_HZ 88200000ULL
#define VIOC_DISP_IREQ_DD 0x10
#define VIOC_NEXT_VSR 0
#define VIOC_NEXT_VSF 1
#define VIOC_NEXT_DD 2

static bool vioc_display_disable_requested(uint32_t old_ctrl, uint32_t new_ctrl)
{
    return (old_ctrl & 1) && !(new_ctrl & 1);
}

static void vioc_rdma_control_write(Gen5WVIOCRegisters *s, unsigned channel,
                                    uint32_t old_ctrl, uint32_t new_ctrl)
{
    uint32_t bit = 1u << channel;
    uint32_t *stat = &s->rdma_words[channel * 0x40 + 0x28 / 4];
    if (channel >= 12) {
        return; /* Offline RDMA12-17 have no display disable boundary. */
    }
    if ((old_ctrl & VIOC_RDMA_IEN) && !(new_ctrl & VIOC_RDMA_IEN)) {
        /* A new request supersedes any retained device-EOF indication. */
        *stat &= ~VIOC_RDMA_SDEOF;
        s->rdma_disable_pending |= bit;
    } else if (!(old_ctrl & VIOC_RDMA_IEN) && (new_ctrl & VIOC_RDMA_IEN)) {
        /* Re-enable cancels an outstanding request and retires stale SDEOF. */
        s->rdma_disable_pending &= ~bit;
        *stat &= ~VIOC_RDMA_SDEOF;
    }
}

static uint32_t vioc_display_htotal(const Gen5WVIOCRegisters *s, unsigned display)
{
    const uint32_t *disp = &s->disp_words[display * 0x40];
    return (disp[0x0c / 4] & 0x3fff) +
           ((disp[0x0c / 4] >> 16) & 0x1ff) +
           (disp[0x10 / 4] & 0xfff) +
           ((disp[0x10 / 4] >> 16) & 0x1ff) + 4;
}

static uint32_t vioc_display_vtotal(const Gen5WVIOCRegisters *s, unsigned display)
{
    const uint32_t *disp = &s->disp_words[display * 0x40];
    return (disp[0x14 / 4] & 0x3fff) +
           ((disp[0x14 / 4] >> 16) & 0x3f) +
           (disp[0x18 / 4] & 0x1ff) +
           ((disp[0x18 / 4] >> 16) & 0x1ff) + 4;
}

static uint64_t vioc_display_ns(const Gen5WVIOCRegisters *s, unsigned display,
                                uint32_t lines)
{
    const uint32_t *disp = &s->disp_words[display * 0x40];
    uint32_t divider = disp[0x08 / 4] & 0xff;
    uint64_t clocks = vioc_display_htotal(s, display) * (uint64_t)lines *
                      (divider ? 2 * divider : 1);
    uint64_t seconds = clocks / VIOC_INPUT_CLOCK_HZ;
    uint64_t remainder = clocks % VIOC_INPUT_CLOCK_HZ;
    return seconds * 1000000000ULL +
           (remainder * 1000000000ULL + VIOC_INPUT_CLOCK_HZ / 2) /
           VIOC_INPUT_CLOCK_HZ;
}

static uint64_t vioc_display_period_ns(const Gen5WVIOCRegisters *s,
                                       unsigned display)
{
    return vioc_display_ns(s, display, vioc_display_vtotal(s, display));
}

static uint64_t vioc_display_vsync_ns(const Gen5WVIOCRegisters *s,
                                      unsigned display)
{
    uint32_t lines = ((s->disp_words[display * 0x40 + 0x14 / 4] >> 16) &
                      0x3f) + 1;
    return vioc_display_ns(s, display, lines);
}

/* Logical progressive VSYNC edges; output polarity and interlace are not
 * modeled. RU and scanout RDMA EOF occur at the VSF register-update boundary.
 * Offline RDMA channels receive no periodic display EOF. */
static void vioc_display_vsr(Gen5WVIOCRegisters *s, unsigned display)
{
    if (s->disp_words[display * 0x40] & 1) {
        s->disp_status[display] |= 0x02;
    }
}

static void vioc_display_vsf(Gen5WVIOCRegisters *s, unsigned display)
{
    if (!(s->disp_words[display * 0x40] & 1)) {
        return;
    }
    s->disp_status[display] |= 0x0c; /* VSF and RU */
    for (unsigned j = 0; j < 4; j++) {
        unsigned channel = 4 * display + j;
        uint32_t *rdma = &s->rdma_words[channel * 0x40];
        bool update = rdma[0] & VIOC_RDMA_UPD;

        if (update) {
            /* UPD is one pending request, not an event counter. Publish its
             * completion with this display's register update and consume it. */
            rdma[0] &= ~VIOC_RDMA_UPD;
            rdma[0x28 / 4] |= VIOC_RDMA_UPDD;
        }
        if ((s->rdma_disable_pending & (1u << channel)) ||
            (update && !(rdma[0] & VIOC_RDMA_IEN))) {
            /* Stock CM4 requests UPD and waits for device EOF even when IEN
             * is already clear. Complete that request at the same VSF.
             * SDEOF stays readable across repeated disabled updates. */
            rdma[0x28 / 4] |= VIOC_RDMA_SDEOF;
            s->rdma_disable_pending &= ~(1u << channel);
        } else if (rdma[0] & VIOC_RDMA_IEN) {
            rdma[0x28 / 4] |= 0x06;
        }
    }
}

static uint32_t vioc_word_mask(const VIOCRegisterMap *map, unsigned count,
                               unsigned offset)
{
    unsigned i;
    for (i = 0; i < count; i++) {
        if (map[i].offset == offset) { return map[i].mask; }
    }
    /* Unnamed words latch independently. The reserved DISP decimal-stride
     * words are unobserved by the surveyed drivers. Storage/read-back is an
     * explicit model choice, not measured silicon behavior. */
    return UINT32_MAX;
}

/* Aligned 32-bit DISP/RDMA/WDMA/VIN storage follows the TOPST TCC803x map.
 * Named words retain documented field masks. Display timing is frame-level.
 * CFG and other blocks outside these windows remain sparse and strict.
 * MASKSET/MASKCLR alias one mask latch. Local DIM/IRQMASK are ordinary RW;
 * local status is W1C. VIN combines RW enables with W1C status bits. */
static bool vioc_access(Gen5WVIOCRegisters *s, uint32_t addr,
                        unsigned size, bool write, uint32_t *value)
{
    uint32_t *reg = NULL, bits = UINT32_MAX;
    enum { RW, W1C, SET, CLEAR } kind = RW;
    unsigned i;
    if ((addr == 0xa0d4 || addr == 0xa0d8) && size == 4) {
        unsigned bank = (addr - 0xa0d4) / 4;
        if (!write) { *value = s->softreset[bank]; return true; }
        s->softreset[bank] = *value;
        /* Both 0xA0D4 (legacy) and 0xA0D8 (DT RDMA reset) clear the
         * RDMA channel state for set channel bits. */
        for (i = 0; i < 18; i++) {
            if (*value & (1u << i)) {
                vioc_rdma_reset(s, i);
            }
        }
        return true;
    }
    if (addr == 0xa0dc && size == 4) {
        /* DT WDMA/WMIX reset: bits 0-8 reset WDMA0-8, bits 9-15 reset
         * WMIX0-6 (driver RMWs this in vioc_wdma_swreset /
         * wmixer open; unmapped reads abort the guest with a
         * synchronous external abort). */
        if (!write) { *value = s->softreset[2]; return true; }
        s->softreset[2] = *value;
        for (i = 0; i < 9; i++) {
            if (*value & (1u << i)) {
                memset(&s->wdma_words[i*0x40], 0, 0x100);
                s->wdma_status[i] = s->wdma_mask[i] = 0;
            }
        }
        for (i = 0; i < 7; i++) {
            if (*value & (1u << (i+9))) {
                memset(s->wmix_words[i], 0, sizeof(s->wmix_words[i]));
                memset(s->wmix_mpat[i], 0, sizeof(s->wmix_mpat[i]));
            }
        }
        return true;
    }
    if (addr == 0xa12c && size == 4) {
        /* DT SC reset: bits 16-23 reset SC0-SC7. */
        if (!write) { *value = s->softreset[3]; return true; }
        s->softreset[3] = *value;
        for (i = 0; i < 8; i++) {
            if (*value & (1u << (i + 16))) {
                memset(s->sc_words[i], 0, sizeof(s->sc_words[i]));
            }
        }
        return true;
    }
    if (addr == 0xa1a0 && size == 4) {
        /* PWDN3 has no reset side effect. */
        if (!write) { *value = s->softreset[4]; return true; }
        s->softreset[4] = *value;
        return true;
    }
    if (addr == 0xa1a4 && size == 4) {
        if (!write) { *value = s->swr4; return true; }
        s->swr4 = *value;
        for (i = 0; i < 3; i++) {
            if (*value & (1u << i)) {
                memset(&s->wdma_high_words[i * 0x40], 0, 0x100);
                s->wdma_high_status[i] = s->wdma_high_mask[i] = 0;
            }
        }
        return true;
    }
    if (addr == 0x10020c && size == 4) {
        if (write) { s->outcfg = *value & 0x33333; }
        else { *value = s->outcfg; }
        return true;
    }
    if ((addr == 0xa040 || addr == 0xa084) && size == 4) {
        unsigned idx = addr == 0xa040 ? 0 : 1;
        if (!write) { *value = s->cfg_misc[idx]; return true; }
        s->cfg_misc[idx] = *value;
        return true;
    }
    if (addr == 0xa03c && size == 4) {
        if (!write) { *value = s->cfg_03c; return true; }
        s->cfg_03c = *value;
        return true;
    }
    if (size != 4 || (addr & 3)) {
        return false;
    }
    static const uint16_t sc_path_offsets[] = {
        0xa044, 0xa048, 0xa04c, 0xa050, 0xa054, 0xa0f8, 0xa0fc, 0xa1a8, 0xa1ac,
    };
    for (i = 0; i < sizeof(sc_path_offsets) / sizeof(sc_path_offsets[0]); i++) {
        if (addr == sc_path_offsets[i]) {
            /* EN selects CONNECTED (2) or DISCONNECTED (0). */
            if (write) {
                s->sc_path[i] = (*value & 0x800000ff) |
                                ((*value & (1u << 31)) ? 0x00020000 : 0);
            } else {
                *value = s->sc_path[i];
            }
            return true;
        }
    }
    if (addr < 0x300) {
        reg = &s->disp_words[addr / 4];
        bits = vioc_word_mask(vioc_disp_map,
                             sizeof(vioc_disp_map) / sizeof(vioc_disp_map[0]),
                             addr % 0x100);
    } else if (addr >= 0x400 && addr < 0x1600) {
        unsigned offset = (addr - 0x400) % 0x100;
        reg = &s->rdma_words[(addr - 0x400) / 4];
        bits = vioc_word_mask(vioc_rdma_map,
                             sizeof(vioc_rdma_map) / sizeof(vioc_rdma_map[0]), offset);
        if (write && offset == 0) {
            vioc_rdma_control_write(s, (addr - 0x400) / 0x100,
                                    *reg, *value & bits);
        }
        if (offset == 0x28) { kind = W1C; bits = 0x7f; }
    } else if (addr >= 0x1800 && addr < 0x1f00 &&
               (addr & 0xff) <= 0x6c) {
        /* Vendor structures_display.h: WMIX control, size, background,
         * positions, chroma keys, alpha words and ROP patterns. No mixer
         * activity. Offset 0x0c is plain RW storage (stock
         * test_registers probes 0x1d0c); 0x38 is W1C, 0x3c masked. */
        unsigned offset = addr & 0xff;
        unsigned bank = (addr - 0x1800) / 0x100;
        if (offset == 0x4c || offset == 0x5c || offset == 0x6c) {
            reg = &s->wmix_mpat[bank][(offset - 0x4c) / 0x10];
            bits = 0x00ffffff;
        } else {
            reg = &s->wmix_words[bank][offset / 4];
        }
        if (offset == 0x38) { kind = W1C; bits = 0x1f; }
        if (offset == 0x3c) { bits = 0x1f; }
    } else if (addr >= 0x2000 && addr < 0x2800 && (addr & 0xff) < 0x20) {
        /* SC0-SC7 control, source/destination/output geometry and local
         * interrupt words. The SC1 writeback route uses this geometry when
         * WDMA4 starts a transfer. */
        unsigned offset = addr & 0xff;
        reg = &s->sc_words[(addr - 0x2000) / 0x100][offset / 4];
        if (offset == 0) { bits = 0xc0010001; }
        if (offset == 8 || offset == 0x0c || offset == 0x10 || offset == 0x14) {
            bits = 0x1fff1fff;
        }
        if (offset == 0x18) { kind = W1C; bits = 0x0f; }
        if (offset == 0x1c) { bits = 0x0f; }
    } else if (addr >= 0x2800 && addr < 0x3100) {
        unsigned offset = addr & 0xff;
        if (write && offset == 0 && *value == 0x3ff) {
            /* Stock bootloader interrupt initialization (observed on V016 image) writes the all-masked value
             * to WDMACTRL, including its reserved bits. Honor that mask
             * request so a bootloader EOF cannot hold the shared IRQ high. */
            s->wdma_mask[(addr - 0x2800) / 0x100] = 0x1ff;
        }
        reg = &s->wdma_words[(addr - 0x2800) / 4];
        bits = vioc_word_mask(vioc_wdma_map,
                             sizeof(vioc_wdma_map) / sizeof(vioc_wdma_map[0]),
                             (addr - 0x2800) % 0x100);
    } else if (addr >= 0x14000 && addr < 0x14300) {
        unsigned offset = addr & 0xff;
        if (write && offset == 0 && *value == 0x3ff) {
            s->wdma_high_mask[(addr - 0x14000) / 0x100] = 0x1ff;
        }
        reg = &s->wdma_high_words[(addr - 0x14000) / 4];
        bits = vioc_word_mask(vioc_wdma_map,
                             sizeof(vioc_wdma_map) / sizeof(vioc_wdma_map[0]),
                             offset);
    } else if (addr >= 0x9000 && addr < 0x9800) {
        /* DT ground truth: vioc_lut@12009000, 0x800 bytes of table data.
         * No narrower field mask is documented; full 32-bit RW storage. */
        reg = &s->lut_words[(addr - 0x9000) / 4];
    } else if (addr >= 0x4000 && addr < 0x8000) {
        unsigned offset = (addr - 0x4000) % 0x1000;
        reg = &s->vin_words[(addr - 0x4000) / 4];
        bits = vioc_word_mask(vioc_vin_map,
                             sizeof(vioc_vin_map) / sizeof(vioc_vin_map[0]), offset);
        if (offset >= 0x28 && offset <= 0x38) {
            /* Read-only input monitor values remain zero without video. */
            if (!write) { *value = 0; }
            return true;
        }
        if (offset == 0x24) {
            /* Monitor-clear strobe; all monitor values are already zero. */
            if (!write) { *value = 0; }
            return true;
        }
    }
    for (i = 0; i < 3; i++) {
        if (addr == 0xa000 + 4*i || addr == 0xa010 + 4*i) {
            if (write) { return false; }
            *value = vioc_sources(s, i); /* Frame-level synchronization. */
            return true;
        }
        if (addr == 0x50 + 0x100*i) {
            reg = &s->disp_status[i]; bits = 0x3f; kind = W1C;
        }
        if (addr == 0x54 + 0x100*i) { reg = &s->disp_mask[i]; bits = 0x3f; }
    }
    /* TCC803x CFG has four independent 0x30-byte output-group maps. */
    for (i = 0; i < 4; i++) {
        for (unsigned bank = 0; bank < 3; bank++) {
            uint32_t base = 0xa400 + 0x30 * i;
            if (addr == base + 4 * bank) {
                reg = i ? &s->select_123[i - 1][bank] : &s->select[bank];
            }
            if (addr == base + 0x10 + 4 * bank) {
                reg = i ? &s->mask_123[i - 1][bank] : &s->mask[bank];
                kind = SET;
            }
            if (addr == base + 0x20 + 4 * bank) {
                reg = i ? &s->mask_123[i - 1][bank] : &s->mask[bank];
                kind = CLEAR;
            }
        }
    }
    for (i = 0; i < 9; i++) {
        if (addr == 0x2840 + 0x100*i) {
            reg = &s->wdma_status[i]; bits = 0x1ff; kind = W1C;
        }
        if (addr == 0x2844 + 0x100*i) { reg = &s->wdma_mask[i]; bits = 0x1ff; }
    }
    for (i = 0; i < 3; i++) {
        if (addr == 0x14040 + 0x100*i) {
            reg = &s->wdma_high_status[i]; bits = 0x1ff; kind = W1C;
        }
        if (addr == 0x14044 + 0x100*i) {
            reg = &s->wdma_high_mask[i]; bits = 0x1ff;
        }
    }
    for (i = 0; i < 4; i++) {
        if (addr == 0x4060 + 0x1000*i) {
            if (write) {
                s->vin[i] = (s->vin[i] & 0xf & ~*value) | (*value & 0x800f0000);
            } else {
                *value = s->vin[i];
            }
            return true;
        }
    }
    /* CM4 early-display setup also uses these configuration windows. Named
     * registers above retain their specialized behavior; the remaining words
     * are independent RW storage and reset to zero. */
    if (!reg && addr >= 0xa000 && addr < 0xa100 && addr != 0xa020) {
        reg = &s->cfg_words[(addr - 0xa000) / 4];
    }
    if (!reg && addr >= 0xd000 && addr < 0xd300) {
        reg = &s->cfg_words[0x40 + (addr - 0xd000) / 4];
    }
    if (!reg && addr >= 0x3b00 && addr < 0x3c00) {
        reg = &s->cfg_words[0x100 + (addr - 0x3b00) / 4];
    }
    if (!reg) { return false; }
    if (!write) { *value = *reg; return true; }
    switch (kind) {
    case RW: *reg = *value & bits; break;
    case W1C: *reg &= ~(*value & bits); break;
    case SET: *reg |= *value; break;
    case CLEAR: *reg &= ~*value; break;
    }
    return true;
}

#ifndef GEN5W_VIOC_STANDALONE
#include "gen5w-display.h"
#include "gen5w-camera.h"
#define TYPE_GEN5W_VIOC "gen5w-tcc803x-vioc-intr"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WVIOC, GEN5W_VIOC)
struct Gen5WVIOC {
    SysBusDevice parent_obj;
    MemoryRegion backing, regs, outcfg;
    QemuConsole *console;
    qemu_irq irq[4];
    Gen5WVIOCRegisters r;
    /* Host console scanout uses DISP0's active register bank. Offline
     * conversions continue to use their independently programmed channels. */
    uint32_t scanout_rdma[4][8];
    uint32_t scanout_ovp;
    QemuMutex *framebuffer_lock;
    /* Keep display 0 on the legacy migration field. Each timer alternates
     * between VSR and VSF; deadline is the next event's virtual-clock time. */
    QEMUTimer *frame_timer;
    QEMUTimer *frame_timer_12[2];
    uint8_t display_next_event[3];
    int64_t display_deadline[3];
    QEMUTimer *wdma_timer;
    QEMUTimer *scaler_wdma_timer;
    QEMUTimer *camera_timer;
    Gen5WCamera *camera;
    uint64_t diagnostic_tick_count;
    bool diagnostic_last_enabled;
    /* Rebuilt under the BQL before driving IRQs, including after load. */
    QemuSeqLock poll_seq;
    bool fast_writes;
    uint32_t poll_config[0x31][0x38 / 4];
    uint32_t poll_disp_ctrl[3], poll_rdma_ctrl[18], poll_wdma_ctrl[12];
    uint32_t poll_disp[3], poll_rdma[18], poll_wdma[9], poll_sources[3];
    uint64_t poll_frame_deadline[3], poll_wdma_deadline[2], poll_next_deadline;
};

static QEMUTimer *vioc_display_timer(Gen5WVIOC *s, unsigned display)
{
    return display ? s->frame_timer_12[display - 1] : s->frame_timer;
}

static void vioc_update_irq(Gen5WVIOC *s)
{
    uint32_t sources[3];
    uint64_t wdma_deadline = timer_expire_time_ns(s->wdma_timer);
    uint64_t scaler_deadline = timer_expire_time_ns(s->scaler_wdma_timer);
    uint64_t next_deadline = MIN(wdma_deadline, scaler_deadline);

    seqlock_write_begin(&s->poll_seq);
    for (unsigned i = 0; i < 3; i++) {
        uint64_t deadline = timer_expire_time_ns(vioc_display_timer(s, i));
        next_deadline = MIN(next_deadline, deadline);
        qatomic_set(&s->poll_frame_deadline[i], deadline);
        qatomic_set(&s->poll_disp_ctrl[i], s->r.disp_words[i * 0x40]);
        qatomic_set(&s->poll_disp[i], s->r.disp_status[i]);
        qatomic_set(&s->poll_wdma_ctrl[9 + i], s->r.wdma_high_words[i * 0x40]);
        sources[i] = vioc_selected_sources(&s->r, 0, i);
        qatomic_set(&s->poll_sources[i], sources[i]);
    }
    for (unsigned i = 0; i < 18; i++) {
        qatomic_set(&s->poll_rdma_ctrl[i], s->r.rdma_words[i * 0x40]);
        qatomic_set(&s->poll_rdma[i], s->r.rdma_words[i * 0x40 + 0x28 / 4]);
    }
    for (unsigned i = 0; i < 9; i++) {
        qatomic_set(&s->poll_wdma_ctrl[i], s->r.wdma_words[i * 0x40]);
        qatomic_set(&s->poll_wdma[i], s->r.wdma_status[i]);
    }
    qatomic_set(&s->poll_wdma_deadline[0], wdma_deadline);
    qatomic_set(&s->poll_wdma_deadline[1], scaler_deadline);
    qatomic_set(&s->poll_next_deadline, next_deadline);
    seqlock_write_end(&s->poll_seq);

    /* Raw and synchronized selectors see the same latched sources. */
    for (unsigned group = 0; group < 4; group++) {
        bool level = false;
        for (unsigned bank = 0; bank < 3; bank++) {
            uint32_t mask = group ? s->r.mask_123[group - 1][bank] :
                                    s->r.mask[bank];
            level |= (sources[bank] & ~mask) != 0;
        }
        qemu_set_irq(s->irq[group], level);
    }
}

static void vioc_schedule_display(Gen5WVIOC *s, unsigned display)
{
    QEMUTimer *timer = vioc_display_timer(s, display);
    if (!(s->r.disp_words[display * 0x40] & 1) &&
        s->display_next_event[display] == VIOC_NEXT_DD &&
        s->display_deadline[display] > 0) {
        /* A disabled timing/control rewrite does not restart an already
         * requested shutdown. Re-enabling takes the ordinary path below and
         * cancels that phase; a later disable starts a new request. */
        timer_mod(timer, s->display_deadline[display]);
        return;
    }
    timer_del(timer);
    s->display_next_event[display] = VIOC_NEXT_VSR;
    s->display_deadline[display] = 0;
    if (s->r.disp_words[display * 0x40] & 1) {
        s->display_deadline[display] = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                                       vioc_display_period_ns(&s->r, display);
        timer_mod(timer, s->display_deadline[display]);
    }
}

static void vioc_disable_display(Gen5WVIOC *s, unsigned display)
{
    QEMUTimer *timer = vioc_display_timer(s, display);
    if (s->display_next_event[display] > VIOC_NEXT_VSF ||
        s->display_deadline[display] <= 0) {
        /* An enabled display normally always has a deadline. Retain a bounded
         * frame boundary even if an old/invalid migrated state did not. */
        s->display_deadline[display] = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                                       vioc_display_period_ns(&s->r, display);
    }
    /* vioc_disp.c clears LEN and then polls DSTATUS.DD. Reuse the already
     * programmed next VSR/VSF deadline as the logical shutdown boundary, but
     * replace that sync callback so no VSR/VSF/RU/RDMA EOF is emitted for the
     * disabled display. DD is a one-shot phase on the same per-display timer. */
    s->display_next_event[display] = VIOC_NEXT_DD;
    timer_mod(timer, s->display_deadline[display]);
}

static void vioc_present(Gen5WVIOC *s, uint32_t rdma[4][8], uint32_t ovp);

static void vioc_present_vblank(Gen5WVIOC *s)
{
    for (unsigned i = 0; i < 4; i++) {
        const uint32_t *rdma = &s->r.rdma_words[i * 0x40];
        if (rdma[0] & VIOC_RDMA_UPD) {
            memcpy(s->scanout_rdma[i], rdma, sizeof(s->scanout_rdma[i]));
        }
        if (!(rdma[0] & VIOC_RDMA_IEN)) {
            s->scanout_rdma[i][0] &= ~VIOC_RDMA_IEN;
        }
    }
    s->scanout_ovp = s->r.wmix_words[0][0];
    /* Snapshot pixels before RU wakes the guest. The old buffer can be
     * reused as soon as the driver observes that the address was latched. */
    vioc_present(s, s->scanout_rdma, s->scanout_ovp);
}

static void vioc_display_tick(Gen5WVIOC *s, unsigned display)
{
    bool enabled = false;
    for (unsigned i = 0; i < 3; i++) {
        enabled |= (s->r.disp_words[i * 0x40] & 1) != 0;
    }
    if (enabled != s->diagnostic_last_enabled) {
        qemu_log_mask(LOG_UNIMP, "gen5w-vioc-frame: t=%" PRIu64 " enabled=%d\n",
                      qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL), enabled);
        s->diagnostic_last_enabled = enabled;
    }
    if (s->display_next_event[display] == VIOC_NEXT_DD) {
        s->display_next_event[display] = VIOC_NEXT_VSR;
        s->display_deadline[display] = 0;
        if (s->r.disp_words[display * 0x40] & 1) {
            /* Defensive only: re-enable normally cancels this timer phase. */
            vioc_schedule_display(s, display);
            vioc_update_irq(s);
            return;
        }
        s->r.disp_status[display] |= VIOC_DISP_IREQ_DD;
        vioc_update_irq(s);
        return; /* Expired one-shot: no following sync event or duplicate DD. */
    }
    if (!(s->r.disp_words[display * 0x40] & 1)) {
        s->display_next_event[display] = VIOC_NEXT_VSR;
        s->display_deadline[display] = 0;
        vioc_update_irq(s);
        return;
    }

    uint64_t period = vioc_display_period_ns(&s->r, display);
    uint64_t vsync = vioc_display_vsync_ns(&s->r, display);
    int64_t late = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) -
                   s->display_deadline[display];
    if (late > 0 && (uint64_t)late / period > 1) {
        /* Missed frames latch the same status bits. Retain a full overdue
         * period so both edges and any pending RDMA update are processed,
         * without replaying every elapsed frame under the BQL. */
        s->display_deadline[display] += ((uint64_t)late / period - 1) * period;
    }
    if (s->display_next_event[display] == VIOC_NEXT_VSF) {
        if (display == 0) {
            vioc_present_vblank(s);
        }
        vioc_display_vsf(&s->r, display);
        s->display_next_event[display] = VIOC_NEXT_VSR;
        s->display_deadline[display] += period - vsync;
    } else {
        vioc_display_vsr(&s->r, display);
        s->display_next_event[display] = VIOC_NEXT_VSF;
        s->display_deadline[display] += vsync;
        if (++s->diagnostic_tick_count % 600 == 0) {
            qemu_log_mask(LOG_UNIMP,
                          "gen5w-vioc-frame: t=%" PRIu64 " tick=%" PRIu64
                          " status=%x/%x/%x mask=%x/%x/%x\n",
                          qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL),
                          s->diagnostic_tick_count,
                          s->r.disp_status[0], s->r.disp_status[1],
                          s->r.disp_status[2], s->r.mask[0], s->r.mask[1],
                          s->r.mask[2]);
        }
    }
    timer_mod(vioc_display_timer(s, display), s->display_deadline[display]);
    vioc_update_irq(s);
}

static void vioc_frame_tick(void *opaque)
{
    vioc_display_tick(opaque, 0);
}

static void vioc_frame1_tick(void *opaque)
{
    vioc_display_tick(opaque, 1);
}

static void vioc_frame2_tick(void *opaque)
{
    vioc_display_tick(opaque, 2);
}

static uint8_t vioc_clamp(int value) { return MIN(255, MAX(0, value)); }

static void vioc_yuv_to_rgb(int yy, int cb, int cr, uint8_t *out)
{
    out[0] = vioc_clamp(yy + ((116130*cb) >> 16));
    out[1] = vioc_clamp(yy - ((22554*cb + 46802*cr) >> 16));
    out[2] = vioc_clamp(yy + ((91881*cr) >> 16));
    out[3] = 0xff;
}

/* LK's fixed default offline path: RDMA13 -> WMIX3 -> WDMA3. Other
 * routes and blending remain unsupported. Complete only real DMA writes.
 * RDMA format 21 is planar YUV444. Formats 28/29 are NV12/NV21: one
 * full-width Y plane and one full-width interleaved chroma plane,
 * subsampled 2x in each direction (vioc_global.h and tccfb_ioctrl.h). */
static bool vioc_convert(Gen5WVIOC *s)
{
    uint32_t *r = &s->r.rdma_words[13*0x40];
    uint32_t *w = &s->r.wdma_words[3*0x40];
    unsigned width = w[2] & 0x1fff, height = (w[2] >> 16) & 0x1fff;
    unsigned ys = r[0x1c/4] & 0xffff, cs = r[0x1c/4] >> 16;
    unsigned stride = w[0x1c/4] & 0xffff;
    unsigned format = r[0] & 31;
    unsigned wformat = w[0] & 31;
    bool interleaved = format == 28 || format == 29;
    bool to_rgb = (w[0] & (1 << 17)) != 0;
    unsigned dcs = w[0x1c/4] >> 16;
    if ((r[0] & 0x10000000) == 0 || (format != 21 && !interleaved) ||
        (to_rgb && wformat != 12) ||
        (!to_rgb && (!interleaved || wformat != format)) ||
        !width || !height || width > 4096 || height > 4096 ||
        ys < width || cs < width ||
        (to_rgb && stride < width*4) ||
        (!to_rgb && (stride < width || dcs < width)) ||
        (interleaved && ((width | height) & 1))) { return false; }
    uint8_t *planes = g_malloc(width*3), *out = g_malloc(width*4);
    bool ok = true;
    for (unsigned y = 0; y < height && ok; y++) {
        if (interleaved && !to_rgb) {
            /* Straight NV12/NV21 copy: preserve the interleaved plane and
             * chroma order. This is the Android video writeback path. */
            if (dma_memory_read(&address_space_memory,
                                (uint64_t)r[0x0c/4] + y*ys,
                                planes, width,
                                MEMTXATTRS_UNSPECIFIED) != MEMTX_OK ||
                dma_memory_read(&address_space_memory,
                                (uint64_t)r[0x14/4] + (y/2)*cs,
                                planes + width, width,
                                MEMTXATTRS_UNSPECIFIED) != MEMTX_OK ||
                dma_memory_write(&address_space_memory,
                                 (uint64_t)w[3] + y*stride,
                                 planes, width,
                                 MEMTXATTRS_UNSPECIFIED) != MEMTX_OK ||
                dma_memory_write(&address_space_memory,
                                 (uint64_t)w[5] + (y/2)*dcs,
                                 planes + width, width,
                                 MEMTXATTRS_UNSPECIFIED) != MEMTX_OK) {
                ok = false;
            }
            continue;
        }
        if (interleaved) {
            if (dma_memory_read(&address_space_memory,
                                (uint64_t)r[0x0c/4] + y*ys,
                                planes, width,
                                MEMTXATTRS_UNSPECIFIED) != MEMTX_OK ||
                dma_memory_read(&address_space_memory,
                                (uint64_t)r[0x14/4] + (y/2)*cs,
                                planes + width, width,
                                MEMTXATTRS_UNSPECIFIED) != MEMTX_OK) {
                ok = false;
                break;
            }
            for (unsigned x = 0; x < width; x++) {
                int cb = planes[width + 2*(x/2) +
                                (format == 29 ? 1 : 0)] - 128;
                int cr = planes[width + 2*(x/2) +
                                (format == 29 ? 0 : 1)] - 128;
                vioc_yuv_to_rgb(planes[x], cb, cr, out + 4*x);
            }
        } else {
            for (unsigned i = 0; i < 3; i++) {
                unsigned off = i == 0 ? 0x0c : i == 1 ? 0x14 : 0x18;
                if (dma_memory_read(&address_space_memory,
                                    (uint64_t)r[off/4] + y*(i ? cs : ys),
                                    planes + width*i, width,
                                    MEMTXATTRS_UNSPECIFIED) != MEMTX_OK) {
                    ok = false;
                    break;
                }
            }
            if (!ok) { break; }
            for (unsigned x = 0; x < width; x++) {
                vioc_yuv_to_rgb(planes[x], planes[width+x]-128,
                                planes[width*2+x]-128, out + 4*x);
            }
        }
        ok = dma_memory_write(&address_space_memory,
                              (uint64_t)w[3] + y*stride,
                              out, width*4, MEMTXATTRS_UNSPECIFIED) == MEMTX_OK;
    }
    g_free(out); g_free(planes);
    return ok;
}

/* Stock scaler1 path: RDMA15 -> SC1 -> WMIX4 -> WDMA4. WDMA consumes
 * packed YUYV, with vertically upsampled chroma from the NV12 source.
 * Use nearest-neighbor scaling for the programmed destination and crop. */
static bool vioc_scaler_writeback(Gen5WVIOC *s)
{
    const uint32_t *r = &s->r.rdma_words[15 * 0x40];
    const uint32_t *sc = s->r.sc_words[1];
    const uint32_t *w = &s->r.wdma_words[4 * 0x40];
    unsigned sw = r[2] & 0x1fff, sh = (r[2] >> 16) & 0x1fff;
    unsigned dw = w[2] & 0x1fff, dh = (w[2] >> 16) & 0x1fff;
    unsigned scaled_w = sc[3] & 0x1fff, scaled_h = (sc[3] >> 16) & 0x1fff;
    unsigned xoff = sc[4] & 0x1fff, yoff = (sc[4] >> 16) & 0x1fff;
    unsigned ys = r[7] & 0xffff, cs = r[7] >> 16;
    unsigned ds = w[7] & 0xffff;
    unsigned format = r[0] & 31;

    if ((s->r.sc_path[1] & 0x800000ff) != 0x8000000f ||
        !(r[0] & (1u << 28)) || (format != 28 && format != 29) ||
        (w[0] & 31) != 26 || !sw || !sh || !dw || !dh ||
        ((sw | sh | dw) & 1) || MAX(sw, dw) > 4096 ||
        MAX(sh, dh) > 4096 || ys < sw || cs < sw || ds < dw * 2) {
        return false;
    }
    if (sc[0] & 1) {
        scaled_w = sw;
        scaled_h = sh;
    }
    if (xoff + dw > scaled_w || yoff + dh > scaled_h) {
        return false;
    }

    g_autofree uint8_t *row = g_malloc(2 * sw + 2 * dw);
    uint8_t *uv = row + sw;
    uint8_t *out = uv + sw;
    for (unsigned y = 0; y < dh; y++) {
        unsigned sy = (y + yoff) * sh / scaled_h;
        if (dma_memory_read(&address_space_memory,
                            (uint64_t)r[3] + sy * ys, row, sw,
                            MEMTXATTRS_UNSPECIFIED) != MEMTX_OK ||
            dma_memory_read(&address_space_memory,
                            (uint64_t)r[5] + (sy / 2) * cs, uv, sw,
                            MEMTXATTRS_UNSPECIFIED) != MEMTX_OK) {
            return false;
        }
        for (unsigned x = 0; x < dw; x += 2) {
            unsigned sx0 = (x + xoff) * sw / scaled_w;
            unsigned sx1 = (x + xoff + 1) * sw / scaled_w;
            unsigned chroma = sx0 & ~1u;
            unsigned order = format == 29;
            out[2 * x] = row[sx0];
            out[2 * x + 1] = uv[chroma + order];
            out[2 * x + 2] = row[sx1];
            out[2 * x + 3] = uv[chroma + (1 - order)];
        }
        if (dma_memory_write(&address_space_memory,
                             (uint64_t)w[3] + y * ds, out, dw * 2,
                             MEMTXATTRS_UNSPECIFIED) != MEMTX_OK) {
            return false;
        }
    }
    return true;
}

/*
 * Stock camera_videoin selects VIN0 and camera_wdma selects WDMA5.
 * Model the decoded NTSC frame at the WDMA output, after guest setup
 * of the VIN/VIQE/scaler path, using the requested output geometry.
 */
enum {
    CAMERA_WDMA = 5,
    CAMERA_CONTROL = 0x2d00,
    CAMERA_WDMA_IEN = 1u << 28,
    CAMERA_WDMA_CONT = 1u << 23,
    CAMERA_EOFR = 1u << 5,
    CAMERA_EOFF = 1u << 6,
    CAMERA_PERIOD_NS = 33366667, /* 30000/1001 Hz */
};

static bool vioc_camera_active(Gen5WVIOC *s)
{
    return s->camera && (s->r.vin_words[0] & 1) &&
           (s->r.wdma_words[CAMERA_WDMA * 0x40] & CAMERA_WDMA_IEN);
}

static void vioc_camera_tick(void *opaque)
{
    Gen5WVIOC *s = opaque;
    uint32_t *w = &s->r.wdma_words[CAMERA_WDMA * 0x40];

    if (!vioc_camera_active(s)) {
        /* A disable completes at the next frame boundary. */
        s->r.wdma_status[CAMERA_WDMA] |= CAMERA_EOFF;
    } else {
        if (gen5w_camera_dma(s->camera, w)) {
            w[0x10 / 4] = w[3];
            s->r.wdma_status[CAMERA_WDMA] |= CAMERA_EOFR | CAMERA_EOFF;
            if (!(w[0] & CAMERA_WDMA_CONT)) {
                w[0] &= ~CAMERA_WDMA_IEN;
            }
        }
        if (w[0] & CAMERA_WDMA_IEN) {
            timer_mod(s->camera_timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                                       CAMERA_PERIOD_NS);
        }
    }
    vioc_update_irq(s);
}

void gen5w_vioc_set_camera(DeviceState *vioc, const char *image,
                            const char *device, Error **errp)
{
    GEN5W_VIOC(vioc)->camera = gen5w_camera_new(image, device, errp);
}

static void vioc_wdma_complete(Gen5WVIOC *s, unsigned channel)
{
    /* vioc_wdma_set_image clears IRQSTS after enabling the channel. Publish
     * completion after that clear, not synchronously with WDMACTRL. */
    s->r.wdma_status[channel] |= 1u << 5;
    s->r.wdma_words[channel * 0x40] &= ~(1u << 28);
    vioc_update_irq(s);
}

static void vioc_wdma_done(void *opaque)
{
    vioc_wdma_complete(opaque, 3);
}

static void vioc_scaler_wdma_done(void *opaque)
{
    vioc_wdma_complete(opaque, 4);
}

static void vioc_present(Gen5WVIOC *s, uint32_t rdma[4][8], uint32_t ovp)
{
    /* A GPU writeback already in progress leaves the previous complete
     * frame visible until the next scanout. Never wait under the BQL. */
    if (s->framebuffer_lock && qemu_mutex_trylock(s->framebuffer_lock)) {
        return;
    }
    /* Display0 shows WMIX0 (RDMA0-3). The stock AVN profile uses OVP=24
     * (Image0-Image1-Image2-Image3 bottom to top); other profiles rotate
     * which RDMA is background. Decode background from OVP[4:3] as
     * bg = 3 - (OVP>>3), then remaining layers ascend. The largest valid
     * layer wins so a small video overlay does not shrink the console away
     * from fullscreen UI; ties prefer the topmost (e.g. fullscreen video
     * over fullscreen UI). Scanout accepts linear ARGB8888 and packed YUYV.
     * Invalid RAM spans are skipped without device
     * reads; with no valid layer the prior surface stays. */
    unsigned bg = 3 - ((ovp >> 3) & 3);
    unsigned order[4];
    order[0] = bg;
    unsigned at = 1;
    for (unsigned j = 0; j < 4; j++) {
        if (j != bg) { order[at++] = j; }
    }
    unsigned zrank[4];
    for (unsigned k = 0; k < 4; k++) { zrank[order[k]] = k; }
    unsigned cand[4];
    unsigned ncand = 0;
    for (unsigned i = 0; i < 4; i++) {
        const uint32_t *r = rdma[i];
        unsigned format = r[0] & 31;
        if (!(r[0] & (1u << 28)) || (format != 12 && format != 26)) {
            continue;
        }
        unsigned width = r[2] & 0x1fff, height = (r[2] >> 16) & 0x1fff;
        unsigned stride = r[0x1c / 4] & 0xffff;
        unsigned bpp = format == 12 ? 4 : 2;
        if (!width || !height || width > 4096 || height > 4096 ||
            stride < width * bpp || (format == 26 && (width & 1))) {
            continue;
        }
        cand[ncand++] = i;
    }
    /* Sort by area descending, z-rank descending (topmost first on ties). */
    for (unsigned a = 0; a < ncand; a++) {
        for (unsigned b = a + 1; b < ncand; b++) {
            const uint32_t *ra = rdma[cand[a]];
            const uint32_t *rb = rdma[cand[b]];
            unsigned aa = (ra[2] & 0x1fff) * ((ra[2] >> 16) & 0x1fff);
            unsigned ab = (rb[2] & 0x1fff) * ((rb[2] >> 16) & 0x1fff);
            if (ab > aa ||
                (ab == aa && zrank[cand[b]] > zrank[cand[a]])) {
                unsigned t = cand[a]; cand[a] = cand[b]; cand[b] = t;
            }
        }
    }
    for (unsigned c = 0; c < ncand; c++) {
        unsigned i = cand[c];
        const uint32_t *r = rdma[i];
        unsigned width = r[2] & 0x1fff, height = (r[2] >> 16) & 0x1fff;
        unsigned stride = r[0x1c / 4] & 0xffff;
        bool yuyv = (r[0] & 31) == 26;
        /* Scanout is RAM-only. Validate the complete strided span before
         * changing the surface; an invalid source must neither read MMIO
         * nor show a partial frame. Hold one native RAM mapping per pick. */
        uint64_t span = (uint64_t)(height - 1) * stride + width * (yuyv ? 2 : 4);
        MemoryRegionSection section =
            memory_region_find(get_system_memory(), r[3], span);
        if (!section.mr) { continue; }
        if (!memory_region_is_ram(section.mr) ||
            int128_lt(section.size, int128_make64(span))) {
            memory_region_unref(section.mr);
            continue;
        }
        const uint8_t *pixels =
            (const uint8_t *)memory_region_get_ram_ptr(section.mr) +
            section.offset_within_region;
        bool resized = qemu_console_get_width(s->console, 0) != width ||
                       qemu_console_get_height(s->console, 0) != height;
        if (resized) {
            qemu_console_resize(s->console, width, height);
        }
        DisplaySurface *surface = qemu_console_surface(s->console);
        unsigned first_dirty = height, last_dirty = 0;
        for (unsigned y = 0; y < height; y++) {
            uint8_t *out = surface_data(surface) + y * surface_stride(surface);
            const uint8_t *in = pixels + y * stride;
            if (yuyv) {
                for (unsigned x = 0; x < width; x += 2) {
                    int cb = in[2 * x + 1] - 128;
                    int cr = in[2 * x + 3] - 128;
                    vioc_yuv_to_rgb(in[2 * x], cb, cr, out + 4 * x);
                    vioc_yuv_to_rgb(in[2 * x + 2], cb, cr, out + 4 * x + 4);
                }
            } else {
                /* Skip identical rows before notifying display listeners. */
                if (!resized && memcmp(out, in, width * 4) == 0) {
                    continue;
                }
                memcpy(out, in, width * 4);
            }
            first_dirty = MIN(first_dirty, y);
            last_dirty = y;
        }
        memory_region_unref(section.mr);
        if (first_dirty < height) {
            dpy_gfx_update(s->console, 0, first_dirty, width,
                           last_dirty - first_dirty + 1);
        }
        break;
    }
    if (s->framebuffer_lock) {
        qemu_mutex_unlock(s->framebuffer_lock);
    }
}

void gen5w_vioc_set_fast_writes(DeviceState *vioc, bool enabled)
{
    GEN5W_VIOC(vioc)->fast_writes = enabled;
}

void gen5w_vioc_set_framebuffer_lock(DeviceState *vioc, QemuMutex *lock)
{
    GEN5W_VIOC(vioc)->framebuffer_lock = lock;
}

static void vioc_gfx_update(void *opaque)
{
    Gen5WVIOC *s = opaque;
    if (!(s->r.disp_words[0] & 1)) {
        /* The untimed console path also displays the boot splash and
         * supports explicit framebuffer readback while timing is disabled. */
        uint32_t rdma[4][8];
        for (unsigned i = 0; i < 4; i++) {
            memcpy(rdma[i], &s->r.rdma_words[i * 0x40], sizeof(rdma[i]));
        }
        vioc_present(s, rdma, s->r.wmix_words[0][0]);
    }
}
static const GraphicHwOps vioc_gfx_ops = { .gfx_update = vioc_gfx_update };
/*
 * Configuration words that latch a mask of the written value and cannot
 * change an IRQ or schedule a device event. Keep command and status words
 * out of this table, including the DMA current-address register.
 */
static const uint32_t *vioc_config_word(const Gen5WVIOC *s, hwaddr addr)
{
    unsigned bank = addr >> 8;
    unsigned offset = addr & 0xff;
    unsigned word = offset / 4;
    if (bank >= 4 && bank < 0x16 && offset && offset <= 0x24) {
        return &s->r.rdma_words[(bank - 4) * 0x40 + word];
    }
    if (bank >= 0x18 && bank < 0x1f && offset < 0x38) {
        return &s->r.wmix_words[bank - 0x18][word];
    }
    if (bank >= 0x20 && bank < 0x28 && offset < 0x18) {
        return &s->r.sc_words[bank - 0x20][word];
    }
    if (bank >= 0x28 && bank < 0x31 &&
        (offset == 8 || offset == 0xc || (offset >= 0x14 && offset <= 0x1c))) {
        return &s->r.wdma_words[(bank - 0x28) * 0x40 + word];
    }
    return NULL;
}

static void vioc_publish_config(Gen5WVIOC *s)
{
    if (!s->fast_writes) {
        return;
    }
    seqlock_write_begin(&s->poll_seq);
    for (unsigned bank = 0; bank < ARRAY_SIZE(s->poll_config); bank++) {
        for (unsigned word = 0; word < ARRAY_SIZE(s->poll_config[0]); word++) {
            const uint32_t *value = vioc_config_word(s, bank * 0x100 + word * 4);
            if (value) {
                qatomic_set(&s->poll_config[bank][word], *value);
            }
        }
    }
    seqlock_write_end(&s->poll_seq);
}

static MemTxResult vioc_read(void *opaque, hwaddr addr, uint64_t *value,
                              unsigned size, MemTxAttrs attrs)
{
    Gen5WVIOC *s = opaque;
    uint32_t word = 0;
    if (!vioc_access(&s->r, addr, size, false, &word)) {
        qemu_log_mask(LOG_UNIMP, "gen5w-vioc: unsupported read 0x%" HWADDR_PRIx "\n", addr);
        return MEMTX_ERROR;
    }
    *value = word;
    return MEMTX_OK;
}
static MemTxResult vioc_write(void *opaque, hwaddr addr, uint64_t value,
                               unsigned size, MemTxAttrs attrs)
{
    Gen5WVIOC *s = opaque;
    uint32_t word = value;
    unsigned display = addr / 0x100;
    unsigned offset = addr % 0x100;
    bool display_timing = display < 3 &&
                          (offset == 0 || (offset >= 0x08 && offset <= 0x18));
    uint32_t old_timing = 0;
    bool camera_was_active = (addr == CAMERA_CONTROL || addr == 0x4000) &&
                             vioc_camera_active(s);

    if (display_timing) {
        old_timing = s->r.disp_words[addr / 4];
    }
    if (!vioc_access(&s->r, addr, size, true, &word)) {
        qemu_log_mask(LOG_UNIMP, "gen5w-vioc: unsupported write 0x%" HWADDR_PRIx "\n", addr);
        return MEMTX_ERROR;
    }
    if (s->fast_writes) {
        const uint32_t *config = vioc_config_word(s, addr);
        if (config) {
            qatomic_set(&s->poll_config[addr >> 8][(addr & 0xff) / 4], *config);
            return MEMTX_OK;
        }
    }
    if (addr == 0xa0d4 || addr == 0xa0d8 || addr == 0xa0dc || addr == 0xa12c) {
        vioc_publish_config(s);
    }
    if (addr == 0xa0d8) {
        for (unsigned i = 0; i < 4; i++) {
            if (word & (1u << i)) {
                memset(s->scanout_rdma[i], 0, sizeof(s->scanout_rdma[i]));
            }
        }
    }
    if (addr == 0x2b00) {
        timer_del(s->wdma_timer);
        if (word & (1u << 28)) {
            if (vioc_convert(s)) {
                timer_mod(s->wdma_timer,
                          qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 1000000);
            } else {
                uint32_t *rdma = &s->r.rdma_words[13 * 0x40];
                uint32_t *wdma = &s->r.wdma_words[3 * 0x40];
                qemu_log_mask(LOG_UNIMP,
                              "gen5w-vioc: WDMA3 failed: RDMA13 ctrl=%08x "
                              "size=%08x stride=%08x, WDMA3 ctrl=%08x "
                              "size=%08x stride=%08x\n",
                              rdma[0], rdma[2], rdma[7],
                              wdma[0], wdma[2], wdma[7]);
            }
        }
    }
    if (addr == 0xa0dc && (word & (1u << 3))) {
        timer_del(s->wdma_timer);
    }
    if (addr == 0x2c00) {
        timer_del(s->scaler_wdma_timer);
        if (word & (1u << 28)) {
            if (vioc_scaler_writeback(s)) {
                timer_mod(s->scaler_wdma_timer,
                          qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 1000000);
            } else {
                qemu_log_mask(LOG_UNIMP, "gen5w-vioc: unsupported WDMA4 conversion\n");
            }
        }
    }
    if (addr == 0xa0dc && (word & (1u << 4))) {
        timer_del(s->scaler_wdma_timer);
    }
    if ((addr == CAMERA_CONTROL || addr == 0x4000) &&
        (vioc_camera_active(s) || camera_was_active) &&
        !timer_pending(s->camera_timer)) {
        timer_mod(s->camera_timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                                   CAMERA_PERIOD_NS);
    }
    if (s->camera && addr == 0xa0dc && (word & (1u << CAMERA_WDMA))) {
        timer_del(s->camera_timer);
        s->r.wdma_mask[CAMERA_WDMA] = 0x1ff;
    }
    if (display_timing) {
        uint32_t new_timing = s->r.disp_words[addr / 4];
        if (!offset && vioc_display_disable_requested(old_timing, new_timing)) {
            vioc_disable_display(s, display);
        } else if ((old_timing ^ new_timing) & (offset ? UINT32_MAX : 1)) {
            /* Framebuffer commits can rewrite DCTRL every frame. An
             * unchanged LEN does not restart the running scanout. */
            vioc_schedule_display(s, display);
        }
    }
    vioc_update_irq(s);
    return MEMTX_OK;
}
static bool vioc_try_read_u32(void *opaque, hwaddr addr, uint32_t *value)
{
    Gen5WVIOC *s = opaque;
    hwaddr bank = addr >> 8;
    unsigned offset = addr & 0xff;
    const uint32_t *word;
    const uint64_t *expires = NULL;

    if (bank < 3 && (offset == 0 || offset == 0x50)) {
        word = offset ? &s->poll_disp[bank] : &s->poll_disp_ctrl[bank];
        expires = &s->poll_frame_deadline[bank];
    } else if (bank >= 4 && bank < 0x16 && (offset == 0 || offset == 0x28)) {
        unsigned channel = bank - 4;
        word = offset ? &s->poll_rdma[channel] : &s->poll_rdma_ctrl[channel];
        if (channel < 12) {
            expires = &s->poll_frame_deadline[channel / 4];
        }
    } else if (s->fast_writes && vioc_config_word(s, addr)) {
        word = &s->poll_config[bank][offset / 4];
    } else if (bank >= 0x28 && bank < 0x31 && (offset == 0 || offset == 0x40)) {
        unsigned channel = bank - 0x28;
        word = offset ? &s->poll_wdma[channel] : &s->poll_wdma_ctrl[channel];
        if (channel == 3 || channel == 4) {
            expires = &s->poll_wdma_deadline[channel - 3];
        }
    } else if (bank >= 0x140 && bank < 0x143 && offset == 0) {
        word = &s->poll_wdma_ctrl[9 + bank - 0x140];
    } else if ((addr >= 0xa000 && addr <= 0xa008) ||
               (addr >= 0xa010 && addr <= 0xa018)) {
        word = &s->poll_sources[(addr & 0x0f) / 4];
        expires = &s->poll_next_deadline;
    } else {
        return false;
    }

    unsigned seq = seqlock_read_begin(&s->poll_seq);
    *value = qatomic_read(word);
    uint64_t deadline = expires ? qatomic_read(expires) : UINT64_MAX;
    /* A due callback can change the snapshot. Retry through MMIO. */
    bool due = deadline != UINT64_MAX &&
               (uint64_t)qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) >= deadline;
    return !due && !seqlock_read_retry(&s->poll_seq, seq);
}
static bool vioc_try_noop_write_u32(void *opaque, hwaddr addr, uint32_t value)
{
    Gen5WVIOC *s = opaque;
    hwaddr bank = addr >> 8;
    uint32_t previous;

    /*
     * An unchanged display, RDMA or mixer control word has no write effect.
     * The poll snapshot also rejects a due display event that could consume
     * a pending RDMA update. Status, reset and WDMA commands stay serialized.
     */
    return s->fast_writes &&
           (vioc_config_word(s, addr) ||
            (!(addr & 0xff) && (bank < 3 || (bank >= 4 && bank < 0x16)))) &&
           vioc_try_read_u32(s, addr, &previous) && previous == value;
}

static const MemoryRegionOps vioc_ops = {
    .try_read_u32 = vioc_try_read_u32,
    .try_noop_write_u32 = vioc_try_noop_write_u32,
    .read_with_attrs = vioc_read, .write_with_attrs = vioc_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static void vioc_reset(DeviceState *dev)
{
    Gen5WVIOC *s = GEN5W_VIOC(dev);
    timer_del(s->frame_timer);
    for (unsigned i = 0; i < 2; i++) {
        timer_del(s->frame_timer_12[i]);
    }
    memset(s->display_next_event, 0, sizeof(s->display_next_event));
    memset(s->display_deadline, 0, sizeof(s->display_deadline));
    timer_del(s->wdma_timer);
    timer_del(s->scaler_wdma_timer);
    timer_del(s->camera_timer);
    s->diagnostic_tick_count = 0;
    s->diagnostic_last_enabled = false;
    memset(s->scanout_rdma, 0, sizeof(s->scanout_rdma));
    s->scanout_ovp = 0;
    memset(&s->r, 0, sizeof(s->r));
    /*
     * LK can leave VIN0/WDMA5 running through the kernel handoff.
     * The capture IRQ stays locally masked until a driver asks for it.
     */
    if (s->camera) {
        s->r.wdma_mask[CAMERA_WDMA] = 0x1ff;
    }
    /* Every group's three IRQMASKSET words reset to all ones. Local status
     * remains visible while its output IRQ is masked. */
    for (unsigned i = 0; i < 3; i++) {
        s->r.mask[i] = UINT32_MAX;
        for (unsigned bank = 0; bank < 3; bank++) {
            s->r.mask_123[i][bank] = UINT32_MAX;
        }
    }
    for (unsigned i = 0; i < 18; i++) {
        vioc_rdma_reset(&s->r, i);
    }
    vioc_publish_config(s);
    vioc_update_irq(s);
}
static int vioc_pre_load(void *opaque)
{
    vioc_reset(DEVICE(opaque));
    return 0;
}

static int vioc_post_load(void *opaque, int version_id)
{
    Gen5WVIOC *s = opaque;
    if (version_id < 17) {
        for (unsigned i = 0; i < 4; i++) {
            memcpy(s->scanout_rdma[i], &s->r.rdma_words[i * 0x40],
                   sizeof(s->scanout_rdma[i]));
        }
        s->scanout_ovp = s->r.wmix_words[0][0];
    }
    if (s->r.disp_words[0] & 1) {
        vioc_present(s, s->scanout_rdma, s->scanout_ovp);
    }
    if (version_id < 15) {
        /* Older streams cannot contain this feature's request or device EOF. */
        s->r.rdma_disable_pending = 0;
        for (unsigned i = 0; i < 18; i++) {
            s->r.rdma_words[i * 0x40 + 0x28 / 4] &= ~VIOC_RDMA_SDEOF;
        }
    }
    s->r.rdma_disable_pending &= 0xfff;
    for (unsigned i = 0; i < 12; i++) {
        if (s->r.rdma_words[i * 0x40] & VIOC_RDMA_IEN) {
            s->r.rdma_disable_pending &= ~(1u << i);
        }
    }
    for (unsigned i = 0; i < 3; i++) {
        QEMUTimer *timer = vioc_display_timer(s, i);
        bool enabled = (s->r.disp_words[i * 0x40] & 1) != 0;
        bool disable_pending = !enabled &&
                               s->display_next_event[i] == VIOC_NEXT_DD &&
                               s->display_deadline[i] > 0;
        if (version_id < 14 || s->display_next_event[i] > VIOC_NEXT_DD ||
            (!enabled && !disable_pending) ||
            (enabled && s->display_next_event[i] == VIOC_NEXT_DD) ||
            s->display_deadline[i] <= 0) {
            /* Legacy streams have only a shared 60 Hz deadline and cannot
             * contain DD. Never carry that deadline into a new event. */
            vioc_schedule_display(s, i);
            continue;
        }
        /* Rebuild one pending timer from the migrated per-display phase and
         * deadline. VIOC_NEXT_DD fits the existing v14 fields, so an in-flight
         * disable resumes once without adding or resizing migration arrays. */
        timer_del(timer);
        timer_mod(timer, s->display_deadline[i]);
    }
    if (s->camera && version_id < 19) {
        s->r.wdma_mask[CAMERA_WDMA] = 0x1ff;
        if (vioc_camera_active(s)) {
            timer_mod(s->camera_timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                                       CAMERA_PERIOD_NS);
        }
    }
    if (!s->camera) {
        timer_del(s->camera_timer);
    }
    vioc_publish_config(s);
    vioc_update_irq(s);
    return 0;
}

static const VMStateDescription vmstate_vioc = {
    .name = TYPE_GEN5W_VIOC, .version_id = 19, .minimum_version_id = 2,
    .pre_load = vioc_pre_load,
    .post_load = vioc_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(r.mask, Gen5WVIOC, 3),
        VMSTATE_UINT32_ARRAY(r.select, Gen5WVIOC, 3),
        VMSTATE_UINT32_2DARRAY_V(r.mask_123, Gen5WVIOC, 3, 3, 13),
        VMSTATE_UINT32_2DARRAY_V(r.select_123, Gen5WVIOC, 3, 3, 13),
        VMSTATE_UINT32_ARRAY(r.disp_mask, Gen5WVIOC, 3),
        VMSTATE_UINT32_ARRAY(r.disp_status, Gen5WVIOC, 3),
        VMSTATE_UINT32_ARRAY(r.wdma_mask, Gen5WVIOC, 9),
        VMSTATE_UINT32_ARRAY(r.wdma_status, Gen5WVIOC, 9),
        VMSTATE_UINT32_ARRAY_V(r.wdma_high_mask, Gen5WVIOC, 3, 12),
        VMSTATE_UINT32_ARRAY_V(r.wdma_high_status, Gen5WVIOC, 3, 12),
        VMSTATE_UINT32_ARRAY(r.vin, Gen5WVIOC, 4),
        VMSTATE_UINT32_ARRAY(r.rdma_words, Gen5WVIOC, 0x1200 / 4),
        VMSTATE_UINT32_ARRAY(r.disp_words, Gen5WVIOC, 0x300 / 4),
        VMSTATE_UINT32_ARRAY(r.wdma_words, Gen5WVIOC, 0x900 / 4),
        VMSTATE_UINT32_ARRAY_V(r.wdma_high_words, Gen5WVIOC, 0x300 / 4, 12),
        VMSTATE_UINT32_ARRAY(r.vin_words, Gen5WVIOC, 0x4000 / 4),
        VMSTATE_UINT32_ARRAY_V(r.lut_words, Gen5WVIOC, 0x800 / 4, 18),
        VMSTATE_UINT32_ARRAY_V(r.softreset, Gen5WVIOC, 5, 5),
        VMSTATE_UINT32_V(r.swr4, Gen5WVIOC, 12),
        VMSTATE_UINT32_ARRAY_V(r.cfg_misc, Gen5WVIOC, 2, 6),
        VMSTATE_UINT32_V(r.cfg_03c, Gen5WVIOC, 7),
        VMSTATE_UINT32_V(r.outcfg, Gen5WVIOC, 3),
        VMSTATE_UINT32_2DARRAY_V(r.wmix_words, Gen5WVIOC, 7, 0x6c / 4, 3),
        VMSTATE_UINT32_2DARRAY_V(r.wmix_mpat, Gen5WVIOC, 7, 3, 11),
        VMSTATE_UINT32_2DARRAY_V(r.sc_words, Gen5WVIOC, 8, 0x20 / 4, 8),
        VMSTATE_UINT32_ARRAY_V(r.sc_path, Gen5WVIOC, 9, 8),
        VMSTATE_UINT32_ARRAY_V(r.cfg_words, Gen5WVIOC, 0x140, 16),
        VMSTATE_TIMER_PTR_V(frame_timer, Gen5WVIOC, 4),
        VMSTATE_TIMER_PTR_V(frame_timer_12[0], Gen5WVIOC, 14),
        VMSTATE_TIMER_PTR_V(frame_timer_12[1], Gen5WVIOC, 14),
        VMSTATE_UINT8_ARRAY_V(display_next_event, Gen5WVIOC, 3, 14),
        VMSTATE_INT64_ARRAY_V(display_deadline, Gen5WVIOC, 3, 14),
        VMSTATE_UINT32_V(r.rdma_disable_pending, Gen5WVIOC, 15),
        VMSTATE_TIMER_PTR_V(wdma_timer, Gen5WVIOC, 9),
        VMSTATE_TIMER_PTR_V(scaler_wdma_timer, Gen5WVIOC, 10),
        VMSTATE_UINT32_2DARRAY_V(scanout_rdma, Gen5WVIOC, 4, 8, 17),
        VMSTATE_UINT32_V(scanout_ovp, Gen5WVIOC, 17),
        VMSTATE_TIMER_PTR_V(camera_timer, Gen5WVIOC, 19),
        VMSTATE_END_OF_LIST()
    }
};
static void vioc_init(Object *obj)
{
    Gen5WVIOC *s = GEN5W_VIOC(obj);
    memory_region_init_io(&s->backing, obj, &vioc_ops, s, "gen5w.vioc-storage", 0x100210);
    memory_region_init_alias(&s->regs, obj, "gen5w.vioc", &s->backing, 0, 0x14300);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
    memory_region_init_alias(&s->outcfg, obj, "gen5w.vioc-outcfg", &s->backing,
                             0x10020c, 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->outcfg);

    for (unsigned i = 0; i < 4; i++) {
        sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->irq[i]);
    }

}
static void vioc_realize(DeviceState *dev, Error **errp)
{
    Gen5WVIOC *s = GEN5W_VIOC(dev);
    s->frame_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, vioc_frame_tick, s);
    s->frame_timer_12[0] = timer_new_ns(QEMU_CLOCK_VIRTUAL, vioc_frame1_tick, s);
    s->frame_timer_12[1] = timer_new_ns(QEMU_CLOCK_VIRTUAL, vioc_frame2_tick, s);
    s->wdma_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, vioc_wdma_done, s);
    s->scaler_wdma_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL,
                                       vioc_scaler_wdma_done, s);
    s->camera_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, vioc_camera_tick, s);
    s->console = graphic_console_init(dev, 0, &vioc_gfx_ops, s);
}
static void vioc_finalize(Object *obj)
{
    Gen5WVIOC *s = GEN5W_VIOC(obj);
    timer_free(s->frame_timer);
    for (unsigned i = 0; i < 2; i++) {
        timer_free(s->frame_timer_12[i]);
    }
    timer_free(s->wdma_timer);
    timer_free(s->scaler_wdma_timer);
    timer_free(s->camera_timer);
    gen5w_camera_free(s->camera);
}

static void vioc_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, vioc_reset);
    dc->vmsd = &vmstate_vioc;
    dc->realize = vioc_realize;
}
static const TypeInfo vioc_type = {
    .name = TYPE_GEN5W_VIOC, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WVIOC), .instance_init = vioc_init,
    .class_init = vioc_class_init, .instance_finalize = vioc_finalize,
};
static void register_vioc(void) { type_register_static(&vioc_type); }
type_init(register_vioc)
#endif
