/* SPDX-License-Identifier: GPL-2.0-or-later */
/* NIC-400 ASIB FN_MOD: issuing overrides. QEMU's synchronous memory
 * transactions already meet the one-outstanding-transaction restriction.
 * Arm DDI0475J table 3-1; SoC GPV base from TCC805x MICOM map.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"
#define TYPE_GEN5W_NIC400 "gen5w-nic400-fn-mod"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WNIC400, GEN5W_NIC400)
struct Gen5WNIC400 {
    SysBusDevice parent_obj;
    MemoryRegion regs;
    uint32_t fn_mod;
};
static uint64_t nic_read(void *opaque, hwaddr off, unsigned size)
{
    return GEN5W_NIC400(opaque)->fn_mod;
}
static void nic_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    GEN5W_NIC400(opaque)->fn_mod = value & 3;
}
static const MemoryRegionOps nic_ops = {
    .read = nic_read, .write = nic_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static void nic_reset(DeviceState *dev) { GEN5W_NIC400(dev)->fn_mod = 0; }
static const VMStateDescription nic_vmstate = {
    .name = TYPE_GEN5W_NIC400, .version_id = 1, .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32(fn_mod, Gen5WNIC400), VMSTATE_END_OF_LIST()
    },
};
static void nic_init(Object *obj)
{
    Gen5WNIC400 *s = GEN5W_NIC400(obj);
    memory_region_init_io(&s->regs, obj, &nic_ops, s, TYPE_GEN5W_NIC400, 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
}
static void nic_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    device_class_set_legacy_reset(dc, nic_reset);
    dc->vmsd = &nic_vmstate;
}
static const TypeInfo nic_type = {
    .name = TYPE_GEN5W_NIC400, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WNIC400), .instance_init = nic_init,
    .class_init = nic_class_init,
};
static void nic_register(void) { type_register_static(&nic_type); }
type_init(nic_register)
