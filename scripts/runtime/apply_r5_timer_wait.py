"""Park exact, side-effect-free timer polling loops until the next guest event."""


def apply(src):
    def edit(name, before, after):
        path = src / name
        text = path.read_text()
        if after in text:
            return
        if text.count(before) != 1:
            raise RuntimeError(f'R5 timer wait hook anchor changed: {name}')
        path.write_text(text.replace(before, after, 1))

    edit('target/arm/cpu.h', '    QEMUTimer *wfxt_timer;',
         '''    QEMUTimer *wfxt_timer;
    bool gen5w_r5_poll_timer, gen5w_r5_fast_poll;''')
    edit('target/arm/cpu.c', '''static void arm_cpu_reset_hold(Object *obj, ResetType type)
{''', '''static void arm_cpu_reset_hold(Object *obj, ResetType type)
{
#ifndef CONFIG_USER_ONLY
    ARMCPU *poll_cpu = ARM_CPU(obj);
    if (poll_cpu->gen5w_r5_poll_timer && poll_cpu->wfxt_timer) {
        timer_del(poll_cpu->wfxt_timer);
    }
#endif''')
    edit('target/arm/cpu.c', '    if (tcg_enabled() && cpu_isar_feature(aa64_wfxt, cpu)) {',
         '''    if (tcg_enabled() && (cpu->gen5w_r5_poll_timer ||
                          cpu_isar_feature(aa64_wfxt, cpu))) {''')
    edit('target/arm/machine.c', '#include "qemu/osdep.h"',
         '#include "qemu/osdep.h"\n#include "qemu/timer.h"')
    edit('target/arm/machine.c', '    return cpu->wfxt_timer;',
         '''    return cpu->wfxt_timer &&
           (!cpu->gen5w_r5_poll_timer || timer_pending(cpu->wfxt_timer));''')

    edit('include/system/memory.h',
         '    bool (*try_noop_write_u32)(void *opaque, hwaddr addr, uint32_t value);',
         '''    bool (*try_noop_write_u32)(void *opaque, hwaddr addr, uint32_t value);
    int64_t (*poll_u32_deadline)(void *opaque, hwaddr addr, uint32_t threshold);''')
    edit('include/system/memory.h', 'MemTxResult memory_region_dispatch_read(MemoryRegion *mr,',
         '''int64_t memory_region_poll_u32_deadline(MemoryRegion *mr, hwaddr addr,
                                         uint32_t threshold);
MemTxResult memory_region_dispatch_read(MemoryRegion *mr,''')
    edit('system/physmem.c', 'static MemTxResult subpage_read(void *opaque, hwaddr addr, uint64_t *data,',
         '''int64_t memory_region_poll_u32_deadline(MemoryRegion *mr, hwaddr addr,
                                         uint32_t threshold)
{
    mr = memory_region_resolve_u32(mr, &addr);
    if (!mr || !mr->ops || !mr->ops->poll_u32_deadline || (addr & 3)) {
        return 0;
    }
    return mr->ops->poll_u32_deadline(mr->opaque, addr, threshold);
}

static MemTxResult subpage_read(void *opaque, hwaddr addr, uint64_t *data,''')
    edit('include/accel/tcg/probe.h', 'int gen5w_probe_store_page(CPUArchState *env, vaddr addr, int size,',
         '''int64_t gen5w_poll_u32_deadline(CPUArchState *env, vaddr addr, int mmu_idx,
                                uint32_t threshold);

int gen5w_probe_store_page(CPUArchState *env, vaddr addr, int size,''')
    edit('accel/tcg/cputlb.c', '/* A writable mirror must never implicitly dirty or unprotect a page. */',
         '''int64_t gen5w_poll_u32_deadline(CPUArchState *env, vaddr addr, int mmu_idx,
                                uint32_t threshold)
{
    CPUTLBEntryFull *full;
    void *host;
    int flags = probe_access_full(env, addr, 4, MMU_DATA_LOAD, mmu_idx,
                                  true, &host, &full, 0);
    if (flags != TLB_MMIO || !full) {
        return 0;
    }

    CPUState *cpu = env_cpu(env);
    MemoryRegionSection *section = iotlb_to_section(cpu, full->xlat_section,
                                                     full->attrs);
    hwaddr offset = (full->xlat_section & TARGET_PAGE_MASK) + addr;
    return memory_region_poll_u32_deadline(section->mr, offset, threshold);
}

/* A writable mirror must never implicitly dirty or unprotect a page. */''')
    trace = src / 'target/arm/trace-events'
    event = 'gen5w_r5_poll_wait(uint32_t pc) "pc=0x%" PRIx32\n'
    if event not in trace.read_text():
        with trace.open('a') as output:
            output.write(event)

    edit('target/arm/tcg/helper.h', 'DEF_HELPER_2(gen5w_sev, void, env, i32)',
         '''DEF_HELPER_2(gen5w_sev, void, env, i32)
DEF_HELPER_5(gen5w_wait_poll, void, env, i32, i32, i32, i32)''')
    edit('target/arm/tcg/op_helper.c', 'void HELPER(gen5w_sev)(CPUARMState *env, uint32_t local)',
         '''void HELPER(gen5w_wait_poll)(CPUARMState *env, uint32_t address,
                            uint32_t threshold, uint32_t mmu_idx, uint32_t next)
{
#ifndef CONFIG_USER_ONLY
    CPUState *cs = env_cpu(env);
    ARMCPU *cpu = env_archcpu(env);
    if ((address & 3) || bql_locked() || cs->singlestep_enabled ||
        !QTAILQ_EMPTY(&cs->watchpoints) || !QTAILQ_EMPTY(&cs->breakpoints)) {
        return;
    }

    bql_lock();
    int64_t deadline = gen5w_poll_u32_deadline(env, address, mmu_idx, threshold);
    if (!deadline || cpu_has_work(cs)) {
        bql_unlock();
        return;
    }

    /* Park at the loop's load. IRQs, timer reprogramming or the virtual
     * deadline wake the original instruction stream to read the counter. */
    trace_gen5w_r5_poll_wait(next);
    timer_mod_ns(cpu->wfxt_timer, deadline);
    env->regs[15] = next;
    cs->exception_index = EXCP_HLT;
    cs->halted = 1;
    bql_unlock();
    cpu_loop_exit(cs);
#endif
}

void HELPER(gen5w_sev)(CPUARMState *env, uint32_t local)''')
    edit('target/arm/tcg/translate.h', '    bool gen5w_fallthrough;',
         '''    bool gen5w_fallthrough;
    bool gen5w_r5_fast_poll;
    uint32_t gen5w_previous_arm[2];''')
    edit('target/arm/tcg/translate.c', '    dc->isar = &cpu->isar;',
         '''    dc->gen5w_r5_fast_poll = cpu->gen5w_r5_fast_poll;
    dc->gen5w_previous_arm[0] = dc->gen5w_previous_arm[1] = 0;
    dc->isar = &cpu->isar;''')
    edit('target/arm/tcg/translate.c', '    disas_arm_insn(dc, insn);',
         '''    disas_arm_insn(dc, insn);
    dc->gen5w_previous_arm[0] = dc->gen5w_previous_arm[1];
    dc->gen5w_previous_arm[1] = insn;''')
    edit('target/arm/tcg/translate.c', '''static bool trans_B(DisasContext *s, arg_i *a)
{
    gen_conditional_branch(s, jmp_diff(s, a->imm));''',
         '''/*
 * A taken backward branch in an LDR; CMP; BLO polling loop has already
 * established the compared register and NZCV state. Only the device
 * callback can decide whether this particular address is safe to park on.
 */
static void gen5w_try_timer_wait(DisasContext *s)
{
    uint32_t ldr = s->gen5w_previous_arm[0];
    uint32_t cmp = s->gen5w_previous_arm[1];
    unsigned base = extract32(ldr, 16, 4);
    unsigned result = extract32(ldr, 12, 4);
    unsigned bound = cmp & 15;
    if (!s->gen5w_r5_fast_poll || s->thumb || s->ss_active ||
        s->be_data != MO_LE || s->base.plugin_enabled || !s->condjmp ||
        (tb_cflags(s->base.tb) & (CF_USE_ICOUNT | CF_NO_GOTO_TB |
                                 CF_SINGLE_STEP | CF_BP_PAGE |
                                 CF_NOIRQ | CF_MEMI_ONLY)) ||
        s->insn != 0x3afffffc || s->base.num_insns < 3 ||
        (ldr & 0xfff00000) != 0xe5900000 ||
        (cmp & 0xfff0fff0) != 0xe1500000 ||
        extract32(cmp, 16, 4) != result || result == base || result == bound ||
        base == 15 || bound == 15 || result == 15) {
        return;
    }

    TCGv_i32 address = load_reg(s, base);
    TCGv_i32 next = tcg_temp_new_i32();
    tcg_gen_addi_i32(address, address, ldr & 4095);
    gen_pc_plus_diff(s, next, -8);
    gen_helper_gen5w_wait_poll(tcg_env, address, load_reg(s, bound),
                              tcg_constant_i32(get_mem_index(s)), next);
}

static bool trans_B(DisasContext *s, arg_i *a)
{
    gen5w_try_timer_wait(s);
    gen_conditional_branch(s, jmp_diff(s, a->imm));''')
