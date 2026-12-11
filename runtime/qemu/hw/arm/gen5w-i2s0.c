/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Enabled I2S DT tuples plus probe-touched header DCLKDIV only. Zero initial/reset state: profiled assumption.
 * Plain latches, admission, tracing and lifecycle: diagnostic policy.
 * See tests/qemu/test_i2s0.py. ADMA consumes the transmitter/receiver enable bits.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "hw/qdev-properties.h"
#include "migration/vmstate.h"
#include "qemu/module.h"
#include "qemu/log.h"
#include "gen5w-audio.h"

#define TYPE_GEN5W_I2S0 "gen5w-tcc803x-i2s0-storage"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WI2S0, GEN5W_I2S0)

typedef struct I2S0Bank {
    MemoryRegion region;
    uint32_t *words;
    hwaddr base;
    DeviceState *audio;
} I2S0Bank;

struct Gen5WI2S0 {
    SysBusDevice parent_obj;
    uint64_t base;
    I2S0Bank banks[3];
    uint32_t registers[20];
    uint32_t gint[2];
    uint32_t dclkdiv[1];
};

void gen5w_i2s_bind_audio(DeviceState *i2s, DeviceState *audio)
{
    GEN5W_I2S0(i2s)->banks[0].audio = audio;
}

uint32_t gen5w_i2s_mode(DeviceState *i2s)
{
    return GEN5W_I2S0(i2s)->registers[0x40 / 4];
}

static uint64_t storage_read(void *opaque, hwaddr offset, unsigned size)
{
    I2S0Bank *bank = opaque;
    uint32_t value = bank->words[offset / 4];
    qemu_log_mask(LOG_UNIMP, "gen5w-i2s0: read addr=0x%08"
                  HWADDR_PRIx " value=0x%08x\n", bank->base + offset, value);
    return value;
}

static void storage_write(void *opaque, hwaddr offset, uint64_t value,
                          unsigned size)
{
    I2S0Bank *bank = opaque;
    bank->words[offset / 4] = value;
    if (offset == 0x40 && bank->audio) {
        gen5w_audio_update(bank->audio);
    }
    qemu_log_mask(LOG_UNIMP, "gen5w-i2s0: write addr=0x%08"
                  HWADDR_PRIx " value=0x%08x\n", bank->base + offset,
                  (uint32_t)value);
}

static bool storage_accepts(void *opaque, hwaddr offset, unsigned size,
                            bool is_write, MemTxAttrs attrs)
{
    return size == 4 && !(offset & 3);
}

static const MemoryRegionOps storage_ops = {
    .read = storage_read,
    .write = storage_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 8,
               .unaligned = false, .accepts = storage_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4,
              .unaligned = true },
};

static void i2s0_reset(DeviceState *dev)
{
    Gen5WI2S0 *s = GEN5W_I2S0(dev);
    memset(s->registers, 0, sizeof(s->registers));
    memset(s->gint, 0, sizeof(s->gint));
    memset(s->dclkdiv, 0, sizeof(s->dclkdiv));
}

static const VMStateDescription i2s0_vmstate = {
    .name = TYPE_GEN5W_I2S0,
    .version_id = 2,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(registers, Gen5WI2S0, 20),
        VMSTATE_UINT32_ARRAY(gint, Gen5WI2S0, 2),
        VMSTATE_UINT32_ARRAY_V(dclkdiv, Gen5WI2S0, 1, 2),
        VMSTATE_END_OF_LIST()
    },
};

static void i2s0_init(Object *obj)
{
    Gen5WI2S0 *s = GEN5W_I2S0(obj);
    static const hwaddr offsets[] = { 0x1000, 0x80, 0x1054 };
    static const unsigned sizes[] = { 0x50, 8, 4 };
    static const char * const names[] = { "gen5w.i2s0", "gen5w.i2s0-gint", "gen5w.i2s0-dclkdiv" };
    s->banks[0].words = s->registers;
    s->banks[1].words = s->gint;
    s->banks[2].words = s->dclkdiv;
    for (unsigned i = 0; i < 3; i++) {
        s->banks[i].base = offsets[i];
        memory_region_init_io(&s->banks[i].region, obj, &storage_ops,
                              &s->banks[i], names[i], sizes[i]);
        sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->banks[i].region);
    }
}

static void i2s0_realize(DeviceState *dev, Error **errp)
{
    Gen5WI2S0 *s = GEN5W_I2S0(dev);
    for (unsigned i = 0; i < 3; i++) {
        s->banks[i].base += s->base;
    }
}

static const Property i2s0_properties[] = {
    DEFINE_PROP_UINT64("base", Gen5WI2S0, base, 0x16100000),
};

static void i2s0_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, i2s0_reset);
    dc->vmsd = &i2s0_vmstate;
    dc->realize = i2s0_realize;
    device_class_set_props(dc, i2s0_properties);
    dc->desc = "TCC803x I2S probe and stream control registers";
}

static const TypeInfo i2s0_type = {
    .name = TYPE_GEN5W_I2S0,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WI2S0),
    .instance_init = i2s0_init,
    .class_init = i2s0_class_init,
};
static void i2s0_register(void)
{
    type_register_static(&i2s0_type);
}
type_init(i2s0_register)
