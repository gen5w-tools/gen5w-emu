/* SPDX-License-Identifier: GPL-2.0-or-later */
/* TCC803x MIPI CSI-2 receiver stub at 0x123C0000 (guest virt 0xF33C0000).
 * The stock camera path (sensor_if_init_mipi_csi2_interface /
 * MIPI_CSIS_Set_CSIS_Reset) programs reset/clock/lane registers here when
 * the rear camera is selected. The common-control software reset completes
 * synchronously. The receiver has no sensor, video frames, or IRQs. */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"

#define TYPE_GEN5W_CSI "gen5w-tcc803x-csi"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WCSI, GEN5W_CSI)

enum {
    CSI_WORDS = 0x1000 / 4,
    CSI_RECEIVER_SIZE = 0x120,
    CSI_COMMON_CTRL = 0x04,
    CSI_SW_RESET = 1u << 1,
};

struct Gen5WCSI {
    SysBusDevice parent_obj;
    MemoryRegion regs;
    uint32_t words[CSI_WORDS];
};

static bool csi_accepts(void *opaque, hwaddr offset, unsigned size,
                        bool is_write, MemTxAttrs attrs)
{
    (void)opaque; (void)is_write; (void)attrs;
    return size == 4 && !(offset & 3) && offset < sizeof(((Gen5WCSI *)0)->words);
}

static uint64_t csi_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WCSI *s = opaque;
    (void)size;
    return s->words[offset / 4];
}

static void csi_write(void *opaque, hwaddr offset, uint64_t value, unsigned size)
{
    Gen5WCSI *s = opaque;
    (void)size;
    /* The Telechips CSIS driver polls SW_RESET until hardware clears it.
     * Reset the receiver register bank, leaving the PHY window untouched. */
    if (offset == CSI_COMMON_CTRL && (value & CSI_SW_RESET)) {
        memset(s->words, 0, CSI_RECEIVER_SIZE);
        return;
    }
    s->words[offset / 4] = (uint32_t)value;
}

static const MemoryRegionOps csi_ops = {
    .read = csi_read,
    .write = csi_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false, .accepts = csi_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void csi_reset(DeviceState *dev)
{
    Gen5WCSI *s = GEN5W_CSI(dev);
    memset(s->words, 0, sizeof(s->words));
}

static const VMStateDescription csi_vmstate = {
    .name = TYPE_GEN5W_CSI,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(words, Gen5WCSI, CSI_WORDS),
        VMSTATE_END_OF_LIST()
    },
};

static void csi_init(Object *obj)
{
    Gen5WCSI *s = GEN5W_CSI(obj);
    memory_region_init_io(&s->regs, obj, &csi_ops, s,
                          "gen5w.csi", CSI_WORDS * 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
}

static void csi_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    (void)data;
    device_class_set_legacy_reset(dc, csi_reset);
    dc->vmsd = &csi_vmstate;
    dc->desc = "TCC803x MIPI CSI-2 receiver registers";
}

static const TypeInfo csi_type = {
    .name = TYPE_GEN5W_CSI,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WCSI),
    .instance_init = csi_init,
    .class_init = csi_class_init,
};

static void csi_register(void)
{
    type_register_static(&csi_type);
}
type_init(csi_register)
