/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Experimental MICOM CCU: ROM-observed interface, TCC805x ch21 reset profile.
 * PLL locking is synchronous. Frequency propagation and fault monitors remain
 * unsupported; this device supplies clock configuration, not CPU timing.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"
#include "qemu/log.h"
#include "gen5w-clock.h"

#define TYPE_GEN5W_R5_CCU "gen5w-r5-ccu"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WR5CCU, GEN5W_R5_CCU)
struct Gen5WR5CCU {
    SysBusDevice parent_obj;
    DeviceState *ap_timer;
    MemoryRegion video_regs;
    uint32_t video_words[0x3c / 4];
    MemoryRegion regs, ap_regs, cpu_regs[6];
    uint32_t cpu_words[6][6];
    uint32_t ap_bus[12], ap_pll[5], ap_peri[137], ap_div[2], ap_pll_control[5], ap_pll_config[5];
    uint32_t words[41];
};

static bool ccu_valid(hwaddr off)
{
    return off <= 0x44 || (off >= 0x4c && off <= 0x5c) ||
           (off >= 0x64 && off <= 0xa0);
}
static MemTxResult ccu_read(void *opaque, hwaddr off, uint64_t *result,
                            unsigned size, MemTxAttrs attrs)
{
    Gen5WR5CCU *s = opaque;
    if (!ccu_valid(off)) {
        qemu_log_mask(LOG_UNIMP, "R5 CCU unsupported read +0x%" HWADDR_PRIx "\n", off);
        return MEMTX_DECODE_ERROR;
    }
    uint32_t value = s->words[off / 4];
    if (off >= 0x24 && off <= 0xa0 && (value & (1u << 30))) {
        value |= 1u << 31; /* OUT_STS follows the output gate synchronously. */
    }
    *result = value;
    return MEMTX_OK;
}
static MemTxResult ccu_write(void *opaque, hwaddr off, uint64_t value,
                             unsigned size, MemTxAttrs attrs)
{
    Gen5WR5CCU *s = opaque;
    if (!ccu_valid(off)) {
        qemu_log_mask(LOG_UNIMP, "R5 CCU unsupported write +0x%" HWADDR_PRIx "\n", off);
        return MEMTX_DECODE_ERROR;
    }
    if (off == 0 || off == 0x0c) {
        /* LOCK is read-only, asserted only for an enabled valid integer PLL. */
        value &= ~(1u << 23);
        if ((value & (1u << 31)) && (value & (1u << 26)) &&
            (value & 63) && ((value >> 6) & 1023) >= 64 &&
            ((value >> 16) & 7) <= 6) {
            value |= 1u << 23;
        }
    }
    if (off >= 0x24 && off <= 0xa0) {
        value &= ~(1u << 31);
    }
    s->words[off / 4] = value;
    return MEMTX_OK;
}
static const MemoryRegionOps ccu_ops = {
    .read_with_attrs = ccu_read, .write_with_attrs = ccu_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
/* Same-SoC ROM programs CMBUS, MEM, HSIO and IO through ordinary CKC
 * CLKCTRL fields. Changes complete synchronously; request bits are read-only.
 * No catch-all register storage: other CKC blocks require their own models.
 */
void gen5w_r5_ccu_bind_timer(DeviceState *dev, DeviceState *timer)
{
    GEN5W_R5_CCU(dev)->ap_timer = timer;
    gen5w_timer_set_ccu(timer, dev);
}
uint32_t gen5w_r5_ccu_source_rate(DeviceState *dev, unsigned source)
{
    Gen5WR5CCU *s = GEN5W_R5_CCU(dev);
    if (source == 5) { return 24000000; }
    if (source == 6) { return 32768; }
    bool divided = source >= 10 && source <= 14;
    unsigned id = divided ? source - 10 : source;
    if (id > 4) { return 0; }
    uint32_t pms = s->ap_pll[id];
    unsigned p = pms & 63, m = (pms >> 6) & 1023, shift = (pms >> 16) & 7;
    if (!(pms & (1U << 31)) || !p || !m) { return 0; }
    uint64_t rate = 24000000ULL * m / ((uint64_t)p << shift);
    if (divided) {
        unsigned byte = id < 4 ? (s->ap_div[0] >> (24 - 8 * id)) & 255 : s->ap_div[1] >> 24;
        if (!(byte & 0x80)) { return 0; }
        rate /= (byte & 63) + 1;
    }
    return rate;
}
static bool ap_bus_valid(hwaddr off)
{
    return off == 0 || off == 4 || off == 0x08 || off == 0x0c || off == 0x10 || off == 0x18 ||
           off == 0x1c || off == 0x24 || off == 0x2c;
}
static MemTxResult ap_read(void *opaque, hwaddr off, uint64_t *value,
                           unsigned size, MemTxAttrs attrs)
{
    Gen5WR5CCU *s = opaque;
    /* Clock services also perform discarded top-level reads for domains
     * whose actual controls live in their subsystem CCUs (video/GPU/G2D). */
    if (off == 0x14 || off == 0x20 || off == 0x28 ||
        (off >= 0x30 && off <= 0x3c)) { *value = 0; return MEMTX_OK; }
    /* The stock monitor speculatively reads PMS[13] at +74 before
     * dispatching to external video PLL1; that loaded value is discarded. */
    if (off == 0x74) { *value = 0; return MEMTX_OK; }
    if (off >= 0x60 && off <= 0x70) {
        *value = s->ap_pll_config[(off - 0x60) / 4];
        return MEMTX_OK;
    }
    if (off >= 0x80 && off <= 0x90) {
        unsigned id = (off - 0x80) / 4;
        uint32_t pms = s->ap_pll[id];
        *value = s->ap_pll_control[id] & ~(1u << 30);
        if (id >= 2 && (*value & (1u << 31)) && (pms & (1u << 31)) &&
            (pms & 63) && ((pms >> 6) & 1023) >= 64 && ((pms >> 16) & 7) <= 6) {
            *value |= 1u << 30;
        }
        return MEMTX_OK;
    }
    if (off == 0xa0 || off == 0xa4) {
        *value = s->ap_div[(off - 0xa0) / 4];
        return MEMTX_OK;
    }
    if (off >= 0xd0 && off <= 0x2f0) {
        *value = s->ap_peri[(off - 0xd0) / 4];
        return MEMTX_OK;
    }
    if (off >= 0x40 && off <= 0x50) {
        *value = s->ap_pll[(off - 0x40) / 4];
        return MEMTX_OK;
    }
    if (!ap_bus_valid(off)) {
        qemu_log_mask(LOG_UNIMP, "AP CKC unsupported read +0x%" HWADDR_PRIx "\n", off);
        return MEMTX_DECODE_ERROR;
    }
    *value = s->ap_bus[off / 4];
    return MEMTX_OK;
}
static MemTxResult ap_write_register(void *opaque, hwaddr off, uint64_t value,
                            unsigned size, MemTxAttrs attrs)
{
    Gen5WR5CCU *s = opaque;
    if (off >= 0x60 && off <= 0x70) {
        s->ap_pll_config[(off - 0x60) / 4] = value;
        return MEMTX_OK;
    }
    if (off >= 0x80 && off <= 0x90) {
        s->ap_pll_control[(off - 0x80) / 4] = value & ~(1u << 30);
        return MEMTX_OK;
    }
    if (off == 0xa0 || off == 0xa4) {
        s->ap_div[(off - 0xa0) / 4] = value;
        return MEMTX_OK;
    }
    if (off >= 0xd0 && off <= 0x2f0) {
        s->ap_peri[(off - 0xd0) / 4] = value;
        return MEMTX_OK;
    }
    if (off >= 0x40 && off <= 0x50) {
        if (off >= 0x48) {
            s->ap_pll[(off - 0x40) / 4] = value;
            return MEMTX_OK;
        }
        value &= ~(1u << 23);
        if ((value & (1u << 31)) && (value & (1u << 26)) &&
            (value & 63) && ((value >> 6) & 1023) >= 64 &&
            ((value >> 16) & 7) <= 6) {
            value |= 1u << 23;
        }
        s->ap_pll[(off - 0x40) / 4] = value;
        return MEMTX_OK;
    }
    if (!ap_bus_valid(off)) {
        qemu_log_mask(LOG_UNIMP, "AP CKC unsupported write +0x%" HWADDR_PRIx "\n", off);
        return MEMTX_DECODE_ERROR;
    }
    s->ap_bus[off / 4] = value & ~((1u << 31) | (1u << 29));
    return MEMTX_OK;
}
static MemTxResult ap_write(void *opaque, hwaddr off, uint64_t value,
                            unsigned size, MemTxAttrs attrs)
{
    Gen5WR5CCU *s = opaque;
    gen5w_timer_clock_before_change(s->ap_timer);
    MemTxResult result = ap_write_register(opaque, off, value, size, attrs);
    gen5w_timer_clock_after_change(s->ap_timer);
    return result;
}
static const MemoryRegionOps ap_ops = {
    .read_with_attrs = ap_read, .write_with_attrs = ap_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
/* Video CKC, sibling Part8 table6.2, same offsets used by stock803x. */
static MemTxResult video_read(void *opaque, hwaddr off, uint64_t *value, unsigned size, MemTxAttrs attrs)
{
    if (off == 0x1c || off == 0x2c) { return MEMTX_DECODE_ERROR; }
    *value = ((uint32_t *)opaque)[off / 4];
    return MEMTX_OK;
}
static MemTxResult video_write(void *opaque, hwaddr off, uint64_t value, unsigned size, MemTxAttrs attrs)
{
    if (off == 0x1c || off == 0x2c) { return MEMTX_DECODE_ERROR; }
    if (off <= 0xc || off >= 0x34) { value &= 7; }
    if (off == 0x10 || off == 0x20) {
        value &= ~(1U << 23);
        if ((value & (1U << 31)) && (value & (1U << 26)) &&
            (value & 63) && ((value >> 6) & 1023) >= 64 && ((value >> 16) & 7) <= 6) {
            value |= 1U << 23;
        }
    }
    ((uint32_t *)opaque)[off / 4] = value;
    return MEMTX_OK;
}
static const MemoryRegionOps video_ops = {
    .read_with_attrs = video_read, .write_with_attrs = video_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
/* Dedicated application-cluster CCUs, Part10 table4.2. */
static MemTxResult cpu_clock_read(void *opaque, hwaddr off, uint64_t *value,
                                  unsigned size, MemTxAttrs attrs)
{
    uint32_t *words = opaque;
    if (off == 4 || off > 0x14) { return MEMTX_DECODE_ERROR; }
    *value = words[off / 4];
    return MEMTX_OK;
}
static MemTxResult cpu_clock_write(void *opaque, hwaddr off, uint64_t value,
                                   unsigned size, MemTxAttrs attrs)
{
    uint32_t *words = opaque;
    if (off == 4 || off > 0x14) { return MEMTX_DECODE_ERROR; }
    if (off == 0) { value &= 3; }
    if (off == 8) {
        value &= ~(1u << 23);
        if ((value & (1u << 31)) && (value & (1u << 26)) &&
            (value & 63) && ((value >> 6) & 1023) >= 64 && ((value >> 16) & 7) <= 6) {
            value |= 1u << 23;
        }
    }
    words[off / 4] = value;
    return MEMTX_OK;
}
static const MemoryRegionOps cpu_clock_ops = {
    .read_with_attrs = cpu_clock_read, .write_with_attrs = cpu_clock_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
/* TCC803x DRAM CKCs have two clock selectors before their PMS word;
 * the exact layout/polls are present in the unchanged early application loader.
 */
static MemTxResult memory_clock_read(void *opaque, hwaddr off, uint64_t *value,
                                     unsigned size, MemTxAttrs attrs)
{
    if (off == 4) { *value = ((uint32_t *)opaque)[1]; return MEMTX_OK; }
    return cpu_clock_read(opaque, off, value, size, attrs);
}
static MemTxResult memory_clock_write(void *opaque, hwaddr off, uint64_t value,
                                      unsigned size, MemTxAttrs attrs)
{
    if (off == 4) { ((uint32_t *)opaque)[1] = value & 3; return MEMTX_OK; }
    return cpu_clock_write(opaque, off, value, size, attrs);
}
static const MemoryRegionOps memory_clock_ops = {
    .read_with_attrs = memory_clock_read, .write_with_attrs = memory_clock_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static void ccu_reset(DeviceState *dev)
{
    Gen5WR5CCU *s = GEN5W_R5_CCU(dev);
    memset(s->words, 0, sizeof(s->words));
    memset(s->cpu_words, 0, sizeof(s->cpu_words));
    for (unsigned i = 0; i < 6; i++) {
        s->cpu_words[i][2] = (i < 2 || i >= 4) ? 0x05017c86 : 0;
        s->cpu_words[i][3] = 0xfc0;
        s->cpu_words[i][4] = 0x8800;
        s->cpu_words[i][5] = 0xc1;
    }
    for (unsigned i = 0; i < ARRAY_SIZE(s->ap_bus); i++) {
        s->ap_bus[i] = 0x005e3e25;
    }
    s->ap_bus[0] = s->ap_bus[1] = 0;
    memset(s->ap_pll, 0, sizeof(s->ap_pll));
    memset(s->ap_pll_control, 0, sizeof(s->ap_pll_control));
    s->ap_pll_control[0] = s->ap_pll_control[1] = 0xfc0;
    s->ap_div[0] = 0xc1c1c1c1;
    s->ap_div[1] = 0xc10081c1;
    memset(s->video_words, 0, sizeof(s->video_words));
    s->video_words[0x10 / 4] = s->video_words[0x20 / 4] = 0x05017c86;
    s->video_words[0x14 / 4] = s->video_words[0x24 / 4] = 0xfc0;
    s->video_words[0x18 / 4] = s->video_words[0x28 / 4] = 0x8800;
    s->video_words[0x30 / 4] = 0x81818181;
    for (unsigned i = 0; i < 5; i++) { s->ap_pll_config[i] = i < 2 ? 0xfc0 : 0; }
    for (unsigned i = 0; i < ARRAY_SIZE(s->ap_peri); i++) {
        s->ap_peri[i] = 0xe5000000;
    }
    s->words[0] = 0x05016404;
    s->words[1] = s->words[4] = 0xfc0;
    s->words[2] = s->words[5] = 0x800;
    s->words[3] = 0x05016403;
    s->words[6] = 0x80808000;
    s->words[8] = 0xf;
    for (unsigned off = 0x24; off <= 0xa0; off += 4) {
        if (ccu_valid(off)) {
            s->words[off / 4] = 0x65000000;
        }
    }
}
static int ccu_post_load(void *opaque, int version_id)
{
    Gen5WR5CCU *s = opaque;

    /* The timer also refreshes its mirror after loading its own state. */
    gen5w_timer_clock_restored(s->ap_timer);
    return 0;
}

static const VMStateDescription ccu_vmstate = {
    .name = TYPE_GEN5W_R5_CCU, .version_id = 1, .minimum_version_id = 1,
    .post_load = ccu_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(words, Gen5WR5CCU, 41),
        VMSTATE_UINT32_2DARRAY(cpu_words, Gen5WR5CCU, 6, 6),
        VMSTATE_UINT32_ARRAY(ap_bus, Gen5WR5CCU, 12),
        VMSTATE_UINT32_ARRAY(ap_pll, Gen5WR5CCU, 5),
        VMSTATE_UINT32_ARRAY(ap_peri, Gen5WR5CCU, 137),
        VMSTATE_UINT32_ARRAY(ap_div, Gen5WR5CCU, 2),
        VMSTATE_UINT32_ARRAY(video_words, Gen5WR5CCU, 0x3c / 4),
        VMSTATE_UINT32_ARRAY(ap_pll_config, Gen5WR5CCU, 5),
        VMSTATE_UINT32_ARRAY(ap_pll_control, Gen5WR5CCU, 5), VMSTATE_END_OF_LIST()
    },
};
static void ccu_init(Object *obj)
{
    Gen5WR5CCU *s = GEN5W_R5_CCU(obj);
    memory_region_init_io(&s->regs, obj, &ccu_ops, s, TYPE_GEN5W_R5_CCU, 0x100);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
    memory_region_init_io(&s->ap_regs, obj, &ap_ops, s, "gen5w.ap-ckc-bus", 0x2f4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->ap_regs);
    const char *names[] = {"gen5w.cpu0-ccu", "gen5w.cpu1-ccu",
                           "gen5w.memory0-ccu", "gen5w.memory1-ccu", "gen5w.gpu-ccu", "gen5w.g2d-ccu"};
    for (unsigned i = 0; i < 6; i++) {
        memory_region_init_io(&s->cpu_regs[i], obj, (i < 2 || i >= 4) ? &cpu_clock_ops : &memory_clock_ops,
                              s->cpu_words[i], names[i], 0x18);
        sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->cpu_regs[i]);
    }
    memory_region_init_io(&s->video_regs, obj, &video_ops, s->video_words,
                          "gen5w.video-ckc", sizeof(s->video_words));
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->video_regs);
}
static void ccu_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    device_class_set_legacy_reset(dc, ccu_reset);
    dc->vmsd = &ccu_vmstate;
}
static const TypeInfo ccu_type = {
    .name = TYPE_GEN5W_R5_CCU, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WR5CCU), .instance_init = ccu_init,
    .class_init = ccu_class_init,
};
static void ccu_register(void) { type_register_static(&ccu_type); }
type_init(ccu_register)
