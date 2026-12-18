"""Optimize the nonsecure AArch32 Android path of the Gen5W TCG runtime."""


def apply(src):
    def edit(name, before, after):
        path = src / name
        source = path.read_text()
        if after in source:
            return
        if source.count(before) != 1:
            raise RuntimeError(f'Android Fast Mode hook anchor changed: {name}')
        path.write_text(source.replace(before, after, 1))

    edit('target/arm/cpu.h', '    bool gen5w_wfe_enabled, gen5w_wfe, gen5w_event;',
         '    bool gen5w_wfe_enabled, gen5w_wfe, gen5w_event;\n'
         '    bool gen5w_android_fast;')
    edit('target/arm/cpu.h', 'FIELD(TBFLAG_A32, SME_TRAP_NONSTREAMING, 11, 1)',
         'FIELD(TBFLAG_A32, SME_TRAP_NONSTREAMING, 11, 1)\n'
         'FIELD(TBFLAG_A32, GEN5W_ANDROID_FAST, 12, 1)')
    edit('target/arm/internals.h', 'static inline void arm_call_pre_el_change_hook(ARMCPU *cpu)', '''
/* This board boots unchanged through the secure monitor. Only its nonsecure
 * A-profile kernel and applications use the opt-in TCG fast paths. */
static inline bool gen5w_android_fast_active(CPUARMState *env)
{
    return env_archcpu(env)->gen5w_android_fast && !is_a64(env) &&
           arm_current_el(env) <= 1 && !arm_is_secure(env) &&
           (env->cp15.sctlr_el[1] & SCTLR_M);
}

static inline bool gen5w_el_change_hook_idle(ARMCPU *cpu, ARMELChangeHook *hook,
                                             ARMELChangeHookFn *pmu_hook)
{
    /*
     * PMCNTEN gates every PMU counter, including the hypervisor counters.
     * The disabled PMU's transient deltas are established again when a
     * guest enables counting. Always run hooks that can affect guest state.
     */
    return gen5w_android_fast_active(&cpu->env) &&
           !(uint32_t)cpu->env.cp15.c9_pmcnten &&
           (!hook || (hook->hook == pmu_hook && !QLIST_NEXT(hook, node)));
}

static inline void arm_call_pre_el_change_hook(ARMCPU *cpu)'''.lstrip('\n'))
    for field, hook in (
        ('pre_el_change_hooks', 'pmu_pre_el_change'),
        ('el_change_hooks', 'pmu_post_el_change'),
    ):
        anchor = f'    QLIST_FOREACH_SAFE(hook, &cpu->{field}, node, next) {{'
        edit('target/arm/internals.h', anchor, f'''    if (gen5w_el_change_hook_idle(cpu, QLIST_FIRST(&cpu->{field}),
                                  {hook})) {{
        return;
    }}
''' + anchor)
    edit('target/arm/tcg/hflags.c',
         '    DP_TBFLAG_A32(flags, NS, !access_secure_reg(env));',
         '    DP_TBFLAG_A32(flags, NS, !access_secure_reg(env));\n'
         '    DP_TBFLAG_A32(flags, GEN5W_ANDROID_FAST, gen5w_android_fast_active(env));')
    edit('target/arm/tcg/helper.h', 'DEF_HELPER_2(get_cp_reg64, i64, env, cptr)',
         'DEF_HELPER_2(get_cp_reg64, i64, env, cptr)\n'
         'DEF_HELPER_FLAGS_2(gen5w_read_counter, TCG_CALL_NO_WG, i64, env, cptr)')
    edit('target/arm/tcg/helper.h', 'DEF_HELPER_2(cpsr_write_eret, void, env, i32)',
         'DEF_HELPER_2(cpsr_write_eret, void, env, i32)\n'
         'DEF_HELPER_2(gen5w_svc, void, env, i32)')
    edit('target/arm/tcg/helper.h', 'DEF_HELPER_2(gen5w_svc, void, env, i32)',
         'DEF_HELPER_2(gen5w_svc, void, env, i32)\n'
         'DEF_HELPER_FLAGS_4(gen5w_ram_ldm, TCG_CALL_NO_WG, ptr, env, i32, i32, i32)')
    edit('target/arm/tcg/op_helper.c', '#include "cpregs.h"',
         '#include "cpregs.h"\n#include "trace.h"')
    edit('target/arm/trace-events', '# helper.c\n', '# helper.c\n'
         'gen5w_fast_a32_counter(void) "read generic counter"\n'
         'gen5w_fast_a32_svc(void) "enter nonsecure EL1"\n')
    edit('target/arm/trace-events', 'gen5w_fast_a32_svc(void) "enter nonsecure EL1"\n',
         'gen5w_fast_a32_svc(void) "enter nonsecure EL1"\n'
         'gen5w_fast_a32_ldm(unsigned words) "load %u words from RAM"\n')
    edit('target/arm/trace-events',
         'gen5w_fast_a32_ldm(unsigned words) "load %u words from RAM"\n',
         'gen5w_fast_a32_ldm(unsigned words) "load %u words from RAM"\n'
         'gen5w_fast_a32_asid(unsigned retained) "retained=%u"\n')
    edit('target/arm/internals.h', 'int exception_target_el(CPUARMState *env);',
         'int exception_target_el(CPUARMState *env);\n'
         'bool gen5w_try_a32_svc(CPUARMState *env, uint32_t syndrome);')
    edit('target/arm/helper.c', 'static int aarch64_regnum(CPUARMState *env, int aarch32_reg)', '''
bool gen5w_try_a32_svc(CPUARMState *env, uint32_t syndrome)
{
    ARMCPU *cpu = env_archcpu(env);
    CPUState *cs = env_cpu(env);

    /* A normal AArch32 SVC to EL1 changes only this CPU's state. Leave
     * redirects, active PMU hooks and instrumented runs on the regular path. */
    if (!gen5w_android_fast_active(env) || arm_el_is_aa64(env, 1) ||
        (arm_hcr_el2_eff(env) & HCR_TGE) || cs->singlestep_enabled ||
        qemu_loglevel_mask(CPU_LOG_INT) ||
        !gen5w_el_change_hook_idle(cpu, QLIST_FIRST(&cpu->pre_el_change_hooks),
                                   pmu_pre_el_change) ||
        !gen5w_el_change_hook_idle(cpu, QLIST_FIRST(&cpu->el_change_hooks),
                                   pmu_post_el_change)) {
        return false;
    }

    cs->exception_index = EXCP_SWI;
    env->exception.target_el = 1;
    env->exception.syndrome = syndrome;
    arm_cpu_do_interrupt_aarch32(cs);
    cs->exception_index = -1;
    trace_gen5w_fast_a32_svc();
    return true;
}

static int aarch64_regnum(CPUARMState *env, int aarch32_reg)'''.lstrip('\n'))
    edit('target/arm/tcg/op_helper.c', 'uint32_t HELPER(cpsr_read)(CPUARMState *env)', '''
void HELPER(gen5w_svc)(CPUARMState *env, uint32_t syndrome)
{
#ifndef CONFIG_USER_ONLY
    if (gen5w_try_a32_svc(env, syndrome)) {
        return;
    }
#endif
    raise_exception(env, EXCP_SWI, syndrome, exception_target_el(env));
}

uint32_t HELPER(cpsr_read)(CPUARMState *env)'''.lstrip('\n'))
    edit('target/arm/tcg/op_helper.c', 'void HELPER(pre_hvc)(CPUARMState *env)', '''
uint64_t HELPER(gen5w_read_counter)(CPUARMState *env, const void *rip)
{
    const ARMCPRegInfo *ri = rip;

    /*
     * CNTPCT/CNTVCT read per-vCPU registers and the seqlock-protected VM
     * clock. Neither read changes timer state. Translation retains the
     * CP15 access check and uses the ordinary helper with icount.
     */
    trace_gen5w_fast_a32_counter();
    return ri->readfn(env, ri);
}

void HELPER(pre_hvc)(CPUARMState *env)'''.lstrip('\n'))
    edit('target/arm/tcg/op_helper.c', '''
    bql_lock();
    arm_call_pre_el_change_hook(env_archcpu(env));
    bql_unlock();

    mask = aarch32_cpsr_valid_mask''', '''
    ARMCPU *cpu = env_archcpu(env);
    if (!gen5w_el_change_hook_idle(cpu, QLIST_FIRST(&cpu->pre_el_change_hooks),
                                   pmu_pre_el_change)) {
        BQL_LOCK_GUARD();
        arm_call_pre_el_change_hook(cpu);
    }

    mask = aarch32_cpsr_valid_mask''')
    edit('target/arm/tcg/op_helper.c', '''
    bql_lock();
    arm_call_el_change_hook(env_archcpu(env));
    bql_unlock();
}
''', '''
    if (!gen5w_el_change_hook_idle(cpu, QLIST_FIRST(&cpu->el_change_hooks),
                                   pmu_post_el_change)) {
        BQL_LOCK_GUARD();
        arm_call_el_change_hook(cpu);
    }
}
''')
    edit('target/arm/tcg/translate.c', '''    if (ri->type & ARM_CP_IO) {
        /* I/O operations must end the TB here (whether read or write) */''', '''
    /*
     * CNTPCT and CNTVCT keep the regular CP15 privilege and timer-offset
     * checks. A live VM-clock read in Fast Mode needs neither an I/O TB
     * boundary nor the global device lock.
     */
    bool fast_counter = isread && is64 && cpnum == 15 && crm == 14 &&
        (opc1 == 0 || opc1 == 1) && (ri->type & ARM_CP_IO) &&
        !(tb_cflags(s->base.tb) & CF_USE_ICOUNT) &&
        EX_TBFLAG_A32(arm_tbflags_from_tb(s->base.tb), GEN5W_ANDROID_FAST);
    if ((ri->type & ARM_CP_IO) && !fast_counter) {
        /* I/O operations must end the TB here (whether read or write) */'''.lstrip('\n'))
    edit('target/arm/tcg/translate.c',
         '                gen_helper_get_cp_reg64(tmp64, tcg_env, tcg_ri);', '''
                if (fast_counter) {
                    gen_helper_gen5w_read_counter(tmp64, tcg_env, tcg_ri);
                } else {
                    gen_helper_get_cp_reg64(tmp64, tcg_env, tcg_ri);
                }'''.lstrip('\n'))
    edit('target/arm/tcg/translate.c', '''
        case DISAS_SWI:
            gen_exception(EXCP_SWI, syn_aa32_svc(dc->svc_imm, dc->thumb));
            break;
        case DISAS_HVC:''', '''
        case DISAS_SWI: {
            uint32_t syndrome = syn_aa32_svc(dc->svc_imm, dc->thumb);
            if (!(tb_cflags(dcbase->tb) & (CF_USE_ICOUNT | CF_SINGLE_STEP)) &&
                EX_TBFLAG_A32(arm_tbflags_from_tb(dcbase->tb),
                              GEN5W_ANDROID_FAST)) {
                gen_helper_gen5w_svc(tcg_env, tcg_constant_i32(syndrome));
                /* Check pending interrupts before entering the kernel. */
                tcg_gen_exit_tb(NULL, 0);
            } else {
                gen_exception(EXCP_SWI, syndrome);
            }
            break;
        }
        case DISAS_HVC:''')
    edit('include/tcg/tcg.h', '    TCGType addr_type;            /* TCG_TYPE_I32 or TCG_TYPE_I64 */',
         '    TCGType addr_type;            /* TCG_TYPE_I32 or TCG_TYPE_I64 */\n'
         '#if defined(__APPLE__) && defined(__aarch64__)\n'
         '    bool gen5w_pair_tlb;          /* Adjacent data tag and addend. */\n'
         '#endif')
    edit('target/arm/tcg/translate.c',
         '    translator_loop(cpu, tb, max_insns, pc, host_pc, ops, &dc.base);',
         '''#if defined(__APPLE__) && defined(__aarch64__)
    tcg_ctx->gen5w_pair_tlb = !EX_TBFLAG_ANY(tb_flags, AARCH64_STATE) &&
        EX_TBFLAG_A32(tb_flags, GEN5W_ANDROID_FAST);
#endif
    translator_loop(cpu, tb, max_insns, pc, host_pc, ops, &dc.base);''')
    edit('include/exec/tlb-common.h', '''        uintptr_t addr_read;
        uintptr_t addr_write;''', '''        uintptr_t addr_read;
#if defined(__APPLE__) && defined(__aarch64__)
        /* An LDP can fetch either data tag together with the addend. */
        uintptr_t addend;
#endif
        uintptr_t addr_write;''')
    edit('include/exec/tlb-common.h', '''        uintptr_t addr_code;
        /*
         * Addend to virtual address to get host address.  IO accesses
         * use the corresponding iotlb value.
         */
        uintptr_t addend;''', '''        uintptr_t addr_code;
#if !defined(__APPLE__) || !defined(__aarch64__)
        /*
         * Addend to virtual address to get host address.  IO accesses
         * use the corresponding iotlb value.
         */
        uintptr_t addend;
#endif''')
    edit('accel/tcg/cputlb.c', '''static inline uint64_t tlb_read_idx(const CPUTLBEntry *entry,
                                    MMUAccessType access_type)
{
    /* Do not rearrange the CPUTLBEntry structure members. */
    QEMU_BUILD_BUG_ON(offsetof(CPUTLBEntry, addr_read) !=
                      MMU_DATA_LOAD * sizeof(uintptr_t));
    QEMU_BUILD_BUG_ON(offsetof(CPUTLBEntry, addr_write) !=
                      MMU_DATA_STORE * sizeof(uintptr_t));
    QEMU_BUILD_BUG_ON(offsetof(CPUTLBEntry, addr_code) !=
                      MMU_INST_FETCH * sizeof(uintptr_t));

    const uintptr_t *ptr = &entry->addr_idx[access_type];''', '''
static inline unsigned tlb_comparator_index(MMUAccessType access_type)
{
#if defined(__APPLE__) && defined(__aarch64__)
    return access_type + (access_type != MMU_DATA_LOAD);
#else
    return access_type;
#endif
}

static inline uint64_t tlb_read_idx(const CPUTLBEntry *entry,
                                    MMUAccessType access_type)
{
    const uintptr_t *ptr = &entry->addr_idx[tlb_comparator_index(access_type)];'''.lstrip('\n'))
    edit('accel/tcg/cputlb.c', '    ent->addr_idx[access_type] = address;',
         '    ent->addr_idx[tlb_comparator_index(access_type)] = address;')
    edit('include/accel/tcg/probe.h', '#ifndef CONFIG_USER_ONLY\n',
         '#ifndef CONFIG_USER_ONLY\n\n'
         'void *gen5w_tlb_read_words(CPUState *cpu, vaddr addr, int bytes, int mmu_idx);\n')
    edit('accel/tcg/cputlb.c', 'static bool victim_tlb_hit(CPUState *cpu, size_t mmu_idx, size_t index,',
         '''
void *gen5w_tlb_read_words(CPUState *cpu, vaddr addr, int bytes, int mmu_idx)
{
    vaddr page = addr & TARGET_PAGE_MASK;
    if ((addr & 3) || (addr - page) + bytes > TARGET_PAGE_SIZE) {
        return NULL;
    }

    /* A single, already validated RAM TLB entry covers every word. Never
     * bypass a miss, device transaction, watchpoint or slow-path check. */
    const CPUTLBEntry *entry = tlb_entry(cpu, mmu_idx, addr);
    if (tlb_read_idx(entry, MMU_DATA_LOAD) != page) {
        return NULL;
    }
    return (void *)(uintptr_t)(addr + entry->addend);
}

static bool victim_tlb_hit(CPUState *cpu, size_t mmu_idx, size_t index,'''.lstrip('\n'))
    edit('target/arm/tcg/op_helper.c', 'void HELPER(gen5w_svc)(CPUARMState *env, uint32_t syndrome)',
         '''
void *HELPER(gen5w_ram_ldm)(CPUARMState *env, uint32_t addr, uint32_t words,
                           uint32_t mmu_idx)
{
#ifndef CONFIG_USER_ONLY
    void *host = gen5w_tlb_read_words(env_cpu(env), addr, words * 4, mmu_idx);
    if (host) {
        trace_gen5w_fast_a32_ldm(words);
    }
    return host;
#else
    return NULL;
#endif
}

void HELPER(gen5w_svc)(CPUARMState *env, uint32_t syndrome)'''.lstrip('\n'))
    edit('target/arm/tcg/translate.c', '''    loaded_base = false;
    loaded_var = NULL;

    for (i = j = 0; i < 16; i++) {''', '''
    loaded_base = false;
    loaded_var = NULL;

    TCGLabel *done = NULL;
    TCGv_i32 fast_pc = NULL;
    if (n >= 6 && !user && !(list & (1u << a->rn)) &&
        s->be_data == MO_LE && !s->sctlr_b && !s->base.plugin_enabled &&
        !(tb_cflags(s->base.tb) & CF_USE_ICOUNT) &&
        EX_TBFLAG_A32(arm_tbflags_from_tb(s->base.tb), GEN5W_ANDROID_FAST)) {
        TCGLabel *slow = gen_new_label();
        TCGv_ptr host = tcg_temp_new_ptr();
        done = gen_new_label();
        if (list & (1u << 15)) {
            fast_pc = tcg_temp_new_i32();
        }
        gen_helper_gen5w_ram_ldm(host, tcg_env, addr, tcg_constant_i32(n),
                                 tcg_constant_i32(mem_idx));
        tcg_gen_brcondi_ptr(TCG_COND_EQ, host, 0, slow);
        for (int offset = 0, regs = list; regs; regs &= regs - 1, offset += 4) {
            tmp = tcg_temp_new_i32();
            tcg_gen_ld_i32(tmp, host, offset);
            int reg = ctz32(regs);
            if (reg == 15) {
                tcg_gen_mov_i32(fast_pc, tmp);
            } else {
                store_reg_from_load(s, reg, tmp);
            }
        }
        tcg_gen_addi_i32(addr, addr, (n - 1) * 4);
        tcg_gen_br(done);
        gen_set_label(slow);
    }

    for (i = j = 0; i < 16; i++) {'''.lstrip('\n'))
    edit('target/arm/tcg/translate.c',
         '        } else if (i == 15 && exc_return) {\n',
         '        } else if (i == 15 && fast_pc) {\n'
         '            tcg_gen_mov_i32(fast_pc, tmp);\n'
         '        } else if (i == 15 && exc_return) {\n')
    edit('target/arm/tcg/translate.c',
         '    op_addr_block_post(s, a, addr, n);\n\n    if (loaded_base) {',
         '    if (done) {\n'
         '        gen_set_label(done);\n'
         '    }\n'
         '    if (fast_pc) {\n'
         '        if (exc_return) {\n'
         '            store_pc_exc_ret(s, fast_pc);\n'
         '        } else {\n'
         '            store_reg_from_load(s, 15, fast_pc);\n'
         '        }\n'
         '    }\n'
         '    op_addr_block_post(s, a, addr, n);\n\n    if (loaded_base) {')
    edit('tcg/aarch64/tcg-target.c.inc', '''        tcg_out_ld(s, addr_type, TCG_REG_TMP0, TCG_REG_TMP1,
                   is_ld ? offsetof(CPUTLBEntry, addr_read)
                         : offsetof(CPUTLBEntry, addr_write));
        tcg_out_ld(s, TCG_TYPE_PTR, TCG_REG_TMP1, TCG_REG_TMP1,
                   offsetof(CPUTLBEntry, addend));''', '''
#ifdef __APPLE__
        if (s->gen5w_pair_tlb) {
            QEMU_BUILD_BUG_ON(offsetof(CPUTLBEntry, addr_read) + 8 !=
                              offsetof(CPUTLBEntry, addend));
            QEMU_BUILD_BUG_ON(offsetof(CPUTLBEntry, addend) + 8 !=
                              offsetof(CPUTLBEntry, addr_write));
            tcg_out_insn(s, 3314, LDP,
                         is_ld ? TCG_REG_TMP0 : TCG_REG_TMP1,
                         is_ld ? TCG_REG_TMP1 : TCG_REG_TMP0, TCG_REG_TMP1,
                         is_ld ? offsetof(CPUTLBEntry, addr_read)
                               : offsetof(CPUTLBEntry, addend), 1, 0);
        } else
#endif
        {
            tcg_out_ld(s, addr_type, TCG_REG_TMP0, TCG_REG_TMP1,
                       is_ld ? offsetof(CPUTLBEntry, addr_read)
                             : offsetof(CPUTLBEntry, addr_write));
            tcg_out_ld(s, TCG_TYPE_PTR, TCG_REG_TMP1, TCG_REG_TMP1,
                       offsetof(CPUTLBEntry, addend));
        }'''.lstrip('\n'))

    edit('include/hw/core/cpu.h', '            bool guarded;\n',
         '            bool guarded;\n'
         '            bool gen5w_global_ttbr1;\n')
    edit('target/arm/ptw.c', '''    result->f.phys_addr = descaddr;
    result->f.lg_page_size = ctz64(page_size);''', '''    /*
     * A nonsecure AArch32 TTBR1 global mapping is independent of TTBR0
     * and the current ASID. Record the descriptor's nG bit here, after
     * the walk has selected the root and resolved the final leaf.
     */
    result->f.extra.arm.gen5w_global_ttbr1 =
        param.select == 1 && mmu_idx == ARMMMUIdx_Stage1_E1 &&
        ptw->in_space == ARMSS_NonSecure && !aarch64 &&
        !(descriptor & (1ull << 11)) &&
        gen5w_android_fast_active(env) &&
        !(arm_hcr_el2_eff(env) & (HCR_VM | HCR_DC));
    result->f.phys_addr = descaddr;
    result->f.lg_page_size = ctz64(page_size);''')
    edit('include/exec/cputlb.h',
         'void tlb_flush_by_mmuidx(CPUState *cpu, uint16_t idxmap);',
         'void tlb_flush_by_mmuidx(CPUState *cpu, uint16_t idxmap);\n'
         'unsigned gen5w_tlb_switch_asid(CPUState *cpu, int kernel_idx);')
    cputlb = src / 'accel/tcg/cputlb.c'
    old_asid = 'unsigned gen5w_tlb_switch_asid(CPUState *cpu, int kernel_idx)\n{\n    CPUTLBDesc *desc'
    cputlb_source = cputlb.read_text()
    if old_asid in cputlb_source:
        start = cputlb_source.index(old_asid)
        stop = cputlb_source.index('/* Called with tlb_c.lock held */', start)
        cputlb.write_text(cputlb_source[:start] + cputlb_source[stop:])
    edit('accel/tcg/cputlb.c', '/* Called with tlb_c.lock held */\n'
         'static bool tlb_flush_entry_mask_locked(',
         '''
/*
 * Only the vCPU that owns this TLB may switch its ASID. Use the normal
 * flush for every other regime and for large TLBs where scanning would
 * cost more than re-filling the hot kernel entries.
 */
static unsigned gen5w_tlb_switch_asid_inner(CPUState *cpu, int kernel_idx)
{
    CPUTLBDesc *desc = &cpu->neg.tlb.d[kernel_idx];
    CPUTLBDescFast *fast = &cpu->neg.tlb.f[kernel_idx];
    size_t entries = tlb_n_entries(fast);
    unsigned retained = 0;

    if (entries > 1024) {
        tlb_flush(cpu);
        return 0;
    }

    assert_cpu_is_self(cpu);
    qemu_spin_lock(&cpu->neg.tlb.c.lock);
    if (!(cpu->neg.tlb.c.dirty & (1u << kernel_idx))) {
        qemu_spin_unlock(&cpu->neg.tlb.c.lock);
        tlb_flush(cpu);
        return 0;
    }
    for (size_t i = 0; i < entries; i++) {
        CPUTLBEntry *entry = &fast->table[i];
        if (tlb_entry_is_empty(entry)) {
            continue;
        }
        if (desc->fulltlb[i].extra.arm.gen5w_global_ttbr1) {
            retained++;
        } else {
            memset(entry, -1, sizeof(*entry));
        }
    }
    /*
     * Dropping every victim entry is cheap. Keep the existing large-page
     * range tracking so a later guest TLBI can invalidate the survivors.
     */
    memset(desc->vtable, -1, sizeof(desc->vtable));
    desc->n_used_entries = retained;
    qemu_spin_unlock(&cpu->neg.tlb.c.lock);
    tlb_flush_by_mmuidx(cpu, ALL_MMUIDX_BITS & ~(1u << kernel_idx));
    return retained;
}

unsigned gen5w_tlb_switch_asid(CPUState *cpu, int kernel_idx)
{
#if defined(__APPLE__) && defined(__aarch64__)
    /* The shadow is tagged with both TTBRs and the ASID. A software
     * address-space switch is distinct from guest TLB maintenance. */
    uint64_t epoch = cpu->gen5w_hvf_mmu_epoch;
#endif
    unsigned retained = gen5w_tlb_switch_asid_inner(cpu, kernel_idx);
#if defined(__APPLE__) && defined(__aarch64__)
    cpu->gen5w_hvf_mmu_epoch = epoch;
#endif
    return retained;
}

/* Called with tlb_c.lock held */
static bool tlb_flush_entry_mask_locked('''.lstrip('\n'))
    edit('target/arm/helper.c', '''    /* If the ASID changes (with a 64-bit write), we must flush the TLB.  */
    if (cpreg_field_is_64bit(ri) &&
        extract64(raw_read(env, ri) ^ value, 48, 16) != 0) {
        ARMCPU *cpu = env_archcpu(env);
        tlb_flush(CPU(cpu));
    }
    raw_write(env, ri, value);''', '''    if (cpreg_field_is_64bit(ri)) {
        uint64_t changed = raw_read(env, ri) ^ value;
#if defined(CONFIG_TCG) && !defined(CONFIG_USER_ONLY)
        bool ttbr1 = ri->fieldoffset == offsetof(CPUARMState, cp15.ttbr1_ns);
        bool ttbr0 = ri->fieldoffset == offsetof(CPUARMState, cp15.ttbr0_ns);

        if ((ttbr0 || ttbr1) && gen5w_android_fast_active(env) &&
            (env->cp15.tcr_el[1] & TTBCR_EAE) &&
            extract32(env->cp15.tcr_el[1], 16, 3) && /* TTBCR.T1SZ */
            !(arm_hcr_el2_eff(env) & (HCR_VM | HCR_DC))) {
            if (ttbr1 && extract64(changed, 0, 48)) {
                tlb_flush(env_cpu(env));
            } else if (extract64(changed, 48, 16)) {
                unsigned retained = gen5w_tlb_switch_asid(
                    env_cpu(env), arm_to_core_mmu_idx(ARMMMUIdx_E10_1));
                trace_gen5w_fast_a32_asid(retained);
            }
        } else
#endif
        if (extract64(changed, 48, 16)) {
            tlb_flush(env_cpu(env));
        }
    }
    raw_write(env, ri, value);''')

    edit('target/arm/tcg/translate.h', '    int condjmp;',
         '    int condjmp;\n'
         '    bool gen5w_fallthrough;')
    edit('target/arm/tcg/translate.c',
         '    if (translator_use_goto_tb(&s->base, s->pc_curr + diff)) {',
         '    if (!(n == 0 && s->gen5w_fallthrough) &&\n'
         '        translator_use_goto_tb(&s->base, s->pc_curr + diff)) {')
    if 'static void gen_conditional_branch(' not in (src / 'target/arm/tcg/translate.c').read_text():
        edit('target/arm/tcg/translate.c', '''static bool trans_B(DisasContext *s, arg_i *a)
{
    gen_jmp(s, jmp_diff(s, a->imm));
    return true;
}''', '''/*
 * Keep the not-taken path of a forward branch in the same translation.
 * A taken branch uses the normal page-local chain. Reserve one slot for
 * this side exit, leaving the terminating instruction the fall-through
 * slot and the ordinary lookup path. Instruction counting and tracing
 * keep their original basic block boundaries.
 */
static void gen_conditional_branch(DisasContext *s, target_long diff)
{
    uint32_t cflags = tb_cflags(s->base.tb);
    bool extend = s->condjmp && !s->condexec_mask && !s->ss_active &&
                  !s->gen5w_fallthrough && !s->base.plugin_enabled &&
                  s->base.is_jmp == DISAS_NEXT &&
                  s->base.num_insns < s->base.max_insns &&
                  diff > curr_insn_len(s) &&
                  !(cflags & (CF_USE_ICOUNT | CF_NO_GOTO_TB | CF_SINGLE_STEP)) &&
                  EX_TBFLAG_A32(arm_tbflags_from_tb(s->base.tb),
                                GEN5W_ANDROID_FAST) &&
                  translator_use_goto_tb(&s->base, s->pc_curr + diff);

    gen_jmp(s, diff);
    if (extend) {
        set_disas_label(s, s->condlabel);
        s->condjmp = 0;
        s->gen5w_fallthrough = true;
        s->base.is_jmp = DISAS_NEXT;
    }
}

static bool trans_B(DisasContext *s, arg_i *a)
{
    gen_conditional_branch(s, jmp_diff(s, a->imm));
    return true;
}''')
    edit('target/arm/tcg/translate.c', '''    arm_skip_unless(s, a->cond);
    gen_jmp(s, jmp_diff(s, a->imm));''', '''    arm_skip_unless(s, a->cond);
    gen_conditional_branch(s, jmp_diff(s, a->imm));''')
    edit('target/arm/tcg/translate.c', '''                        tmp, 0, s->condlabel.label);
    gen_jmp(s, jmp_diff(s, a->imm));''', '''                        tmp, 0, s->condlabel.label);
    gen_conditional_branch(s, jmp_diff(s, a->imm));''')
    edit('target/arm/tcg/translate.c',
         '    dc->isar = &cpu->isar;\n    dc->condjmp = 0;\n',
         '    dc->isar = &cpu->isar;\n'
         '    dc->gen5w_fallthrough = false;\n'
         '    dc->condjmp = 0;\n')

    edit('include/tcg/tcg-op-common.h', 'void tcg_gen_lookup_and_goto_ptr(void);',
         'void tcg_gen_lookup_and_goto_ptr(void);\n'
         'void tcg_gen_lookup_and_goto_ptr_with(void (*lookup)(TCGv_ptr, TCGv_env));')
    edit('tcg/tcg-op.c', 'void tcg_gen_lookup_and_goto_ptr(void)\n{',
         'void tcg_gen_lookup_and_goto_ptr(void)\n'
         '{\n'
         '    tcg_gen_lookup_and_goto_ptr_with(gen_helper_lookup_tb_ptr);\n'
         '}\n\n'
         'void tcg_gen_lookup_and_goto_ptr_with(void (*lookup)(TCGv_ptr, TCGv_env))\n'
         '{')
    edit('tcg/tcg-op.c', '    gen_helper_lookup_tb_ptr(ptr, tcg_env);',
         '    lookup(ptr, tcg_env);')
    edit('include/accel/tcg/cpu-ops.h', 'struct TCGCPUOps {',
         'const void *gen5w_lookup_tb_state(CPUState *cpu, vaddr pc,\n'
         '                                  uint32_t flags, uint32_t flags2);\n\n'
         'struct TCGCPUOps {')
    cpu_exec = src / 'accel/tcg/cpu-exec.c'
    old_lookup = '    TranslationBlock *tb = tb_lookup(cpu, state);\n\n    return tb ? tb->tc.ptr : tcg_code_gen_epilogue;'
    new_lookup = '    TranslationBlock *tb = tb_lookup(cpu, state);\n#if defined(__APPLE__) && defined(__aarch64__) && !defined(CONFIG_USER_ONLY)\n    if (tb && tb->icount >= 12 && cpu->tcg_exec_fast_slice &&\n        !(++cpu->gen5w_hvf_indirect & 255)) {\n        cpu->gen5w_hvf_sample_pc = pc + 1;\n        return tcg_code_gen_epilogue;\n    }\n#endif\n\n    return tb ? tb->tc.ptr : tcg_code_gen_epilogue;'
    lookup_source = cpu_exec.read_text()
    if old_lookup in lookup_source and 'gen5w_lookup_tb_state' not in lookup_source:
        cpu_exec.write_text(lookup_source.replace(old_lookup, new_lookup, 1))
    edit('accel/tcg/cpu-exec.c',
         '/* Return the current PC from CPU, which may be cached in TB. */', '''
const void *gen5w_lookup_tb_state(CPUState *cpu, vaddr pc,
                                  uint32_t flags, uint32_t flags2)
{
    if (unlikely(cpu->singlestep_enabled || !QTAILQ_EMPTY(&cpu->breakpoints) ||
                 qatomic_read(&one_insn_per_tb) ||
                 qemu_loglevel_mask(CPU_LOG_TB_CPU | CPU_LOG_EXEC |
                                    CPU_LOG_TB_NOCHAIN))) {
        return HELPER(lookup_tb_ptr)(cpu_env(cpu));
    }

    cpu->neg.can_do_io = true;
    TCGTBCPUState state = {
        .pc = pc,
        .flags = flags,
        .cs_base = flags2,
        .cflags = cpu->tcg_cflags,
    };
    TranslationBlock *tb = tb_lookup(cpu, state);
#if defined(__APPLE__) && defined(__aarch64__) && !defined(CONFIG_USER_ONLY)
    if (tb && tb->icount >= 12 && cpu->tcg_exec_fast_slice &&
        !(++cpu->gen5w_hvf_indirect & 255)) {
        cpu->gen5w_hvf_sample_pc = pc + 1;
        return tcg_code_gen_epilogue;
    }
#endif

    return tb ? tb->tc.ptr : tcg_code_gen_epilogue;
}

/* Return the current PC from CPU, which may be cached in TB. */'''.lstrip('\n'))
    edit('target/arm/tcg/helper.h',
         'DEF_HELPER_FLAGS_2(gen5w_read_counter, TCG_CALL_NO_WG, i64, env, cptr)',
         'DEF_HELPER_FLAGS_2(gen5w_read_counter, TCG_CALL_NO_WG, i64, env, cptr)\n'
         'DEF_HELPER_FLAGS_1(gen5w_lookup_a32, TCG_CALL_NO_WG_SE, cptr, env)')
    edit('target/arm/tcg/op_helper.c', '#include "exec/helper-proto.h"',
         '#include "exec/helper-proto.h"\n'
         '#include "exec/helper-proto-common.h"\n'
         '#include "accel/tcg/cpu-ops.h"')
    edit('target/arm/tcg/op_helper.c',
         'uint64_t HELPER(gen5w_read_counter)(CPUARMState *env, const void *rip)', '''
const void *HELPER(gen5w_lookup_a32)(CPUARMState *env)
{
#ifndef CONFIG_DEBUG_TCG
    CPUARMTBFlags flags = env->hflags;

    /* Only the board's Cortex-A53s emit this exit. Changes to execution
     * regime and architectural single step still use the generic lookup. */
    if (!EX_TBFLAG_ANY(flags, AARCH64_STATE) &&
        !EX_TBFLAG_ANY(flags, SS_ACTIVE) &&
        EX_TBFLAG_A32(flags, GEN5W_ANDROID_FAST)) {
        DP_TBFLAG_A32(flags, VECLEN, env->vfp.vec_len);
        DP_TBFLAG_A32(flags, VECSTRIDE, env->vfp.vec_stride);
        DP_TBFLAG_A32(flags, VFPEN, (env->vfp.xregs[ARM_VFP_FPEXC] >> 30) & 1);
        DP_TBFLAG_AM32(flags, THUMB, env->thumb);
        DP_TBFLAG_AM32(flags, CONDEXEC, env->condexec_bits);
        return gen5w_lookup_tb_state(env_cpu(env), env->regs[15],
                                     flags.flags, flags.flags2);
    }
#endif
    return HELPER(lookup_tb_ptr)(env);
}

uint64_t HELPER(gen5w_read_counter)(CPUARMState *env, const void *rip)'''.lstrip('\n'))
    edit('target/arm/tcg/translate.c', '''static void gen_goto_ptr(void)
{
    tcg_gen_lookup_and_goto_ptr();
}''', '''static void gen_goto_ptr(DisasContext *s)
{
    if (EX_TBFLAG_A32(arm_tbflags_from_tb(s->base.tb), GEN5W_ANDROID_FAST)) {
        tcg_gen_lookup_and_goto_ptr_with(gen_helper_gen5w_lookup_a32);
    } else {
        tcg_gen_lookup_and_goto_ptr();
    }
}''')
    edit('target/arm/tcg/translate.c', '''        gen_update_pc(s, diff);
        gen_goto_ptr();
    }''', '''        gen_update_pc(s, diff);
        gen_goto_ptr(s);
    }''')
    edit('target/arm/tcg/translate.c', '''        gen_goto_ptr();
        s->base.is_jmp = DISAS_NORETURN;''', '''        gen_goto_ptr(s);
        s->base.is_jmp = DISAS_NORETURN;''')
    edit('target/arm/tcg/translate.c', '''        case DISAS_JUMP:
            gen_goto_ptr();''', '''        case DISAS_JUMP:
            gen_goto_ptr(dc);''')
