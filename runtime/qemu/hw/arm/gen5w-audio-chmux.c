/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Probe-touched TCC803x CHMUX registers. Zero initial/reset profile:
 * profiled assumption. Admission, latches and lifecycle: diagnostic policy.
 * See tests/qemu/test_audio_chmux.py.
 * Clock-bank offsets are holes; SMC clock state is independent. */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"
#include "qemu/module.h"
#include "qemu/log.h"
#include "gen5w-audio.h"

#define TYPE_GEN5W_AUDIO_CHMUX "gen5w-tcc803x-audio-chmux-storage"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WAudioCHMUX, GEN5W_AUDIO_CHMUX)

struct Gen5WAudioCHMUX {
    SysBusDevice parent_obj;
    MemoryRegion region;
    uint32_t registers[6];
    DeviceState *audio;
};

void gen5w_audio_chmux_bind_audio(DeviceState *chmux, DeviceState *audio)
{
    GEN5W_AUDIO_CHMUX(chmux)->audio = audio;
}

static int chmux_index(hwaddr offset)
{
    switch (offset) {
    case 0x5c: return 0;
    case 0x60: return 1;
    case 0x6c: return 2;
    case 0x70: return 3;
    case 0x8c: return 4;
    case 0x90: return 5;
    default: return -1;
    }
}

bool gen5w_audio_port_connected(DeviceState *chmux, unsigned block, bool spdif)
{
    Gen5WAudioCHMUX *s = GEN5W_AUDIO_CHMUX(chmux);
    /* Stock board's wired ports from the CHMUX DT. */
    switch (block) {
    case 0:
        return !spdif && (s->registers[0] & 0xf) == BIT(1);
    case 2:
        return spdif && (s->registers[3] & 0x7f) == BIT(2);
    case 3:
        return !spdif && (s->registers[1] & 0x3f) == BIT(4);
    default:
        return false;
    }
}

static bool chmux_accepts(void *opaque, hwaddr offset, unsigned size,
                          bool is_write, MemTxAttrs attrs)
{
    return size == 4 && chmux_index(offset) >= 0;
}

static uint64_t chmux_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WAudioCHMUX *s = opaque;
    uint32_t value = s->registers[chmux_index(offset)];
    qemu_log_mask(LOG_UNIMP, "gen5w-audio-chmux: read addr=0x%08"
                  HWADDR_PRIx " value=0x%08x\n", 0x16051000 + offset, value);
    return value;
}

static void chmux_write(void *opaque, hwaddr offset, uint64_t value,
                        unsigned size)
{
    Gen5WAudioCHMUX *s = opaque;
    s->registers[chmux_index(offset)] = value;
    if (s->audio && offset == 0x60) {
        gen5w_audio_update(s->audio);
    }
    qemu_log_mask(LOG_UNIMP, "gen5w-audio-chmux: write addr=0x%08"
                  HWADDR_PRIx " value=0x%08x\n", 0x16051000 + offset,
                  (uint32_t)value);
}

static const MemoryRegionOps chmux_ops = {
    .read = chmux_read,
    .write = chmux_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 8,
               .unaligned = false, .accepts = chmux_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4,
              .unaligned = true },
};

static void chmux_reset(DeviceState *dev)
{
    Gen5WAudioCHMUX *s = GEN5W_AUDIO_CHMUX(dev);
    memset(s->registers, 0, sizeof(s->registers));
}

static const VMStateDescription chmux_vmstate = {
    .name = TYPE_GEN5W_AUDIO_CHMUX,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(registers, Gen5WAudioCHMUX, 6),
        VMSTATE_END_OF_LIST()
    },
};

static void chmux_init(Object *obj)
{
    Gen5WAudioCHMUX *s = GEN5W_AUDIO_CHMUX(obj);
    memory_region_init_io(&s->region, obj, &chmux_ops, s,
                          "gen5w.audio-chmux", 0x98);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->region);
}

static void chmux_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, chmux_reset);
    dc->vmsd = &chmux_vmstate;
    dc->desc = "TCC803x audio channel mux";
}

static const TypeInfo chmux_type = {
    .name = TYPE_GEN5W_AUDIO_CHMUX,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WAudioCHMUX),
    .instance_init = chmux_init,
    .class_init = chmux_class_init,
};
static void chmux_register(void)
{
    type_register_static(&chmux_type);
}
type_init(chmux_register)
