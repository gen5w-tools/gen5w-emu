/* SPDX-License-Identifier: GPL-2.0-or-later */
/* MICOM watchdog, TCC805x Part11 ch20 and observed TCC803x programming.
 * Counters run from XIN (24 MHz); fault voting/FMUs are not modeled.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "hw/irq.h"
#include "qemu/timer.h"
#include "qemu/log.h"
#include "system/runstate.h"
#include "migration/vmstate.h"
#define TYPE_R5_WATCHDOG "gen5w-r5-watchdog"
OBJECT_DECLARE_SIMPLE_TYPE(R5Watchdog, R5_WATCHDOG)
struct R5Watchdog {
    SysBusDevice parent_obj;
    MemoryRegion regs;
    qemu_irq irq, cold_reset;
    QEMUTimer *irq_timer, *reset_timer;
    uint32_t enabled, irq_count, reset_count, mode;
    bool unlocked, pending;
};
static void watchdog_expire(void *opaque);
static void watchdog_irq(void *opaque)
{
    R5Watchdog *s = opaque;
    s->pending = true;
    qemu_set_irq(s->irq, 1);
    /* Part11 ch20.3: reset countdown starts only after IRQ timeout. */
    timer_mod(s->reset_timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
              muldiv64((uint64_t)s->reset_count + 1,
                       NANOSECONDS_PER_SECOND, 24000000));
}
static void watchdog_expire(void *opaque)
{
    R5Watchdog *s = opaque;
    qemu_log_mask(CPU_LOG_RESET, "gen5w R5 watchdog reset: irq_count=%u reset_count=%u mode=%u\n",
                  s->irq_count, s->reset_count, s->mode);
    qemu_irq_pulse(s->cold_reset);
    qemu_system_reset_request(SHUTDOWN_CAUSE_GUEST_RESET);
}
static void watchdog_arm(R5Watchdog *s)
{
    timer_del(s->irq_timer);
    timer_del(s->reset_timer);
    s->pending = false;
    qemu_set_irq(s->irq, 0);
    if (s->enabled) {
        int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
        timer_mod(s->irq_timer, now + muldiv64((uint64_t)s->irq_count + 1,
                                              NANOSECONDS_PER_SECOND, 24000000));

    }
}
static MemTxResult watchdog_read(void *opaque, hwaddr off, uint64_t *value,
                                 unsigned size, MemTxAttrs attrs)
{
    R5Watchdog *s = opaque;
    switch (off) {
    case 0: *value = s->enabled; return MEMTX_OK;
    case 4: case 0x14: *value = 0; return MEMTX_OK;
    case 8: *value = s->irq_count; return MEMTX_OK;
    case 0xc: *value = s->reset_count; return MEMTX_OK;
    case 0x10: *value = s->mode; return MEMTX_OK;
    default: return MEMTX_DECODE_ERROR;
    }
}
static MemTxResult watchdog_write(void *opaque, hwaddr off, uint64_t value,
                                  unsigned size, MemTxAttrs attrs)
{
    R5Watchdog *s = opaque;
    if (off != 0x14) {
        if (!s->unlocked) { return MEMTX_OK; }
        s->unlocked = false;
    }
    switch (off) {
    case 0:
        if (s->enabled != (value & 1)) {
            s->enabled = value & 1;
            watchdog_arm(s);
        }
        return MEMTX_OK;
    case 4:
        /* Windowed kick: early kicks leave the current countdown intact. */
        if (s->pending) { watchdog_arm(s); }
        return MEMTX_OK;
    case 0x14: s->unlocked = value == 0x8030ace5; return MEMTX_OK;
    case 8: case 0xc: case 0x10:
        {
            if (off == 8) { s->irq_count = value; }
            if (off == 0xc) { s->reset_count = value; }
            if (off == 0x10) { s->mode = value & 15; }
            s->unlocked = false;
        }
        return MEMTX_OK;
    default: return MEMTX_DECODE_ERROR;
    }
}
static const MemoryRegionOps watchdog_ops = {
    .read_with_attrs = watchdog_read, .write_with_attrs = watchdog_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static void watchdog_reset(DeviceState *dev)
{
    R5Watchdog *s = R5_WATCHDOG(dev);
    s->enabled = s->mode = 0;
    s->irq_count = s->reset_count = 0xffff;
    s->unlocked = false;
    watchdog_arm(s);
}
static int watchdog_post_load(void *opaque, int version)
{
    R5Watchdog *s = opaque;
    qemu_set_irq(s->irq, s->pending);
    return 0;
}
static const VMStateDescription watchdog_vmstate = {
    .name = TYPE_R5_WATCHDOG, .version_id = 1, .minimum_version_id = 1,
    .post_load = watchdog_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32(enabled, R5Watchdog), VMSTATE_UINT32(mode, R5Watchdog),
        VMSTATE_UINT32(irq_count, R5Watchdog), VMSTATE_UINT32(reset_count, R5Watchdog),
        VMSTATE_BOOL(unlocked, R5Watchdog), VMSTATE_BOOL(pending, R5Watchdog),
        VMSTATE_TIMER_PTR(irq_timer, R5Watchdog), VMSTATE_TIMER_PTR(reset_timer, R5Watchdog),
        VMSTATE_END_OF_LIST()
    },
};
static void watchdog_init(Object *obj)
{
    R5Watchdog *s = R5_WATCHDOG(obj);
    memory_region_init_io(&s->regs, obj, &watchdog_ops, s, TYPE_R5_WATCHDOG, 0x18);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
    sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->irq);
    s->irq_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, watchdog_irq, s);
    s->reset_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, watchdog_expire, s);
    qdev_init_gpio_out_named(DEVICE(obj), &s->cold_reset, "cold-reset", 1);
}
static void watchdog_finalize(Object *obj)
{
    R5Watchdog *s = R5_WATCHDOG(obj);
    timer_free(s->irq_timer);
    timer_free(s->reset_timer);
}
static void watchdog_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    device_class_set_legacy_reset(dc, watchdog_reset);
    dc->vmsd = &watchdog_vmstate;
}
static const TypeInfo watchdog_type = {
    .name = TYPE_R5_WATCHDOG, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(R5Watchdog), .instance_init = watchdog_init,
    .instance_finalize = watchdog_finalize, .class_init = watchdog_class_init,
};
static void watchdog_register(void) { type_register_static(&watchdog_type); }
type_init(watchdog_register)
