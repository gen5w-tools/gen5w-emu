/* SPDX-License-Identifier: GPL-2.0-or-later */
/* DDI_CONFIG register storage used by the CM4 early-display initializer.
 * Reset defaults come from structures_display.h. Video output, analog PHY
 * timing and display interrupts are outside this model.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"

#define TYPE_GEN5W_DDI_CONFIG "gen5w-tcc803x-ddi-config"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WDDIConfig, GEN5W_DDI_CONFIG)

struct Gen5WDDIConfig {
    SysBusDevice parent_obj;
    MemoryRegion regs;
    uint32_t words[0x1000 / 4];
};

static bool ddi_accepts(void *opaque, hwaddr offset, unsigned size,
                        bool is_write, MemTxAttrs attrs)
{
    return size == 4 && !(offset & 3) && offset < 0x1000;
}

static uint64_t ddi_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WDDIConfig *s = opaque;
    uint32_t value = s->words[offset / 4];
    return value;
}

static void ddi_write(void *opaque, hwaddr offset, uint64_t value,
                      unsigned size)
{
    Gen5WDDIConfig *s = opaque;
    s->words[offset / 4] = value;
}

static const MemoryRegionOps ddi_ops = {
    .read = ddi_read,
    .write = ddi_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false, .accepts = ddi_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void ddi_reset(DeviceState *dev)
{
    Gen5WDDIConfig *s = GEN5W_DDI_CONFIG(dev);
    memset(s->words, 0, sizeof(s->words));
    s->words[0x0c / 4] = 0x00043210;
    s->words[0x30 / 4] = 1;
    s->words[0x40 / 4] = 0x00850a01;
    s->words[0x44 / 4] = 0x03020100;
    s->words[0x48 / 4] = 0x09080504;
    s->words[0x4c / 4] = 0x0d0c0b0a;
    s->words[0x50 / 4] = 0x13121110;
    s->words[0x54 / 4] = 0x1a191514;
    s->words[0x58 / 4] = 0x0e070618;
    s->words[0x5c / 4] = 0x1b17160f;
    s->words[0x60 / 4] = 0x1f1e1f1e;
    s->words[0x64 / 4] = 0x001e1f1e;
    s->words[0x68 / 4] = 0x22222222;
}

static const VMStateDescription ddi_vmstate = {
    .name = TYPE_GEN5W_DDI_CONFIG,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(words, Gen5WDDIConfig, 0x1000 / 4),
        VMSTATE_END_OF_LIST()
    },
};

static void ddi_init(Object *obj)
{
    Gen5WDDIConfig *s = GEN5W_DDI_CONFIG(obj);
    memory_region_init_io(&s->regs, obj, &ddi_ops, s,
                          "gen5w.ddi-config", 0x1000);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
}

static void ddi_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, ddi_reset);
    dc->vmsd = &ddi_vmstate;
    dc->desc = "TCC803x DDI configuration register storage";
}

static const TypeInfo ddi_type = {
    .name = TYPE_GEN5W_DDI_CONFIG,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WDDIConfig),
    .instance_init = ddi_init,
    .class_init = ddi_class_init,
};

static void ddi_register(void)
{
    type_register_static(&ddi_type);
}
type_init(ddi_register)
