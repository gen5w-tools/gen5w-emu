/* SPDX-License-Identifier: GPL-2.0-or-later */
/* TCC803x polarity storage, decoded from pinned irq-tcc803x.c.
 * Set bits select inverted (level-low / falling-edge) polarity.
 * No IRQ inputs/outputs: this slice stores configuration only.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"
#include "qom/object.h"

#define TYPE_GEN5W_POLARITY "gen5w-tcc803x-polarity"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WPolarity, GEN5W_POLARITY)

struct Gen5WPolarity {
    SysBusDevice parent_obj;
    MemoryRegion vpic_regs;
    MemoryRegion gicpol_regs;
    uint32_t vpic[6];
    uint32_t gicpol;
};

static uint64_t vpic_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WPolarity *s = opaque;
    return s->vpic[offset / 4];
}

static void vpic_write(void *opaque, hwaddr offset, uint64_t value,
                       unsigned size)
{
    Gen5WPolarity *s = opaque;
    s->vpic[offset / 4] = value;
}

static uint64_t gicpol_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WPolarity *s = opaque;
    return s->gicpol;
}

static void gicpol_write(void *opaque, hwaddr offset, uint64_t value,
                         unsigned size)
{
    Gen5WPolarity *s = opaque;
    s->gicpol = value;
}

static const MemoryRegionOps vpic_ops = {
    .read = vpic_read,
    .write = vpic_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static const MemoryRegionOps gicpol_ops = {
    .read = gicpol_read,
    .write = gicpol_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void polarity_reset(DeviceState *dev)
{
    Gen5WPolarity *s = GEN5W_POLARITY(dev);
    /* Deterministic emulator profile. Silicon/firmware reset values are
     * unreconstructed and unmeasured; zero is not a hardware reset claim. */
    memset(s->vpic, 0, sizeof(s->vpic));
    s->gicpol = 0;
}

static const VMStateDescription polarity_vmstate = {
    .name = TYPE_GEN5W_POLARITY,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(vpic, Gen5WPolarity, 6),
        VMSTATE_UINT32(gicpol, Gen5WPolarity),
        VMSTATE_END_OF_LIST()
    },
};

static void polarity_init(Object *obj)
{
    Gen5WPolarity *s = GEN5W_POLARITY(obj);
    memory_region_init_io(&s->vpic_regs, obj, &vpic_ops, s,
                          "gen5w.vpic-polarity", 0x18);
    memory_region_init_io(&s->gicpol_regs, obj, &gicpol_ops, s,
                          "gen5w.gic-polarity", 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->vpic_regs);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->gicpol_regs);
}

static void polarity_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, polarity_reset);
    dc->vmsd = &polarity_vmstate;
    dc->desc = "TCC803x VPIC/GIC polarity storage (no IRQ wiring)";
}

static const TypeInfo polarity_type = {
    .name = TYPE_GEN5W_POLARITY,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WPolarity),
    .instance_init = polarity_init,
    .class_init = polarity_class_init,
};

static void polarity_register(void)
{
    type_register_static(&polarity_type);
}
type_init(polarity_register)
