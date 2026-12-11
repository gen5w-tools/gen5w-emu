/* SPDX-License-Identifier: GPL-2.0-or-later */
/* TCC803x SDHCI capability overrides and channel-config storage.
 * New words reset to zero: profiled assumption, unmeasured/unreconstructed.
 * No card, clock/tap effects, completion or tuning model.
 * See tests/qemu/test_sdhci.py for the validated register contract.
 */
#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/module.h"
#include "qemu/log.h"
#include "qemu/timer.h"
#include "hw/sysbus.h"
#include "hw/qdev-properties.h"
#include "hw/sd/sdhci.h"
#include "migration/vmstate.h"

#define TYPE_GEN5W_SDHCI_CONTROL "gen5w-tcc803x-sdhci-control"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WSDHCIControl, GEN5W_SDHCI_CONTROL)

struct Gen5WSDHCIControl {
    SysBusDevice parent;
    MemoryRegion regs;
    SDHCIState *host;
    bool vendor_capabilities;
    uint64_t reset_caps;
    uint64_t cold_caps;
    uint64_t caps;
    uint32_t channel[128];
};

/* sdhci-tcc.h: same-generation offsets; aliases share one storage word.
 * DT chctrl bases are aperture+ch*0x50 for IDs 0..2. Macro
 * offsets below include that base displacement. No extra host mapping. */
static bool channel_word_v1(hwaddr addr)
{
    switch (addr) {
    case 0x00:
    case 0x28: case 0x2c: case 0x30: case 0x34: case 0x38:
    case 0x4c:
    case 0x100: case 0x104: case 0x108:
        return true;
    }
    for (unsigned ch = 0; ch < 3; ch++) {
        unsigned cmd = 0x12c + ch * 0x24;
        if (addr == 0x10c + (ch / 2) * 4 ||
            addr == 0x128 + ch * 8 ||
            (addr >= cmd && addr <= cmd + 0x20 && !(addr & 3))) {
            return true;
        }
    }
    return false;
}

/* Common offsets are relative to each DT control base. Ch0 CAPREGs
 * stay on the guarded ch0 host path; ch1/2 CAPREGs remain storage. Physical
 * overlaps with macro words retain the existing aperture-word aliasing. */
static bool channel_word(hwaddr addr)
{
    for (unsigned ch = 1; ch < 3; ch++) {
        switch (addr - ch * 0x50) {
        case 0x00: case 0x04: case 0x08:
        case 0x28: case 0x2c: case 0x30: case 0x34: case 0x38:
        case 0x4c:
        case 0x100: case 0x104: case 0x108:
            return true;
        }
    }
    return channel_word_v1(addr);
}

static void control_trace(hwaddr addr, uint32_t value, bool write)
{
    qemu_log_mask(LOG_UNIMP, "gen5w-sdhci-control: %s addr=0x%08"
                  HWADDR_PRIx " value=0x%08x\n",
                  write ? "write" : "read", 0x16470000 + addr, value);
}

static bool host_idle(SDHCIState *host)
{
    /* SDHCI command/data inhibit and read/write transfer active bits. */
    return !(host->prnsts & 0x307) && !host->data_count &&
           !timer_pending(host->transfer_timer);
}

static void set_caps(Gen5WSDHCIControl *s, uint64_t caps)
{
    SDHCIState *host = s->host;
    unsigned length = 512U << ((caps >> 16) & 3);

    /* Upstream sizes and bounds the data FIFO from this capability field.
     * Resize it too: changing only capareg leaves stale transfer bounds.
     * Callers require an idle host (or whole-device reset).
     */
    g_free(host->fifo_buffer);
    host->fifo_buffer = g_malloc0(length);
    host->buf_maxsz = length;
    host->capareg = caps;
    s->caps = caps;
}

/* v1 serialized the entire aperture, including inaccessible holes. Give
 * newly exposed words their zero profile even if old hole bytes are nonzero;
 * preserve all v1-visible macro aliases and the linked capabilities. */
static int control_post_load(void *opaque, int version_id)
{
    Gen5WSDHCIControl *s = opaque;

    if (s->cold_caps != s->reset_caps ||
        (((s->caps >> 16) & 3) == 3 && !s->vendor_capabilities) ||
        ((s->caps >> 32) != (s->reset_caps >> 32) && (s->caps >> 32) > 7)) {
        return -EINVAL;
    }

    /* The host VMState reads buf_maxsz bytes into the existing FIFO. */
    set_caps(s, s->caps);
    if (version_id < 2) {
        for (unsigned addr = 0; addr < sizeof(s->channel); addr += 4) {
            if (channel_word(addr) && !channel_word_v1(addr)) {
                s->channel[addr / 4] = 0;
            }
        }
    }
    return 0;
}

static MemTxResult control_read(void *opaque, hwaddr addr, uint64_t *value,
                                unsigned size, MemTxAttrs attrs)
{
    Gen5WSDHCIControl *s = opaque;

    if (channel_word(addr)) {
        *value = s->channel[addr / 4];
        control_trace(addr, *value, false);
        return MEMTX_OK;
    }
    switch (addr) {
    case 4:
        *value = (uint32_t)s->host->capareg;
        control_trace(addr, *value, false);
        return MEMTX_OK;
    case 8:
        *value = s->host->capareg >> 32;
        control_trace(addr, *value, false);
        return MEMTX_OK;
    default:
        return MEMTX_ERROR;
    }
}

static MemTxResult control_write(void *opaque, hwaddr addr, uint64_t value,
                                 unsigned size, MemTxAttrs attrs)
{
    Gen5WSDHCIControl *s = opaque;
    SDHCIState *host = s->host;
    uint64_t caps;
    unsigned length;

    if (channel_word(addr)) {
        s->channel[addr / 4] = value;
        control_trace(addr, value, true);
        return MEMTX_OK;
    }
    if (!host_idle(host)) {
        return MEMTX_ERROR;
    }
    switch (addr) {
    case 4:
        /* Standard SDHCI reserves encoding 3. Stock TCC803x early firmware
         * writes it in 0xedff9970; opt-in raw vendor capabilities preserve it,
         * with set_caps allocating the corresponding 4096-byte FIFO safely.
         */
        if (((value >> 16) & 3) == 3 && !s->vendor_capabilities) {
            return MEMTX_ERROR;
        }
        caps = (host->capareg & 0xffffffff00000000ULL) | value;
        break;
    case 8:
        /* Only the three speed-support bits used by the supplied driver.
         * This is register configuration, not validated HS200/400 timing.
         */
        if (value & ~7ULL) {
            return MEMTX_ERROR;
        }
        caps = (host->capareg & 0xffffffffULL) | (value << 32);
        break;
    default:
        return MEMTX_ERROR;
    }
    length = 512U << ((caps >> 16) & 3);
    /* Do not leave an already-programmed block larger than the new FIFO. */
    if ((host->blksize & 0xfff) > length) {
        return MEMTX_ERROR;
    }
    if (caps != host->capareg) {
        set_caps(s, caps);
    }
    control_trace(addr, value, true);
    return MEMTX_OK;
}

/* Preserve qtest wide/unaligned transactions for explicit rejection, rather
 * than pre-splitting them into valid aligned words. */
static bool control_accepts(void *opaque, hwaddr addr, unsigned size,
                            bool is_write, MemTxAttrs attrs)
{
    return size == 4 && !(addr & 3) &&
           (addr == 4 || addr == 8 || channel_word(addr));
}

static const MemoryRegionOps control_ops = {
    .read_with_attrs = control_read,
    .write_with_attrs = control_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 8,
               .unaligned = false, .accepts = control_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4,
              .unaligned = true },
};

static void control_reset(DeviceState *dev)
{
    Gen5WSDHCIControl *s = GEN5W_SDHCI_CONTROL(dev);

    memset(s->channel, 0, sizeof(s->channel));
    set_caps(s, s->reset_caps);
    s->cold_caps = s->reset_caps;
}

static void control_realize(DeviceState *dev, Error **errp)
{
    Gen5WSDHCIControl *s = GEN5W_SDHCI_CONTROL(dev);

    if (!s->host || !DEVICE(s->host)->realized) {
        error_setg(errp, "SDHCI control requires a realized host");
        return;
    }
    if (((s->host->capareg >> 16) & 3) == 3) {
        error_setg(errp, "SDHCI control: reserved initial block length");
        return;
    }
    s->cold_caps = s->host->capareg;
    s->reset_caps = s->cold_caps;
    s->caps = s->cold_caps;
}

static void control_init(Object *obj)
{
    Gen5WSDHCIControl *s = GEN5W_SDHCI_CONTROL(obj);

    memory_region_init_io(&s->regs, obj, &control_ops, s,
                          "gen5w.sdhci-control", 0x200);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
}

static const VMStateDescription control_vmstate = {
    .name = TYPE_GEN5W_SDHCI_CONTROL,
    .priority = MIG_PRI_GEN5W_SDHCI_CONTROL,
    .version_id = 2,
    .minimum_version_id = 1,
    .post_load = control_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT64(cold_caps, Gen5WSDHCIControl),
        VMSTATE_UINT64(caps, Gen5WSDHCIControl),
        VMSTATE_UINT32_ARRAY(channel, Gen5WSDHCIControl, 128),
        VMSTATE_END_OF_LIST()
    },
};

static const Property control_properties[] = {
    DEFINE_PROP_BOOL("vendor-capabilities", Gen5WSDHCIControl, vendor_capabilities, false),
    DEFINE_PROP_LINK("host", Gen5WSDHCIControl, host,
                     TYPE_SYSBUS_SDHCI, SDHCIState *),
};

static void control_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);

    dc->realize = control_realize;
    device_class_set_legacy_reset(dc, control_reset);
    device_class_set_props(dc, control_properties);
    dc->vmsd = &control_vmstate;
    dc->desc = "TCC803x SDHCI capability control and channel storage";
}

static const TypeInfo control_type = {
    .name = TYPE_GEN5W_SDHCI_CONTROL,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WSDHCIControl),
    .instance_init = control_init,
    .class_init = control_class_init,
};

static void control_register(void)
{
    type_register_static(&control_type);
}
type_init(control_register)
