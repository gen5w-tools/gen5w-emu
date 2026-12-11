/* SPDX-License-Identifier: GPL-2.0-or-later */
/* ADC: two DT storage windows with synchronous AIN0..6 completion.
 * Profile/provenance and limitations are covered by tests/qemu/test_adc.py.
 * round04/ADC-ANTENNA-195.md. Captured post-boot state, NOT silicon reset
 * values or measured LK-time straps. No analog timing, DMA or IRQ engine. */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "hw/qdev-properties.h"
#include "qemu/bitops.h"
#include "migration/vmstate.h"
#include "qom/object.h"

/* Vendor platform/tcc803x/adc.c: adc_read selects SMP_CMD[9:0], polls
 * DONE[31], then reads DATA0[11:0], for every channel. Kernel tcc_adc.c
 * uses the same sequence. Conversion samples for AIN2..5 are reconstructed
 * from gen5w-stock-capture/cmdline.txt millivolts, NOT raw measurements.
 * Other DATA bits/words remain storage; channel metadata is not synthesized. */
#define TYPE_GEN5W_ADC "gen5w-tcc803x-adc"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WADC, GEN5W_ADC)

struct Gen5WADC {
    SysBusDevice parent_obj;
    MemoryRegion adc_regs;
    MemoryRegion clock_regs;
    uint32_t adc_words[0xac / 4];
    uint32_t clock_words[1];
    uint32_t board_adc[4];
};

static uint64_t adc_read(void *opaque, hwaddr offset, unsigned size)
{
    uint32_t *words = opaque;
    return words[offset / 4];
}

static void adc_write(void *opaque, hwaddr offset, uint64_t value,
                      unsigned size)
{
    uint32_t *words = opaque;
    words[offset / 4] = value;
}

static void adc_command_write(void *opaque, hwaddr offset, uint64_t value,
                              unsigned size)
{
    Gen5WADC *s = opaque;
    uint32_t *words = s->adc_words;
    uint32_t channels = value & 0x3ff;

    if (offset == 0 && channels) {
        /* New requests must not inherit DONE from an earlier conversion.
         * Only one-hot AIN0..6 is modeled. Other requests stay incomplete.
         * Immediate completion is a functional profile, not silicon latency.
         * DATA0 remains writable storage between requests. */
        value &= ~0x80000000u;
        if (channels == 1 || channels == 2 || channels == 4 || channels == 8 ||
            channels == 16 || channels == 32 || channels == 64) {
            /* ADCCONV(X)=(X+1)*1800/4095. Choose the upper median of
             * each inverse interval: main=1312, HW=1311, LCD=1240,
             * BT=164 mV. Raw LK samples are unmeasured/nonunique.
             * Release LK also requests AIN6 (R7 source only has 2..5):
             * its unknown strap uses captured DATA0 as an explicit proxy.
             * AIN0 uses the same captured 0x3b6, paired with SMP_CMD=1
             * and DONE=1 in adc-regs.txt. Post-boot profile only; no
             * LK-time measurement is inferred from it. AIN1=0x71c maps
             * to 800 mV: user-selected healthy antenna profile, not a
             * captured voltage, raw silicon value or RF simulation.
             */
            uint32_t sample = 0x3b6;
            switch (channels) {
            case 2:  sample = 0x71c; break;
            case 4:
            case 8:
            case 16:
            case 32:
                sample = s->board_adc[ctz32(channels) - 2];
                break;
            }
            words[0x80 / 4] = (words[0x80 / 4] & ~0xfffu) | sample;
            value |= 0x80000000u;
        }
    }
    words[offset / 4] = value;
}

static uint64_t adc_command_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WADC *s = opaque;

    return adc_read(s->adc_words, offset, size);
}

static const MemoryRegionOps adc_command_ops = {
    .read = adc_command_read,
    .write = adc_command_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static const MemoryRegionOps adc_ops = {
    .read = adc_read,
    .write = adc_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void adc_reset(DeviceState *dev)
{
    Gen5WADC *s = GEN5W_ADC(dev);
    /* new-batch/adc-regs.txt and adc-clk.txt: post-boot capture-profile.
     * LK-time values unmeasured. Remaining ADC words were captured as zero.
     * DATA0=0x3b6 is the initial result, not a per-channel strap value. */
    memset(s->adc_words, 0, sizeof(s->adc_words));
    s->adc_words[0] = 0x80100001;
    s->adc_words[0x80 / 4] = 0x000003b6;
    s->clock_words[0] = 0xe5000000;
}

static const VMStateDescription adc_vmstate = {
    .name = TYPE_GEN5W_ADC,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(adc_words, Gen5WADC, 0xac / 4),
        VMSTATE_UINT32_ARRAY(clock_words, Gen5WADC, 1),
        VMSTATE_END_OF_LIST()
    },
};

static void adc_init(Object *obj)
{
    Gen5WADC *s = GEN5W_ADC(obj);
    memory_region_init_io(&s->adc_regs, obj, &adc_command_ops, s,
                          "gen5w.adc", 0xac);
    memory_region_init_io(&s->clock_regs, obj, &adc_ops, s->clock_words,
                          "gen5w.adc-clock", 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->adc_regs);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->clock_regs);
}

static const Property adc_properties[] = {
    DEFINE_PROP_UINT32("board-adc-main", Gen5WADC, board_adc[0], 0xba9),
    DEFINE_PROP_UINT32("board-adc-hw", Gen5WADC, board_adc[1], 0xba7),
    DEFINE_PROP_UINT32("board-adc-lcd", Gen5WADC, board_adc[2], 0xb05),
    DEFINE_PROP_UINT32("board-adc-bt", Gen5WADC, board_adc[3], 0x176),
};

static void adc_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, adc_reset);
    dc->vmsd = &adc_vmstate;
    device_class_set_props(dc, adc_properties);
    dc->desc = "TCC803x ADC capture-profile storage and AIN2..6 completion";
}

static const TypeInfo adc_type = {
    .name = TYPE_GEN5W_ADC,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WADC),
    .instance_init = adc_init,
    .class_init = adc_class_init,
};

static void adc_register(void)
{
    type_register_static(&adc_type);
}
type_init(adc_register)
