/* SPDX-License-Identifier: GPL-2.0-or-later */
/* DT geometry and driver expression are pinned by test_rdma_arbiter.py.
 * Zero initial/reset and inert RW are unmeasured profiled assumptions.
 * No field interpretation, IRQ outputs, side effects or counters.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"
#include "qemu/module.h"

#define TYPE_GEN5W_RDMA_ARBITER "gen5w-tcc803x-rdma-arbiter"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WRDMAArbiter, GEN5W_RDMA_ARBITER)

struct Gen5WRDMAArbiter {
    SysBusDevice parent_obj;
    MemoryRegion regs;
    uint32_t words[4];
};

static bool arbiter_accepts(void *opaque, hwaddr offset, unsigned size,
                            bool is_write, MemTxAttrs attrs)
{
    return size == 4 && offset < 0x80 && offset % 0x20 == 0;
}

static uint64_t arbiter_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WRDMAArbiter *s = opaque;
    return s->words[offset / 0x20];
}

static void arbiter_write(void *opaque, hwaddr offset, uint64_t value,
                           unsigned size)
{
    Gen5WRDMAArbiter *s = opaque;
    s->words[offset / 0x20] = value;
}

static const MemoryRegionOps arbiter_ops = {
    .read = arbiter_read,
    .write = arbiter_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false, .accepts = arbiter_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void arbiter_reset(DeviceState *dev)
{
    Gen5WRDMAArbiter *s = GEN5W_RDMA_ARBITER(dev);
    memset(s->words, 0, sizeof(s->words));
}

static const VMStateDescription arbiter_vmstate = {
    .name = TYPE_GEN5W_RDMA_ARBITER,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(words, Gen5WRDMAArbiter, 4),
        VMSTATE_END_OF_LIST()
    },
};

static void arbiter_init(Object *obj)
{
    Gen5WRDMAArbiter *s = GEN5W_RDMA_ARBITER(obj);
    memory_region_init_io(&s->regs, obj, &arbiter_ops, s,
                          "gen5w.rdma-arbiter", 0x80);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
}

static void arbiter_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, arbiter_reset);
    dc->vmsd = &arbiter_vmstate;
    dc->desc = "TCC803x sparse RDMA arbiter storage";
}

static const TypeInfo arbiter_type = {
    .name = TYPE_GEN5W_RDMA_ARBITER,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WRDMAArbiter),
    .instance_init = arbiter_init,
    .class_init = arbiter_class_init,
};
static void arbiter_register(void)
{
    type_register_static(&arbiter_type);
}
type_init(arbiter_register)
