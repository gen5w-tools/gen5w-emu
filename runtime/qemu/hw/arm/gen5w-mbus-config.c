/* SPDX-License-Identifier: GPL-2.0-or-later */
/* MBUSCFG +0x34 DB0/DB1 ARQOS: LK target/tcc803x_android_widepe/clock.c
 * writes 0x00000f0f here. Retain the programmed word. Bus arbitration effects
 * are not modeled; initial zero is an emulator profile. */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"
#include "qom/object.h"

#define TYPE_GEN5W_MBUS_CONFIG "gen5w-tcc803x-mbus-config"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WMbusConfig, GEN5W_MBUS_CONFIG)

struct Gen5WMbusConfig {
    SysBusDevice parent_obj;
    MemoryRegion regs, sdma_reset;
    uint32_t words[2];
};

static uint64_t mbus_config_read(void *opaque, hwaddr offset, unsigned size)
{
    return *(uint32_t *)opaque;
}

static void mbus_config_write(void *opaque, hwaddr offset, uint64_t value,
                              unsigned size)
{
    *(uint32_t *)opaque = value;
}

static const MemoryRegionOps mbus_config_ops = {
    .read = mbus_config_read,
    .write = mbus_config_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void mbus_config_reset(DeviceState *dev)
{
    Gen5WMbusConfig *s = GEN5W_MBUS_CONFIG(dev);
    /* Unmeasured emulator profile, not a silicon reset-state claim. */
    memset(s->words, 0, sizeof(s->words));
}

static const VMStateDescription mbus_config_vmstate = {
    .name = TYPE_GEN5W_MBUS_CONFIG,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(words, Gen5WMbusConfig, 2),
        VMSTATE_END_OF_LIST()
    },
};

static void mbus_config_init(Object *obj)
{
    Gen5WMbusConfig *s = GEN5W_MBUS_CONFIG(obj);
    memory_region_init_io(&s->regs, obj, &mbus_config_ops, &s->words[0],
                          "gen5w.mbus-arqos", 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
    /* LK pulses SWRST_SDMA bit18 before its software framebuffer setup.
     * Retain this reset-control word; no SDMA engine is attached yet. */
    memory_region_init_io(&s->sdma_reset, obj, &mbus_config_ops, &s->words[1],
                          "gen5w.ckc-sdma-reset", 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->sdma_reset);
}

static void mbus_config_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, mbus_config_reset);
    dc->vmsd = &mbus_config_vmstate;
    dc->desc = "TCC803x MBUS ARQOS storage";
}

static const TypeInfo mbus_config_type = {
    .name = TYPE_GEN5W_MBUS_CONFIG,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WMbusConfig),
    .instance_init = mbus_config_init,
    .class_init = mbus_config_class_init,
};

static void mbus_config_register(void)
{
    type_register_static(&mbus_config_type);
}
type_init(mbus_config_register)
