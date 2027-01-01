/* SPDX-License-Identifier: GPL-2.0-or-later */
/* TC32 compare and LK periodic divider modes, with XIN/XTIN peripheral clock.
 * See tests/qemu/test_core.py and test_lk_devices.py for validated scope.
 */
#include "qemu/osdep.h"
#include "qemu/log.h"
#include "qemu/module.h"
#include "qemu/seqlock.h"
#include "qemu/timer.h"
#include "hw/sysbus.h"
#include "target/arm/cpu.h"
#include "hw/qdev-properties.h"
#include "hw/irq.h"
#include "migration/vmstate.h"
#include "gen5w-clock.h"

#define TYPE_GEN5W_TIMER "gen5w-tcc803x-timer32"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WTimer, GEN5W_TIMER)

struct Gen5WTimer {
    SysBusDevice parent;
    MemoryRegion regs, clock_reg, reset_reg;
    qemu_irq irq;
    QEMUTimer *event[2];
    QEMUTimer *periodic_event;
    uint32_t load, periodic_mask, periodic_pending;
    uint32_t en, cmp[2], count, pending, mask, pclk, smu_reset;
    uint32_t count_hi; /* Keep the original low-word migration slot. */
    int64_t epoch;
    bool micom, full_clock;
    DeviceState *full_ccu;
    ARMCPU *poll_cpu;
    bool secure_clock;
    uint32_t secure_rate;

    /* Derived counter state. Writers hold the BQL and publish together. */
    QemuSeqLock counter_seq;
    uint64_t read_count;
    uint32_t read_rate, read_period, read_irq_status;
    int64_t read_epoch;
    uint64_t read_deadline;
};

static uint32_t timer_rate(Gen5WTimer *s)
{
    unsigned sel = (s->pclk >> 24) & 31;
    if (s->secure_clock) {
        return s->secure_rate;
    }
    if ((s->pclk & (3U << 29)) != (3U << 29)) {
        return 0;
    }
    uint32_t source = s->full_clock && s->full_ccu ?
                      gen5w_r5_ccu_source_rate(s->full_ccu, sel) :
                      sel == 5 ? 24000000 : 32768;
    return source / ((s->pclk & 0xfff) + 1);
}

static uint32_t period(Gen5WTimer *s)
{
    uint32_t load = s->en & 0xffffff;
    return s->micom ? load + 1 : load;
}

static uint64_t counter(Gen5WTimer *s)
{
    uint64_t count = ((uint64_t)s->count_hi << 32) | s->count;
    uint32_t divider = period(s);
    if ((s->en & (1U << 24)) && s->smu_reset) {
        count += muldiv64(qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) - s->epoch,
                          timer_rate(s), NANOSECONDS_PER_SECOND);
    }
    /*
     * The stock R5 guest under Windows QEMU polls MCNT (timer + 0x14)
     * with an unsigned comparison until about 500,000. A separate trace
     * captured prescaler 0x7fff (/32768): wrapping raw ticks at 32 bits
     * capped MCNT at 131071. Model the 32-bit wrap after division instead.
     * TCC805x Part 2, ch. 5, Fig. 5.4 is supporting evidence only;
     * neither source verifies LOAD semantics or physical TCC803x behavior.
     */
    return divider ? count % ((uint64_t)divider << 32) : (uint32_t)count;
}

static void set_counter(Gen5WTimer *s, uint64_t count)
{
    s->count = count;
    s->count_hi = count >> 32;
}

static void sync_counter(Gen5WTimer *s)
{
    set_counter(s, counter(s));
    s->epoch = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
}

static void update_irq(Gen5WTimer *s)
{
    qemu_set_irq(s->irq, (s->pending & s->mask) != 0 ||
                 (s->periodic_pending && s->periodic_mask));
}

static uint32_t timer_irq_status(const Gen5WTimer *s)
{
    return (s->mask << 16) | (s->pending << 8) |
           (s->periodic_mask << 19) | (s->periodic_pending << 31);
}

static void publish_counter(Gen5WTimer *s)
{
    uint64_t deadline = MIN(timer_expire_time_ns(s->event[0]),
                            timer_expire_time_ns(s->event[1]));
    deadline = MIN(deadline, timer_expire_time_ns(s->periodic_event));

    seqlock_write_begin(&s->counter_seq);
    qatomic_set(&s->read_count, ((uint64_t)s->count_hi << 32) | s->count);
    qatomic_set(&s->read_rate, (s->en & (1U << 24)) && s->smu_reset ?
                              timer_rate(s) : 0);
    qatomic_set(&s->read_period, period(s));
    qatomic_set(&s->read_irq_status, timer_irq_status(s));
    qatomic_set(&s->read_epoch, s->epoch);
    qatomic_set(&s->read_deadline, deadline);
    seqlock_write_end(&s->counter_seq);
    /* Re-evaluate the polling condition immediately on counter changes. */
    if (s->poll_cpu && s->poll_cpu->wfxt_timer &&
        timer_pending(s->poll_cpu->wfxt_timer)) {
        cpu_interrupt(CPU(s->poll_cpu), CPU_INTERRUPT_EXITTB);
    }
}

void gen5w_timer_set_poll_cpu(DeviceState *timer, ARMCPU *cpu)
{
    GEN5W_TIMER(timer)->poll_cpu = cpu;
}

static int64_t timer_poll_deadline(void *opaque, hwaddr addr, uint32_t threshold)
{
    Gen5WTimer *s = opaque;
    if (addr != 20 || !s->poll_cpu || !(s->en & (1U << 24)) || !s->smu_reset) {
        return 0;
    }

    uint32_t rate = timer_rate(s);
    uint64_t target = (uint64_t)threshold * MAX(period(s), 1);
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    uint64_t count = counter(s);
    if (!rate || target > UINT32_MAX || target <= count + 1) {
        return 0;
    }

    /* The fractional tick is unknown. Wake before the threshold, before
     * another timer event and before an unsigned counter wrap. */
    uint64_t delay = (target - count - 1) * NANOSECONDS_PER_SECOND / rate;
    int64_t deadline = now + MIN(delay, 5 * SCALE_MS);
    uint64_t next_event = qatomic_read(&s->read_deadline);
    if (next_event < INT64_MAX) {
        deadline = MIN(deadline, (int64_t)next_event);
    }
    return deadline > now + 100 * SCALE_US ? deadline : 0;
}

static bool timer_try_read_u32(void *opaque, hwaddr addr, uint32_t *value)
{
    Gen5WTimer *s = opaque;

    if (addr != 16 && addr != 20 && addr != 24) {
        return false;
    }
    unsigned seq = seqlock_read_begin(&s->counter_seq);
    uint64_t count = qatomic_read(&s->read_count);
    uint32_t rate = qatomic_read(&s->read_rate);
    uint32_t divider = qatomic_read(&s->read_period);
    uint32_t irq_status = qatomic_read(&s->read_irq_status);
    int64_t epoch = qatomic_read(&s->read_epoch);
    uint64_t deadline = qatomic_read(&s->read_deadline);
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);

    /* A due event must still update the latch and IRQ before the read. */
    if (seqlock_read_retry(&s->counter_seq, seq) || (uint64_t)now >= deadline) {
        return false;
    }
    if (addr == 24) {
        *value = irq_status;
        return true;
    }
    if (rate) {
        count += muldiv64(now - epoch, rate, NANOSECONDS_PER_SECOND);
    }
    if (addr == 16) {
        *value = divider ? count % divider : 0;
    } else {
        *value = divider ? count / divider : count;
    }
    return true;
}

static void schedule_periodic(Gen5WTimer *s)
{
    uint32_t rate = timer_rate(s), ticks = period(s);
    timer_del(s->periodic_event);
    /* Additional matches leave the latch set. Keep the counter running
     * and schedule the next divider boundary when the guest clears it. */
    if (!s->periodic_pending && (s->en & (1U << 24)) &&
        s->smu_reset && rate && ticks) {
        uint32_t delta = ticks - counter(s) % ticks;
        timer_mod(s->periodic_event, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                  ((uint64_t)delta * NANOSECONDS_PER_SECOND + rate - 1) / rate);
    }
}

static void periodic_expire(void *opaque)
{
    Gen5WTimer *s = opaque;
    timer_del(s->periodic_event);
    s->periodic_pending = 1;
    update_irq(s);
    publish_counter(s);
}

static void schedule(Gen5WTimer *s)
{
    uint32_t now = counter(s), rate = timer_rate(s);
    int i;
    schedule_periodic(s);
    for (i = 0; i < 2; i++) {
        uint64_t delta = (uint32_t)(s->cmp[i] - now);
        timer_del(s->event[i]);
        if (!(s->en & (1U << 24)) || !s->smu_reset || !rate || period(s)) {
            continue;
        }
        if (!delta) {
            delta = 1ULL << 32;
        }
        timer_mod(s->event[i], qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                  (delta * NANOSECONDS_PER_SECOND + rate - 1) / rate);
    }
    publish_counter(s);
}

void gen5w_timer_set_ccu(DeviceState *timer, DeviceState *ccu)
{
    Gen5WTimer *s = GEN5W_TIMER(timer);
    s->full_ccu = ccu;
    publish_counter(s);
}
void gen5w_timer_clock_before_change(DeviceState *timer)
{
    if (timer) { sync_counter(GEN5W_TIMER(timer)); }
}
void gen5w_timer_clock_after_change(DeviceState *timer)
{
    if (timer) { schedule(GEN5W_TIMER(timer)); }
}

void gen5w_timer_clock_restored(DeviceState *timer)
{
    if (timer) {
        publish_counter(GEN5W_TIMER(timer));
    }
}

/* SMC clock changes preserve the old-rate count before rescheduling. */
static void clear_timer(Gen5WTimer *s);
void gen5w_timer_secure_clock(DeviceState *dev, uint32_t rate, bool reset)
{
    Gen5WTimer *s = GEN5W_TIMER(dev);
    sync_counter(s);
    s->secure_clock = true;
    s->secure_rate = rate;
    if (reset) {
        clear_timer(s);
    }
    schedule(s);
}

static void expire(Gen5WTimer *s, int index)
{
    uint32_t rate = timer_rate(s);
    uint64_t delta = (uint32_t)(s->cmp[index] - counter(s));
    s->pending |= 1U << index;
    update_irq(s);
    /* Next match is after the 32-bit wrap; the latch remains set until W1C. */
    if (!delta) {
        delta = 1ULL << 32;
    }
    timer_mod(s->event[index], qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
              (delta * NANOSECONDS_PER_SECOND + rate - 1) / rate);
    publish_counter(s);
}
static void expire0(void *opaque) { expire(opaque, 0); }
static void expire1(void *opaque) { expire(opaque, 1); }

static void poll_expired(Gen5WTimer *s)
{
    int i;
    if (timer_pending(s->periodic_event) &&
        timer_expired(s->periodic_event, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL))) {
        periodic_expire(s);
    }
    /* A busy TCG vCPU may read MMIO before the main loop dispatches an
     * already-due timer. The register-visible latch follows virtual time. */
    for (i = 0; i < 2; i++) {
        if (timer_pending(s->event[i]) &&
            timer_expired(s->event[i], qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL))) {
            expire(s, i);
        }
    }
}

static MemTxResult unsupported(hwaddr addr, bool write)
{
    qemu_log_mask(LOG_UNIMP, "gen5w-timer32: unsupported %s offset 0x%" HWADDR_PRIx "\n",
                  write ? "write" : "read", addr);
    return MEMTX_ERROR;
}

static MemTxResult timer_read(void *opaque, hwaddr addr, uint64_t *value,
                              unsigned size, MemTxAttrs attrs)
{
    Gen5WTimer *s = opaque;
    poll_expired(s);
    switch (addr) {
    case 0: *value = s->en; break;
    case 4: *value = s->load; break;
    case 8: *value = s->cmp[0]; break;
    case 12: *value = s->cmp[1]; break;
    case 16: *value = period(s) ? counter(s) % period(s) : 0; break;
    case 20: *value = (uint32_t)(period(s) ? counter(s) / period(s) : counter(s)); break;
    case 24: *value = timer_irq_status(s); break;
    default: *value = 0; return unsupported(addr, false);
    }
    return MEMTX_OK;
}

static MemTxResult timer_write(void *opaque, hwaddr addr, uint64_t value,
                               unsigned size, MemTxAttrs attrs)
{
    Gen5WTimer *s = opaque;
    poll_expired(s);
    if (!s->smu_reset) {
        return unsupported(addr, true);
    }
    switch (addr) {
    case 0:
        /* LK uses the low 24 bits as the periodic tick interval. */
        if (value & ~0x1ffffffU) {
            return unsupported(addr, true);
        }
        sync_counter(s);
        s->en = value;
        schedule(s);
        break;
    case 4:
        s->load = value;
        set_counter(s, (uint64_t)s->load * (period(s) ? period(s) : 1));
        s->epoch = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
        schedule(s);
        break;
    case 8: case 12:
        s->cmp[(addr - 8) / 4] = value;
        schedule(s);
        break;
    case 24:
        /* Kernel compare mode: EN0/1, TF0/1 W1C; bit31 clears all.
         * LK bit19 enables the periodic match interrupt. */
        if (value != 0x80001f1fU && (value & ~0x800b0303U)) {
            return unsupported(addr, true);
        }
        s->mask = (value >> 16) & 3;
        s->pending &= ~((value >> 8) & 3);
        if (value & (1U << 31)) {
            s->pending = 0;
            if (s->periodic_pending) {
                s->periodic_pending = 0;
                schedule_periodic(s);
            }
        }
        /* The LK handler acknowledges with bit31 alone. */
        if (value != 0x80000000U) {
            s->periodic_mask = (value >> 19) & 1;
        }
        update_irq(s);
        publish_counter(s);
        break;
    default: return unsupported(addr, true);
    }
    return MEMTX_OK;
}

static void clear_timer(Gen5WTimer *s)
{
    s->en = s->count = s->count_hi = s->pending = s->mask = 0;
    s->load = s->periodic_mask = s->periodic_pending = 0;
    s->cmp[0] = s->cmp[1] = 0;
    s->epoch = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    timer_del(s->event[0]);
    timer_del(s->event[1]);
    timer_del(s->periodic_event);
    update_irq(s);
}

static MemTxResult clock_read(void *opaque, hwaddr addr, uint64_t *value,
                              unsigned size, MemTxAttrs attrs)
{
    Gen5WTimer *s = opaque;
    *value = s->pclk | ((s->micom || s->full_clock) && (s->pclk & (1u << 30)) ? (1u << 31) : 0);
    return MEMTX_OK;
}

static MemTxResult clock_write(void *opaque, hwaddr addr, uint64_t value,
                               unsigned size, MemTxAttrs attrs)
{
    Gen5WTimer *s = opaque;
    unsigned sel = (value >> 24) & 31;
    if (s->micom || s->full_clock) {
        value &= ~(1u << 31); /* OUT_STS is read-only. */
    }
    if ((value & ~0x7f000fffU) || (sel != 5 && sel != 6 && !s->full_clock)) {
        qemu_log_mask(LOG_GUEST_ERROR, "timer PCLK rejected value=0x%08" PRIx64 " selector=%u full=%u\n", value, sel, s->full_clock);
        return unsupported(0xd8, true);
    }
    poll_expired(s);
    sync_counter(s);
    s->pclk = value;
    schedule(s);
    return MEMTX_OK;
}

static MemTxResult reset_read(void *opaque, hwaddr addr, uint64_t *value,
                              unsigned size, MemTxAttrs attrs)
{
    *value = ((Gen5WTimer *)opaque)->smu_reset;
    return MEMTX_OK;
}

static MemTxResult reset_write(void *opaque, hwaddr addr, uint64_t value,
                               unsigned size, MemTxAttrs attrs)
{
    Gen5WTimer *s = opaque;
    if (value & ~0x80U) {
        return unsupported(0xb0, true);
    }
    s->smu_reset = value;
    if (!value) {
        clear_timer(s);
    }
    publish_counter(s);
    return MEMTX_OK;
}

#define REG_OPS(readfn, writefn, fastfn) { \
    .try_read_u32 = fastfn, \
    .read_with_attrs = readfn, .write_with_attrs = writefn, \
    .endianness = DEVICE_LITTLE_ENDIAN, \
    .valid = { .min_access_size = 4, .max_access_size = 4 }, \
    .impl = { .min_access_size = 4, .max_access_size = 4 } }
static const MemoryRegionOps timer_ops = {
    .read_with_attrs = timer_read,
    .write_with_attrs = timer_write,
    .try_read_u32 = timer_try_read_u32,
    .poll_u32_deadline = timer_poll_deadline,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static const MemoryRegionOps clock_ops = REG_OPS(clock_read, clock_write, NULL);
static const MemoryRegionOps reset_ops = REG_OPS(reset_read, reset_write, NULL);

static void gen5w_timer_reset(DeviceState *dev)
{
    Gen5WTimer *s = GEN5W_TIMER(dev);
    s->pclk = 0;
    s->smu_reset = 0x80;  /* Diagnostic reset recipe: implemented SMU domain released. */
    clear_timer(s);
    if (s->micom) {
        s->pclk = 0x65000000;
        s->en = 0x7fff;
    }
    publish_counter(s);
}

static int timer_post_load(void *opaque, int version_id)
{
    Gen5WTimer *s = opaque;
    if (version_id < 3) {
        s->count_hi = 0;
    }
    if (s->periodic_pending) {
        timer_del(s->periodic_event);
    }
    publish_counter(s);
    return 0;
}

static const VMStateDescription vmstate_timer = {
    .name = TYPE_GEN5W_TIMER, .version_id = 3, .minimum_version_id = 2,
    .post_load = timer_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32(en, Gen5WTimer), VMSTATE_UINT32_ARRAY(cmp, Gen5WTimer, 2),
        VMSTATE_UINT32(count, Gen5WTimer), VMSTATE_UINT32(pending, Gen5WTimer),
        VMSTATE_UINT32(mask, Gen5WTimer), VMSTATE_UINT32(pclk, Gen5WTimer),
        VMSTATE_UINT32(smu_reset, Gen5WTimer), VMSTATE_INT64(epoch, Gen5WTimer),
        VMSTATE_TIMER_PTR(event[0], Gen5WTimer), VMSTATE_TIMER_PTR(event[1], Gen5WTimer),
        VMSTATE_UINT32(load, Gen5WTimer),
        VMSTATE_UINT32(periodic_mask, Gen5WTimer),
        VMSTATE_UINT32(periodic_pending, Gen5WTimer),
        VMSTATE_TIMER_PTR(periodic_event, Gen5WTimer),
        VMSTATE_UINT32_V(count_hi, Gen5WTimer, 3),
        VMSTATE_END_OF_LIST()
    }
};

static void gen5w_timer_init(Object *obj)
{
    Gen5WTimer *s = GEN5W_TIMER(obj);
    SysBusDevice *bus = SYS_BUS_DEVICE(obj);
    s->event[0] = timer_new_ns(QEMU_CLOCK_VIRTUAL, expire0, s);
    s->event[1] = timer_new_ns(QEMU_CLOCK_VIRTUAL, expire1, s);
    s->periodic_event = timer_new_ns(QEMU_CLOCK_VIRTUAL, periodic_expire, s);
    memory_region_init_io(&s->regs, obj, &timer_ops, s, "gen5w.timer32", 0x1c);
    memory_region_init_io(&s->clock_reg, obj, &clock_ops, s, "gen5w.pclk-tcz", 4);
    memory_region_init_io(&s->reset_reg, obj, &reset_ops, s, "gen5w.smu-reset", 4);
    sysbus_init_mmio(bus, &s->regs);
    sysbus_init_mmio(bus, &s->clock_reg);
    sysbus_init_mmio(bus, &s->reset_reg);
    sysbus_init_irq(bus, &s->irq);
}

static void gen5w_timer_finalize(Object *obj)
{
    Gen5WTimer *s = GEN5W_TIMER(obj);
    timer_free(s->event[0]);
    timer_free(s->event[1]);
    timer_free(s->periodic_event);
}

static const Property timer_properties[] = {
    DEFINE_PROP_BOOL("full-clock", Gen5WTimer, full_clock, false),
    DEFINE_PROP_BOOL("micom", Gen5WTimer, micom, false),
};

static void gen5w_timer_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, gen5w_timer_reset);
    dc->vmsd = &vmstate_timer;
    device_class_set_props(dc, timer_properties);
}
static const TypeInfo gen5w_timer_type = {
    .name = TYPE_GEN5W_TIMER, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WTimer), .instance_init = gen5w_timer_init,
    .instance_finalize = gen5w_timer_finalize, .class_init = gen5w_timer_class_init,
};
static void register_timer(void) { type_register_static(&gen5w_timer_type); }
type_init(register_timer)
