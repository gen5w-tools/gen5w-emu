/* SPDX-License-Identifier: GPL-2.0-or-later */
/* TRNG register interface used by ROM randomized seal comparison. Entropy is
 * supplied by QEMU's guest-random API; no deterministic ready-only substitute.
 * Generation is synchronous and interrupt delivery is not implemented yet.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "qemu/guest-random.h"
#include "migration/vmstate.h"
#define TYPE_GEN5W_TRNG "gen5w-trng"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WTRNG, GEN5W_TRNG)
struct Gen5WTRNG {
    SysBusDevice parent_obj;
    MemoryRegion regs, gates;
    uint32_t mask, status, config, enabled, sample, debug;
    uint32_t entropy[6], gate[2];
};
static void generate(Gen5WTRNG *s)
{
    if (!s->status && (s->enabled & 1) && (s->gate[0] & (1u << 22)) &&
        (s->gate[1] & (1u << 22))) {
        qemu_guest_getrandom_nofail(s->entropy, sizeof(s->entropy));
        s->status = 1;
    }
}
static MemTxResult rng_read(void *opaque, hwaddr off, uint64_t *value,
                            unsigned size, MemTxAttrs attrs)
{
    Gen5WTRNG *s = opaque;
    switch (off) {
    case 0: *value = s->mask; return MEMTX_OK;
    case 4: case 0x10: generate(s); *value = s->status; return MEMTX_OK;
    case 8: *value = 0; return MEMTX_OK;
    case 0xc: *value = s->config; return MEMTX_OK;
    case 0x14: case 0x18: case 0x1c: case 0x20: case 0x24: case 0x28:
        *value = s->entropy[(off - 0x14) / 4]; return MEMTX_OK;
    case 0x2c: *value = s->enabled; return MEMTX_OK;
    case 0x30: *value = s->sample; return MEMTX_OK;
    case 0x38: *value = s->debug; return MEMTX_OK;
    case 0x40: case 0xb8: *value = 0; return MEMTX_OK;
    default: return MEMTX_DECODE_ERROR;
    }
}
static void rng_clear(Gen5WTRNG *s)
{
    s->mask = 0xf;
    s->status = s->config = s->enabled = s->debug = 0;
    s->sample = 0xffff;
    memset(s->entropy, 0, sizeof(s->entropy));
}
static MemTxResult rng_write(void *opaque, hwaddr off, uint64_t value,
                             unsigned size, MemTxAttrs attrs)
{
    Gen5WTRNG *s = opaque;
    switch (off) {
    case 0: s->mask = value & 0xf; return MEMTX_OK;
    case 8: s->status &= ~value; return MEMTX_OK;
    case 0xc: s->config = value; return MEMTX_OK;
    case 0x2c: s->enabled = value & 1; return MEMTX_OK;
    case 0x30: s->sample = value; return MEMTX_OK;
    case 0x38: s->debug = value; return MEMTX_OK;
    case 0x40: if (value & 1) { rng_clear(s); } return MEMTX_OK;
    default: return MEMTX_DECODE_ERROR;
    }
}
static uint64_t gate_read(void *opaque, hwaddr off, unsigned size)
{
    return ((Gen5WTRNG *)opaque)->gate[off / 4];
}
static void gate_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    Gen5WTRNG *s = opaque;
    s->gate[off / 4] = value;
    if (off == 4 && !(value & (1u << 22))) {
        rng_clear(s);
    }
}
static const MemoryRegionOps rng_ops = {
    .read_with_attrs = rng_read, .write_with_attrs = rng_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static const MemoryRegionOps gate_ops = {
    .read = gate_read, .write = gate_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static void rng_reset(DeviceState *dev)
{
    Gen5WTRNG *s = GEN5W_TRNG(dev);
    rng_clear(s);
    s->gate[0] = s->gate[1] = 0xffffffff;
}
static const VMStateDescription rng_vmstate = {
    .name = TYPE_GEN5W_TRNG, .version_id = 1, .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32(mask, Gen5WTRNG), VMSTATE_UINT32(status, Gen5WTRNG),
        VMSTATE_UINT32(config, Gen5WTRNG), VMSTATE_UINT32(enabled, Gen5WTRNG),
        VMSTATE_UINT32(sample, Gen5WTRNG), VMSTATE_UINT32(debug, Gen5WTRNG),
        VMSTATE_UINT32_ARRAY(entropy, Gen5WTRNG, 6),
        VMSTATE_UINT32_ARRAY(gate, Gen5WTRNG, 2), VMSTATE_END_OF_LIST()
    },
};
static void rng_init(Object *obj)
{
    Gen5WTRNG *s = GEN5W_TRNG(obj);
    memory_region_init_io(&s->regs, obj, &rng_ops, s, TYPE_GEN5W_TRNG, 0x100);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
    memory_region_init_io(&s->gates, obj, &gate_ops, s, "gen5w.hsio-gates", 8);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->gates);
}
static void rng_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    device_class_set_legacy_reset(dc, rng_reset);
    dc->vmsd = &rng_vmstate;
}
static const TypeInfo rng_type = {
    .name = TYPE_GEN5W_TRNG, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WTRNG), .instance_init = rng_init,
    .class_init = rng_class_init,
};
static void rng_register(void) { type_register_static(&rng_type); }
type_init(rng_register)
