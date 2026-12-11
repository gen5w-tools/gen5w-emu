/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Minimal disconnected HDMI register model. Vendor LK reg_physical.h,
 * hdmi_v2_0.c and soc/phy_803x.c describe the clock/reset/standby sequence.
 * No rendering, sink, EDID, analog PLL or HDMI IRQ is modeled. */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"
#include "qom/object.h"

#define TYPE_GEN5W_HDMI "gen5w-tcc803x-hdmi"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WHdmi, GEN5W_HDMI)
struct Gen5WHdmi {
    SysBusDevice parent_obj;
    MemoryRegion backing, ddi, link, phy;
    uint32_t power, swreset, ctrl, phy_conf, phy_reset, mode;
    uint32_t link_words[0x20000 / 4], phy_words[0xc0 / 4];
};

static uint32_t *hdmi_reg(Gen5WHdmi *s, hwaddr addr)
{
    switch (addr) {
    case 0: return &s->power;
    /* DDI SWRESET, vendor HwDDIC_SWRESET_* and sibling Part7 table9.1.
     * Configuration latch only; whole-domain reset interposition is pending. */
    case 4: return &s->swreset;
    case 0x10: return &s->ctrl;
    case 0x8c000: return &s->phy_conf;
    case 0x90014: return &s->phy_reset;
    case 0x100084: return &s->mode;
    default:
        /* Configuration registers used by vendor HDMI v2.0 driver. These
         * ranges are 8-bit DWC registers on a 32-bit-strided APB bus. */
        if ((addr >= 0x80400 && addr < 0x804a0) ||
            (addr >= 0x80800 && addr < 0x80820) ||
            (addr >= 0x82000 && addr < 0x82020) ||
            (addr >= 0x84000 && addr < 0x844c0) ||
            (addr >= 0x90000 && addr < 0x90020) ||
            (addr >= 0x90400 && addr < 0x90468) ||
            (addr >= 0x9f800 && addr < 0x9f8a0)) {
            return &s->link_words[(addr - 0x80000) / 4];
        }
        if (addr >= 0x100004 && addr <= 0x1000bc &&
            addr != 0x100088 && addr != 0x1000b8) {
            return &s->phy_words[(addr - 0x100000) / 4];
        }
        return NULL;
    }
}
static bool hdmi_accepts(void *opaque, hwaddr addr, unsigned size, bool write,
                         MemTxAttrs attrs)
{
    return size == 4 && !(addr & 3) && hdmi_reg(opaque, addr);
}
static uint64_t hdmi_read(void *opaque, hwaddr addr, unsigned size)
{
    return *hdmi_reg(opaque, addr);
}
static void hdmi_write(void *opaque, hwaddr addr, uint64_t value, unsigned size)
{
    /* PHY status +0x10[8:6] is read-only and inactive in this profile. */
    if (addr == 0x10) { value &= ~0x1c0u; }
    if (addr >= 0x80000) { value &= 0xff; }
    *hdmi_reg(opaque, addr) = value;
}
static const MemoryRegionOps hdmi_ops = {
    .read = hdmi_read, .write = hdmi_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false, .accepts = hdmi_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static void hdmi_reset(DeviceState *dev)
{
    Gen5WHdmi *s = GEN5W_HDMI(dev);
    /* Explicit unmeasured zero profile. */
    memset(s->link_words, 0, sizeof(s->link_words));
    memset(s->phy_words, 0, sizeof(s->phy_words));
    s->swreset = 0;
    s->power = s->ctrl = s->phy_conf = s->phy_reset = s->mode = 0;
}
static const VMStateDescription hdmi_vmstate = {
    .name = TYPE_GEN5W_HDMI, .version_id = 2, .minimum_version_id = 2,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32(power, Gen5WHdmi), VMSTATE_UINT32(swreset, Gen5WHdmi), VMSTATE_UINT32(ctrl, Gen5WHdmi),
        VMSTATE_UINT32(phy_conf, Gen5WHdmi), VMSTATE_UINT32(phy_reset, Gen5WHdmi),
        VMSTATE_UINT32(mode, Gen5WHdmi),
        VMSTATE_UINT32_ARRAY(link_words, Gen5WHdmi, 0x20000 / 4),
        VMSTATE_UINT32_ARRAY(phy_words, Gen5WHdmi, 0xc0 / 4),
        VMSTATE_END_OF_LIST()
    },
};
static void hdmi_init(Object *obj)
{
    Gen5WHdmi *s = GEN5W_HDMI(obj);
    /* One sparse owner. Aliases share callbacks with offsets relative to DDI. */
    memory_region_init_io(&s->backing, obj, &hdmi_ops, s, "gen5w.hdmi", 0x1000c0);
    memory_region_init_alias(&s->ddi, obj, "gen5w.hdmi-ddi", &s->backing, 0, 0x14);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->ddi);
    memory_region_init_alias(&s->link, obj, "gen5w.hdmi-link", &s->backing,
                             0x80000, 0x20000);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->link);
    memory_region_init_alias(&s->phy, obj, "gen5w.hdmi-phy", &s->backing,
                             0x100000, 0xc0);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->phy);
}
static void hdmi_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, hdmi_reset);
    dc->vmsd = &hdmi_vmstate;
    dc->desc = "TCC803x disconnected HDMI clock/reset/standby registers";
}
static const TypeInfo hdmi_type = {
    .name = TYPE_GEN5W_HDMI, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WHdmi), .instance_init = hdmi_init,
    .class_init = hdmi_class_init,
};
static void hdmi_register(void) { type_register_static(&hdmi_type); }
type_init(hdmi_register)
