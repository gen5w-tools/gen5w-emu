"""Wire the Gen5W EL3 translator into the pinned QEMU system TCG dispatcher."""
import shutil
from pathlib import Path


def apply(src):
    owned = Path(__file__).resolve().parents[2] / 'runtime/qemu/target/arm/tcg'
    for path in owned.glob('gen5w-fast-el3*'):
        shutil.copyfile(path, src / 'target/arm/tcg' / path.name)

    def edit(name, before, after, previous=None):
        path = src / name
        source = path.read_text()
        if after in source:
            return
        if previous is not None and previous in source:
            before = previous
        if source.count(before) != 1:
            raise RuntimeError(f'Fast Mode hook anchor changed in {name}')
        path.write_text(source.replace(before, after, 1))

    vcpu_hook = """    CPUClass *cc;
#if defined(__APPLE__) && defined(__aarch64__)
    /* Optional per-CPU TCG offload with canonical state at entry and exit. */
    bool (*tcg_exec_fast_slice)(CPUState *cs, const struct TCGTBCPUState *state);
#endif
"""
    fast_slice = '    bool (*tcg_exec_fast_slice)(CPUState *cs, const struct TCGTBCPUState *state);'
    cpu_hook = vcpu_hook.replace(
        fast_slice, fast_slice + """
    vaddr gen5w_hvf_sample_pc;
    unsigned gen5w_hvf_indirect;
    uint64_t gen5w_hvf_mmu_epoch;
    uint64_t *gen5w_hvf_store_epoch;""")
    old_cpu_hook = cpu_hook.replace('    uint64_t *gen5w_hvf_store_epoch;\n', '')
    cpu_header = src / 'include/hw/core/cpu.h'
    edit('include/hw/core/cpu.h', '    CPUClass *cc;\n', cpu_hook,
         previous=old_cpu_hook if old_cpu_hook in cpu_header.read_text() else vcpu_hook)
    edit('include/hw/core/cpu.h', 'struct CPUState {\n',
         'struct TCGTBCPUState;\n\nstruct CPUState {\n')
    dispatch_hook = '''
#if defined(__APPLE__) && defined(__aarch64__) && !defined(CONFIG_USER_ONLY)
            if (cpu->tcg_exec_fast_slice && cpu->tcg_exec_fast_slice(cpu, &s)) {
                last_tb = NULL;
                align_clocks(sc, cpu);
                continue;
            }
#endif
            tb = tb_lookup(cpu, s);
'''.lstrip('\n')
    old_dispatch = '''
#if defined(__APPLE__) && defined(__aarch64__) && !defined(CONFIG_USER_ONLY)
            if (cpu->tcg_exec_fast_slice) {
                uint32_t cflags = s.cflags;
                if (cpu->tcg_exec_fast_slice(cpu, &s)) {
                    last_tb = NULL;
                    align_clocks(sc, cpu);
                    continue;
                }
                if (cflags != s.cflags) {
                    last_tb = NULL;
                }
            }
#endif
            tb = tb_lookup(cpu, s);
'''.lstrip('\n')
    edit('accel/tcg/cpu-exec.c', '            tb = tb_lookup(cpu, s);\n',
         dispatch_hook, previous=old_dispatch)
    edit('target/arm/tcg/meson.build', "arm_system_ss.add(files(\n  'psci.c',\n))\n", '''
arm_system_ss.add(files(
  'psci.c',
))

if host_os == 'darwin' and host_machine.cpu_family() == 'aarch64'
  arm_common_system_ss.add([
    files('gen5w-fast-el3.c'),
    dependency('appleframeworks', modules: 'Hypervisor'),
  ])
endif
'''.lstrip('\n'))
    edit('meson.build', "      if 'CONFIG_HVF' in config_target\n",
         "      if 'CONFIG_HVF' in config_target or (host_machine.cpu_family() == 'aarch64'\n"
         "          and target == 'aarch64-softmmu' and 'CONFIG_TCG' in config_target)\n")
    edit('target/arm/cpu.h', '    CPUARMState env;\n',
         '    CPUARMState env;\n'
         '    bool gen5w_ap_cpu;\n'
         '    int64_t gen5w_ns_mmu_ns;\n'
         '    uint64_t gen5w_hvf_slices;\n')
    reset_wfe = ('    qatomic_set(&cpu->gen5w_wfe, false);\n'
                 '    qatomic_set(&cpu->gen5w_event, false);\n')
    edit('target/arm/cpu.c', reset_wfe,
         '    qatomic_set(&cpu->gen5w_ns_mmu_ns, 0);\n'
         '    qatomic_set(&cpu->gen5w_hvf_slices, 0);\n' + reset_wfe)
    edit('target/arm/tcg/hflags.c', '#include "cpregs.h"',
         '#include "cpregs.h"\n#include "qemu/timer.h"')
    edit('target/arm/tcg/hflags.c', '    DP_TBFLAG_A32(flags, NS, !access_secure_reg(env));',
         """    /* Record the same architectural handoff in Precision and Fast Mode. */
    ARMCPU *cpu = env_archcpu(env);
    if (cpu->gen5w_ap_cpu && !qatomic_read(&cpu->gen5w_ns_mmu_ns) &&
        arm_current_el(env) <= 1 && !arm_is_secure(env) &&
        (env->cp15.sctlr_el[1] & SCTLR_M)) {
        int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
        qatomic_set(&cpu->gen5w_ns_mmu_ns, MAX(now, 1));
    }
    DP_TBFLAG_A32(flags, NS, !access_secure_reg(env));""")
    header = '# See docs/devel/tracing.rst for syntax documentation.\n'
    el3_event = ('gen5w_fast_el3_exec(int cpu, uint64_t pc, uint64_t next, unsigned insns) '
                 '"cpu=%d pc=0x%" PRIx64 " next=0x%" PRIx64 " insns=%u"\n')
    a32_event = ('gen5w_hvf_a32_exec(int cpu, uint64_t pc, uint32_t next, bool thumb, unsigned insns) '
                 '"cpu=%d pc=0x%" PRIx64 " next=0x%x thumb=%d insns=%u"\n')
    memory_events = (
        'gen5w_hvf_a32_memory(int cpu, uint64_t pc) "cpu=%d pc=0x%" PRIx64\n'
        'gen5w_hvf_a32_fallback(int cpu, uint64_t pc) "cpu=%d pc=0x%" PRIx64\n'
    )
    store_event = ('gen5w_hvf_a32_write_map(int cpu, uint32_t page) '
                   '"cpu=%d va=0x%x"\n')
    trace = src / 'target/arm/trace-events'
    before = trace.read_text()
    after = before
    for event in (el3_event, a32_event, memory_events, store_event):
        after = after.replace(event, '')
    after = after.replace(header, header + el3_event + a32_event + memory_events + store_event, 1)
    if before != after:
        trace.write_text(after)

    edit('target/arm/cpu.h', '    uint32_t regs[16];\n',
         '    uint32_t regs[16];\n'
         '    uint32_t gen5w_hvf_edges, gen5w_hvf_pending, gen5w_hvf_target;\n')
    edit('target/arm/cpu.h', 'FIELD(TBFLAG_M32, HANDLER, 0, 1)\n',
         'FIELD(TBFLAG_A32, GEN5W_HVF_LOOP, 13, 1)\n'
         'FIELD(TBFLAG_M32, HANDLER, 0, 1)\n')
    edit('target/arm/tcg/hflags.c', '    /* Record the same architectural handoff',
         '''#if defined(__APPLE__) && defined(__aarch64__) && !defined(CONFIG_USER_ONLY)
    DP_TBFLAG_A32(flags, GEN5W_HVF_LOOP,
                 env_cpu(env)->tcg_exec_fast_slice && gen5w_android_fast_active(env));
#endif
    /* Record the same architectural handoff''')
    edit('target/arm/tcg/translate.c', '/* This will end the TB but doesn\'t guarantee we\'ll return to',
         '''
/* Sample executed backward edges. Cold dispatcher entries stay in TCG. */
static void gen5w_sample_loop(DisasContext *s, target_long diff)
{
    if (diff >= 0 || diff < -256 || s->condexec_mask || s->base.plugin_enabled ||
        (tb_cflags(s->base.tb) & (CF_USE_ICOUNT | CF_NO_GOTO_TB | CF_SINGLE_STEP)) ||
        !EX_TBFLAG_A32(arm_tbflags_from_tb(s->base.tb), GEN5W_HVF_LOOP) ||
        !translator_use_goto_tb(&s->base, s->pc_curr + diff)) {
        return;
    }

    TCGv_i32 edges = load_cpu_field(gen5w_hvf_edges);
    DisasLabel resume = gen_disas_label(s);
    tcg_gen_addi_i32(edges, edges, 1);
    tcg_gen_andi_i32(edges, edges, 1023);
    store_cpu_field(edges, gen5w_hvf_edges);
    tcg_gen_brcondi_i32(TCG_COND_NE, edges, 0, resume.label);
    gen_update_pc(s, diff);
    store_cpu_field(cpu_R[15], gen5w_hvf_target);
    store_cpu_field_constant(1, gen5w_hvf_pending);
    tcg_gen_exit_tb(NULL, 0);
    set_disas_label(s, resume);
}

/* This will end the TB but doesn't guarantee we'll return to'''.lstrip('\n'))
    edit('target/arm/tcg/translate.c',
         'static void gen_goto_tb(DisasContext *s, int n, target_long diff)\n{\n',
         'static void gen_goto_tb(DisasContext *s, int n, target_long diff)\n{\n'
         '    gen5w_sample_loop(s, diff);\n')

    # Every QEMU TLB invalidation also invalidates the owning CPU's hardware
    # mirror. This is on the vCPU thread, just like the software invalidation.
    for signature in (
        'static void tlb_flush_by_mmuidx_async_work(CPUState *cpu, run_on_cpu_data data)',
        'static void tlb_flush_page_by_mmuidx_async_0(CPUState *cpu,\n'
        '                                             vaddr addr,\n'
        '                                             uint16_t idxmap)',
        'static void tlb_flush_range_by_mmuidx_async_0(CPUState *cpu,\n'
        '                                              TLBFlushRangeData d)',
    ):
        before = signature + '\n{\n'
        edit('accel/tcg/cputlb.c', before,
             before + '''#if defined(__APPLE__) && defined(__aarch64__)
    if (cpu->tcg_exec_fast_slice) {
        cpu->gen5w_hvf_mmu_epoch++;
    }
#endif
''')

    edit('accel/tcg/cputlb.c', 'void tlb_reset_dirty(CPUState *cpu, uintptr_t start, uintptr_t length)\n'
         '{\n    int mmu_idx;\n\n    qemu_spin_lock(&cpu->neg.tlb.c.lock);',
         '''void tlb_reset_dirty(CPUState *cpu, uintptr_t start, uintptr_t length)
{
    int mmu_idx;

    qemu_spin_lock(&cpu->neg.tlb.c.lock);
#if defined(__APPLE__) && defined(__aarch64__)
    if (cpu->gen5w_hvf_store_epoch) {
        qatomic_inc(cpu->gen5w_hvf_store_epoch);
    }
#endif''')
    edit('accel/tcg/cputlb.c', '    qemu_spin_unlock(&cpu->neg.tlb.c.lock);\n}\n\n'
         '/* Called with tlb_c.lock held */\nstatic inline void tlb_set_dirty1_locked',
         '''#if defined(__APPLE__) && defined(__aarch64__)
    if (cpu->gen5w_hvf_store_epoch) {
        qatomic_inc(cpu->gen5w_hvf_store_epoch);
    }
#endif
    qemu_spin_unlock(&cpu->neg.tlb.c.lock);
}

/* Called with tlb_c.lock held */
static inline void tlb_set_dirty1_locked''')
    edit('include/accel/tcg/probe.h', '/**\n * probe_access_full_mmu:',
         '''int gen5w_probe_store_page(CPUArchState *env, vaddr addr, int size,
                           int mmu_idx, void **host, CPUTLBEntryFull **full);

/**
 * probe_access_full_mmu:''')
    edit('accel/tcg/cputlb.c', 'int probe_access_full_mmu(CPUArchState *env, vaddr addr, int size,',
         '''/* A writable mirror must never implicitly dirty or unprotect a page. */
int gen5w_probe_store_page(CPUArchState *env, vaddr addr, int size,
                           int mmu_idx, void **host, CPUTLBEntryFull **full)
{
    return probe_access_internal(env_cpu(env), addr, size, MMU_DATA_STORE,
                                 mmu_idx, true, host, full, 0, true);
}

int probe_access_full_mmu(CPUArchState *env, vaddr addr, int size,''')
