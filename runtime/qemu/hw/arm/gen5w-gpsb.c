/* SPDX-License-Identifier: GPL-2.0-or-later */
/* GPSB0-2 master loopback PIO FIFOs, bounded dedicated DMA and shared windows.
 * RX/TX FIFOs are 16 entries for 8/16-bit and 8 entries for 32-bit transfers.
 * DMA supports one normal-mode master packet, with idle-high input on an
 * unconnected bus. Multi-packet/continuous/TSIF engines remain absent.
 * Unimplemented registers retain aligned-32 RW storage.
 * See tests/qemu/test_gpsb.py for the validated storage profile. */
#include "qemu/osdep.h"
#include "qemu/log.h"
#include "qemu/timer.h"
#include "qemu/bswap.h"
#include "system/address-spaces.h"
#include "hw/sysbus.h"
#include "hw/irq.h"
#include "migration/vmstate.h"
#include "qom/object.h"

#define TYPE_GEN5W_GPSB "gen5w-tcc803x-gpsb"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WGPSB, GEN5W_GPSB)

#define GPSB_CHANNELS 3
#define GPSB_FIFO_MAX_DEPTH 16
#define GPSB_FIFO_32_DEPTH 8
#define GPSB_DMA_DELAY_NS (10 * 1000 * 1000)

#define GPSB_PORT 0x00
#define GPSB_STAT 0x04
#define GPSB_INTEN 0x08
#define GPSB_MODE 0x0c
#define GPSB_TXBASE 0x20
#define GPSB_RXBASE 0x24
#define GPSB_PACKET 0x28
#define GPSB_DMACTR 0x2c
#define GPSB_DMASTR 0x30
#define GPSB_DMAICR 0x34
#define GPSB_PORTCFG_CIRQST 0x0c
#define GPSB_ACCESS_CIRQST 0x1c

#define GPSB_STAT_RTH BIT(0)
#define GPSB_STAT_WTH BIT(1)
#define GPSB_STAT_RNE BIT(2)
#define GPSB_STAT_WE BIT(3)
#define GPSB_STAT_RF BIT(4)
#define GPSB_STAT_LEVEL_MASK 0x1f
#define GPSB_STAT_CNT_MASK 0x1f1f0000

#define GPSB_MODE_CRF BIT(15)
#define GPSB_MODE_CWF BIT(14)
#define GPSB_MODE_BWS_MASK (0x1f << 8)
#define GPSB_MODE_LB BIT(6)
#define GPSB_MODE_EN BIT(3)
#define GPSB_MODE_SLV BIT(2)
#define GPSB_MODE_MD_MASK 0x3

#define GPSB_INTEN_DW BIT(31)
#define GPSB_INTEN_DR BIT(30)

#define GPSB_PACKET_SIZE_MASK 0x1fff
#define GPSB_PACKET_MAX_SIZE GPSB_PACKET_SIZE_MASK

#define GPSB_DMACTR_DTE BIT(31)
#define GPSB_DMACTR_DRE BIT(30)
#define GPSB_DMACTR_CT BIT(29)
#define GPSB_DMACTR_END BIT(28)
#define GPSB_DMACTR_MP BIT(19)
#define GPSB_DMACTR_MS BIT(18)
#define GPSB_DMACTR_TXAM_MASK (0x3 << 16)
#define GPSB_DMACTR_RXAM_MASK (0x3 << 14)
#define GPSB_DMACTR_MD_MASK (0x3 << 4)
#define GPSB_DMACTR_PCLR BIT(2)
#define GPSB_DMACTR_TSIF BIT(1)
#define GPSB_DMACTR_EN BIT(0)
#define GPSB_DMACTR_UNSUPPORTED_MASK \
    (GPSB_DMACTR_CT | GPSB_DMACTR_MP | GPSB_DMACTR_MS | \
     GPSB_DMACTR_MD_MASK | GPSB_DMACTR_TSIF)

#define GPSB_DMASTR_TXPCNT_MASK 0x1fff
#define GPSB_DMASTR_RXPCNT_SHIFT 17

#define GPSB_DMAICR_ISD BIT(29)
#define GPSB_DMAICR_ISP BIT(28)
#define GPSB_DMAICR_IRQS BIT(20)
#define GPSB_DMAICR_IED BIT(17)
#define GPSB_DMAICR_IEP BIT(16)
#define GPSB_DMAICR_IRQPCNT_MASK 0x1fff
#define GPSB_DMAICR_W1C_MASK (GPSB_DMAICR_ISD | GPSB_DMAICR_ISP)

typedef struct GPSBWindow {
    uint32_t *words;
    hwaddr base;
    Gen5WGPSB *owner;
    int channel;
} GPSBWindow;

typedef struct GPSBDMAContext {
    Gen5WGPSB *owner;
    unsigned channel;
} GPSBDMAContext;

struct Gen5WGPSB {
    SysBusDevice parent_obj;
    MemoryRegion regs[5];
    GPSBWindow windows[5];
    uint32_t gpsb1[14];
    uint32_t gpsb2[14];
    uint32_t port[8];
    uint32_t access[33];
    uint32_t gpsb0[14];
    uint32_t rx_fifo[GPSB_CHANNELS * GPSB_FIFO_MAX_DEPTH];
    uint32_t tx_fifo[GPSB_CHANNELS * GPSB_FIFO_MAX_DEPTH];
    uint8_t rx_head[GPSB_CHANNELS];
    uint8_t tx_head[GPSB_CHANNELS];
    uint8_t rx_count[GPSB_CHANNELS];
    uint8_t tx_count[GPSB_CHANNELS];
    uint16_t tx_packet_count[GPSB_CHANNELS];
    uint16_t rx_packet_count[GPSB_CHANNELS];
    uint32_t dma_offset[GPSB_CHANNELS];
    uint8_t dma_active[GPSB_CHANNELS];
    QEMUTimer *dma_timer[GPSB_CHANNELS];
    GPSBDMAContext dma_context[GPSB_CHANNELS];
    qemu_irq irq[GPSB_CHANNELS];
};

static uint32_t *gpsb_channel_regs(Gen5WGPSB *s, unsigned channel)
{
    switch (channel) {
    case 0:
        return s->gpsb0;
    case 1:
        return s->gpsb1;
    default:
        return s->gpsb2;
    }
}

static unsigned gpsb_fifo_depth(Gen5WGPSB *s, unsigned channel)
{
    uint32_t mode = gpsb_channel_regs(s, channel)[GPSB_MODE / 4];
    unsigned width = ((mode & GPSB_MODE_BWS_MASK) >> 8) + 1;

    return width == 32 ? GPSB_FIFO_32_DEPTH : GPSB_FIFO_MAX_DEPTH;
}

static uint32_t gpsb_status(Gen5WGPSB *s, unsigned channel)
{
    uint32_t *regs = gpsb_channel_regs(s, channel);
    unsigned rx_count = s->rx_count[channel];
    unsigned tx_count = s->tx_count[channel];
    unsigned rx_threshold = (regs[GPSB_INTEN / 4] >> 16) & 7;
    unsigned tx_threshold = (regs[GPSB_INTEN / 4] >> 20) & 7;
    uint32_t status = regs[GPSB_STAT / 4] &
                      ~(GPSB_STAT_LEVEL_MASK | GPSB_STAT_CNT_MASK);

    status |= (rx_count << 16) | (tx_count << 24);
    if (rx_count) {
        status |= GPSB_STAT_RNE;
    }
    if (rx_count >= gpsb_fifo_depth(s, channel)) {
        status |= GPSB_STAT_RF;
    }
    if (!tx_count) {
        status |= GPSB_STAT_WE;
    }
    if (rx_count > rx_threshold) {
        status |= GPSB_STAT_RTH;
    }
    if (tx_count < tx_threshold) {
        status |= GPSB_STAT_WTH;
    }
    return status;
}

static bool gpsb_dma_irq_pending(Gen5WGPSB *s, unsigned channel)
{
    uint32_t icr = gpsb_channel_regs(s, channel)[GPSB_DMAICR / 4];

    return ((icr & GPSB_DMAICR_ISD) && (icr & GPSB_DMAICR_IED)) ||
           ((icr & GPSB_DMAICR_ISP) && (icr & GPSB_DMAICR_IEP));
}

static uint32_t gpsb_cirqst(Gen5WGPSB *s)
{
    uint32_t status = 0;

    for (unsigned i = 0; i < GPSB_CHANNELS; i++) {
        if (gpsb_dma_irq_pending(s, i)) {
            status |= 1u << (2 * i + 1); /* ISTDn is active high. */
        }
    }
    return status;
}

static bool gpsb_is_cirqst(GPSBWindow *w, hwaddr offset)
{
    /* Stock tcc-spi reads CIRQST through the shared port-config window. */
    return (w->words == w->owner->port && offset == GPSB_PORTCFG_CIRQST) ||
           (w->words == w->owner->access && offset == GPSB_ACCESS_CIRQST);
}

static void gpsb_update_irq(Gen5WGPSB *s, unsigned channel)
{
    uint32_t *regs = gpsb_channel_regs(s, channel);
    bool level = gpsb_status(s, channel) & regs[GPSB_INTEN / 4] &
                 GPSB_STAT_LEVEL_MASK;

    qemu_set_irq(s->irq[channel], level || gpsb_dma_irq_pending(s, channel));
}

static void gpsb_dma_cancel(Gen5WGPSB *s, unsigned channel)
{
    timer_del(s->dma_timer[channel]);
    s->dma_active[channel] = 0;
    s->dma_offset[channel] = 0;
}

static void gpsb_clear_rx(Gen5WGPSB *s, unsigned channel)
{
    s->rx_head[channel] = 0;
    s->rx_count[channel] = 0;
    memset(&s->rx_fifo[channel * GPSB_FIFO_MAX_DEPTH], 0,
           GPSB_FIFO_MAX_DEPTH * sizeof(s->rx_fifo[0]));
}

static void gpsb_clear_tx(Gen5WGPSB *s, unsigned channel)
{
    s->tx_head[channel] = 0;
    s->tx_count[channel] = 0;
    memset(&s->tx_fifo[channel * GPSB_FIFO_MAX_DEPTH], 0,
           GPSB_FIFO_MAX_DEPTH * sizeof(s->tx_fifo[0]));
}

static void gpsb_loopback_write(Gen5WGPSB *s, unsigned channel,
                                uint32_t value)
{
    uint32_t mode = gpsb_channel_regs(s, channel)[GPSB_MODE / 4];
    unsigned width = ((mode & GPSB_MODE_BWS_MASK) >> 8) + 1;
    unsigned depth = gpsb_fifo_depth(s, channel);
    unsigned shift;
    uint32_t aligned;
    unsigned rx_tail;

    if ((mode & (GPSB_MODE_LB | GPSB_MODE_EN)) !=
            (GPSB_MODE_LB | GPSB_MODE_EN) ||
        (mode & (GPSB_MODE_SLV | GPSB_MODE_MD_MASK)) ||
        (width != 8 && width != 16 && width != 32) ||
        s->rx_count[channel] >= depth ||
        s->tx_count[channel] >= depth) {
        return;
    }

    shift = 32 - width;
    aligned = shift ? value & (UINT32_MAX << shift) : value;
    s->tx_fifo[channel * GPSB_FIFO_MAX_DEPTH + s->tx_head[channel]] = aligned;
    s->tx_head[channel] = (s->tx_head[channel] + 1) % depth;
    s->tx_count[channel]++;

    rx_tail = (s->rx_head[channel] + s->rx_count[channel]) % depth;
    s->rx_fifo[channel * GPSB_FIFO_MAX_DEPTH + rx_tail] = aligned;
    s->rx_count[channel]++;
}

static uint32_t gpsb_loopback_read(Gen5WGPSB *s, unsigned channel)
{
    uint32_t value;

    if (!s->rx_count[channel]) {
        return 0;
    }
    value = s->rx_fifo[channel * GPSB_FIFO_MAX_DEPTH + s->rx_head[channel]];
    s->rx_head[channel] = (s->rx_head[channel] + 1) %
                          gpsb_fifo_depth(s, channel);
    s->rx_count[channel]--;
    return value;
}

static void gpsb_dma_tx_consumed(Gen5WGPSB *s, unsigned channel)
{
    if (s->tx_count[channel]) {
        s->tx_head[channel] = (s->tx_head[channel] + 1) %
                              gpsb_fifo_depth(s, channel);
        s->tx_count[channel]--;
    }
}

static bool gpsb_dma_config(Gen5WGPSB *s, unsigned channel,
                            unsigned *width, uint32_t *bytes)
{
    uint32_t *regs = gpsb_channel_regs(s, channel);
    uint32_t mode = regs[GPSB_MODE / 4];
    uint32_t control = regs[GPSB_DMACTR / 4];
    uint32_t packet = regs[GPSB_PACKET / 4];
    uint32_t requests = control & (GPSB_DMACTR_DTE | GPSB_DMACTR_DRE);
    unsigned w = ((mode & GPSB_MODE_BWS_MASK) >> 8) + 1;
    unsigned frame_bytes = w / 8;
    uint32_t size = packet & GPSB_PACKET_SIZE_MASK;

    if (!(mode & GPSB_MODE_EN) ||
        (mode & (GPSB_MODE_SLV | GPSB_MODE_MD_MASK)) ||
        (w != 8 && w != 16 && w != 32) ||
        (control & GPSB_DMACTR_UNSUPPORTED_MASK) || !requests ||
        (!(mode & GPSB_MODE_LB) &&
         requests != (GPSB_DMACTR_DTE | GPSB_DMACTR_DRE)) ||
        ((control & GPSB_DMACTR_TXAM_MASK) & (2 << 16)) ||
        ((control & GPSB_DMACTR_RXAM_MASK) & (2 << 14)) ||
        (packet & ~GPSB_PACKET_SIZE_MASK) || !size || size % frame_bytes) {
        return false;
    }
    if (((requests & GPSB_DMACTR_DTE) &&
         !(regs[GPSB_INTEN / 4] & GPSB_INTEN_DW)) ||
        ((requests & GPSB_DMACTR_DRE) &&
         !(regs[GPSB_INTEN / 4] & GPSB_INTEN_DR))) {
        return false;
    }
    for (unsigned i = 0; i < 2; i++) {
        uint32_t request = i ? GPSB_DMACTR_DRE : GPSB_DMACTR_DTE;
        uint32_t address_mode = i ? GPSB_DMACTR_RXAM_MASK : GPSB_DMACTR_TXAM_MASK;
        uint32_t base = regs[(i ? GPSB_RXBASE : GPSB_TXBASE) / 4];
        uint32_t span = control & address_mode ? frame_bytes : size;

        if ((requests & request) &&
            ((base & (frame_bytes - 1)) ||
             (uint64_t)base + span - 1 > UINT32_MAX)) {
            return false;
        }
    }
    *width = w;
    *bytes = size;
    return true;
}

static bool gpsb_dma_can_start(Gen5WGPSB *s, unsigned channel,
                               unsigned width, uint32_t bytes)
{
    uint32_t control = gpsb_channel_regs(s, channel)[GPSB_DMACTR / 4];
    uint32_t frames = bytes / (width / 8);
    bool tx = control & GPSB_DMACTR_DTE;
    bool rx = control & GPSB_DMACTR_DRE;

    if (tx && (s->tx_count[channel] || s->rx_count[channel])) {
        return false;
    }
    if (tx && !rx && frames > gpsb_fifo_depth(s, channel)) {
        return false; /* Loopback RX has no consumer in a TX-only transfer. */
    }
    return !rx || tx || s->rx_count[channel] >= frames;
}

static bool gpsb_dma_read_frame(hwaddr address, unsigned width, bool big_endian,
                                uint32_t *value)
{
    uint8_t data[4] = { 0 };
    uint32_t frame;

    if (address_space_read(&address_space_memory, address,
                           MEMTXATTRS_UNSPECIFIED, data, width / 8) != MEMTX_OK) {
        return false;
    }
    if (width == 8) {
        frame = data[0];
    } else if (width == 16) {
        frame = big_endian ? lduw_be_p(data) : lduw_le_p(data);
    } else {
        frame = big_endian ? ldl_be_p(data) : ldl_le_p(data);
    }
    *value = frame << (32 - width);
    return true;
}

static bool gpsb_dma_write_frame(hwaddr address, unsigned width, bool big_endian,
                                 uint32_t value)
{
    uint8_t data[4] = { 0 };
    uint32_t frame = value >> (32 - width);

    if (width == 8) {
        data[0] = frame;
    } else if (width == 16) {
        if (big_endian) {
            stw_be_p(data, frame);
        } else {
            stw_le_p(data, frame);
        }
    } else if (big_endian) {
        stl_be_p(data, frame);
    } else {
        stl_le_p(data, frame);
    }
    return address_space_write(&address_space_memory, address,
                               MEMTXATTRS_UNSPECIFIED, data,
                               width / 8) == MEMTX_OK;
}

static void gpsb_dma_transfer(void *opaque)
{
    GPSBDMAContext *context = opaque;
    Gen5WGPSB *s = context->owner;
    unsigned channel = context->channel;
    uint32_t *regs = gpsb_channel_regs(s, channel);
    uint32_t control = regs[GPSB_DMACTR / 4];
    uint32_t bytes, offset = 0;
    unsigned width;
    bool tx = control & GPSB_DMACTR_DTE;
    bool rx = control & GPSB_DMACTR_DRE;
    bool big_endian = control & GPSB_DMACTR_END;
    bool loopback = regs[GPSB_MODE / 4] & GPSB_MODE_LB;

    if (!s->dma_active[channel] || !(control & GPSB_DMACTR_EN) ||
        !gpsb_dma_config(s, channel, &width, &bytes) ||
        !gpsb_dma_can_start(s, channel, width, bytes)) {
        goto out;
    }
    while (offset < bytes) {
        uint32_t value = 0;
        hwaddr tx_address = regs[GPSB_TXBASE / 4] +
            ((control & GPSB_DMACTR_TXAM_MASK) ? 0 : offset);
        hwaddr rx_address = regs[GPSB_RXBASE / 4] +
            ((control & GPSB_DMACTR_RXAM_MASK) ? 0 : offset);

        if (tx && !gpsb_dma_read_frame(tx_address, width, big_endian, &value)) {
            goto out;
        }
        if (tx && loopback) {
            gpsb_loopback_write(s, channel, value);
            gpsb_dma_tx_consumed(s, channel);
        }
        if (rx) {
            if (loopback) {
                if (!s->rx_count[channel]) {
                    goto out;
                }
                value = gpsb_loopback_read(s, channel);
            } else {
                /* The controller clocks the packet even with no SPI
                 * peripheral attached. The undriven input reads high. */
                value = UINT32_MAX;
            }
            if (!gpsb_dma_write_frame(rx_address, width, big_endian, value)) {
                goto out;
            }
        }
        offset += width / 8;
        s->dma_offset[channel] = offset;
    }

    if (tx) {
        uint16_t previous = s->tx_packet_count[channel];

        s->tx_packet_count[channel] = (previous + 1) & GPSB_DMASTR_TXPCNT_MASK;
        if (!rx || (control & GPSB_DMAICR_IRQS)) {
            uint32_t threshold = regs[GPSB_DMAICR / 4] & GPSB_DMAICR_IRQPCNT_MASK;

            if (previous <= threshold && s->tx_packet_count[channel] > threshold) {
                regs[GPSB_DMAICR / 4] |= GPSB_DMAICR_ISP;
            }
        }
    }
    if (rx) {
        uint16_t previous = s->rx_packet_count[channel];

        s->rx_packet_count[channel] = (previous + 1) & GPSB_DMASTR_TXPCNT_MASK;
        if (!(control & GPSB_DMAICR_IRQS)) {
            uint32_t threshold = regs[GPSB_DMAICR / 4] & GPSB_DMAICR_IRQPCNT_MASK;

            if (previous <= threshold && s->rx_packet_count[channel] > threshold) {
                regs[GPSB_DMAICR / 4] |= GPSB_DMAICR_ISP;
            }
        }
    }
    regs[GPSB_DMAICR / 4] |= GPSB_DMAICR_ISD;
out:
    s->dma_active[channel] = 0;
    s->dma_offset[channel] = 0;
    gpsb_update_irq(s, channel);
}

static void gpsb_dma_start(Gen5WGPSB *s, unsigned channel)
{
    uint32_t mode = gpsb_channel_regs(s, channel)[GPSB_MODE / 4];
    unsigned width;
    uint32_t bytes;

    if (!s->dma_active[channel] &&
        gpsb_dma_config(s, channel, &width, &bytes) &&
        gpsb_dma_can_start(s, channel, width, bytes)) {
        s->dma_active[channel] = 1;
        s->dma_offset[channel] = 0;
        if (mode & GPSB_MODE_LB) {
            timer_mod(s->dma_timer[channel],
                      qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + GPSB_DMA_DELAY_NS);
        } else {
            /* An unconnected bus has all its RX data ready. Finish the
             * bounded packet on START, so a short SPI request does not wait
             * on an artificial 10 ms delay plus host timer dispatch. */
            gpsb_dma_transfer(&s->dma_context[channel]);
        }
    }
}

static uint64_t gpsb_read(void *opaque, hwaddr offset, unsigned size)
{
    GPSBWindow *w = opaque;
    uint32_t value;

    if (w->channel >= 0 && offset == GPSB_PORT) {
        value = gpsb_loopback_read(w->owner, w->channel);
    } else if (w->channel >= 0 && offset == GPSB_STAT) {
        value = gpsb_status(w->owner, w->channel);
    } else if (w->channel >= 0 && offset == GPSB_DMASTR) {
        value = w->owner->tx_packet_count[w->channel] |
            (uint32_t)w->owner->rx_packet_count[w->channel] <<
            GPSB_DMASTR_RXPCNT_SHIFT;
    } else if (gpsb_is_cirqst(w, offset)) {
        value = gpsb_cirqst(w->owner);
    } else {
        value = w->words[offset / 4];
    }
    if (w->channel >= 0) {
        gpsb_update_irq(w->owner, w->channel);
    }
    qemu_log_mask(LOG_UNIMP, "gen5w-gpsb: read addr=0x%08" HWADDR_PRIx
                  " value=0x%08x\n", w->base + offset, value);
    return value;
}

static void gpsb_write(void *opaque, hwaddr offset, uint64_t value,
                       unsigned size)
{
    GPSBWindow *w = opaque;
    int channel = w->channel;

    if (channel >= 0 && w->owner->dma_active[channel] &&
        offset != GPSB_PORT && offset != GPSB_STAT && offset != GPSB_DMAICR) {
        gpsb_dma_cancel(w->owner, channel);
    }
    if (gpsb_is_cirqst(w, offset)) {
        /* CIRQST is a read-only aggregation of enabled per-channel status. */
    } else if (channel >= 0 && offset == GPSB_DMASTR) {
        /* Packet counters are changed by PCLR and completed packets only. */
    } else if (channel >= 0 && offset == GPSB_DMAICR) {
        uint32_t old = w->words[offset / 4];

        w->words[offset / 4] = (value & ~GPSB_DMAICR_W1C_MASK) |
            (old & GPSB_DMAICR_W1C_MASK & ~(value & GPSB_DMAICR_W1C_MASK));
    } else {
        uint32_t old = w->words[offset / 4];

        w->words[offset / 4] = value;
        if (channel >= 0 && offset == GPSB_DMACTR) {
            if (value & GPSB_DMACTR_PCLR) {
                w->owner->tx_packet_count[channel] = 0;
                w->owner->rx_packet_count[channel] = 0;
            }
            if ((value & GPSB_DMACTR_EN) && !(old & GPSB_DMACTR_EN)) {
                gpsb_dma_start(w->owner, channel);
            }
        }
    }
    if (channel >= 0 && offset == GPSB_PORT) {
        gpsb_loopback_write(w->owner, channel, value);
    } else if (channel >= 0 && offset == GPSB_MODE) {
        if (value & GPSB_MODE_CRF) {
            gpsb_clear_rx(w->owner, channel);
        }
        if (value & GPSB_MODE_CWF) {
            gpsb_clear_tx(w->owner, channel);
        }
    }
    if (channel >= 0) {
        gpsb_update_irq(w->owner, channel);
    }
    qemu_log_mask(LOG_UNIMP, "gen5w-gpsb: write addr=0x%08" HWADDR_PRIx
                  " value=0x%08x\n", w->base + offset, (uint32_t)value);
}

/* Permit the memory core to present an 8-byte transaction intact, then
 * reject it rather than letting address_space_* split it into two words. */
static bool gpsb_accepts(void *opaque, hwaddr offset, unsigned size,
                         bool is_write, MemTxAttrs attrs)
{
    return size == 4 && !(offset & 3);
}

static const MemoryRegionOps gpsb_ops = {
    .read = gpsb_read,
    .write = gpsb_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 8,
               .unaligned = false, .accepts = gpsb_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void gpsb_reset_fifo_state(Gen5WGPSB *s)
{
    memset(s->rx_fifo, 0, sizeof(s->rx_fifo));
    memset(s->tx_fifo, 0, sizeof(s->tx_fifo));
    memset(s->rx_head, 0, sizeof(s->rx_head));
    memset(s->tx_head, 0, sizeof(s->tx_head));
    memset(s->rx_count, 0, sizeof(s->rx_count));
    memset(s->tx_count, 0, sizeof(s->tx_count));
}

static void gpsb_reset_dma_state(Gen5WGPSB *s)
{
    for (unsigned i = 0; i < GPSB_CHANNELS; i++) {
        gpsb_dma_cancel(s, i);
    }
    memset(s->tx_packet_count, 0, sizeof(s->tx_packet_count));
    memset(s->rx_packet_count, 0, sizeof(s->rx_packet_count));
    memset(s->dma_offset, 0, sizeof(s->dma_offset));
    memset(s->dma_active, 0, sizeof(s->dma_active));
}

static void gpsb_reset(DeviceState *dev)
{
    Gen5WGPSB *s = GEN5W_GPSB(dev);
    /* Unmeasured register profile, with empty loopback FIFOs and no IRQs. */
    memset(s->gpsb1, 0, sizeof(s->gpsb1));
    memset(s->gpsb2, 0, sizeof(s->gpsb2));
    memset(s->port, 0, sizeof(s->port));
    memset(s->access, 0, sizeof(s->access));
    memset(s->gpsb0, 0, sizeof(s->gpsb0));
    gpsb_reset_fifo_state(s);
    gpsb_reset_dma_state(s);
    for (unsigned i = 0; i < GPSB_CHANNELS; i++) {
        gpsb_update_irq(s, i);
    }
}

static int gpsb_pre_save(void *opaque)
{
    Gen5WGPSB *s = opaque;

    /* A frame callback can touch several RAM frames atomically under the BQL,
     * but its exact position is not observable between frames. Refuse to turn
     * an armed transfer into a false idle/completed state in a migration. */
    for (unsigned i = 0; i < GPSB_CHANNELS; i++) {
        if (s->dma_active[i]) {
            return -EBUSY;
        }
    }
    return 0;
}

static int gpsb_pre_load(void *opaque)
{
    Gen5WGPSB *s = opaque;

    gpsb_reset_fifo_state(s);
    gpsb_reset_dma_state(s);
    return 0;
}

static int gpsb_post_load(void *opaque, int version_id)
{
    Gen5WGPSB *s = opaque;

    for (unsigned i = 0; i < GPSB_CHANNELS; i++) {
        unsigned depth = gpsb_fifo_depth(s, i);
        unsigned width;
        uint32_t bytes;

        if (s->rx_head[i] >= depth || s->tx_head[i] >= depth ||
            s->rx_count[i] > depth || s->tx_count[i] > depth ||
            s->tx_packet_count[i] > GPSB_DMASTR_TXPCNT_MASK ||
            s->rx_packet_count[i] > GPSB_DMASTR_TXPCNT_MASK) {
            return -EINVAL;
        }
        if (s->dma_active[i]) {
            /* Validate even a malformed stream before applying the no-resume
             * policy. pre_save ensures valid v4 streams never take this path. */
            if (!(gpsb_channel_regs(s, i)[GPSB_DMACTR / 4] & GPSB_DMACTR_EN) ||
                !gpsb_dma_config(s, i, &width, &bytes) ||
                s->dma_offset[i] >= bytes ||
                s->dma_offset[i] % (width / 8)) {
                return -EINVAL;
            }
            return -EINVAL;
        }
        if (s->dma_offset[i]) {
            return -EINVAL;
        }
        gpsb_update_irq(s, i);
    }
    return 0;
}

static const VMStateDescription gpsb_vmstate = {
    .name = TYPE_GEN5W_GPSB,
    .version_id = 4,
    .minimum_version_id = 1,
    .pre_save = gpsb_pre_save,
    .pre_load = gpsb_pre_load,
    .post_load = gpsb_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(gpsb1, Gen5WGPSB, 14),
        VMSTATE_UINT32_ARRAY(gpsb2, Gen5WGPSB, 14),
        VMSTATE_UINT32_ARRAY(port, Gen5WGPSB, 8),
        VMSTATE_UINT32_ARRAY(access, Gen5WGPSB, 33),
        VMSTATE_UINT32_ARRAY_V(gpsb0, Gen5WGPSB, 14, 2),
        VMSTATE_UINT32_ARRAY_V(rx_fifo, Gen5WGPSB,
                               GPSB_CHANNELS * GPSB_FIFO_MAX_DEPTH, 3),
        VMSTATE_UINT32_ARRAY_V(tx_fifo, Gen5WGPSB,
                               GPSB_CHANNELS * GPSB_FIFO_MAX_DEPTH, 3),
        VMSTATE_UINT8_ARRAY_V(rx_head, Gen5WGPSB, GPSB_CHANNELS, 3),
        VMSTATE_UINT8_ARRAY_V(tx_head, Gen5WGPSB, GPSB_CHANNELS, 3),
        VMSTATE_UINT8_ARRAY_V(rx_count, Gen5WGPSB, GPSB_CHANNELS, 3),
        VMSTATE_UINT8_ARRAY_V(tx_count, Gen5WGPSB, GPSB_CHANNELS, 3),
        VMSTATE_UINT16_ARRAY_V(tx_packet_count, Gen5WGPSB, GPSB_CHANNELS, 4),
        VMSTATE_UINT16_ARRAY_V(rx_packet_count, Gen5WGPSB, GPSB_CHANNELS, 4),
        VMSTATE_UINT32_ARRAY_V(dma_offset, Gen5WGPSB, GPSB_CHANNELS, 4),
        VMSTATE_UINT8_ARRAY_V(dma_active, Gen5WGPSB, GPSB_CHANNELS, 4),
        VMSTATE_END_OF_LIST()
    },
};

static void gpsb_init(Object *obj)
{
    Gen5WGPSB *s = GEN5W_GPSB(obj);
    uint32_t *words[] = { s->gpsb1, s->gpsb2, s->port, s->access, s->gpsb0 };
    const hwaddr bases[] = { 0x16910000, 0x16920000, 0x16960000, 0x16970000,
                             0x16900000 };
    const unsigned sizes[] = { 0x38, 0x38, 0x20, 0x84, 0x38 };
    const char *names[] = { "gen5w.gpsb1", "gen5w.gpsb2",
                            "gen5w.gpsb-port", "gen5w.gpsb-access",
                            "gen5w.gpsb0" };
    const int channels[] = { 1, 2, -1, -1, 0 };

    for (unsigned i = 0; i < GPSB_CHANNELS; i++) {
        s->dma_context[i] = (GPSBDMAContext) { .owner = s, .channel = i };
        s->dma_timer[i] = timer_new_ns(QEMU_CLOCK_VIRTUAL, gpsb_dma_transfer,
                                       &s->dma_context[i]);
        sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->irq[i]);
    }
    for (unsigned i = 0; i < ARRAY_SIZE(words); i++) {
        s->windows[i] = (GPSBWindow) {
            .words = words[i], .base = bases[i], .owner = s,
            .channel = channels[i],
        };
        memory_region_init_io(&s->regs[i], obj, &gpsb_ops, &s->windows[i],
                              names[i], sizes[i]);
        sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs[i]);
    }
}

static void gpsb_finalize(Object *obj)
{
    Gen5WGPSB *s = GEN5W_GPSB(obj);

    for (unsigned i = 0; i < GPSB_CHANNELS; i++) {
        timer_free(s->dma_timer[i]);
    }
}

static void gpsb_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, gpsb_reset);
    dc->vmsd = &gpsb_vmstate;
    dc->desc = "TCC803x GPSB master-loopback PIO, bounded DMA and storage";
}

static const TypeInfo gpsb_type = {
    .name = TYPE_GEN5W_GPSB,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WGPSB),
    .instance_init = gpsb_init,
    .instance_finalize = gpsb_finalize,
    .class_init = gpsb_class_init,
};

static void gpsb_register(void)
{
    type_register_static(&gpsb_type);
}
type_init(gpsb_register)
