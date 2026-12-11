/* SPDX-License-Identifier: GPL-2.0-or-later */
/* PWM: plain storage; zero reset is an unmeasured emulator profile.
 * Register behavior follows the same-generation vendor PDM/PWM driver.
 * No output, busy-bit, IRQ, DMA or FIFO behavior. */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"
#include "qom/object.h"

#define TYPE_GEN5W_PWM "gen5w-tcc803x-pwm"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WPWM, GEN5W_PWM)

struct Gen5WPWM {
    SysBusDevice parent_obj;
    MemoryRegion pwm_regs;
    uint32_t pwm_words[0x90 / 4];
};

static uint64_t pwm_read(void *opaque, hwaddr offset, unsigned size)
{
    uint32_t *words = opaque;
    return words[offset / 4];
}

static void pwm_write(void *opaque, hwaddr offset, uint64_t value,
                      unsigned size)
{
    uint32_t *words = opaque;
    words[offset / 4] = value;
}

static const MemoryRegionOps pwm_ops = {
    .read = pwm_read,
    .write = pwm_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void pwm_reset(DeviceState *dev)
{
    Gen5WPWM *s = GEN5W_PWM(dev);
    /* Unmeasured emulator profile, not a silicon reset-state claim. */
    memset(s->pwm_words, 0, sizeof(s->pwm_words));
}

static const VMStateDescription pwm_vmstate = {
    .name = TYPE_GEN5W_PWM,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(pwm_words, Gen5WPWM, 0x90 / 4),
        VMSTATE_END_OF_LIST()
    },
};

static void pwm_init(Object *obj)
{
    Gen5WPWM *s = GEN5W_PWM(obj);
    memory_region_init_io(&s->pwm_regs, obj, &pwm_ops, s->pwm_words,
                          "gen5w.pwm", 0x90);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->pwm_regs);
}

static void pwm_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, pwm_reset);
    dc->vmsd = &pwm_vmstate;
    dc->desc = "TCC803x PWM storage (unmeasured initial profile)";
}

static const TypeInfo pwm_type = {
    .name = TYPE_GEN5W_PWM,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WPWM),
    .instance_init = pwm_init,
    .class_init = pwm_class_init,
};

static void pwm_register(void)
{
    type_register_static(&pwm_type);
}
type_init(pwm_register)
