/* SPDX-License-Identifier: GPL-2.0-or-later */
/* CM4 configuration only. Stock LK / early-camera loader executes camera.c's mailbox configuration
 * and reset release after copying early-camera firmware into shared SRAM.
 * No CM4 execution or mailbox peer/acknowledgment is supplied. */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "hw/irq.h"
#include "hw/qdev-properties.h"
#include "migration/vmstate.h"
#include "qom/object.h"

#define TYPE_GEN5W_CM4_CONFIG "gen5w-tcc803x-cm4-config"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WCM4Config, GEN5W_CM4_CONFIG)

struct Gen5WCM4Config {
    SysBusDevice parent_obj;
    MemoryRegion regs, irq_mask, cm_reset, hclk, boot_flag;
    uint32_t words[5];
    qemu_irq reset_out;
    bool boot_chain;
};

static uint64_t cm4_config_read(void *opaque, hwaddr offset, unsigned size)
{
    return *(uint32_t *)opaque;
}

static void cm4_config_write(void *opaque, hwaddr offset, uint64_t value,
                              unsigned size)
{
    *(uint32_t *)opaque = value;
}

static void cm4_reset_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    Gen5WCM4Config *s = opaque;
    s->words[2] = value;
    /* TCC803x structures_cm4.h: POR bit1, SYS bit2; asserted high. */
    qemu_set_irq(s->reset_out, !!(value & 6));
}
static uint64_t cm4_reset_read(void *opaque, hwaddr off, unsigned size)
{
    return GEN5W_CM4_CONFIG(opaque)->words[2];
}
static const MemoryRegionOps cm4_reset_ops = {
    .read = cm4_reset_read, .write = cm4_reset_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static const MemoryRegionOps cm4_config_ops = {
    .read = cm4_config_read,
    .write = cm4_config_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void cm4_config_reset(DeviceState *dev)
{
    Gen5WCM4Config *s = GEN5W_CM4_CONFIG(dev);
    /* Unmeasured emulator profile, not a silicon reset-state claim. */
    memset(s->words, 0, sizeof(s->words));
    s->words[2] = s->boot_chain ? 0xffffffff : 0;
    qemu_set_irq(s->reset_out, 1);
}

static const VMStateDescription cm4_config_vmstate = {
    .name = TYPE_GEN5W_CM4_CONFIG,
    .version_id = 2,
    .minimum_version_id = 2,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(words, Gen5WCM4Config, 5),
        VMSTATE_END_OF_LIST()
    },
};

static void cm4_config_init(Object *obj)
{
    Gen5WCM4Config *s = GEN5W_CM4_CONFIG(obj);
    memory_region_init_io(&s->regs, obj, &cm4_config_ops, &s->words[0],
                          "gen5w.cm4-mailbox-control", 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
    memory_region_init_io(&s->irq_mask, obj, &cm4_config_ops, &s->words[1],
                          "gen5w.cm4-irq-mask", 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->irq_mask);
    qdev_init_gpio_out_named(DEVICE(obj), &s->reset_out, "cm4-reset", 1);
    memory_region_init_io(&s->cm_reset, obj, &cm4_reset_ops, s,
                          "gen5w.cm4-reset", 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->cm_reset);
    memory_region_init_io(&s->hclk, obj, &cm4_config_ops, &s->words[3], "gen5w.cm4-hclk", 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->hclk);
    /* Early loader and CM4 firmware exchange this shared bootstrap flag. */
    memory_region_init_io(&s->boot_flag, obj, &cm4_config_ops, &s->words[4], "gen5w.cm4-boot-flag", 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->boot_flag);
}

static const Property cm4_properties[] = {
    DEFINE_PROP_BOOL("boot-chain", Gen5WCM4Config, boot_chain, false),
};
static void cm4_config_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, cm4_config_reset);
    dc->vmsd = &cm4_config_vmstate;
    device_class_set_props(dc, cm4_properties);
    dc->desc = "TCC803x CM4 mailbox/reset configuration storage";
}

static const TypeInfo cm4_config_type = {
    .name = TYPE_GEN5W_CM4_CONFIG,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WCM4Config),
    .instance_init = cm4_config_init,
    .class_init = cm4_config_class_init,
};

static void cm4_config_register(void)
{
    type_register_static(&cm4_config_type);
}
type_init(cm4_config_register)
