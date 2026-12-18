/* SPDX-License-Identifier: GPL-2.0-or-later */
/* PMU_SECUREINFO01/02 plus LK reset-status and user scratch latches.
 * On the ROM path, writes to RST_STS0..3 acknowledge bits. Stock R5 BL1
 * clears the registers with all-ones writes before handing off to LK.
 * The direct diagnostic path retains full-width scratch storage.
 * Ordinary system_reset preserves these latches. The board's PMU and
 * watchdog cold-reset signals clear LK's boot-session marker.
 * LK platform/tcc803x/reboot.c reads RST_STS0 (0x14400164) and PMU_USER
 * (0x14400174, onehot set during boot), the TCC805x PMU clears RST_STS on POR
 * and the corresponding event only, and the MICOM SDK checkBootReason()
 * distinguishes WDT vs ACC_OFF vs BU_OFF from latch contents that must
 * survive the reset being diagnosed. Zero power-on profile is unmeasured.
 * Hardware-generated reset cause bits and secure boot/debug enforcement
 * remain outside this device's model. */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"
#include "qom/object.h"
#include "hw/qdev-properties.h"
#include "gen5w-r5-otp.h"

#define TYPE_GEN5W_SECURE_INFO "gen5w-tcc803x-secure-info"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WSecureInfo, GEN5W_SECURE_INFO)

struct Gen5WSecureInfo {
    SysBusDevice parent_obj;
    MemoryRegion regs, reset_status, user;
    DeviceState *otp;
    uint32_t words[7];
    bool reset_status_w1c;
};

static uint64_t secure_info_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WSecureInfo *s = opaque;
    if (offset < 8 && s->otp) {
        uint32_t value;
        if (gen5w_r5_otp_read(s->otp, 0x14 + offset, &value, sizeof(value))) {
            return value;
        }
    }
    return s->words[offset / 4];
}

static void secure_info_write(void *opaque, hwaddr offset, uint64_t value,
                              unsigned size)
{
    Gen5WSecureInfo *s = opaque;
    s->words[offset / 4] = value;
}

static const MemoryRegionOps secure_info_ops = {
    .read = secure_info_read,
    .write = secure_info_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

/* PMU_USER and the diagnostic reset status words are ordinary scratch. */
static uint64_t scratch_read(void *opaque, hwaddr offset, unsigned size)
{
    return ((uint32_t *)opaque)[offset / 4];
}

static void scratch_write(void *opaque, hwaddr offset, uint64_t value,
                          unsigned size)
{
    ((uint32_t *)opaque)[offset / 4] = value;
}

static const MemoryRegionOps scratch_ops = {
    .read = scratch_read, .write = scratch_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static uint64_t reset_status_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WSecureInfo *s = opaque;
    return s->words[2 + offset / 4];
}

static void reset_status_write(void *opaque, hwaddr offset, uint64_t value,
                               unsigned size)
{
    Gen5WSecureInfo *s = opaque;
    uint32_t *word = &s->words[2 + offset / 4];

    if (s->reset_status_w1c) {
        *word &= ~(uint32_t)value;
    } else {
        *word = value;
    }
}

static const MemoryRegionOps reset_status_ops = {
    .read = reset_status_read,
    .write = reset_status_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void cold_reset(void *opaque, int line, int level)
{
    Gen5WSecureInfo *s = opaque;

    if (level) {
        /* LK sets the low one-hot boot marker. A board-level cold reset
         * starts a new boot session even though QEMU keeps the PMU latches. */
        s->words[6] &= ~1u;
    }
}

/* No legacy reset handler: RST_STS/PMU_USER are sticky latches diagnosed
 * across warm reset. Fresh object state (zero-filled) is the POR profile. */

static const VMStateDescription secure_info_vmstate = {
    .name = TYPE_GEN5W_SECURE_INFO,
    .version_id = 3,
    .minimum_version_id = 3,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(words, Gen5WSecureInfo, 7),
        VMSTATE_END_OF_LIST()
    },
};

static void secure_info_init(Object *obj)
{
    Gen5WSecureInfo *s = GEN5W_SECURE_INFO(obj);
    memory_region_init_io(&s->regs, obj, &secure_info_ops, s,
                          "gen5w.pmu-secure-info", 8);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
    memory_region_init_io(&s->reset_status, obj, &reset_status_ops, s,
                          "gen5w.pmu-reset-status", 16);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->reset_status);
    memory_region_init_io(&s->user, obj, &scratch_ops, &s->words[6],
                          "gen5w.pmu-user", 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->user);
    qdev_init_gpio_in_named(DEVICE(obj), cold_reset, "cold-reset", 2);
}

static const Property secure_info_properties[] = {
    DEFINE_PROP_LINK("otp", Gen5WSecureInfo, otp, "gen5w-r5-otp", DeviceState *),
    DEFINE_PROP_BOOL("reset-status-w1c", Gen5WSecureInfo, reset_status_w1c, false),
};

static void secure_info_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_props(dc, secure_info_properties);
    dc->vmsd = &secure_info_vmstate;
    dc->desc = "TCC803x PMU secure-info storage (sticky latches; unmeasured POR profile)";
}

static const TypeInfo secure_info_type = {
    .name = TYPE_GEN5W_SECURE_INFO,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WSecureInfo),
    .instance_init = secure_info_init,
    .class_init = secure_info_class_init,
};

static void secure_info_register(void)
{
    type_register_static(&secure_info_type);
}
type_init(secure_info_register)
