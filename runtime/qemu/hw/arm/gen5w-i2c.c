/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * Unattached slave addresses complete with NACK.
 * Zero reset is profiled/unmeasured, not silicon evidence.
 * i2c-tcc.c deliberately accesses TR1 at +0x24 for core > 3 despite
 * DT resource 0 size 0x1c. ARM ioremap page rounding permits this access.
 * Own TR1 separately; +0x1c..+0x23 remain holes.
 * One aggregate owner maps resource 1 ONCE for all eight DT master nodes.
 * TCC803X non-GFB I2C_PORT_CFG0/1/2 = 0/4/8; +0xc unnamed DT storage.
 * I2C_IRQ_STS=0x10 is outside resource 1 and remains a hole.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "hw/irq.h"
#include "qemu/bswap.h"
#include "ui/input.h"
#include "hw/qdev-properties.h"
#include "migration/vmstate.h"
#include "qemu/log.h"
#include "qemu/timer.h"
#include "qom/object.h"

#define TYPE_GEN5W_I2C "gen5w-tcc803x-i2c"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WI2C, GEN5W_I2C)

enum {
    TOUCH_ADDRESS = 0x28,
    TOUCH_STATUS = 0x200,
    TOUCH_DEVICE_STATUS = 0x201,
    TOUCH_FRAME_COUNTER = 0x272,
    TOUCH_ALIVE_LEVEL = 0x274,
    TOUCH_INTERRUPT_CONTROL = 0xc01,
    TOUCH_DRIVE_CONTROL = 0xc03,
    TOUCH_DOWN = 1,
    TOUCH_MOVE = 2,
    TOUCH_UP = 3,
    TOUCH_REPORT_SIZE = 24,
    TOUCH_QUEUE_SIZE = 64,
};

typedef struct I2CWindow {
    MemoryRegion regs;
    Gen5WI2C *owner;
    unsigned bus;
} I2CWindow;

struct Gen5WI2C {
    SysBusDevice parent_obj;
    I2CWindow controllers[8];
    MemoryRegion tr1[8];
    MemoryRegion port_cfg;
    bool empty_bus; /* Legacy profile switch; the generic bus is empty too. */
    /* Stock display peripherals on MASTER1 (bus 1). Default off
     * preserves the existing transfer behavior on all buses. */
    bool serdes_strap;
    /* TCC897x kernel polls SR Hw0 (interrupt flag) for transfer completion
     * instead of the port-config IRQ status word. */
    bool sr_if_on_complete;
    uint32_t words[56];
    uint32_t tr1_words[8];
    uint32_t port_words[4];
    /* Per-bus write-phase tracking for bus 1 when strapped. */
    uint8_t serdes_tx[32];
    uint8_t serdes_tx_len[8];
    uint32_t serdes_pending[8];
    bool serdes_pending_valid[8];
    uint8_t serdes_last_cmd[8];
    /* Echo of last written data byte per (slave,cmd1,cmd2) key, so
     * config write/readback-verify pairs pass. */
    uint32_t serdes_echo_key[1024];
    uint8_t serdes_echo_val[1024];
    uint8_t serdes_echo_used[1024];
    bool serdes_miss_logged[1024];
    bool rear_camera;
    bool camera_selected, camera_reading, camera_index_next;
    uint8_t camera_index;
    uint8_t camera_regs[256];
    qemu_irq touch_irq;
    qemu_irq irq[4];
    QEMUTimer touch_irq_timer;
    QemuInputHandlerState *input;
    uint32_t touch_regs[4096];
    uint16_t touch_reg;
    uint16_t touch_offset;
    uint8_t touch_header[2];
    bool touch_selected;
    bool touch_reading;
    uint16_t touch_x, touch_y;
    bool touch_down, touch_reported_down;
    uint8_t touch_head, touch_count;
    uint8_t touch_reports[TOUCH_QUEUE_SIZE * TOUCH_REPORT_SIZE];
};

static uint64_t storage_read(void *opaque, hwaddr offset, unsigned size)
{
    return ((uint32_t *)opaque)[offset / 4];
}

static void storage_write(void *opaque, hwaddr offset, uint64_t value,
                          unsigned size)
{
    ((uint32_t *)opaque)[offset / 4] = value;
}

static MemTxResult controller_read(void *opaque, hwaddr offset, uint64_t *value,
                                    unsigned size, MemTxAttrs attrs)
{
    I2CWindow *w = opaque;
    uint32_t *words = &w->owner->words[w->bus * 7];
    *value = words[offset / 4];
    return MEMTX_OK;
}

/* SW17700 word-addressed I2C protocol and one-contact report layout.
 * Register IDs and initial values follow the SiW HAL and stock boot log. */
static void touch_update_irq(Gen5WI2C *s)
{
    static const unsigned alive_ms[] = {
        0, 500, 660, 830, 1000, 1160, 1330, 1500, 1660, 1830, 2000,
    };
    unsigned level = s->touch_regs[TOUCH_ALIVE_LEVEL];
    bool enabled = s->touch_regs[TOUCH_INTERRUPT_CONTROL] != 0;
    bool pending = enabled && s->touch_count;
    unsigned delay = 0;

    qemu_set_irq(s->touch_irq, pending);
    /* One edge per unread report. The GIC latches edges while the guest
     * masks the input; a retry pulse can queue a second handler after the
     * first has drained the report. */
    if (enabled && !pending && level < ARRAY_SIZE(alive_ms)) {
        delay = alive_ms[level];
    }
    if (delay) {
        timer_mod(&s->touch_irq_timer,
                  qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) + delay);
    } else {
        timer_del(&s->touch_irq_timer);
    }
}

static void touch_irq_tick(void *opaque)
{
    Gen5WI2C *s = opaque;

    if (!s->touch_count && s->touch_regs[TOUCH_INTERRUPT_CONTROL]) {
        /* Type 8 tells the SiW driver's alive monitor the IC is running. */
        uint8_t *report = s->touch_reports + s->touch_head * TOUCH_REPORT_SIZE;
        memset(report, 0, TOUCH_REPORT_SIZE);
        stl_le_p(report + 4, s->touch_regs[TOUCH_DEVICE_STATUS] | (8 << 16));
        s->touch_count = 1;
    }
    touch_update_irq(s);
}

static bool touch_enqueue_report(Gen5WI2C *s);

static void touch_finish_read(Gen5WI2C *s)
{
    if (s->touch_reading && s->touch_reg == TOUCH_STATUS &&
        s->touch_offset >= TOUCH_REPORT_SIZE && s->touch_count) {
        s->touch_head = (s->touch_head + 1) % TOUCH_QUEUE_SIZE;
        s->touch_count--;
        if (s->touch_down != s->touch_reported_down) {
            touch_enqueue_report(s);
        }
        /* The next queued report needs a separate interrupt edge. */
        qemu_irq_lower(s->touch_irq);
        touch_update_irq(s);
    }
}

static void touch_transfer(Gen5WI2C *s, uint32_t *words, uint8_t cmd)
{
    if (cmd & 0x80) {
        touch_finish_read(s);
        s->touch_selected = (words[2] & 0xfe) == (TOUCH_ADDRESS << 1);
        s->touch_reading = s->touch_selected && (words[2] & 1);
        s->touch_offset = 0;
        if (s->touch_reading && s->touch_reg == TOUCH_FRAME_COUNTER) {
            s->touch_regs[TOUCH_FRAME_COUNTER] =
                qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) / 16;
        }
    } else if (cmd & 0x40) {
        touch_finish_read(s);
        s->touch_selected = false;
        s->touch_reading = false;
    } else if (cmd & 0x20) {
        unsigned offset = s->touch_offset++;
        unsigned reg = (s->touch_reg + offset / 4) & 0xfff;
        if (s->touch_reg == TOUCH_STATUS && offset < TOUCH_REPORT_SIZE &&
            s->touch_count) {
            words[4] = s->touch_reports[s->touch_head * TOUCH_REPORT_SIZE + offset];
        } else {
            words[4] = (s->touch_regs[reg] >> (8 * (offset % 4))) & 0xff;
        }
    } else if (cmd & 0x10) {
        unsigned offset = s->touch_offset++;
        if (offset < 2) {
            s->touch_header[offset] = words[2];
            if (offset == 1) {
                s->touch_reg = ((s->touch_header[0] & 0xf) << 8) |
                               s->touch_header[1];
            }
        } else {
            unsigned reg = (s->touch_reg + (offset - 2) / 4) & 0xfff;
            unsigned shift = 8 * ((offset - 2) % 4);
            s->touch_regs[reg] = (s->touch_regs[reg] & ~(0xffu << shift)) |
                                 ((words[2] & 0xff) << shift);
            if (reg == TOUCH_DRIVE_CONTROL) {
                s->touch_regs[TOUCH_DEVICE_STATUS] =
                    0x005080e0 | ((s->touch_regs[reg] & 0x80) ? 4 : 0);
            }
            touch_update_irq(s);
        }
    }
}

static void touch_input(DeviceState *dev, QemuConsole *src, InputEvent *event)
{
    Gen5WI2C *s = GEN5W_I2C(dev);

    if (event->type == INPUT_EVENT_KIND_ABS) {
        InputMoveEvent *move = event->u.abs.data;
        int value = CLAMP(move->value, INPUT_EVENT_ABS_MIN, INPUT_EVENT_ABS_MAX);
        if (move->axis == INPUT_AXIS_X) {
            s->touch_x = value * 1920 / INPUT_EVENT_ABS_MAX;
        } else {
            s->touch_y = value * 720 / INPUT_EVENT_ABS_MAX;
        }
    } else if (event->u.btn.data->button == INPUT_BUTTON_LEFT) {
        s->touch_down = event->u.btn.data->down;
    }
}

static bool touch_enqueue_report(Gen5WI2C *s)
{
    uint8_t *report;
    unsigned phase;

    if (s->touch_count == TOUCH_QUEUE_SIZE ||
        !s->touch_regs[TOUCH_INTERRUPT_CONTROL] ||
        (!s->touch_down && !s->touch_reported_down)) {
        return false;
    }
    phase = s->touch_down ? (s->touch_reported_down ? TOUCH_MOVE : TOUCH_DOWN)
                          : TOUCH_UP;
    if (s->touch_count >= TOUCH_QUEUE_SIZE - 1 && phase == TOUCH_MOVE) {
        return false;
    }
    /* Preserve queued edges. If the FIFO fills, touch_finish_read will
     * enqueue the current button state as soon as a slot is free. */
    report = s->touch_reports + ((s->touch_head + s->touch_count) %
                                 TOUCH_QUEUE_SIZE) * TOUCH_REPORT_SIZE;
    memset(report, 0, TOUCH_REPORT_SIZE);
    stl_le_p(report + 4, s->touch_regs[TOUCH_DEVICE_STATUS] | (5 << 16));
    report[9] = 1;
    report[12] = phase << 4;
    stw_le_p(report + 14, s->touch_x);
    stw_le_p(report + 16, s->touch_y);
    report[18] = s->touch_down ? 64 : 0;
    stw_le_p(report + 20, 4);
    stw_le_p(report + 22, 4);
    s->touch_reported_down = s->touch_down;
    s->touch_count++;
    return true;
}

static void touch_sync(DeviceState *dev)
{
    Gen5WI2C *s = GEN5W_I2C(dev);

    if (touch_enqueue_report(s)) {
        touch_update_irq(s);
    }
}

static const QemuInputHandler touch_handler = {
    .name = "SiW SW17700 touchscreen",
    .mask = INPUT_EVENT_MASK_ABS | INPUT_EVENT_MASK_BTN,
    .event = touch_input,
    .sync = touch_sync,
};

static unsigned serdes_slot(Gen5WI2C *s, uint32_t key)
{
    unsigned first = (key ^ (key >> 10)) & 1023;

    /* Preserve the original hash for existing snapshots. The serializer
     * and deserializer can configure the same register independently. */
    for (unsigned i = 0; i < 1024; i++) {
        unsigned slot = (first + i) & 1023;
        if (!s->serdes_echo_used[slot] || s->serdes_echo_key[slot] == key) {
            return slot;
        }
    }
    return first;
}

/*
 * TW9990 serial register protocol, datasheet sections Serial Host Interface
 * and Control Registers. The virtual video input is locked to NTSC-M.
 */
static void camera_reset_registers(Gen5WI2C *s)
{
    static const uint8_t defaults[256] = {
        [0x01] = 0x68, /* HLOCK, SLOCK, VLOCK */
        [0x02] = 0x40, [0x03] = 0x24, [0x07] = 0x02, [0x08] = 0x12,
        [0x09] = 0xf0, [0x0a] = 0x10, [0x0b] = 0xd0,
        [0x11] = 0x64, [0x13] = 0x80, [0x14] = 0x80,
        [0x1c] = 0x07, [0x1d] = 0x7f,
    };
    memcpy(s->camera_regs, defaults, sizeof(defaults));
}

static bool camera_transfer(Gen5WI2C *s, uint32_t *words, uint32_t cmd)
{
    uint8_t tx = words[2];
    bool ack;

    if (cmd & 0x80) {
        s->camera_selected = (tx & 0xfe) == 0x88;
        s->camera_reading = tx & 1;
        s->camera_index_next = !s->camera_reading;
        ack = s->camera_selected;
    } else if ((cmd & 0x20) && s->camera_selected && s->camera_reading) {
        words[4] = s->camera_regs[s->camera_index];
        s->camera_index += !(s->camera_regs[3] & 0x10);
        ack = true;
    } else if ((cmd & 0x10) && s->camera_selected && !s->camera_reading) {
        if (s->camera_index_next) {
            s->camera_index = tx;
            s->camera_index_next = false;
        } else {
            uint8_t reg = s->camera_index;

            if (reg == 6 && (tx & 0x80)) {
                camera_reset_registers(s);
            } else if (reg > 1) {
                if (reg == 0x1c) {
                    tx &= 0x0f; /* Standard detection is idle, NTSC-M. */
                } else if (reg == 0x1d) {
                    tx &= 0x7f; /* Self-clearing ATSTART. */
                }
                s->camera_regs[reg] = tx;
            }
            s->camera_index += !(s->camera_regs[3] & 0x10);
        }
        ack = true;
    } else {
        ack = (cmd & 0x40) && s->camera_selected;
    }
    if (cmd & 0x40) {
        s->camera_selected = false;
    }
    return ack;
}

static void controller_update_irq(Gen5WI2C *s)
{
    for (unsigned group = 0; group < 4; group++) {
        bool level = false;

        for (unsigned bus = group; bus < 8; bus += 4) {
            const uint32_t *words = &s->words[bus * 7];
            level |= (words[1] & (1u << 6)) && (words[5] & 1u);
        }
        qemu_set_irq(s->irq[group], level);
    }
}

static void controller_write(void *opaque, hwaddr offset, uint64_t value,
                             unsigned size)
{
    I2CWindow *w = opaque;
    Gen5WI2C *s = w->owner;
    uint32_t *words = &s->words[w->bus * 7];
    /* Stock-panel SerDes link (MASTER1/bus 1): complete every transfer synchronously so the LK
     * i2c-tcc wait_intr PORTCFG poll succeeds, ACK everything, and serve
     * profiled bytes for status reads. Write/readback-verify pairs are
     * served from an echo of the last written data byte; the five
     * acceptance reads carry hardware status bits that differ from the
     * written values, so they use fixed stock bytes:
     *   line-fault (0x80,0x00,0x04)=0x2a, mask (ret&0x0C)==0x08
     *   link-lock  (0x80,0x00,0x13)=0xde, mask (ret&0xFA)==0xDA
     *   lcd-type   (0x90,0x02,0x09)=0x81, (0x90,0x02,0x0f)=0x89 -> type 2
     * Slave-0x00 delay entries never reach the bus (driver returns early).
     * Anything else unprofiled reads back 0x00 once-logged, never NACKs,
     * so bounded driver retries keep working instead of hanging. */
    if (s->serdes_strap && w->bus == 1) {
        if (offset == 0x08) {
            if (s->serdes_tx_len[w->bus] < 4) {
                s->serdes_tx[w->bus * 4 + s->serdes_tx_len[w->bus]++] = value & 0xff;
            } else {
                s->serdes_tx[w->bus * 4 + 3] = value & 0xff;
            }
            words[offset / 4] = value;
            return;
        }
        if (offset == 0x0c) {
            uint8_t cmd = value & 0xff;
            uint8_t shadow = value & ~1u;
            /* BITSET(CMD,Hw0) re-writes the previous command with bit0:
             * that only clears the pending interrupt. A fresh command
             * byte completes synchronously. */
            s->port_words[0x0c / 4] &= ~(1u << w->bus);
            if (shadow == 0 || (shadow == s->serdes_last_cmd[w->bus] &&
                                (value & 1u))) {
                words[3] = value & 1u;
                return;
            }
            s->serdes_last_cmd[w->bus] = shadow;
            if (s->touch_selected ||
                ((cmd & 0x80) && (words[2] & 0xfe) == (TOUCH_ADDRESS << 1))) {
                touch_transfer(s, words, cmd);
                s->serdes_tx_len[w->bus] = 0;
                s->serdes_pending_valid[w->bus] = false;
                goto complete;
            }
            if (cmd & 0x80) {
                /* START (Hw7, e.g. 0x90 with the write-phase bit):
                 * a completed write phase becomes the pending key
                 * for the following read phase (repeated START, no STOP
                 * between them in i2c_xfer). Pure clear rewrites
                 * (previous command | Hw0) returned above. */
                if (s->serdes_tx_len[w->bus] >= 3) {
                    s->serdes_pending[w->bus] =
                        ((s->serdes_tx[w->bus * 4 + 0] & 0xfeu) << 16) |
                        (s->serdes_tx[w->bus * 4 + 1] << 8) |
                        s->serdes_tx[w->bus * 4 + 2];
                    s->serdes_pending_valid[w->bus] = true;
                }
                s->serdes_tx_len[w->bus] = 0;
                if (s->serdes_tx_len[w->bus] < 4) {
                    s->serdes_tx[w->bus * 4 + s->serdes_tx_len[w->bus]++] =
                        words[2] & 0xff;
                }
            } else if (cmd & 0x40) {
                /* STOP (Hw6): commit a data byte to the echo cache. */
                if (s->serdes_tx_len[w->bus] >= 4) {
                    uint32_t key =
                        ((s->serdes_tx[w->bus * 4 + 0] & 0xfeu) << 16) |
                        (s->serdes_tx[w->bus * 4 + 1] << 8) |
                        s->serdes_tx[w->bus * 4 + 2];
                    uint8_t data = s->serdes_tx[w->bus * 4 + 3];
                    unsigned slot = serdes_slot(s, key);
                    s->serdes_echo_key[slot] = key;
                    s->serdes_echo_val[slot] = data;
                    s->serdes_echo_used[slot] = 1;
                }
                /* Linux can issue the read as a separate I2C transfer.
                 * Keep the register pointer selected by a write + STOP. */
                if (s->serdes_tx_len[w->bus] == 3) {
                    const uint8_t *tx = &s->serdes_tx[w->bus * 4];
                    s->serdes_pending[w->bus] =
                        ((tx[0] & 0xfeu) << 16) | (tx[1] << 8) | tx[2];
                    s->serdes_pending_valid[w->bus] = true;
                } else {
                    s->serdes_pending_valid[w->bus] = false;
                }
                s->serdes_tx_len[w->bus] = 0;
            } else if (cmd & 0x20) {
                /* READ byte (Hw5, 0x28 last / 0x20 middle):
                 * acceptance ROM, else write echo, else 0x00. */
                uint8_t byte = 0x00;
                bool found = false;
                if (s->serdes_pending_valid[w->bus]) {
                    uint32_t key = s->serdes_pending[w->bus];
                    if (key == 0x800004) { byte = 0x2a; found = true; }
                    else if (key == 0x800013) { byte = 0xde; found = true; }
                    else if (key == 0x900209) { byte = 0x81; found = true; }
                    else if (key == 0x90020f) { byte = 0x89; found = true; }
                    /* Trained-link status from the stock kernel log. */
                    else if (key == 0x8001c9) { byte = 0xe1; found = true; }
                    else if (key == 0x900003) { byte = 0x31; found = true; }
                    else if (key == 0x900108) { byte = 0x62; found = true; }
                    /* GPIO readback from the stock LK configuration. */
                    else if (key == 0x90020c) { byte = 0x83; found = true; }
                    else if (key == 0x900218) { byte = 0x8b; found = true; }
                    else {
                        unsigned slot = serdes_slot(s, key);
                        if (s->serdes_echo_used[slot] &&
                            s->serdes_echo_key[slot] == key) {
                            byte = s->serdes_echo_val[slot];
                            found = true;
                        }
                    }
                    if (!found) {
                        unsigned slot = (key ^ (key >> 10)) & 1023;
                        if (!s->serdes_miss_logged[slot]) {
                            s->serdes_miss_logged[slot] = true;
                            qemu_log_mask(LOG_UNIMP, "gen5w-i2c: serdes bus=1 "
                                          "unprofiled read key=0x%06x returns 0x00\n",
                                          key);
                        }
                    }
                }
                words[4] = byte;
            }
complete:
            /* Complete synchronously: IRQSTR bit for wait_intr, SR ACK
             * (clear Hw7/RXACK) for ack_check. CMD storage keeps only
             * bit0 so later CMD/SR polls never hit the transfer-poll
             * boundary. */
            words[5] = s->sr_if_on_complete;
            s->port_words[0x0c / 4] |= (1u << w->bus);
            words[3] = value & 1u;
            return;
        }
        words[offset / 4] = value;
        return;
    }
    if (offset == 0x0c) {
        /*
         * Vendor i2c.c CMD[7:4] self-clear on completion; SR[7] is
         * RXACK (NACK), SR[1] TIP, SR[0] interrupt pending.
         */
        words[3] = value & 8;
        if (value & 1) { words[5] &= ~1u; }
        if (value & 0xf0) {
            bool ack = s->rear_camera && w->bus == 3 &&
                       camera_transfer(s, words, value);
            words[5] = ack ? 0x01 : 0x81;
            if (!ack && (value & 0x20)) {
                words[4] = 0xff;
            }
        }
        controller_update_irq(s);
        return;
    }
    words[offset / 4] = value;
    controller_update_irq(s);
}

#define STORAGE_OPS(readfn, writefn) { \
    .read = readfn, .write = writefn, .endianness = DEVICE_LITTLE_ENDIAN, \
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false }, \
    .impl = { .min_access_size = 4, .max_access_size = 4 }, \
}
static const MemoryRegionOps controller_ops = {
    .read_with_attrs = controller_read,
    .write = controller_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static const MemoryRegionOps storage_ops =
    STORAGE_OPS(storage_read, storage_write);

static void touch_reset(Gen5WI2C *s)
{
    memset(s->touch_regs, 0, sizeof(s->touch_regs));
    s->touch_regs[0x100] = 0x31373730; /* "1770" */
    s->touch_regs[0x101] = 3;
    s->touch_regs[0x107] = 0x22;
    s->touch_regs[0x10c] = 1;
    s->touch_regs[TOUCH_DEVICE_STATUS] = 0x005080e4;
    s->touch_regs[0x242] = 0x04120007;
    s->touch_regs[0x244] = 0x3231414c; /* "LA12" */
    s->touch_regs[0x245] = 0x37465733; /* "3WF7" */
    s->touch_regs[TOUCH_ALIVE_LEVEL] = 7;
    s->touch_reg = 0;
    s->touch_offset = 0;
    s->touch_selected = false;
    s->touch_reading = false;
    s->touch_x = s->touch_y = 0;
    s->touch_down = s->touch_reported_down = false;
    s->touch_head = s->touch_count = 0;
    memset(s->touch_reports, 0, sizeof(s->touch_reports));
    memset(s->touch_header, 0, sizeof(s->touch_header));
    touch_update_irq(s);
}

static void camera_reset(Gen5WI2C *s)
{
    camera_reset_registers(s);
    s->camera_selected = s->camera_reading = s->camera_index_next = false;
    s->camera_index = 0;
}

static void i2c_reset(DeviceState *dev)
{
    Gen5WI2C *s = GEN5W_I2C(dev);
    touch_reset(s);
    camera_reset(s);
    memset(s->words, 0, sizeof(s->words));
    memset(s->tr1_words, 0, sizeof(s->tr1_words));
    memset(s->port_words, 0, sizeof(s->port_words));
    memset(s->serdes_tx, 0, sizeof(s->serdes_tx));
    memset(s->serdes_tx_len, 0, sizeof(s->serdes_tx_len));
    memset(s->serdes_pending, 0, sizeof(s->serdes_pending));
    memset(s->serdes_pending_valid, 0, sizeof(s->serdes_pending_valid));
    memset(s->serdes_last_cmd, 0, sizeof(s->serdes_last_cmd));
    memset(s->serdes_echo_key, 0, sizeof(s->serdes_echo_key));
    memset(s->serdes_echo_val, 0, sizeof(s->serdes_echo_val));
    memset(s->serdes_echo_used, 0, sizeof(s->serdes_echo_used));
    memset(s->serdes_miss_logged, 0, sizeof(s->serdes_miss_logged));
    controller_update_irq(s);
}

static int i2c_post_load(void *opaque, int version)
{
    Gen5WI2C *s = opaque;
    if (version < 5) {
        camera_reset(s);
    }
    if (version < 3) {
        touch_reset(s);
    }
    if (s->touch_head >= TOUCH_QUEUE_SIZE || s->touch_count > TOUCH_QUEUE_SIZE) {
        return -EINVAL;
    }
    touch_update_irq(s);
    controller_update_irq(s);
    return 0;
}

static const VMStateDescription i2c_vmstate = {
    .name = TYPE_GEN5W_I2C,
    .version_id = 5,
    .post_load = i2c_post_load,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(words, Gen5WI2C, 56),
        VMSTATE_UINT32_ARRAY(tr1_words, Gen5WI2C, 8),
        VMSTATE_UINT32_ARRAY(port_words, Gen5WI2C, 4),
        VMSTATE_UINT8_ARRAY_V(serdes_tx, Gen5WI2C, 32, 2),
        VMSTATE_UINT8_ARRAY_V(serdes_tx_len, Gen5WI2C, 8, 2),
        VMSTATE_UINT32_ARRAY_V(serdes_pending, Gen5WI2C, 8, 2),
        VMSTATE_BOOL_ARRAY_V(serdes_pending_valid, Gen5WI2C, 8, 2),
        VMSTATE_UINT8_ARRAY_V(serdes_last_cmd, Gen5WI2C, 8, 2),
        VMSTATE_UINT32_ARRAY_V(serdes_echo_key, Gen5WI2C, 1024, 2),
        VMSTATE_UINT8_ARRAY_V(serdes_echo_val, Gen5WI2C, 1024, 2),
        VMSTATE_UINT8_ARRAY_V(serdes_echo_used, Gen5WI2C, 1024, 2),
        VMSTATE_UINT32_ARRAY_V(touch_regs, Gen5WI2C, 4096, 3),
        VMSTATE_UINT16_V(touch_reg, Gen5WI2C, 3),
        VMSTATE_UINT16_V(touch_offset, Gen5WI2C, 3),
        VMSTATE_UINT8_ARRAY_V(touch_header, Gen5WI2C, 2, 3),
        VMSTATE_BOOL_V(touch_selected, Gen5WI2C, 3),
        VMSTATE_BOOL_V(touch_reading, Gen5WI2C, 3),
        VMSTATE_UINT16_V(touch_x, Gen5WI2C, 3),
        VMSTATE_UINT16_V(touch_y, Gen5WI2C, 3),
        VMSTATE_BOOL_V(touch_down, Gen5WI2C, 3),
        VMSTATE_BOOL_V(touch_reported_down, Gen5WI2C, 3),
        VMSTATE_UINT8_V(touch_head, Gen5WI2C, 3),
        VMSTATE_UINT8_V(touch_count, Gen5WI2C, 3),
        VMSTATE_BUFFER_V(touch_reports, Gen5WI2C, 3),
        VMSTATE_BUFFER_V(camera_regs, Gen5WI2C, 5),
        VMSTATE_UINT8_V(camera_index, Gen5WI2C, 5),
        VMSTATE_BOOL_V(camera_selected, Gen5WI2C, 5),
        VMSTATE_BOOL_V(camera_reading, Gen5WI2C, 5),
        VMSTATE_BOOL_V(camera_index_next, Gen5WI2C, 5),
        VMSTATE_END_OF_LIST()
    },
};

static void i2c_init(Object *obj)
{
    Gen5WI2C *s = GEN5W_I2C(obj);
    for (unsigned i = 0; i < 8; i++) {
        I2CWindow *w = &s->controllers[i];
        w->owner = s;
        w->bus = i;
        memory_region_init_io(&w->regs, obj, &controller_ops, w,
                              "gen5w.i2c-controller", 0x1c);
        sysbus_init_mmio(SYS_BUS_DEVICE(obj), &w->regs);
        memory_region_init_io(&s->tr1[i], obj, &storage_ops, &s->tr1_words[i],
                              "gen5w.i2c-tr1-dt-overrun", 4);
        sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->tr1[i]);
    }
    memory_region_init_io(&s->port_cfg, obj, &storage_ops, s->port_words,
                          "gen5w.i2c-shared-port-cfg", 0x10);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->port_cfg);
    sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->touch_irq);
    for (unsigned i = 0; i < 4; i++) {
        sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->irq[i]);
    }
    timer_init_ms(&s->touch_irq_timer, QEMU_CLOCK_VIRTUAL, touch_irq_tick, s);
}

static void i2c_realize(DeviceState *dev, Error **errp)
{
    Gen5WI2C *s = GEN5W_I2C(dev);
    if (s->serdes_strap) {
        s->input = qemu_input_handler_register(dev, &touch_handler);
    }
}

static void i2c_unrealize(DeviceState *dev)
{
    Gen5WI2C *s = GEN5W_I2C(dev);
    timer_del(&s->touch_irq_timer);
    if (s->input) {
        qemu_input_handler_unregister(s->input);
    }
}

static const Property i2c_properties[] = {
    DEFINE_PROP_BOOL("rear-camera", Gen5WI2C, rear_camera, false),
    DEFINE_PROP_BOOL("empty-bus", Gen5WI2C, empty_bus, false),
    DEFINE_PROP_BOOL("serdes-strap", Gen5WI2C, serdes_strap, false),
    DEFINE_PROP_BOOL("sr-if-on-complete", Gen5WI2C, sr_if_on_complete, false),
};
static void i2c_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, i2c_reset);
    dc->realize = i2c_realize;
    dc->unrealize = i2c_unrealize;
    dc->vmsd = &i2c_vmstate;
    device_class_set_props(dc, i2c_properties);
    dc->desc = "TCC803x I2C controller with stock display peripherals";
}

static const TypeInfo i2c_type = {
    .name = TYPE_GEN5W_I2C,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WI2C),
    .instance_init = i2c_init,
    .class_init = i2c_class_init,
};
static void i2c_register(void)
{
    type_register_static(&i2c_type);
}
type_init(i2c_register)
