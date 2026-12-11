/* SPDX-License-Identifier: GPL-2.0-or-later */
/* TCC803x DWC_OTG PHY storage. Source pins and contract in
 * See tests/qemu/test_dwc_otg_phy.py for the validated storage contract.
 * Layout/init: OSS-derived, same generation, not a stock-build identity claim.
 * Zero reset: profiled assumption, unmeasured and unreconstructed; upgrade via
 * phase-matched physical reset/pre-kernel capture and permission audit.
 * Synchronous valid status: diagnostic policy, established completion
 * simplification. No clocks, gates, analog timing, VBUS, IRQ or USB transfers.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"
#include "qemu/log.h"
#include "qemu/module.h"

#define TYPE_GEN5W_DWC_OTG_PHY "gen5w-tcc803x-dwc-otg-phy"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WDWCOTGPhy, GEN5W_DWC_OTG_PHY)

/* dwc_otg_phy_reg in phy-tcc-dwc_otg.c:51-64. C offsets rule:
 * the // 0x100 comments are manual-page offsets, not struct padding.
 * pcfg0..4/lsts/lcfg0..1 are +0x00..+0x1c; otgmux is +0x28.
 * Contract deliberately excludes lcfg2/3 (+0x20/+0x24) and +0x2c.
 * OTGMUX is storage only; its RMW converges without mux semantics. */
enum {
    PHY_WORDS = 9,
    PCFG4 = 0x10,
    PHY_VALID_EN = 1U << 20,
    PHY_VALID = 1U << 27,
};

struct Gen5WDWCOTGPhy {
    SysBusDevice parent_obj;
    MemoryRegion regs;
    uint32_t words[PHY_WORDS];
};

static bool phy_accepts(void *opaque, hwaddr offset, unsigned size,
                        bool is_write, MemTxAttrs attrs)
{
    return size == 4 && offset % 4 == 0 && (offset <= 0x1c || offset == 0x28);
}

static uint64_t phy_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WDWCOTGPhy *s = opaque;
    uint32_t value = s->words[offset == 0x28 ? 8 : offset / 4];
    qemu_log_mask(LOG_UNIMP, "gen5w-dwc-otg-phy: read offset=0x%02"
                  HWADDR_PRIx " value=0x%08x\n", offset, value);
    return value;
}

static void phy_write(void *opaque, hwaddr offset, uint64_t value,
                      unsigned size)
{
    Gen5WDWCOTGPhy *s = opaque;
    uint32_t stored = value;
    /* OTG differs from EHCI: pcfg0 bit20 enables pcfg4 bit27.
     * Same synchronous completion pattern; pcfg4 (including bit30) is plain
     * storage and can clear valid. No latch, IRQ, or analog timing. */
    if (offset == 0 && (stored & PHY_VALID_EN)) {
        s->words[PCFG4 / 4] |= PHY_VALID;
    }
    s->words[offset == 0x28 ? 8 : offset / 4] = stored;
    qemu_log_mask(LOG_UNIMP, "gen5w-dwc-otg-phy: write offset=0x%02"
                  HWADDR_PRIx " value=0x%08" PRIx64 " stored=0x%08x\n",
                  offset, value, stored);
}

static const MemoryRegionOps phy_ops = {
    .read = phy_read,
    .write = phy_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false, .accepts = phy_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void phy_reset(DeviceState *dev)
{
    Gen5WDWCOTGPhy *s = GEN5W_DWC_OTG_PHY(dev);
    memset(s->words, 0, sizeof(s->words));
}

static const VMStateDescription phy_vmstate = {
    .name = TYPE_GEN5W_DWC_OTG_PHY,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(words, Gen5WDWCOTGPhy, PHY_WORDS),
        VMSTATE_END_OF_LIST()
    },
};

static void phy_init(Object *obj)
{
    Gen5WDWCOTGPhy *s = GEN5W_DWC_OTG_PHY(obj);
    memory_region_init_io(&s->regs, obj, &phy_ops, s,
                          "gen5w.dwc-otg-phy", 0x30);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
}

static void phy_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, phy_reset);
    dc->vmsd = &phy_vmstate;
    dc->desc = "TCC803x DWC_OTG PHY storage with synchronous valid status";
}

static const TypeInfo phy_type = {
    .name = TYPE_GEN5W_DWC_OTG_PHY,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WDWCOTGPhy),
    .instance_init = phy_init,
    .class_init = phy_class_init,
};

static void phy_register(void)
{
    type_register_static(&phy_type);
}
type_init(phy_register)
