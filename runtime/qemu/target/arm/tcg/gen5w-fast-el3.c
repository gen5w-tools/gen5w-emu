/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * Gen5W Cortex-A53 block translator. QEMU supplies architectural state and
 * validates guest translations. HVF executes generated A64 code.
 */
#include "qemu/osdep.h"
#include <Hypervisor/Hypervisor.h>
#include <libkern/OSCacheControl.h>
#include "qapi/error.h"
#include "qemu/error-report.h"
#include "qemu/log.h"
#include "qemu/plugin.h"
#include "qemu/bitops.h"
#include "qemu/bitmap.h"
#include "qemu/units.h"
#include "exec/translation-block.h"
#include "exec/target_page.h"
#include "target/arm/cpu.h"
#include "accel/tcg/cpu-mmu-index.h"
#include "accel/tcg/probe.h"
#include "target/arm/internals.h"
#include "gen5w-fast-el3.h"
#include "trace.h"

enum {
    MAX_INSNS = 64,
    MIN_REGION_INSNS = 6,
    MIN_A32_STRAIGHT_INSNS = 12,
    LOOP_LIMIT = 4096,
    BRK_EXIT_BASE = 0x4700,
    MAX_EXITS = MAX_INSNS * 4 + 1,
    CODE_SLOT_SIZE = 4096,
    CODE_SLOTS = 4096,
    CODE_WAYS = 4,
    MIRROR_RETURN = 19,
    MIRROR_TLBI = 20,
    STORE_EPOCH_PTR = 21,
    STORE_EPOCH_VALUE = 22,
    STORE_GUARD_TEMP = 24,
    A32_FRAME = 25,
    A32_EXIT = 26,
    A32_BUDGET = 27,
    MIRROR_FAULT_BRK = 0x4600,
    A32_EXIT_BRK = 0x4601,
    A32_EPILOGUE_OFFSET = 64,
    A32_RETURN_CHECK = 23,
    MIRROR_VECTOR_OFFSET = 2048,
    MIRROR_ROOTS = 16,
    MIRROR_ROOT_BYTES = 128 * KiB,
    MIRROR_TABLE_BYTES = MIRROR_ROOTS * MIRROR_ROOT_BYTES,
    MIRROR_DATA_SLOTS = 4096,
    MIRROR_VIRTUAL_PAGES = 128,
    MIRROR_IPA_STRIDE = 16 * MiB,
    MIRROR_RAM_IPA = UINT64_C(1) << 34,
};

typedef enum FastISA {
    FAST_A64,
    FAST_ARM,
    FAST_THUMB,
} FastISA;

typedef struct FastRegion {
    vaddr pc;
    hv_ipa_t entry, chain_entry;
    uint8_t source[MAX_INSNS * 4];
    uint16_t native_heads[MAX_INSNS];
    uint64_t guest_heads;
    FastISA isa;
    vaddr exits[MAX_EXITS];
    unsigned source_units, insns, nr_exits, trials;
    uint32_t regs, outputs, vectors, vector_outputs, scratch;
    int loop_reg;
    bool simd, reads_nzcv, writes_nzcv, loads, stores, avoid;
} FastRegion;

typedef struct FastLink {
    unsigned word, target;
    bool backward;
} FastLink;

typedef struct FastBlock {
    FastRegion *region;
    uint32_t code[CODE_SLOT_SIZE / sizeof(uint32_t)];
    unsigned offsets[MAX_INSNS];
    FastLink links[MAX_INSNS * 2];
    unsigned exit_links[MAX_EXITS];
    uint64_t pending, emitted;
    unsigned words, nr_links, limit, stride;
    unsigned epilogue, store_flag_at, chain_start;
    unsigned return_to, return_address_at, return_compare_at;
} FastBlock;

typedef struct FastMirrorKey {
    uint64_t ttbr0, ttbr1, tcr, sctlr, context, mair, hcr, epoch;
    uint64_t mmu_idx, store_epoch;
} FastMirrorKey;

typedef struct FastMirrorRoot {
    FastMirrorKey key;
    DECLARE_BITMAP(aliases, MIRROR_DATA_SLOTS);
    DECLARE_BITMAP(writable, MIRROR_DATA_SLOTS);
    unsigned bytes, pages;
    bool valid;
} FastMirrorRoot;

typedef struct FastA32LinkEntry {
    uint64_t key, entry, source, context;
} FastA32LinkEntry;

typedef struct FastA32Frame {
    uint64_t regs[16];
    uint64_t nzcv, exit, remaining;
    uint64_t current_region, chain_source, chain_context, chain_stores, chain_count;
    FastA32LinkEntry links[256];
} FastA32Frame;

typedef struct FastVCPU {
    CPUState *cpu;
    hv_vcpu_t id;
    hv_vcpu_exit_t *exit;
    void *code;
    hv_ipa_t ipa;
    unsigned used;
    FastRegion cache[CODE_SLOTS];
    uint8_t replacement[CODE_SLOTS / CODE_WAYS];
    uint64_t gpr_values[32];
    uint32_t gpr_valid;
    struct {
        uint32_t pc;
        unsigned count;
        FastISA isa;
    } hot[4096];
    uint64_t sctlr;
    uint64_t *tables, *store_epoch;
    FastA32Frame *frame;
    uint64_t running_store_epoch;
    uintptr_t running_source_page;
    uintptr_t running_source_target;
    uint64_t chain_serial;
    uint8_t source_snapshot[4096];
    vaddr fault_resume_pc;
    bool fault_resume, entered_write_region;
    hv_ipa_t table_ipa;
    FastMirrorRoot roots[MIRROR_ROOTS];
    unsigned root_index, next_root, next_ram_slot;
    uintptr_t ram_alias[MIRROR_DATA_SLOTS];
    GHashTable *ram_slots;
    bool mirror_pressure;
    bool mirrored;
    bool ready;
} FastVCPU;

static size_t code_page_size;
static unsigned next_mapping;
static uintptr_t board_ram_start;
static size_t board_ram_size;
static bool board_ram_mapped;

void gen5w_fast_set_ram(void *base, size_t size)
{
    board_ram_start = (uintptr_t)base;
    board_ram_size = size;
    board_ram_mapped = hv_vm_map(base, MIRROR_RAM_IPA, size,
                                 HV_MEMORY_READ | HV_MEMORY_WRITE) == HV_SUCCESS;
    if (!board_ram_mapped) {
        warn_report("Fast Mode could not map the board DDR alias; using TCG for RAM accesses");
    }
}

static bool release_mirror(FastVCPU *vcpu);

static bool release_code(FastVCPU *vcpu)
{
    if (!vcpu->ipa) {
        return true;
    }
    if (!release_mirror(vcpu) ||
        hv_vm_unmap(vcpu->ipa, code_page_size) != HV_SUCCESS) {
        return false;
    }
    munmap(vcpu->code, code_page_size);
    vcpu->ipa = 0;
    return true;
}

static void fast_vcpu_free(void *opaque)
{
    FastVCPU *vcpu = opaque;
    release_code(vcpu);
    g_clear_pointer(&vcpu->ram_slots, g_hash_table_destroy);
    if (vcpu->exit) {
        hv_vcpu_destroy(vcpu->id);
    }
    g_free(vcpu);
}

static GPrivate fast_vcpu = G_PRIVATE_INIT(fast_vcpu_free);

bool gen5w_fast_el3_init(Error **errp)
{
    hv_return_t ret = hv_vm_create(NULL);
    if (ret != HV_SUCCESS) {
        error_setg(errp, "Fast Mode could not create an Apple Hypervisor VM "
                   "(0x%x); check host support and QEMU's hypervisor entitlement",
                   (unsigned)ret);
        return false;
    }
    code_page_size = ROUND_UP(CODE_SLOTS * CODE_SLOT_SIZE,
                              qemu_real_host_page_size());
    return true;
}

static FastVCPU *fast_vcpu_get(CPUState *cs)
{
    FastVCPU *vcpu = g_private_get(&fast_vcpu);
    hv_return_t ret;

    if (vcpu) {
        return vcpu;
    }

    vcpu = g_new0(FastVCPU, 1);
    vcpu->cpu = cs;
    g_private_set(&fast_vcpu, vcpu);
    ret = hv_vcpu_create(&vcpu->id, &vcpu->exit, NULL);
    if (ret != HV_SUCCESS) {
        goto fail;
    }
    ret = hv_vcpu_set_trap_debug_exceptions(vcpu->id, true);
    if (ret != HV_SUCCESS) {
        goto fail;
    }
    ret = hv_vcpu_get_sys_reg(vcpu->id, HV_SYS_REG_SCTLR_EL1, &vcpu->sctlr);
    if (ret != HV_SUCCESS) {
        goto fail;
    }
    ret = hv_vcpu_set_sys_reg(vcpu->id, HV_SYS_REG_SCTLR_EL1, vcpu->sctlr & ~SCTLR_M);
    if (ret != HV_SUCCESS) {
        goto fail;
    }

    /* The guest FP/AdvSIMD trap configuration is checked before translation. */
    ret = hv_vcpu_set_sys_reg(vcpu->id, HV_SYS_REG_CPACR_EL1, 3u << 20);
    if (ret != HV_SUCCESS) {
        goto fail;
    }
    ret = hv_vcpu_set_reg(vcpu->id, HV_REG_CPSR,
                          PSTATE_DAIF | PSTATE_MODE_EL1t);
    if (ret != HV_SUCCESS) {
        goto fail;
    }
    ret = hv_vcpu_set_vtimer_mask(vcpu->id, true);
    if (ret != HV_SUCCESS) {
        goto fail;
    }
    vcpu->ready = true;
    return vcpu;

fail:
    warn_report("Fast Mode could not initialize a vCPU (0x%x); using TCG",
                (unsigned)ret);
    return vcpu;
}

static bool allocate_code(FastVCPU *vcpu)
{
    if (!release_code(vcpu)) {
        vcpu->ready = false;
        return false;
    }

    vcpu->code = mmap(NULL, code_page_size, PROT_READ | PROT_WRITE,
                     MAP_SHARED | MAP_ANON, -1, 0);
    if (vcpu->code == MAP_FAILED) {
        return false;
    }
    hv_ipa_t ipa = (UINT64_C(1) << 33) +
                   (uint64_t)qatomic_fetch_inc(&next_mapping) * MIRROR_IPA_STRIDE;
    if (hv_vm_map(vcpu->code, ipa, code_page_size,
                  HV_MEMORY_READ | HV_MEMORY_EXEC) != HV_SUCCESS) {
        munmap(vcpu->code, code_page_size);
        return false;
    }

    vcpu->ipa = ipa;
    memset(vcpu->cache, 0, sizeof(vcpu->cache));
    memset(vcpu->replacement, 0, sizeof(vcpu->replacement));
    /* The first slot contains the private A64 TLB maintenance stub and vectors. */
    vcpu->used = 1;
    return true;
}

static void publish_code(FastVCPU *vcpu, FastBlock *block)
{
    /*
     * Keep executed code immutable and use a fresh IPA when recycling the
     * mapping. A cache entry can be replaced without overwriting host code.
     */
    unsigned offset = vcpu->used++ * CODE_SLOT_SIZE;
    size_t size = block->words * sizeof(uint32_t);
    if (block->region->isa != FAST_A64) {
        for (unsigned i = 0; i < block->region->nr_exits; i++) {
            unsigned word = block->exit_links[i];
            block->code[word] |=
                (block->epilogue - word) & 0x03ffffff;
        }
    }
    memcpy(vcpu->code + offset, block->code, size);
    sys_icache_invalidate(vcpu->code + offset, size);
    block->region->entry = vcpu->ipa + offset;
    block->region->chain_entry = vcpu->ipa + offset + block->chain_start * 4;
}

static void emit(FastBlock *block, uint32_t insn)
{
    assert(block->words < ARRAY_SIZE(block->code));
    block->code[block->words++] = insn;
}

static uint32_t gpr(unsigned reg)
{
    /* Most register fields encode ZR as 31. Track SP explicitly. */
    return reg == 31 ? 0 : UINT32_C(1) << reg;
}

static void emit_address(FastBlock *block, unsigned rd, uint64_t value)
{
    emit(block, 0xd2800000 | ((value & 0xffff) << 5) | rd);
    for (unsigned hw = 1; (value >>= 16) != 0; hw++) {
        if (value & 0xffff) {
            emit(block, 0xf2800000 | (hw << 21) |
                 ((value & 0xffff) << 5) | rd);
        }
    }
}

/* Relocate only base A53 scalar ops with no exception or memory effects. */
static bool emit_a64(FastBlock *block, uint32_t insn, vaddr pc)
{
    unsigned rd = insn & 31, rn = (insn >> 5) & 31, rm = (insn >> 16) & 31;
    bool wide = insn >> 31;
    FastRegion *region = block->region;
    uint32_t inputs, outputs = gpr(rd);

    if (region->simd && (insn & 0x9f20fc00) == 0x0e201c00) {
        /* AND, BIC, ORR, ORN, EOR, BSL, BIT and BIF (vector forms). */
        region->vector_outputs |= 1u << rd;
        region->vectors |= (1u << rd) | (1u << rn) | (1u << rm);
        emit(block, insn);
        return true;
    }

    if (insn == 0xd503201f) { /* NOP */
        emit(block, insn);
        return true;
    }

    if ((insn & 0x1f000000) == 0x10000000) { /* ADR / ADRP */
        int64_t delta = sextract32(((insn >> 3) & 0x1ffffc) |
                                   ((insn >> 29) & 3), 0, 21);
        if (wide) {
            pc = (pc & ~UINT64_C(4095)) + delta * 4096;
        } else {
            pc += delta;
        }
        emit_address(block, rd, pc);
        inputs = 0;
    } else if ((insn & 0x1f800000) == 0x12800000) { /* MOVN/Z/K */
        unsigned opc = (insn >> 29) & 3, hw = (insn >> 21) & 3;
        if (opc == 1 || (!wide && hw >= 2)) {
            return false;
        }
        inputs = opc == 3 ? gpr(rd) : 0;
        emit(block, insn);
    } else if ((insn & 0x1f800000) == 0x11000000) { /* ADD/SUB immediate */
        inputs = 1u << rn;
        if (insn & (1u << 29)) {
            region->writes_nzcv = true;
        } else {
            outputs = 1u << rd;
        }
        emit(block, insn);
    } else if ((insn & 0x1f800000) == 0x12000000) { /* Logical immediate */
        unsigned n = (insn >> 22) & 1, imms = (insn >> 10) & 63;
        unsigned size = (n << 6) | (imms ^ 63);
        if ((!wide && n) || size < 2) {
            return false;
        }
        unsigned levels = (1u << (31 - clz32(size))) - 1;
        if ((imms & levels) == levels) {
            return false;
        }
        if (((insn >> 29) & 3) == 3) {
            region->writes_nzcv = true;
        } else {
            outputs = 1u << rd;
        }
        inputs = gpr(rn);
        emit(block, insn);
    } else if ((insn & 0x1f000000) == 0x0a000000 ||
               (insn & 0x1f200000) == 0x0b000000) {
        /* Logical and ADD/SUB shifted register */
        if ((!wide && (insn & (1u << 15))) ||
            ((insn & 0x01000000) && ((insn >> 22) & 3) == 3)) {
            return false;
        }
        if (insn & 0x01000000 ? insn & (1u << 29) : ((insn >> 29) & 3) == 3) {
            region->writes_nzcv = true;
        }
        inputs = gpr(rn) | gpr(rm);
        emit(block, insn);
    } else if ((insn & 0x1fe0fc00) == 0x1a000000 || /* ADC/SBC */
               (insn & 0x3fe00800) == 0x1a800000) { /* CSEL/CSINC/CSINV/CSNEG */
        region->reads_nzcv = true;
        if (!(insn & 0x00800000) && (insn & (1u << 29))) {
            region->writes_nzcv = true;
        }
        inputs = gpr(rn) | gpr(rm);
        emit(block, insn);
    } else if ((insn & 0x7fe00000) == 0x1b000000) { /* MADD/MSUB */
        inputs = gpr(rn) | gpr(rm) | gpr((insn >> 10) & 31);
        emit(block, insn);
    } else if ((insn & 0x1f800000) == 0x13000000) { /* SBFM/BFM/UBFM */
        if (((insn >> 22) & 1) != wide || ((insn >> 29) & 3) == 3 ||
            (!wide && (insn & 0x00208000))) {
            return false;
        }
        inputs = gpr(rn) | gpr(rd);
        emit(block, insn);
    } else {
        return false;
    }

    region->outputs |= outputs;
    region->regs |= inputs | outputs;
    return true;
}

static void emit_exit(FastBlock *block, vaddr pc)
{
    FastRegion *region = block->region;
    assert(region->nr_exits < MAX_EXITS);
    if (region->isa == FAST_A64) {
        emit(block, 0xd4200000 | ((BRK_EXIT_BASE + region->nr_exits) << 5));
    } else {
        emit(block, 0xd2800000 | (region->nr_exits << 5) | A32_EXIT);
        block->exit_links[region->nr_exits] = block->words;
        emit(block, 0x14000000); /* b to the shared epilogue */
    }
    region->exits[region->nr_exits++] = pc;
}

static void emit_a32_chain(FastBlock *block, vaddr target)
{
    FastRegion *region = block->region;
    if (region->vectors || QEMU_ALIGN_DOWN(target, TARGET_PAGE_SIZE) !=
        QEMU_ALIGN_DOWN(region->pc, TARGET_PAGE_SIZE)) {
        emit_exit(block, target);
        return;
    }

    region->scratch |= gpr(A32_RETURN_CHECK) | gpr(STORE_GUARD_TEMP) | gpr(A32_EXIT);
    uint64_t key = (uint32_t)target | ((uint64_t)region->isa << 32) |
                   ((uint64_t)region->simd << 34);
    emit_address(block, A32_EXIT, key);

    /* Hash the guest PC and look for a region published under this mirror root
     * and host source page. Three independent checks precede every native jump. */
    emit(block, 0x53021c00 | (A32_EXIT << 5) | A32_RETURN_CHECK); /* pc >> 2, 8 bits */
    emit(block, 0x530c1c00 | (A32_EXIT << 5) | STORE_GUARD_TEMP); /* pc >> 12, 8 bits */
    emit(block, 0xca000000 | (STORE_GUARD_TEMP << 16) |
                (A32_RETURN_CHECK << 5) | A32_RETURN_CHECK);
    emit(block, 0x53001c00 | (A32_RETURN_CHECK << 5) | A32_RETURN_CHECK);
    emit(block, 0x8b001400 | (A32_RETURN_CHECK << 16) |
                (A32_RETURN_CHECK << 5) | A32_RETURN_CHECK); /* index * 32 */
    emit(block, 0x8b000000 | (A32_RETURN_CHECK << 16) |
                (A32_FRAME << 5) | A32_RETURN_CHECK);

    unsigned misses[3];
    for (unsigned field = 0; field < 3; field++) {
        static const unsigned offsets[] = {
            offsetof(FastA32LinkEntry, key),
            offsetof(FastA32LinkEntry, source),
            offsetof(FastA32LinkEntry, context),
        };
        static const unsigned frame_offsets[] = {
            0, offsetof(FastA32Frame, chain_source),
            offsetof(FastA32Frame, chain_context),
        };
        emit(block, 0xf9400000 | (((offsetof(FastA32Frame, links) +
                                   offsets[field]) / 8) << 10) |
                    (A32_RETURN_CHECK << 5) | STORE_GUARD_TEMP);
        if (field) {
            emit(block, 0xf9400000 | ((frame_offsets[field] / 8) << 10) |
                        (A32_FRAME << 5) | A32_EXIT);
            emit(block, 0xeb00001f | (A32_EXIT << 16) | (STORE_GUARD_TEMP << 5));
        } else {
            emit(block, 0xeb00001f | (A32_EXIT << 16) | (STORE_GUARD_TEMP << 5));
        }
        misses[field] = block->words;
        emit(block, 0x54000001); /* b.ne fallback */
    }
    emit(block, 0xf9400000 | (((offsetof(FastA32Frame, links) +
                               offsetof(FastA32LinkEntry, entry)) / 8) << 10) |
                (A32_RETURN_CHECK << 5) | A32_RETURN_CHECK);
    emit(block, 0xd61f0000 | A32_RETURN_CHECK);
    unsigned fallback = block->words;
    for (unsigned i = 0; i < ARRAY_SIZE(misses); i++) {
        block->code[misses[i]] |= (fallback - misses[i]) << 5;
    }
    emit_exit(block, target);
}

static void emit_edge(FastBlock *block, unsigned from, int target)
{
    if (target < 0 || target >= block->limit) {
        vaddr pc = block->region->pc + (int64_t)target * block->stride;
        if (block->region->isa == FAST_A64) {
            emit_exit(block, pc);
        } else {
            emit_a32_chain(block, pc);
        }
        return;
    }

    /*
     * Every native cycle includes a backward edge. Bound its execution and
     * resume at the branch target when QEMU needs another dispatch.
     */
    bool backward = target <= from;
    if (backward) {
        emit(block, 0xd1000400); /* sub xScratch, xScratch, #1 */
        emit(block, block->region->isa == FAST_A64 ? 0xb5000040 :
                                                   0xb5000060); /* cbnz */
        emit_exit(block, block->region->pc + (int64_t)target * block->stride);
    }
    assert(block->nr_links < ARRAY_SIZE(block->links));
    block->links[block->nr_links++] = (FastLink) {
        .word = block->words, .target = target, .backward = backward,
    };
    emit(block, 0x14000000);
    block->pending |= UINT64_C(1) << target;
}

/*
 * Emit the taken edge inline and continue along the fallthrough when the
 * condition fails. Return 0 for nonbranches, 1 for conditional branches,
 * and 2 for unconditional transfers.
 */
static unsigned emit_branch(FastBlock *block, uint32_t insn, unsigned index)
{
    uint32_t skip = 0;
    int delta;

    if ((insn & 0xff000010) == 0x54000000) { /* B.cond */
        delta = sextract32(insn, 5, 19);
        if ((insn & 15) < 14) {
            skip = 0x54000000 | ((insn & 15) ^ 1);
            block->region->reads_nzcv = true;
        }
    } else if ((insn & 0x7e000000) == 0x34000000) { /* CBZ / CBNZ */
        delta = sextract32(insn, 5, 19);
        skip = (insn & 0xff00001f) ^ 0x01000000;
        block->region->regs |= gpr(insn & 31);
    } else if ((insn & 0x7e000000) == 0x36000000) { /* TBZ / TBNZ */
        delta = sextract32(insn, 5, 14);
        skip = (insn & 0xfff8001f) ^ 0x01000000;
        block->region->regs |= gpr(insn & 31);
    } else if ((insn & 0x7c000000) == 0x14000000) { /* B / BL */
        delta = sextract32(insn, 0, 26);
        if (insn >> 31) {
            emit_address(block, 30, block->region->pc + 4 * (index + 1));
            block->region->regs |= gpr(30);
            block->region->outputs |= gpr(30);
            int target = (int)index + delta;
            if (!block->return_to && index + 1 < block->limit &&
                target >= 0 && target < block->limit) {
                block->return_to = index + 1;
            }
        }
    } else if (insn == 0xd65f03c0 && block->return_to &&
               !block->return_compare_at) { /* RET x30 */
        /*
         * Link one hot return to its local caller. The guest link register
         * retains its architectural address. TCG handles other return targets.
         */
        block->region->regs |= gpr(30);
        block->return_address_at = block->words;
        emit_address(block, 0, block->region->pc + block->return_to * 4);
        block->return_compare_at = block->words;
        emit(block, 0xca1e0000); /* eor xScratch, xScratch, x30 */
        unsigned skip_at = block->words;
        emit(block, 0xb5000000); /* cbnz xScratch, fallback */
        emit_edge(block, index, block->return_to);
        block->code[skip_at] |= (block->words - skip_at) << 5;
        emit_exit(block, block->region->pc + index * 4);
        return 2;
    } else {
        return 0;
    }

    unsigned skip_at = block->words;
    if (skip) {
        emit(block, skip);
    }
    emit_edge(block, index, (int)index + delta);
    if (skip) {
        block->code[skip_at] |= (block->words - skip_at) << 5;
    }
    return skip ? 1 : 2;
}

#include "gen5w-fast-el3-a32.inc"

static uint32_t a32_frame_pair(uint32_t op, unsigned r)
{
    return op | (r << 15) | ((r + 1) << 10) | (A32_FRAME << 5) | r;
}

static uint32_t a32_frame_reg(uint32_t op, size_t offset, unsigned r)
{
    return op | ((offset / 8) << 10) | (A32_FRAME << 5) | r;
}

static void emit_a32_prologue(FastBlock *block)
{
    for (unsigned r = 0; r < 14; r += 2) {
        emit(block, a32_frame_pair(0xa9400000, r)); /* ldp */
    }
    emit(block, a32_frame_reg(0xf9400000, 14 * 8, 14));
    emit(block, a32_frame_reg(0xf9400000, offsetof(FastA32Frame, nzcv), A32_EXIT));
    emit(block, 0xd51b4200 | A32_EXIT); /* msr nzcv */
    block->chain_start = block->words;
    emit(block, 0xd2800000 | (LOOP_LIMIT << 5) | A32_BUDGET);
    emit_address(block, A32_EXIT, (uintptr_t)block->region);
    emit(block, a32_frame_reg(0xf9000000, offsetof(FastA32Frame, current_region),
                             A32_EXIT));
    emit(block, a32_frame_reg(0xf9400000, offsetof(FastA32Frame, chain_count),
                             A32_EXIT));
    emit(block, 0x91000400 | (A32_EXIT << 5) | A32_EXIT); /* add xExit,xExit,#1 */
    emit(block, a32_frame_reg(0xf9000000, offsetof(FastA32Frame, chain_count),
                             A32_EXIT));
    block->store_flag_at = block->words;
    emit(block, 0xd503201f);
    emit(block, 0xd503201f);
}

static void emit_a32_epilogue(FastBlock *block)
{
    FastRegion *region = block->region;
    block->epilogue = block->words;

    for (unsigned r = 0; r < 14; r += 2) {
        emit(block, a32_frame_pair(0xa9000000, r)); /* stp */
    }
    emit(block, a32_frame_reg(0xf9000000, 14 * 8, 14));
    emit(block, a32_frame_reg(0xf9000000, offsetof(FastA32Frame, exit), A32_EXIT));
    if (region->loop_reg >= 0) {
        emit(block, a32_frame_reg(0xf9000000, offsetof(FastA32Frame, remaining),
                                 A32_BUDGET));
    }
    emit(block, 0xd53b4200 | A32_EXIT);
    emit(block, a32_frame_reg(0xf9000000, offsetof(FastA32Frame, nzcv), A32_EXIT));
    emit(block, 0xd4200000 | (A32_EXIT_BRK << 5));
}

static void build_region(FastBlock *block, const void *code)
{
    FastRegion *region = block->region;

    if (region->isa != FAST_A64) {
        emit_a32_prologue(block);
        region->scratch |= gpr(A32_FRAME) | gpr(A32_EXIT) | gpr(A32_BUDGET);
    }
    block->pending = 1;
    memcpy(region->source, code, block->limit * block->stride);
    while (block->pending & ~block->emitted) {
        unsigned index = ctz64(block->pending & ~block->emitted);

        /* Emit a straight-line path, then pick up its unvisited successors. */
        for (;;) {
            uint64_t bit = UINT64_C(1) << index;
            const uint8_t *source = region->source + index * block->stride;
            vaddr pc = region->pc + index * block->stride;
            unsigned width = 1;
            unsigned branch;

            block->emitted |= bit;
            block->offsets[index] = block->words;
            region->native_heads[index] = block->words;
            region->guest_heads |= bit;
            if (block->words + MAX_INSNS + 32 >= ARRAY_SIZE(block->code)) {
                emit_exit(block, pc);
                region->source_units = MAX(region->source_units, index + 1);
                break;
            }
            if (region->isa == FAST_THUMB) {
                uint16_t first = lduw_le_p(source);
                if (first >= 0xe800) {
                    if (index + 1 == block->limit) {
                        emit_exit(block, pc);
                        region->source_units = MAX(region->source_units, index + 1);
                        break;
                    }
                    width = 2;
                }
                uint32_t insn = width == 2 ?
                    ((uint32_t)first << 16) | lduw_le_p(source + 2) : first;
                branch = emit_thumb(block, insn, width, index);
            } else {
                uint32_t insn = ldl_le_p(source);
                if (region->isa == FAST_A64) {
                    branch = emit_branch(block, insn, index);
                    if (!branch && emit_a64(block, insn, pc)) {
                        branch = 1;
                    }
                } else {
                    branch = emit_arm(block, insn, index);
                }
            }
            index += width;
            region->source_units = MAX(region->source_units, index);
            if (!branch) {
                emit_exit(block, pc);
                break;
            }
            region->insns++;
            if (branch == 2) {
                break;
            }
            if (index == block->limit ||
                (block->emitted & (UINT64_C(1) << index))) {
                emit_edge(block, index - width, index);
                break;
            }
        }
    }

    /* Scratch can be any register this region leaves untouched. */
    region->loop_reg = -1;
    if (region->loads || region->stores) {
        region->scratch |= gpr(MIRROR_RETURN) | gpr(MIRROR_TLBI);
    }
    uint32_t spare = ~(region->regs | region->scratch) & 0x7fffffff;
    for (unsigned i = 0; i < block->nr_links; i++) {
        const FastLink *link = &block->links[i];
        unsigned word = link->word;
        if (link->backward) {
            if (!spare) {
                region->insns = 0;
                return;
            }
            unsigned reg = region->isa == FAST_A64 ? ctz32(spare) : A32_BUDGET;
            region->loop_reg = reg;
            region->scratch |= gpr(reg);
            unsigned budget = word - (region->isa == FAST_A64 ? 3 : 4);
            block->code[budget] |= (reg << 5) | reg;
            block->code[budget + 1] |= reg;
        }
        block->code[word] |= (block->offsets[link->target] - word) & 0x03ffffff;
    }

    if (block->return_compare_at) {
        if (region->loop_reg >= 0) {
            spare &= ~gpr(region->loop_reg);
        }
        if (!spare) {
            region->insns = 0;
            return;
        }
        unsigned reg = ctz32(spare);
        region->scratch |= gpr(reg);
        unsigned cmp = block->return_compare_at;
        for (unsigned word = block->return_address_at; word < cmp; word++) {
            block->code[word] |= reg;
        }
        block->code[cmp] |= (reg << 5) | reg;
        block->code[cmp + 1] |= reg;
    }

    if (region->isa != FAST_A64) {
        for (unsigned r = 0; r < 14; r += 2) {
            if (!(region->regs & (gpr(r) | gpr(r + 1)))) {
                block->code[r / 2] = 0xd503201f;
            }
        }
        if (!(region->regs & gpr(14))) {
            block->code[7] = 0xd503201f;
        }
        if (!region->reads_nzcv) {
            block->code[8] = 0xd503201f;
            block->code[9] = 0xd503201f;
        }
        if (region->loop_reg < 0) {
            block->code[10] = 0xd503201f;
        }
        if (region->stores) {
            block->code[block->store_flag_at] = 0xd2800020 | A32_EXIT;
            block->code[block->store_flag_at + 1] =
                a32_frame_reg(0xf9000000, offsetof(FastA32Frame, chain_stores),
                              A32_EXIT);
        }
        emit_a32_epilogue(block);
    }
}

static FastRegion *find_region(FastVCPU *vcpu, vaddr pc, const void *code,
                               unsigned limit, FastISA isa, bool simd)
{
    unsigned stride = isa == FAST_THUMB ? 2 : 4;
    uint64_t hash = (pc >> 2) ^ (pc >> 12) ^ (pc >> 22);
    unsigned set = hash % (CODE_SLOTS / CODE_WAYS);

    for (unsigned way = 0; way < CODE_WAYS; way++) {
        FastRegion *candidate = &vcpu->cache[set * CODE_WAYS + way];
        if (candidate->source_units && candidate->pc == pc &&
            candidate->isa == isa && candidate->simd == simd &&
            candidate->source_units <= limit &&
            !memcmp(candidate->source, code,
                    candidate->source_units * stride)) {
            return candidate;
        }
    }
    return NULL;
}

static FastRegion *lookup_region(FastVCPU *vcpu, vaddr pc, const void *code,
                                 unsigned limit, FastISA isa, bool simd)
{
    unsigned stride = isa == FAST_THUMB ? 2 : 4;
    uint64_t hash = (pc >> 2) ^ (pc >> 12) ^ (pc >> 22);
    unsigned set = hash % (CODE_SLOTS / CODE_WAYS);
    FastRegion *region = find_region(vcpu, pc, code, limit, isa, simd);
    FastRegion *empty = NULL;

    if (region) {
        return region;
    }
    /* Keep hot neighbors from evicting one another on every indirect sample. */
    for (unsigned way = 0; way < CODE_WAYS; way++) {
        FastRegion *candidate = &vcpu->cache[set * CODE_WAYS + way];
        if (!candidate->source_units && !empty) {
            empty = candidate;
        }
    }
    region = empty ? empty :
        &vcpu->cache[set * CODE_WAYS + vcpu->replacement[set]++ % CODE_WAYS];

    if ((!vcpu->ipa || vcpu->used == CODE_SLOTS) && !allocate_code(vcpu)) {
        return NULL;
    }
    *region = (FastRegion) { .pc = pc, .isa = isa, .simd = simd };
    FastBlock block = { .region = region, .limit = limit, .stride = stride };
    build_region(&block, code);
    /* Register transfer and vCPU entry dominate tiny straight-line regions. */
    unsigned minimum = isa == FAST_A64 ? MIN_REGION_INSNS : MIN_A32_STRAIGHT_INSNS;
    if (region->insns >= minimum || (region->insns >= 2 && region->loop_reg >= 0)) {
        publish_code(vcpu, &block);
    }
    return region;
}

static hv_return_t set_gpr(FastVCPU *vcpu, unsigned reg, uint64_t value)
{
    if (reg == 31) {
        return hv_vcpu_set_sys_reg(vcpu->id, HV_SYS_REG_SP_EL0, value);
    }
    return hv_vcpu_set_reg(vcpu->id, HV_REG_X0 + reg, value);
}

static hv_return_t get_gpr(FastVCPU *vcpu, unsigned reg, uint64_t *value)
{
    if (reg == 31) {
        return hv_vcpu_get_sys_reg(vcpu->id, HV_SYS_REG_SP_EL0, value);
    }
    return hv_vcpu_get_reg(vcpu->id, HV_REG_X0 + reg, value);
}

#include "gen5w-fast-el3-mirror.inc"

static bool run_region(FastVCPU *vcpu, CPUARMState *env,
                       FastRegion *region, const void *source)
{
    uint64_t result[32], nzcv = 0, remaining = LOOP_LIMIT;
    uintptr_t source_target = QEMU_ALIGN_DOWN((uintptr_t)source, TARGET_PAGE_SIZE);
    hv_simd_fp_uchar16_t vector_result[32];
    bool sync_nzcv = region->reads_nzcv || region->writes_nzcv;
    bool a32 = region->isa != FAST_A64;
    uint32_t psr = sync_nzcv ? (a32 ? cpsr_read(env) : pstate_read(env)) : 0;
    uint32_t host_psr = (psr & PSTATE_NZCV) | PSTATE_DAIF | PSTATE_MODE_EL1t;

    if (a32) {
        if (!allocate_mirror(vcpu) ||
            set_gpr(vcpu, A32_FRAME, vcpu->table_ipa + MIRROR_TABLE_BYTES +
                     qemu_real_host_page_size()) != HV_SUCCESS) {
            return false;
        }
        vcpu->gpr_valid = 0;
        for (unsigned r = 0; r < 15; r++) {
            vcpu->frame->regs[r] = env->regs[r];
        }
        vcpu->frame->nzcv = psr & PSTATE_NZCV;
        memcpy(vcpu->source_snapshot, (const void *)source_target, TARGET_PAGE_SIZE);
        smp_wmb();
    }
    for (uint32_t regs = a32 ? 0 : region->regs; regs; regs &= regs - 1) {
        unsigned r = ctz32(regs);
        uint64_t value = env->xregs[r];
        if ((vcpu->gpr_valid & (1u << r)) && vcpu->gpr_values[r] == value) {
            continue;
        }
        if (set_gpr(vcpu, r, value) != HV_SUCCESS) {
            return false;
        }
        vcpu->gpr_values[r] = value;
    }
    if (!a32) {
        vcpu->gpr_valid |= region->regs;
    }
    for (uint32_t regs = region->vectors; regs; regs &= regs - 1) {
        unsigned r = ctz32(regs);
        hv_simd_fp_uchar16_t value;
        memcpy(&value, &env->vfp.zregs[r], sizeof(value));
        if (hv_vcpu_set_simd_fp_reg(vcpu->id, HV_SIMD_FP_REG_Q0 + r,
                                   value) != HV_SUCCESS) {
            return false;
        }
    }

    if ((!a32 && region->loop_reg >= 0 &&
         set_gpr(vcpu, region->loop_reg, LOOP_LIMIT) != HV_SUCCESS) ||
        ((sync_nzcv || region->loads || region->stores) &&
         hv_vcpu_set_reg(vcpu->id, HV_REG_CPSR, host_psr) != HV_SUCCESS) ||
        !execute_region(vcpu, env, region, source)) {
        return false;
    }

    if (a32 && vcpu->frame->current_region) {
        region = (FastRegion *)vcpu->frame->current_region;
    }

    /* If no linked region stored, validate the whole source page before
     * committing any state. Writable links are protected by the mirror root. */
    if (a32 && !vcpu->frame->chain_stores) {
        unsigned stride = region->isa == FAST_THUMB ? 2 : 4;
        bool changed = vcpu->frame->chain_count > 1 ?
            memcmp(vcpu->source_snapshot, (const void *)source_target,
                   TARGET_PAGE_SIZE) :
            memcmp(region->source, source, region->source_units * stride);
        if (changed) {
            return false;
        }
    }
    unsigned syndrome = vcpu->exit->exception.syndrome;
    unsigned exit_index = (syndrome & 0xffff) - BRK_EXIT_BASE;
    bool frame_exit = a32 && !vcpu->fault_resume;
    if (frame_exit) {
        if ((syndrome >> 26) != 0x3c || (syndrome & 0xffff) != A32_EXIT_BRK) {
            return false;
        }
        smp_rmb();
        exit_index = vcpu->frame->exit;
        if (region->loop_reg >= 0) {
            remaining = vcpu->frame->remaining;
        }
        nzcv = vcpu->frame->nzcv;
    } else if ((a32 && region->loop_reg >= 0 &&
                get_gpr(vcpu, region->loop_reg, &remaining) != HV_SUCCESS) ||
               (region->writes_nzcv &&
                hv_vcpu_get_reg(vcpu->id, HV_REG_CPSR, &nzcv) != HV_SUCCESS)) {
        return false;
    }
    if (!vcpu->fault_resume &&
        ((syndrome >> 26) != 0x3c || exit_index >= region->nr_exits)) {
        return false;
    }

    /*
     * Commit after the expected BRK and every register read succeed. On any
     * other exit TCG can resume from the original architectural state.
     */
    bool linked = a32 && vcpu->frame->chain_count > 1;
    uint32_t commit_regs = linked ? 0x7fff : region->outputs;
    for (uint32_t regs = commit_regs; regs; regs &= regs - 1) {
        unsigned r = ctz32(regs);
        if (frame_exit) {
            result[r] = vcpu->frame->regs[r];
        } else if (get_gpr(vcpu, r, &result[r]) != HV_SUCCESS) {
            return false;
        }
    }
    for (uint32_t regs = region->vector_outputs; regs; regs &= regs - 1) {
        unsigned r = ctz32(regs);
        if (hv_vcpu_get_simd_fp_reg(vcpu->id, HV_SIMD_FP_REG_Q0 + r,
                                   &vector_result[r]) != HV_SUCCESS) {
            return false;
        }
    }
    for (uint32_t regs = commit_regs; regs; regs &= regs - 1) {
        unsigned r = ctz32(regs);
        if (a32) {
            env->regs[r] = result[r];
        } else {
            env->xregs[r] = result[r];
        }
        vcpu->gpr_values[r] = result[r];
    }
    for (uint32_t regs = region->vector_outputs; regs; regs &= regs - 1) {
        unsigned r = ctz32(regs);
        memcpy(&env->vfp.zregs[r], &vector_result[r], sizeof(vector_result[r]));
    }
    if (a32) {
        env->regs[15] = vcpu->fault_resume ? vcpu->fault_resume_pc :
                        region->exits[exit_index];
        if (linked || region->writes_nzcv) {
            cpsr_write(env, nzcv, PSTATE_NZCV, CPSRWriteRaw);
        }
        if (remaining <= LOOP_LIMIT - 24) {
            region->trials = 0;
        }
        if (!remaining && !vcpu->fault_resume && env->regs[15] == region->pc) {
            /* The TCG dispatcher checks pending work before the next slice. */
            env->gen5w_hvf_pending = 1;
            env->gen5w_hvf_target = env->regs[15];
        } else if (region->loop_reg >= 0 && remaining > LOOP_LIMIT - 24 &&
                   ++region->trials >= 3) {
            /* Repeated short tails cost more than the hardware entry saves. */
            region->avoid = true;
        }
    } else {
        env->pc = region->exits[exit_index];
        if (region->writes_nzcv) {
            pstate_write(env, (psr & ~PSTATE_NZCV) | (nzcv & PSTATE_NZCV));
        }
    }
    vcpu->gpr_valid &= ~region->scratch;
    return true;
}

bool gen5w_fast_el3_exec(CPUState *cs, const TCGTBCPUState *state)
{
    CPUARMState *env = cpu_env(cs);
    FastRegion *region;
    CPUTLBEntryFull *entry;
    FastVCPU *vcpu;
    void *code;
    FastISA isa;
    unsigned stride;

    if (is_a64(env)) {
        if (arm_current_el(env) != 3) {
            return false;
        }
        isa = FAST_A64;
    } else {
        bool loop = env->gen5w_hvf_pending && env->gen5w_hvf_target == state->pc;
        bool indirect = cs->gen5w_hvf_sample_pc == state->pc + 1;
        env->gen5w_hvf_pending = 0;
        cs->gen5w_hvf_sample_pc = 0;
        if ((!loop && !indirect) ||
            !gen5w_android_fast_active(env) || env->condexec_bits ||
            EX_TBFLAG_A32(env->hflags, SCTLR__B)) {
            return false;
        }
        isa = env->thumb ? FAST_THUMB : FAST_ARM;
    }
    stride = isa == FAST_THUMB ? 2 : 4;
    if (EX_TBFLAG_ANY(env->hflags, PSTATE__IL) || (state->pc & (stride - 1)) ||
        (state->cflags & (CF_COUNT_MASK | CF_USE_ICOUNT | CF_SINGLE_STEP |
                          CF_NOIRQ | CF_BP_PAGE | CF_MEMI_ONLY |
                          CF_NO_GOTO_TB | CF_NO_GOTO_PTR)) ||
        !QTAILQ_EMPTY(&cs->breakpoints) || !QTAILQ_EMPTY(&cs->watchpoints) ||
        arm_singlestep_active(env) ||
        qemu_loglevel_mask(CPU_LOG_EXEC | CPU_LOG_TB_CPU | CPU_LOG_TB_IN_ASM |
                           CPU_LOG_TB_OUT_ASM | CPU_LOG_TB_OP |
                           CPU_LOG_TB_OP_OPT | CPU_LOG_TB_OP_IND)) {
        return false;
    }
#ifdef CONFIG_PLUGIN
    if (test_bit(QEMU_PLUGIN_EV_VCPU_TB_TRANS, cs->plugin_state->event_mask)) {
        return false;
    }
#endif
    vcpu = g_private_get(&fast_vcpu);
    if (vcpu && !vcpu->ready) {
        return false;
    }

    if (isa != FAST_A64) {
        if (!vcpu) {
            vcpu = fast_vcpu_get(cs);
            if (!vcpu->ready) {
                return false;
            }
        }
        uint32_t pc = state->pc;
        unsigned slot = ((pc >> 1) ^ (pc >> 12)) % ARRAY_SIZE(vcpu->hot);
        if (vcpu->hot[slot].pc != pc || vcpu->hot[slot].isa != isa) {
            vcpu->hot[slot].pc = pc;
            vcpu->hot[slot].isa = isa;
            vcpu->hot[slot].count = 1;
            return false;
        }
        if (vcpu->hot[slot].count < 3 && ++vcpu->hot[slot].count < 3) {
            return false;
        }
    }

    /*
     * TCG still owns the translation regime and the fetch permissions. Limit
     * each region to one code page. Revalidate the source bytes on a cache
     * hit to cover writes, remaps, resets and snapshot restores.
     */
    if (probe_access_full(env, state->pc, stride, MMU_INST_FETCH,
                          cpu_mmu_index(cs, true),
                          true, &code, &entry, 0) ||
        !code || entry->lg_page_size < TARGET_PAGE_BITS) {
        return false;
    }

    if (!vcpu) {
        vcpu = fast_vcpu_get(cs);
    }
    if (!vcpu->ready) {
        return false;
    }

    unsigned insns = -(state->pc | TARGET_PAGE_MASK) / stride;
    CPUARMTBFlags flags = { .flags = state->flags, .flags2 = state->cs_base };
    bool simd = !EX_TBFLAG_ANY(flags, FPEXC_EL) &&
                (isa == FAST_A64 || EX_TBFLAG_A32(flags, VFPEN));
    region = lookup_region(vcpu, state->pc, code, MIN(insns, MAX_INSNS), isa, simd);
    if (region && (!region->entry || region->avoid ||
                   ((region->loads || region->stores) && (EX_TBFLAG_ANY(flags, BE_DATA) ||
                                      EX_TBFLAG_ANY(flags, ALIGN_MEM))))) {
        return false;
    }
    vcpu->mirror_pressure = false;
    vcpu->entered_write_region = false;
    if (!region || !run_region(vcpu, env, region, code)) {
        if (vcpu->entered_write_region) {
            cpu_abort(cs, "HVF could not synchronize a writable region at 0x%" VADDR_PRIx,
                      state->pc);
        }
        vcpu->gpr_valid = 0;
        if (region && isa != FAST_A64) {
            if (vcpu->mirror_pressure) {
                vcpu->roots[vcpu->root_index].valid = false;
            } else {
                region->avoid = true;
            }
            trace_gen5w_hvf_a32_fallback(cs->cpu_index, state->pc);
            return false;
        }
        warn_report("Fast Mode vCPU exited unexpectedly at 0x%" VADDR_PRIx
                    "; using TCG on this thread", state->pc);
        vcpu->ready = false;
        return false;
    }
    if (isa == FAST_A64) {
        trace_gen5w_fast_el3_exec(cs->cpu_index, state->pc, env->pc, region->insns);
    } else {
        ARMCPU *cpu = env_archcpu(env);
        qatomic_set(&cpu->gen5w_hvf_slices,
                    cpu->gen5w_hvf_slices + vcpu->frame->chain_count);
        trace_gen5w_hvf_a32_exec(cs->cpu_index, state->pc, env->regs[15],
                                 isa == FAST_THUMB, region->insns);
    }
    return true;
}
