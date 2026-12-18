"""Opt-in ARM standby behavior for Gen5W."""
from pathlib import Path


def apply(source):
    root = Path(source)
    marker = 'gen5w_wfe_enabled'
    header = root / 'target/arm/cpu.h'
    if marker in header.read_text():
        apply_wakeup_gating(root)
        return
    def edit(name, before, after):
        p = root / name
        s = p.read_text()
        if s.count(before) != 1:
            raise RuntimeError(f'WFE patch anchor changed: {name}: {before[:60]}')
        p.write_text(s.replace(before, after))
    edit('target/arm/cpu.h', 'struct ArchCPU {\n    CPUState parent_obj;\n\n    CPUARMState env;',
         'struct ArchCPU {\n    CPUState parent_obj;\n\n    CPUARMState env;\n    bool gen5w_wfe_enabled, gen5w_wfe, gen5w_event;')
    edit('target/arm/cpu.c', 'static const Property arm_cpu_properties[] = {',
         'static const Property arm_cpu_properties[] = {\n    DEFINE_PROP_BOOL("gen5w-wfe-events", ARMCPU, gen5w_wfe_enabled, false),')
    edit('target/arm/cpu.c', '    memset(env, 0, offsetof(CPUARMState, end_reset_fields));',
         '    qatomic_set(&cpu->gen5w_wfe, false);\n    qatomic_set(&cpu->gen5w_event, false);\n    memset(env, 0, offsetof(CPUARMState, end_reset_fields));')
    edit('target/arm/cpu.c', '    return (cpu->power_state != PSCI_OFF)\n        && cs->interrupt_request &',
         '''    if (cpu->gen5w_wfe_enabled && qatomic_read(&cpu->gen5w_wfe) &&
        (qatomic_read(&cpu->gen5w_event) || cs->interrupt_request)) {
        return cpu->power_state != PSCI_OFF;
    }
    return (cpu->power_state != PSCI_OFF)
        && cs->interrupt_request &''')
    edit('target/arm/cpu.c', '        ARMCPU *cpu = ARM_CPU(cs);\n        if (cpu->wfxt_timer)',
         '        ARMCPU *cpu = ARM_CPU(cs);\n        if (cpu->gen5w_wfe_enabled && qatomic_xchg(&cpu->gen5w_wfe, false)) {\n            qatomic_set(&cpu->gen5w_event, false);\n        }\n        if (cpu->wfxt_timer)')
    edit('target/arm/tcg/helper.h', 'DEF_HELPER_1(wfe, void, env)',
         'DEF_HELPER_1(wfe, void, env)\nDEF_HELPER_2(gen5w_sev, void, env, i32)')
    edit('target/arm/tcg/op_helper.c', 'void HELPER(wfe)(CPUARMState *env)\n{', '''void HELPER(gen5w_sev)(CPUARMState *env, uint32_t local)
{
#ifndef CONFIG_USER_ONLY
    CPUState *self = env_cpu(env), *other;
    CPU_FOREACH(other) {
        ARMCPU *cpu = ARM_CPU(other);
        if (!cpu->gen5w_wfe_enabled || (local && other != self)) { continue; }
        qatomic_set(&cpu->gen5w_event, true);
        qemu_cpu_kick(other);
    }
#endif
}
void HELPER(wfe)(CPUARMState *env)
{
#ifndef CONFIG_USER_ONLY
    CPUState *cs = env_cpu(env);
    ARMCPU *cpu = ARM_CPU(cs);
    if (cpu->gen5w_wfe_enabled) {
        if (qatomic_xchg(&cpu->gen5w_event, false) || cpu_has_work(cs)) { return; }
        qatomic_set(&cpu->gen5w_wfe, true);
        cs->halted = 1;
        cs->exception_index = EXCP_HLT;
        cpu_loop_exit(cs);
    }
#endif''')
    for name in ['target/arm/tcg/translate.c', 'target/arm/tcg/translate-a64.c']:
        p = root / name
        s = p.read_text()
        start = s.index('static bool trans_WFE(')
        end = s.index('\nstatic bool ', start + 1)
        block = s[start:end].replace('if (!(tb_cflags(s->base.tb) & CF_PARALLEL)) {', 'if (true) {')
        arg = 'arg_WFI' if name.endswith('translate-a64.c') else 'arg_WFE'
        block += f'''\nstatic bool trans_SEV(DisasContext *s, {arg} *a)
{{
    gen_helper_gen5w_sev(tcg_env, tcg_constant_i32(0));
    return true;
}}
static bool trans_SEVL(DisasContext *s, {arg} *a)
{{
    gen_helper_gen5w_sev(tcg_env, tcg_constant_i32(1));
    return true;
}}
'''
        s = s[:start] + block + s[end:]
        s = s.replace('            gen_helper_wfe(tcg_env);\n            break;', '            gen_helper_wfe(tcg_env);\n            tcg_gen_exit_tb(NULL, 0);\n            break;')
        p.write_text(s)
    for name in ['a32.decode', 't32.decode', 't16.decode', 'a64.decode']:
        p = root / 'target/arm/tcg' / name
        lines = p.read_text().splitlines()
        changed = 0
        for i, line in enumerate(lines):
            stripped = line.lstrip()
            if stripped.startswith('# SEV ') or stripped.startswith('# SEVL '):
                lines[i] = line.replace('# ', '', 1)
                changed += 1
        if changed != 2:
            raise RuntimeError(f'unexpected SEV decode entries in {name}')
        p.write_text('\n'.join(lines) + '\n')
    apply_wakeup_gating(root)


def apply_wakeup_gating(root):
    edits = (
        ('target/arm/tcg/op_helper.c', '''    CPUState *self = env_cpu(env), *other;
    CPU_FOREACH(other) {
        ARMCPU *cpu = ARM_CPU(other);
        if (!cpu->gen5w_wfe_enabled || (local && other != self)) { continue; }
        qatomic_set(&cpu->gen5w_event, true);
        qemu_cpu_kick(other);''', '''    CPUState *self = env_cpu(env), *other;
    if (local) {
        ARMCPU *cpu = ARM_CPU(self);
        if (cpu->gen5w_wfe_enabled) {
            qatomic_set(&cpu->gen5w_event, true);
        }
        return;
    }
    CPU_FOREACH(other) {
        ARMCPU *cpu = ARM_CPU(other);
        if (!cpu->gen5w_wfe_enabled) {
            continue;
        }
        if (other == self) {
            qatomic_set(&cpu->gen5w_event, true);
            continue;
        }
        /* Pair with WFE's second event check after publishing standby. */
        qatomic_set_mb(&cpu->gen5w_event, true);
        if (qatomic_read(&cpu->gen5w_wfe)) {
            /* Serialize the wakeup with the halt condition's check/wait. */
            BQL_LOCK_GUARD();
            if (qatomic_read(&cpu->gen5w_wfe) &&
                qatomic_read(&cpu->gen5w_event)) {
                qemu_cpu_kick(other);
            }
        }'''),
        ('target/arm/tcg/op_helper.c', '''        qatomic_set(&cpu->gen5w_wfe, true);
        cs->halted = 1;''', '''        qatomic_set(&cpu->gen5w_wfe, true);
        if (qatomic_xchg(&cpu->gen5w_event, false)) {
            qatomic_set(&cpu->gen5w_wfe, false);
            return;
        }
        cs->halted = 1;'''),
        ('target/arm/cpu.c', '''        if (cpu->gen5w_wfe_enabled && qatomic_xchg(&cpu->gen5w_wfe, false)) {
            qatomic_set(&cpu->gen5w_event, false);
        }''', '''        if (cpu->gen5w_wfe_enabled && qatomic_read(&cpu->gen5w_wfe)) {
            qatomic_set(&cpu->gen5w_event, false);
            qatomic_store_release(&cpu->gen5w_wfe, false);
        }'''),
        ('target/arm/cpu.c', '''    return (cpu->power_state != PSCI_OFF)
        && cs->interrupt_request &
        (CPU_INTERRUPT_FIQ | CPU_INTERRUPT_HARD
         | CPU_INTERRUPT_NMI | CPU_INTERRUPT_VINMI | CPU_INTERRUPT_VFNMI
         | CPU_INTERRUPT_VFIQ | CPU_INTERRUPT_VIRQ | CPU_INTERRUPT_VSERR
         | CPU_INTERRUPT_EXITTB);''', '''    unsigned irq_mask = CPU_INTERRUPT_FIQ | CPU_INTERRUPT_HARD
        | CPU_INTERRUPT_NMI | CPU_INTERRUPT_VINMI | CPU_INTERRUPT_VFNMI
        | CPU_INTERRUPT_VFIQ | CPU_INTERRUPT_VIRQ | CPU_INTERRUPT_VSERR
        | CPU_INTERRUPT_EXITTB;
    /* Gen5W BL31 parks in EL3 with IRQ and FIQ masked and relies on
     * the cluster SMU publishing WFI standby to the R5 reset handler.
     * Pending physical interrupts must not prevent that standby. */
    if (cpu->gen5w_wfe_enabled && cs->halted &&
        !qatomic_read(&cpu->gen5w_wfe) && arm_current_el(&cpu->env) == 3) {
        if (cpu->env.daif & PSTATE_I) {
            irq_mask &= ~CPU_INTERRUPT_HARD;
        }
        if (cpu->env.daif & PSTATE_F) {
            irq_mask &= ~CPU_INTERRUPT_FIQ;
        }
    }
    return cpu->power_state != PSCI_OFF && (cs->interrupt_request & irq_mask);'''),
        ('target/arm/tcg/op_helper.c', '''    if (cpu_has_work(cs)) {
        /* Don't bother to go into our "low power state" if
         * we would just wake up immediately.
         */
        return;
    }

    if (target_el) {''', '''    /* Publish EL3 standby before checking the wake predicate. */
    if (env_archcpu(env)->gen5w_wfe_enabled && arm_current_el(env) == 3) {
        cs->halted = 1;
    }
    if (cpu_has_work(cs)) {
        cs->halted = 0;
        return;
    }

    if (target_el) {'''),
    )
    for name, before, after in edits:
        path = root / name
        original = path.read_text()
        if after in original:
            continue
        if original.count(before) != 1:
            raise RuntimeError(f'WFE wakeup patch anchor changed: {name}')
        path.write_text(original.replace(before, after, 1))


if __name__ == '__main__':
    import sys
    apply(sys.argv[1])
