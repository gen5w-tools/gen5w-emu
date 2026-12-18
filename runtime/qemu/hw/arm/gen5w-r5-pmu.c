/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Sparse PMU controls. SIL is modeled as a fault-free initializer, completing
 * after a synthetic 100 us; this is not measured silicon timing. OTP content
 * and unsupported PMU registers are never synthesized here.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "hw/irq.h"
#include "system/runstate.h"
#include "qemu/timer.h"
#include "qemu/log.h"
#include "migration/vmstate.h"
#define TYPE_R5_PMU "gen5w-r5-pmu"
#define PMU_MICOM_USER_SIL_READY (1U << 7)
#define PMU_MICOM_USER_CORE_RESET_MASK (0xfU << 12)
#define PMU_MICOM_USER_CORE_RESET_SIGNATURE (0x5U << 12)
#define PMU_MICOM_USER_TZC_WRITE_PROTECT_MASK (0x7U << 28)
#define PMU_WDT_ENABLE (1U << 31)
#define PMU_WDT_SYSTEM_RESET (1U << 6)
OBJECT_DECLARE_SIMPLE_TYPE(R5PMU, R5_PMU)
struct R5PMU {
    SysBusDevice parent_obj;
    MemoryRegion regs, smu54_reg, cpu_reset_reg;
    uint32_t cpu_reset;
    qemu_irq ap_release, secondary_release[3], cold_reset;
    QEMUTimer *wdt_timer;
    uint32_t smu54, wdt_control, wdt_irq_count, wdt_reset_count, ap_power_control;
    uint32_t top, reset, user, usstatus, secure_config, gpio_owner[7];
    int64_t sil_epoch;
};
static bool pmu_watchdog_resets_board(R5PMU *s)
{
    /* Stock Android enables the counter through the monitor with no reset
     * destination bits. On this virtual board an unrouted expiry uses the
     * same full reset as an explicit PMU reset. Other destinations remain
     * outside this model. */
    return (s->wdt_control & PMU_WDT_ENABLE) &&
           (s->wdt_control == PMU_WDT_ENABLE ||
            (s->wdt_control & PMU_WDT_SYSTEM_RESET));
}

/* The vendor watchdog driver uses a fixed 24 MHz PMU clock. */
static void pmu_watchdog_expire(void *opaque)
{
    R5PMU *s = opaque;
    if (pmu_watchdog_resets_board(s)) {
        qemu_log_mask(CPU_LOG_RESET, "gen5w PMU watchdog expired\n");
        qemu_irq_pulse(s->cold_reset);
        qemu_system_reset_request(SHUTDOWN_CAUSE_GUEST_RESET);
    }
}
static void pmu_watchdog_reload(R5PMU *s)
{
    timer_del(s->wdt_timer);
    if (pmu_watchdog_resets_board(s)) {
        timer_mod(s->wdt_timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                  muldiv64((uint64_t)s->wdt_reset_count + 1,
                           NANOSECONDS_PER_SECOND, 24000000));
    }
}
/* Same-SoC monitor uses PMU+44 with the sibling primary-cluster layout:
 * RESETN[13:10], PORN[9:6], CPUCLAMP[17:14], CORECLAMP[18]. */
static void pmu_secondary_update(R5PMU *s)
{
    uint32_t v = s->ap_power_control;
    for (unsigned core = 1; core < 4; core++) {
        uint32_t resets = (1U << (10 + core)) | (1U << (6 + core));
        uint32_t clamps = (1U << (14 + core)) | (1U << 18);
        qemu_set_irq(s->secondary_release[core - 1],
                     (v & resets) == resets && !(v & clamps));
    }
}
static MemTxResult pmu_read(void *opaque, hwaddr off, uint64_t *value,
                            unsigned size, MemTxAttrs attrs)
{
    R5PMU *s = opaque;
    if (off >= 0x148 && off <= 0x160) {
        *value = s->gpio_owner[(off - 0x148) / 4];
        return MEMTX_OK;
    }
    switch (off) {
    case 0x44: *value = s->ap_power_control; return MEMTX_OK;
    case 0xd8: *value = s->wdt_control; return MEMTX_OK;
    case 0xdc: *value = s->wdt_irq_count; return MEMTX_OK;
    case 0xe0: *value = s->wdt_reset_count; return MEMTX_OK;
    case 0xe4: *value = 0; return MEMTX_OK;
    case 0x1c: *value = s->usstatus; return MEMTX_OK;
    case 0x60: *value = s->top; return MEMTX_OK;
    case 0x7c: *value = s->reset; return MEMTX_OK;
    case 0x1b4: *value = s->secure_config; return MEMTX_OK;
    case 0x1bc: *value = 0; return MEMTX_OK; /* Blank virtual OTP mirror. */
    case 0x1c8:
        *value = 0; /* Fresh virtual OTP: no boot mode is fuse-disabled. */
        return MEMTX_OK;
    case 0x178:
        *value = s->user | (qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) - s->sil_epoch >=
                           100000 ? PMU_MICOM_USER_SIL_READY : 0);
        return MEMTX_OK;
    default:
        qemu_log_mask(LOG_UNIMP, "R5 PMU unsupported read +0x%" HWADDR_PRIx "\n", off);
        return MEMTX_DECODE_ERROR;
    }
}
static MemTxResult pmu_write(void *opaque, hwaddr off, uint64_t value,
                             unsigned size, MemTxAttrs attrs)
{
    R5PMU *s = opaque;
    if (off >= 0x148 && off <= 0x160) {
        s->gpio_owner[(off - 0x148) / 4] = value;
        return MEMTX_OK;
    }
    switch (off) {
    case 0x44:
        s->ap_power_control = value;
        pmu_secondary_update(s);
        return MEMTX_OK;
    case 0xdc: s->wdt_irq_count = value; return MEMTX_OK;
    case 0xe0: s->wdt_reset_count = value; return MEMTX_OK;
    case 0xe4: pmu_watchdog_reload(s); return MEMTX_OK;
    case 0xd8:
        s->wdt_control = value;
        pmu_watchdog_reload(s);
        return MEMTX_OK;
    case 0x1b4: s->secure_config = value; return MEMTX_OK;
    case 0x1c: s->usstatus = value; return MEMTX_OK;
    case 0x60: s->top = value; return MEMTX_OK;
    case 0x7c: s->reset = value; return MEMTX_OK;
    case 0x178: s->user = value & ~PMU_MICOM_USER_SIL_READY; return MEMTX_OK;
    /* TCC803x AP early loader requests reset here after OTP provisioning.
     * Its literal differs from the sibling's EXTSLICE register at +144.
     * Support only that observed reset command, no inferred readback. */
    case 0x144:
        if (value != 1) { return MEMTX_ERROR; }
        qemu_log_mask(CPU_LOG_RESET, "gen5w PMU guest cold reset +0x%" HWADDR_PRIx "\n", off);
        qemu_irq_pulse(s->cold_reset);
        qemu_system_reset_request(SHUTDOWN_CAUSE_GUEST_RESET);
        return MEMTX_OK;
    case 0x17c:
        if (value & 1) {
            qemu_log_mask(CPU_LOG_RESET, "gen5w PMU guest cold reset +0x%" HWADDR_PRIx "\n", off);
            qemu_irq_pulse(s->cold_reset);
            qemu_system_reset_request(SHUTDOWN_CAUSE_GUEST_RESET);
        }
        return MEMTX_OK;
    default:
        qemu_log_mask(LOG_UNIMP, "R5 PMU unsupported write +0x%" HWADDR_PRIx "\n", off);
        return MEMTX_DECODE_ERROR;
    }
}
/* BL1 emits one full-width SMU+0x54 configuration write. Its function is
 * unresolved in the supplied material: retain it as a write-only latch, with
 * no invented readback or downstream hardware effect.
 */
static MemTxResult smu54_read(void *opaque, hwaddr off, uint64_t *value,
                             unsigned size, MemTxAttrs attrs)
{
    return MEMTX_DECODE_ERROR;
}
static MemTxResult smu54_write(void *opaque, hwaddr off, uint64_t value,
                              unsigned size, MemTxAttrs attrs)
{
    R5_PMU(opaque)->smu54 = value;
    return MEMTX_OK;
}
static const MemoryRegionOps smu54_ops = {
    .read_with_attrs = smu54_read, .write_with_attrs = smu54_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static uint64_t cpu_reset_read(void *opaque, hwaddr off, unsigned size)
{
    return R5_PMU(opaque)->cpu_reset;
}
static void cpu_reset_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    /* CPU_CFG bus reset gating is distinct from per-core POR/power control.
     * The latter still holds application CPUs off during this setup write.
     */
    R5PMU *s = R5_PMU(opaque);
    s->cpu_reset = value;
    qemu_set_irq(s->ap_release, !!(value & (1u << 15)));
}
static const MemoryRegionOps cpu_reset_ops = {
    .read = cpu_reset_read, .write = cpu_reset_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static const MemoryRegionOps pmu_ops = {
    .read_with_attrs = pmu_read, .write_with_attrs = pmu_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
/* SDK U-Boot reboot.c recognizes PMU_MICOM_USER CORE_RESET[15:12] == 0x5.
 * All guest reset requests and QMP system_reset use this legacy device reset;
 * the machine exposes no separate cold/warm reset callback. Retain only that
 * canonical signature in the existing migrated user latch, clear every other
 * field as before, and rely on zero-initialized object state for power-on.
 * This is the SDK guest-reset profile, not a measured hardware cold/warm model.
 */
static void pmu_reset(DeviceState *dev)
{
    R5PMU *s = R5_PMU(dev);
    s->smu54 = s->wdt_control = s->wdt_irq_count = s->wdt_reset_count = 0;
    timer_del(s->wdt_timer);
    s->cpu_reset = 0xffff7fff; /* Cold-boot profile: primary AP held for R5. */
    qemu_set_irq(s->ap_release, 0);
    s->top = 0x80000001;
    s->reset = 0;
    s->user = (s->user & PMU_MICOM_USER_CORE_RESET_MASK) ==
              PMU_MICOM_USER_CORE_RESET_SIGNATURE ?
              PMU_MICOM_USER_CORE_RESET_SIGNATURE : 0;
    s->usstatus = 0;
    s->secure_config = 0x80000001;
    for (unsigned i = 0; i < 7; i++) {
        s->gpio_owner[i] = i < 5 ? 0xffffffff : 0;
    }
    s->ap_power_control = 0x80003ff0;
    pmu_secondary_update(s);
    s->sil_epoch = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
}
static const VMStateDescription pmu_vmstate = {
    .name = TYPE_R5_PMU, .version_id = 2, .minimum_version_id = 2,
    .fields = (const VMStateField[]) {
        VMSTATE_TIMER_PTR(wdt_timer, R5PMU),
        VMSTATE_UINT32(ap_power_control, R5PMU),
        VMSTATE_UINT32(wdt_irq_count, R5PMU), VMSTATE_UINT32(wdt_reset_count, R5PMU),
        VMSTATE_UINT32(cpu_reset, R5PMU), VMSTATE_UINT32(wdt_control, R5PMU), VMSTATE_UINT32(smu54, R5PMU),
        VMSTATE_UINT32_ARRAY(gpio_owner, R5PMU, 7),
        VMSTATE_UINT32(secure_config, R5PMU), VMSTATE_UINT32(usstatus, R5PMU), VMSTATE_UINT32(top, R5PMU), VMSTATE_UINT32(reset, R5PMU),
        VMSTATE_UINT32(user, R5PMU), VMSTATE_INT64(sil_epoch, R5PMU),
        VMSTATE_END_OF_LIST()
    },
};
static void pmu_init(Object *obj)
{
    R5PMU *s = R5_PMU(obj);
    s->wdt_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, pmu_watchdog_expire, s);
    qdev_init_gpio_out_named(DEVICE(obj), &s->ap_release, "ap-release", 1);
    qdev_init_gpio_out_named(DEVICE(obj), &s->cold_reset, "cold-reset", 1);
    qdev_init_gpio_out_named(DEVICE(obj), s->secondary_release, "secondary-release", 3);
    memory_region_init_io(&s->regs, obj, &pmu_ops, s, TYPE_R5_PMU, 0x200);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
    memory_region_init_io(&s->smu54_reg, obj, &smu54_ops, s, "gen5w.smu54-observed-write", 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->smu54_reg);
    memory_region_init_io(&s->cpu_reset_reg, obj, &cpu_reset_ops, s, "gen5w.cpu-bus-reset", 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->cpu_reset_reg);
}
static void pmu_finalize(Object *obj)
{
    timer_free(R5_PMU(obj)->wdt_timer);
}
static void pmu_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    device_class_set_legacy_reset(dc, pmu_reset);
    dc->vmsd = &pmu_vmstate;
}
static const TypeInfo pmu_type = {
    .name = TYPE_R5_PMU, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(R5PMU), .instance_init = pmu_init,
    .instance_finalize = pmu_finalize,
    .class_init = pmu_class_init,
};
static void pmu_register(void) { type_register_static(&pmu_type); }
type_init(pmu_register)
