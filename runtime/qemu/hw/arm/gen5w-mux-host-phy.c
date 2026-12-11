/* SPDX-License-Identifier: GPL-2.0-or-later */
/* TCC803x mux-host PHY storage. Pinned before implementation in
 * See tests/qemu/test_mux_host_phy.py for the validated storage contract.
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

#define TYPE_GEN5W_MUX_HOST_PHY "gen5w-tcc803x-mux-host-phy"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WMuxHostPhy, GEN5W_MUX_HOST_PHY)

/* Shared ehci_phy_reg in phy-tcc-ehci.c:38-49: bcfg, pcfg0..4, sts,
 * lcfg0..1. The mux DT slice ends after lcfg0: lcfg1 is outside 0x20.
 * Executed stock mux path uses pcfg4 bit30, not OTG pcfg0 bit20. */
enum {
    PHY_WORDS = 8,
    PCFG4 = 0x14,
    PHY_VALID_EN = 1U << 30,
    PHY_VALID = 1U << 27,
};

struct Gen5WMuxHostPhy {
    SysBusDevice parent_obj;
    MemoryRegion regs;
    uint32_t words[PHY_WORDS];
};

static bool phy_accepts(void *opaque, hwaddr offset, unsigned size,
                        bool is_write, MemTxAttrs attrs)
{
    return size == 4 && offset % 4 == 0 && offset < PHY_WORDS * 4;
}

static uint64_t phy_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WMuxHostPhy *s = opaque;
    uint32_t value = s->words[offset / 4];
    qemu_log_mask(LOG_UNIMP, "gen5w-mux-host-phy: read offset=0x%02"
                  HWADDR_PRIx " value=0x%08x\n", offset, value);
    return value;
}

static void phy_write(void *opaque, hwaddr offset, uint64_t value,
                      unsigned size)
{
    Gen5WMuxHostPhy *s = opaque;
    uint32_t stored = value;
    /* Only completion simplification: enable produces valid before next read.
     * Otherwise even status bits are RW storage; no hidden latch or W1C. */
    if (offset == PCFG4 && (stored & PHY_VALID_EN)) {
        stored |= PHY_VALID;
    }
    s->words[offset / 4] = stored;
    qemu_log_mask(LOG_UNIMP, "gen5w-mux-host-phy: write offset=0x%02"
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
    Gen5WMuxHostPhy *s = GEN5W_MUX_HOST_PHY(dev);
    memset(s->words, 0, sizeof(s->words));
}

static const VMStateDescription phy_vmstate = {
    .name = TYPE_GEN5W_MUX_HOST_PHY,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(words, Gen5WMuxHostPhy, PHY_WORDS),
        VMSTATE_END_OF_LIST()
    },
};

static void phy_init(Object *obj)
{
    Gen5WMuxHostPhy *s = GEN5W_MUX_HOST_PHY(obj);
    memory_region_init_io(&s->regs, obj, &phy_ops, s,
                          "gen5w.mux-host-phy", 0x20);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
}

static void phy_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, phy_reset);
    dc->vmsd = &phy_vmstate;
    dc->desc = "TCC803x mux-host PHY storage with synchronous valid status";
}

static const TypeInfo phy_type = {
    .name = TYPE_GEN5W_MUX_HOST_PHY,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WMuxHostPhy),
    .instance_init = phy_init,
    .class_init = phy_class_init,
};

static void phy_register(void)
{
    type_register_static(&phy_type);
}
type_init(phy_register)
