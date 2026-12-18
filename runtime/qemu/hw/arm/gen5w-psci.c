/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Opt-in behavioral PSCI 0.2 diagnostic boundary; not the Telechips monitor.
 * Optional mixed measured-sibling/OSS clock profile; not the Telechips monitor.
 */
#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/module.h"
#include "qemu/log.h"
#include "qemu/main-loop.h"
#include "hw/qdev-core.h"
#include "migration/vmstate.h"
#include "system/runstate.h"
#include "system/reset.h"
#include "gen5w-psci.h"
#include "gen5w-clock.h"
#include "exec/helper-proto.h"
#include "target/arm/internals.h"
#include "target/arm/kvm-consts.h"
#include "target/arm/arm-powerctl.h"
#include "target/arm/multiprocessing.h"

#define TYPE_GEN5W_PSCI "gen5w-diagnostic-psci02"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WPSCI, GEN5W_PSCI)
struct Gen5WPSCI {
    DeviceState parent;
    ARMCPU *cpus[4];
    unsigned count;
    uint64_t epoch;
    bool clocks_enabled;
    Gen5WClock clocks;
    DeviceState *timer;
};
typedef struct CPUStart {
    Gen5WPSCI *model;
    uint64_t epoch, entry, context;
    bool a64;
} CPUStart;

static void start_cpu(CPUState *cs, run_on_cpu_data data)
{
    CPUStart *start = data.host_ptr;
    ARMCPU *cpu = ARM_CPU(cs);
    CPUARMState *env = &cpu->env;
    assert(bql_locked());
    /* System reset invalidates queued work, including an old CPU_ON request. */
    if (start->epoch != start->model->epoch || cpu->power_state != PSCI_ON_PENDING) {
        g_free(start);
        return;
    }
    cpu_reset(cs);
    arm_emulate_firmware_reset(cs, 1);
    if (!start->a64) {
        env->aarch64 = false;
        env->cp15.scr_el3 &= ~SCR_RW;
        env->cp15.hcr_el2 &= ~HCR_RW;
        cpsr_write(env, ARM_CPU_MODE_SVC | CPSR_A | CPSR_I | CPSR_F,
                   UINT32_MAX, CPSRWriteRaw);
        env->regs[0] = (uint32_t)start->context;
    } else {
        env->xregs[0] = start->context;
    }
    cpu_set_pc(cs, start->entry);
    arm_rebuild_hflags(env);
    cpu->power_state = PSCI_ON;
    cs->halted = false;
    g_free(start);
}

static uint64_t argument(ARMCPU *cpu, unsigned index)
{
    return is_a64(&cpu->env) ? cpu->env.xregs[index] : cpu->env.regs[index];
}

/* Stateless chip-info contract; independent of the optional clock device.
 * Physical dmesg line 95 measures REV=1 and decodes version 0.1.26-g91a5a33.
 * Date selectors 1/2 use non-magic replies: observable-equivalent only,
 * underlying monitor date state unrecovered. Other selectors return -1. */
static bool chip_info_supported(uint64_t fn, uint64_t selector)
{
    return fn == 0x82007000 ||
           (fn == 0x8200ff03 && (uint32_t)selector <= 2);
}

static bool is_call(ARMCPU *cpu, int exception)
{
    /* Only nonsecure EL1 SMCs belong to this diagnostic monitor boundary.
     * All unclaimed FIDs return SMCCC NOT_SUPPORTED rather than vectoring. */
    return exception == EXCP_SMC && arm_current_el(&cpu->env) == 1 &&
           !arm_is_secure(&cpu->env);
}

bool gen5w_poweroff_is_call(ARMCPU *cpu, int exception)
{
    /* Stock BL31 parks forever for SYSTEM_OFF. The virtual board provides
     * the final power cut through QEMU's standard SYSTEM_OFF handler.
     * All other calls, including SYSTEM_RESET, run the stock monitor. */
    return is_call(cpu, exception) &&
           argument(cpu, 0) == QEMU_PSCI_0_2_FN_SYSTEM_OFF;
}

static ARMCPU *lookup(Gen5WPSCI *s, uint64_t affinity)
{
    unsigned i;
    for (i = 0; i < s->count; i++) {
        if (arm_cpu_mp_affinity(s->cpus[i]) == affinity) {
            return s->cpus[i];
        }
    }
    return NULL;
}

static int affinity_info(Gen5WPSCI *s, uint64_t affinity, uint64_t level)
{
    uint64_t mask;
    int result = PSCI_OFF;
    bool found = false;
    unsigned i;
    if (level > 3 || (affinity & ~0xff00ffffffULL)) {
        return -2;
    }
    mask = 0xff00ffffffULL & ~((1ULL << (level * 8)) - 1);
    if (level == 3) {
        mask = 0xff00000000ULL;
    }
    for (i = 0; i < s->count; i++) {
        ARMCPU *cpu = s->cpus[i];
        if ((arm_cpu_mp_affinity(cpu) & mask) == (affinity & mask)) {
            found = true;
            if (cpu->power_state == PSCI_ON) {
                result = PSCI_ON;
            } else if (cpu->power_state == PSCI_ON_PENDING && result != PSCI_ON) {
                result = PSCI_ON_PENDING;
            }
        }
    }
    return found ? result : -2;
}

static void call(ARMCPU *cpu)
{
    Gen5WPSCI *s = cpu->board_psci_opaque;
    uint64_t fn = argument(cpu, 0), a = argument(cpu, 1);
    uint64_t b = argument(cpu, 2), c = argument(cpu, 3);
    uint64_t clock_a2 = b; /* IOBUS RESET compares full x6 at monitor +0xddc. */
    bool a64 = is_a64(&cpu->env), wide = fn & 0x40000000;
    int32_t ret = -1;
    assert(bql_locked());
    if (wide && !a64) {
        goto unhandled;
    }
    if (!wide) {
        a = (uint32_t)a; b = (uint32_t)b; c = (uint32_t)c;
    }
    if (chip_info_supported(fn, a)) {
        uint32_t reply[4] = { 0, 0, 0, 0 };
        unsigned i, count = fn == 0x82007000 ? 1 : 4;
        const char *provenance;
        if (fn == 0x82007000) {
            reply[0] = 1;
            provenance = "measured";
        } else if (a == 0) {
            reply[1] = 1;
            reply[2] = 26;
            reply[3] = 0x091a5a33;
            provenance = "measured-via-printed-decode";
        } else {
            /* Zero a1..a3 is a deterministic unused-register profile too;
             * only non-magic a0 is needed for the decoder's zero dates. */
            provenance = "observable-equivalent; monitor dates unrecovered";
        }
        if (count == 1) {
            qemu_log_mask(LOG_UNIMP, "gen5w-sip: %s fn=0x%08" PRIx64
                          " cpu=%u a0=%u; a1..a3 preserved\n",
                          provenance, fn, cpu->parent_obj.cpu_index, reply[0]);
        } else {
            qemu_log_mask(LOG_UNIMP, "gen5w-sip: %s fn=0x%08" PRIx64
                          " cpu=%u selector=%u a0=%u a1=%u a2=%u a3=0x%08x\n",
                          provenance, fn, cpu->parent_obj.cpu_index, (uint32_t)a,
                          reply[0], reply[1], reply[2], reply[3]);
        }
        for (i = 0; i < count; i++) {
            if (a64) { cpu->env.xregs[i] = reply[i]; }
            else { cpu->env.regs[i] = reply[i]; }
        }
        return;
    }
    if (s->clocks_enabled) {
        uint32_t reply[3];
        if (fn == 0x82000000 && gen5w_clock_init_reply_old_monitor(fn, reply)) {
            unsigned i;
            /* Captured 0.1.26 only: SDK-shaped success/version reply, not a
             * generic TF-A INIT implementation. No timer, tree or IOBUS
             * saved-context update; a3 and every later register stay intact. */
            qemu_log_mask(LOG_UNIMP, "gen5w-clock: captured-old-monitor-0.1.26 "
                          "SIP_CLK_INIT success a0=0 a1=1 a2=26; "
                          "a3+ preserved; no state effects\n");
            for (i = 0; i < ARRAY_SIZE(reply); i++) {
                if (a64) { cpu->env.xregs[i] = reply[i]; }
                else { cpu->env.regs[i] = reply[i]; }
            }
            return;
        }
    }
    if (s->clocks_enabled && fn >= 0x82000000 && fn <= 0x8200003f) {
        uint64_t result;
        bool supported = gen5w_clock_smc(&s->clocks, cpu->parent_obj.cpu_index, fn, a, clock_a2, c, &result);
        if (!supported) {
            goto unhandled;
        }
        if (s->timer) {
            gen5w_timer_secure_clock(s->timer,
                gen5w_clock_output(&s->clocks, true, GEN5W_PERI_TCZ) *
                (gen5w_clock_output(&s->clocks, false, 7) != 0),
                s->clocks.bus[7].reset);
        }
        qemu_log_mask(LOG_UNIMP, "gen5w-clock: measured-sibling/OSS profile fn=0x%08"
                      PRIx64 " cpu=%u id=%u a2=%u result=0x%016" PRIx64 "\n",
                      fn, cpu->parent_obj.cpu_index, (uint32_t)a, (uint32_t)b, result);
        if (a64) { cpu->env.xregs[0] = result; }
        else { cpu->env.regs[0] = result; }
        return;
    }
    switch (fn) {
    case 0x84000000: ret = 2; break; /* 0.2, not upstream's 1.1 */
    case 0x84000001: case 0xc4000001:
        /* Platform defines only level-0 standby, state-id 0. Powerdown
         * resume state is not invented; all other state parameters fail. */
        if (a != 0) { ret = -2; break; }
        if (a64) { cpu->env.xregs[0] = 0; } else { cpu->env.regs[0] = 0; }
        helper_wfi(&cpu->env, 4);
        return;
    case 0x84000002:
        arm_set_cpu_off(arm_cpu_mp_affinity(cpu));
        return;
    case 0x84000003: case 0xc4000003: {
        ARMCPU *target = lookup(s, a);
        CPUStart *start;
        /* Valid executable entry points must lie in this board's RAM/SRAM.
         * No IO, zero page, reserved affinity bits or misaligned ARM entry. */
        uint64_t pc = a64 ? b : b & ~1ULL;
        bool in_ram = (pc >= 0x20000000 && pc < 0xc0000000) ||
                      (pc >= 0x1a0000000ULL && pc < 0x200000000ULL) ||
                      (pc >= 0xf0000000 && pc < 0xf0040000);
        if (!target || !in_ram || (a64 ? (b & 3) : (!(b & 1) && (b & 3)))) {
            ret = -2; break;
        }
        if (target->power_state == PSCI_ON) { ret = -4; break; }
        if (target->power_state == PSCI_ON_PENDING) { ret = -5; break; }
        start = g_new(CPUStart, 1);
        *start = (CPUStart) { .model = s, .epoch = s->epoch, .entry = b,
                            .context = c, .a64 = a64 };
        target->power_state = PSCI_ON_PENDING; /* BEFORE queueing; closes CPU_ON race */
        async_run_on_cpu(CPU(target), start_cpu, RUN_ON_CPU_HOST_PTR(start));
        ret = 0;
        break;
    }
    case 0x84000004: case 0xc4000004: ret = affinity_info(s, a, b); break;
    case 0x84000006: ret = 2; break; /* diagnostic has no trusted OS */
    case 0x84000008:
        qemu_system_shutdown_request(SHUTDOWN_CAUSE_GUEST_SHUTDOWN);
        arm_set_cpu_off(arm_cpu_mp_affinity(cpu));
        return;
    case 0x84000009:
        qemu_system_reset_request(SHUTDOWN_CAUSE_GUEST_RESET);
        arm_set_cpu_off(arm_cpu_mp_affinity(cpu));
        return;
    default: goto unhandled;
    }
    goto done;
unhandled:
    /* Physical OP-TEE UID mismatch + survival demonstrates a reply path;
     * ARM-TF SMC_UNKNOWN corroborates -1. Preserve every register except a0.
     * Unsupported calls remain evidence boundaries, but no longer abort. */
    qemu_log_mask(LOG_UNIMP, "gen5w-smccc: unhandled fn=0x%08" PRIx64
                  " cpu=%u pc=0x%08" PRIx64 " a1=0x%016" PRIx64
                  "; NOT_SUPPORTED (-1); other registers preserved\n",
                  fn, cpu->parent_obj.cpu_index,
                  (uint64_t)(a64 ? cpu->env.pc : cpu->env.regs[15]),
                  argument(cpu, 1));
    ret = -1;
    /* Result width follows caller state, including SMC32 from A64. */
done:
    qemu_log_mask(LOG_UNIMP, "gen5w-psci02: fn=0x%08" PRIx64 " ret=%d\n", fn, ret);
    if (a64) { cpu->env.xregs[0] = (uint64_t)(int64_t)ret; }
    else { cpu->env.regs[0] = (uint32_t)ret; }
}

static void model_reset(void *opaque)
{
    Gen5WPSCI *s = GEN5W_PSCI(opaque);
    s->epoch++;
    gen5w_clock_reset(&s->clocks);
    if (s->timer) {
        gen5w_timer_secure_clock(s->timer, gen5w_clock_output(&s->clocks, true, GEN5W_PERI_TCZ), false);
    }
}
/* Pending CPU work is intentionally outside live-checkpoint scope. */
static const VMStateDescription model_vmstate = {
    .name = TYPE_GEN5W_PSCI,
    .unmigratable = true,
};
static void model_class(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    dc->user_creatable = false;
    dc->vmsd = &model_vmstate;
    /* Plain board service has no bus reset tree; registered explicitly. */
}
static const TypeInfo model_type = {
    .name = TYPE_GEN5W_PSCI, .parent = TYPE_DEVICE,
    .instance_size = sizeof(Gen5WPSCI), .class_init = model_class,
};
static void register_model(void) { type_register_static(&model_type); }
type_init(register_model)

DeviceState *gen5w_psci_install(ARMCPU **cpus, unsigned count, bool clocks)
{
    DeviceState *dev = qdev_new(TYPE_GEN5W_PSCI);
    Gen5WPSCI *s = GEN5W_PSCI(dev);
    unsigned i;
    assert(count <= ARRAY_SIZE(s->cpus));
    s->count = count;
    s->clocks_enabled = clocks;
    gen5w_clock_reset(&s->clocks);
    gen5w_iobus_state_bind(&s->clocks.iobus);
    for (i = 0; i < count; i++) {
        s->cpus[i] = cpus[i];
        cpus[i]->board_psci_is_call = is_call;
        cpus[i]->board_psci_call = call;
        cpus[i]->board_psci_opaque = s;
    }
    qdev_realize_and_unref(dev, NULL, &error_fatal);
    qemu_register_reset(model_reset, s);
    return dev;
}

void gen5w_psci_bind_timer(DeviceState *dev, DeviceState *timer)
{
    Gen5WPSCI *s = GEN5W_PSCI(dev);
    if (s->clocks_enabled) {
        s->timer = timer;
        gen5w_timer_secure_clock(timer, gen5w_clock_output(&s->clocks, true, GEN5W_PERI_TCZ), false);
    }
}
