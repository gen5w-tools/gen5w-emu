/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * A64 stage-1 shadow of an A32 virtual address range. Only QEMU-proven normal
 * DDR mappings are installed. Roots survive region switches and share
 * stable stage-2 aliases. QEMU TLB invalidation expires the roots. Writable
 * leaves are restricted to ordinary, already-dirty guest RAM and carry
 * a separate generation checked by each translated store.
 */

static bool unmap_mirror_data(FastVCPU *vcpu)
{
    memset(vcpu->ram_alias, 0, sizeof(vcpu->ram_alias));
    g_hash_table_remove_all(vcpu->ram_slots);
    return true;
}

static bool release_mirror(FastVCPU *vcpu)
{
    if (!vcpu->tables) {
        return true;
    }
    if (vcpu->mirrored &&
        hv_vcpu_set_sys_reg(vcpu->id, HV_SYS_REG_SCTLR_EL1,
                            vcpu->sctlr & ~SCTLR_M) != HV_SUCCESS) {
        return false;
    }
    vcpu->mirrored = false;
    qemu_spin_lock(&vcpu->cpu->neg.tlb.c.lock);
    vcpu->cpu->gen5w_hvf_store_epoch = NULL;
    qemu_spin_unlock(&vcpu->cpu->neg.tlb.c.lock);
    size_t page = qemu_real_host_page_size();
    size_t bytes = MIRROR_TABLE_BYTES + page;
    if (!unmap_mirror_data(vcpu) ||
        hv_vm_unmap(vcpu->table_ipa, bytes) != HV_SUCCESS ||
        hv_vm_unmap(vcpu->table_ipa + bytes, page) != HV_SUCCESS) {
        return false;
    }
    munmap(vcpu->tables, bytes + page);
    vcpu->frame = NULL;
    vcpu->store_epoch = NULL;
    vcpu->tables = NULL;
    memset(vcpu->roots, 0, sizeof(vcpu->roots));
    return true;
}

#define MIRROR_PA_MASK UINT64_C(0x0000fffffffff000)
#define MIRROR_TABLE_PAGE 4096
#define MIRROR_VALID_TABLE 3
#define MIRROR_NORMAL_RO ((1u << 10) | (3u << 8) | (1u << 7))
#define MIRROR_NON_GLOBAL (1u << 11)
#define MIRROR_NO_EXEC ((1ULL << 53) | (1ULL << 54))

static uint64_t *mirror_entry(FastVCPU *vcpu, uint64_t va, unsigned leaf)
{
    FastMirrorRoot *root = &vcpu->roots[vcpu->root_index];
    unsigned offset = vcpu->root_index * MIRROR_ROOT_BYTES;
    uint64_t *table = vcpu->tables + offset / sizeof(*table);
    for (unsigned level = 1; level < leaf; level++) {
        uint64_t *desc = &table[(va >> (39 - 9 * level)) & 511];
        if (!*desc) {
            if (root->bytes == MIRROR_ROOT_BYTES) {
                vcpu->mirror_pressure = true;
                return NULL;
            }
            *desc = (vcpu->table_ipa + offset + root->bytes) | MIRROR_VALID_TABLE;
            root->bytes += MIRROR_TABLE_PAGE;
        }
        table = vcpu->tables + ((*desc & MIRROR_PA_MASK) - vcpu->table_ipa) / 8;
    }
    return &table[(va >> (39 - 9 * leaf)) & 511];
}

static bool allocate_mirror(FastVCPU *vcpu)
{
    static const uint32_t invalidate_asid[] = {
        0xd5033a9f, /* dsb ishst */
        0xd5088754, /* tlbi aside1, x20 */
        0xd5033b9f, /* dsb ish */
        0xd5033fdf, /* isb */
        0xd61f0260, /* br x19 */
    };

    static const uint32_t invalidate_va[] = {
        0xd5033a9f, /* dsb ishst */
        0xd5088734, /* tlbi vae1, x20 */
        0xd5033b9f, /* dsb ish */
        0xd5033fdf, /* isb */
        0xd61f0260, /* br x19 */
    };

    if (!vcpu->tables) {
        size_t page = qemu_real_host_page_size();
        size_t bytes = MIRROR_TABLE_BYTES + page;
        void *tables = mmap(NULL, bytes + page, PROT_READ | PROT_WRITE,
                            MAP_SHARED | MAP_ANON, -1, 0);
        if (tables == MAP_FAILED) {
            return false;
        }
        hv_ipa_t ipa = vcpu->ipa + code_page_size;
        if (hv_vm_map(tables, ipa, bytes, HV_MEMORY_READ) != HV_SUCCESS) {
            munmap(tables, bytes + page);
            return false;
        }
        if (hv_vm_map(tables + bytes, ipa + bytes, page,
                      HV_MEMORY_READ | HV_MEMORY_WRITE) != HV_SUCCESS) {
            hv_vm_unmap(ipa, bytes);
            munmap(tables, bytes + page);
            return false;
        }
        if (!vcpu->ram_slots) {
            vcpu->ram_slots = g_hash_table_new(g_direct_hash, g_direct_equal);
        }
        vcpu->frame = tables + bytes;
        vcpu->tables = tables;
        vcpu->table_ipa = ipa;
        vcpu->store_epoch = tables + MIRROR_TABLE_BYTES;
        *vcpu->store_epoch = 2;
        qemu_spin_lock(&vcpu->cpu->neg.tlb.c.lock);
        vcpu->cpu->gen5w_hvf_store_epoch = vcpu->store_epoch;
        qemu_spin_unlock(&vcpu->cpu->neg.tlb.c.lock);
        uint32_t *vectors = vcpu->code + MIRROR_VECTOR_OFFSET;
        for (unsigned i = 0; i < 16; i++) {
            vectors[i * 32] = 0xd4200000 | (MIRROR_FAULT_BRK << 5);
        }
        memcpy(vcpu->code, invalidate_asid, sizeof(invalidate_asid));
        memcpy(vcpu->code + 32, invalidate_va, sizeof(invalidate_va));
        uint32_t *epilogue = vcpu->code + A32_EPILOGUE_OFFSET;
        for (unsigned r = 0; r < 14; r += 2) {
            *epilogue++ = a32_frame_pair(0xa9000000, r); /* stp */
        }
        *epilogue++ = a32_frame_reg(0xf9000000, 14 * 8, 14);
        *epilogue++ = a32_frame_reg(0xf9000000, offsetof(FastA32Frame, exit), A32_EXIT);
        *epilogue++ = a32_frame_reg(0xf9000000, offsetof(FastA32Frame, remaining),
                                    A32_BUDGET);
        *epilogue++ = 0xd53b4200 | A32_EXIT; /* mrs nzcv */
        *epilogue++ = a32_frame_reg(0xf9000000, offsetof(FastA32Frame, nzcv), A32_EXIT);
        *epilogue++ = 0xd4200000 | (A32_EXIT_BRK << 5);
        sys_icache_invalidate(vcpu->code, CODE_SLOT_SIZE);
    }

    return true;
}

static bool select_mirror(FastVCPU *vcpu, CPUARMState *env,
                          const FastRegion *region, const void *source,
                          bool *flush)
{
    CPUState *cs = env_cpu(env);
    FastMirrorKey key = {
        .ttbr0 = env->cp15.ttbr0_ns, .ttbr1 = env->cp15.ttbr1_ns,
        .tcr = env->cp15.tcr_el[1], .sctlr = env->cp15.sctlr_el[1],
        .context = env->cp15.contextidr_ns, .mair = env->cp15.mair_el[1],
        .hcr = arm_hcr_el2_eff(env), .epoch = cs->gen5w_hvf_mmu_epoch,
        .mmu_idx = cpu_mmu_index(cs, false),
    };

    if (!(key.tcr & TTBCR_EAE) || (key.hcr & (HCR_VM | HCR_DC)) ||
        !allocate_mirror(vcpu)) {
        return false;
    }

    unsigned source_slot = 0;
    if (region->stores) {
        key.store_epoch = qatomic_read(vcpu->store_epoch);
        if (key.store_epoch & 1) {
            vcpu->mirror_pressure = true;
            return false;
        }
        vcpu->running_source_page =
            QEMU_ALIGN_DOWN((uintptr_t)source, qemu_real_host_page_size());
        source_slot = GPOINTER_TO_UINT(g_hash_table_lookup(vcpu->ram_slots,
                                         (void *)vcpu->running_source_page));
        vcpu->running_store_epoch = key.store_epoch;
    }
    unsigned slot;
    for (slot = 0; slot < ARRAY_SIZE(vcpu->roots); slot++) {
        FastMirrorRoot *root = &vcpu->roots[slot];
        if (root->valid && root->key.epoch != key.epoch) {
            root->valid = false;
        }
        if (root->valid && !memcmp(&root->key, &key, sizeof(key))) {
            if (!source_slot || !test_bit(source_slot - 1, root->writable)) {
                break;
            }
            /* A prior region could write the backing of this region's code. */
            root->valid = false;
        }
    }
    *flush = slot == ARRAY_SIZE(vcpu->roots);
    if (*flush) {
        vcpu->chain_serial++;
        for (slot = 0; slot < ARRAY_SIZE(vcpu->roots); slot++) {
            if (!vcpu->roots[slot].valid) {
                break;
            }
        }
        if (slot == ARRAY_SIZE(vcpu->roots)) {
            slot = vcpu->next_root++ % ARRAY_SIZE(vcpu->roots);
        }
        unsigned offset = slot * MIRROR_ROOT_BYTES;
        FastMirrorRoot *root = &vcpu->roots[slot];
        memset((char *)vcpu->tables + offset, 0, root->bytes);
        *root = (FastMirrorRoot) {
            .key = key, .bytes = MIRROR_TABLE_PAGE, .valid = true,
        };
        vcpu->root_index = slot;
        for (size_t offset = 0; offset < code_page_size; offset += 2 * MiB) {
            hv_ipa_t addr = vcpu->ipa + offset;
            uint64_t *desc = mirror_entry(vcpu, addr, 2);
            assert(desc);
            *desc = addr | MIRROR_NORMAL_RO | 1;
        }
        hv_ipa_t control = vcpu->table_ipa + MIRROR_TABLE_BYTES;
        uint64_t *desc = mirror_entry(vcpu, control, 3);
        assert(desc);
        *desc = control | MIRROR_NORMAL_RO | MIRROR_NO_EXEC | MIRROR_VALID_TABLE;
        hv_ipa_t frame = control + qemu_real_host_page_size();
        desc = mirror_entry(vcpu, frame, 3);
        assert(desc);
        *desc = frame | (MIRROR_NORMAL_RO & ~(1u << 7)) | MIRROR_NO_EXEC |
                MIRROR_VALID_TABLE;
    }

    uint64_t ttbr = (vcpu->table_ipa + slot * MIRROR_ROOT_BYTES) |
                    ((uint64_t)(slot + 1) << 56);
    if ((*flush || !vcpu->mirrored || vcpu->root_index != slot) &&
        hv_vcpu_set_sys_reg(vcpu->id, HV_SYS_REG_TTBR0_EL1, ttbr) != HV_SUCCESS) {
        return false;
    }
    vcpu->root_index = slot;

    if (!vcpu->mirrored) {
        uint64_t tcr = (1ULL << 32) | (1u << 23) | (3u << 12) |
                       (1u << 10) | (1u << 8) | 25;
        if (hv_vcpu_set_sys_reg(vcpu->id, HV_SYS_REG_TCR_EL1, tcr) != HV_SUCCESS ||
            hv_vcpu_set_sys_reg(vcpu->id, HV_SYS_REG_MAIR_EL1, 0xff) != HV_SUCCESS ||
            hv_vcpu_set_sys_reg(vcpu->id, HV_SYS_REG_VBAR_EL1,
                                vcpu->ipa + MIRROR_VECTOR_OFFSET) != HV_SUCCESS ||
            hv_vcpu_set_sys_reg(vcpu->id, HV_SYS_REG_SCTLR_EL1,
                                (vcpu->sctlr | SCTLR_M | SCTLR_C | SCTLR_I) &
                                ~(SCTLR_A | SCTLR_EE)) != HV_SUCCESS) {
            return false;
        }
        vcpu->mirrored = true;
    }
    return true;
}

static uintptr_t mirror_probe(CPUARMState *env, uint32_t page, bool write)
{
    uintptr_t host_start = 0;
    unsigned mmu_idx = cpu_mmu_index(env_cpu(env), false);
    for (unsigned offset = 0; offset < MIRROR_TABLE_PAGE; offset += TARGET_PAGE_SIZE) {
        void *host;
        CPUTLBEntryFull *full;
        vaddr addr = (vaddr)page + offset;
        int flags = write ? gen5w_probe_store_page(env, addr, TARGET_PAGE_SIZE,
                                                   mmu_idx, &host, &full) :
                            probe_access_full(env, addr, TARGET_PAGE_SIZE,
                                              MMU_DATA_LOAD, mmu_idx, true,
                                              &host, &full, 0);
        if (flags || !host || full->tlb_fill_flags || full->lg_page_size < TARGET_PAGE_BITS ||
            (write && (full->prot & PAGE_WRITE_INV))) {
            return 0;
        }
        if (!offset) {
            host_start = (uintptr_t)host;
        } else if ((uintptr_t)host != host_start + offset) {
            return 0;
        }
    }
    return (host_start & (MIRROR_TABLE_PAGE - 1)) ? 0 : host_start;
}

static bool mirror_ram_page(FastVCPU *vcpu, CPUARMState *env, uint64_t addr,
                            bool write)
{
    size_t host_page = qemu_real_host_page_size();
    FastMirrorRoot *root = &vcpu->roots[vcpu->root_index];
    if (addr > UINT32_MAX) {
        return false;
    }
    if (root->pages == MIRROR_VIRTUAL_PAGES) {
        vcpu->mirror_pressure = true;
        return false;
    }
    uint32_t page = QEMU_ALIGN_DOWN(addr, MIRROR_TABLE_PAGE);
    uintptr_t host_start = mirror_probe(env, page, write);
    if (!host_start || (write && qatomic_read(vcpu->store_epoch) !=
                                  root->key.store_epoch)) {
        return false;
    }
    uint64_t *desc = mirror_entry(vcpu, page, 3);
    if (!desc || (*desc && (!write || !(*desc & (1u << 7))))) {
        return false;
    }
    bool mapped = *desc != 0;
    /*
     * The main 4 GiB DDR allocation has a fixed host backing for the life
     * of the machine. Stage-1 permissions restrict these stage-2 aliases.
     */
    uintptr_t backing = QEMU_ALIGN_DOWN(host_start, host_page);
    if (!board_ram_mapped || (write && backing == vcpu->running_source_page) ||
        board_ram_size < host_page || backing < board_ram_start ||
        backing - board_ram_start > board_ram_size - host_page) {
        return false;
    }
    unsigned found = GPOINTER_TO_UINT(g_hash_table_lookup(vcpu->ram_slots,
                                                           (void *)backing));
    unsigned slot;
    if (found) {
        slot = found - 1;
    } else {
        do {
            slot = vcpu->next_ram_slot++ % ARRAY_SIZE(vcpu->ram_alias);
        } while (test_bit(slot, root->aliases));

        for (unsigned i = 0; i < ARRAY_SIZE(vcpu->roots); i++) {
            if (test_bit(slot, vcpu->roots[i].aliases)) {
                vcpu->roots[i].valid = false;
            }
        }
        if (vcpu->ram_alias[slot]) {
            g_hash_table_remove(vcpu->ram_slots, (void *)vcpu->ram_alias[slot]);
        }
        vcpu->ram_alias[slot] = backing;
        g_hash_table_insert(vcpu->ram_slots, (void *)backing, GUINT_TO_POINTER(slot + 1));
    }
    set_bit(slot, root->aliases);
    uint64_t attrs = write ? MIRROR_NORMAL_RO & ~(1u << 7) : MIRROR_NORMAL_RO;
    *desc = (MIRROR_RAM_IPA + host_start - board_ram_start) |
            attrs | MIRROR_NO_EXEC | MIRROR_NON_GLOBAL | MIRROR_VALID_TABLE;
    root->pages += !mapped;
    if (write) {
        set_bit(slot, root->writable);
        trace_gen5w_hvf_a32_write_map(env_cpu(env)->cpu_index, page);
    }
    return true;
}

static bool enter_mirror(FastVCPU *vcpu, uint64_t pc, uint64_t addr)
{
    bool page = addr <= UINT32_MAX;
    uint64_t operand = (uint64_t)(vcpu->root_index + 1) << 56;
    if (page) {
        operand |= addr >> 12;
    }
    return set_gpr(vcpu, MIRROR_RETURN, pc) == HV_SUCCESS &&
           set_gpr(vcpu, MIRROR_TLBI, operand) == HV_SUCCESS &&
           hv_vcpu_set_reg(vcpu->id, HV_REG_PC, vcpu->ipa + (page ? 32 : 0)) ==
               HV_SUCCESS;
}

static bool resume_guest_at_fault(FastVCPU *vcpu, const FastRegion *region,
                                  uint64_t native_pc)
{
    unsigned word = (native_pc - region->entry) / 4;
    unsigned best = 0, offset = 0;
    bool found = false;
    for (uint64_t heads = region->guest_heads; heads; heads &= heads - 1) {
        unsigned index = ctz64(heads);
        unsigned start = region->native_heads[index];
        if (start <= word && (!found || start >= offset)) {
            found = true;
            best = index;
            offset = start;
        }
    }
    if (!found) {
        return false;
    }
    vcpu->fault_resume = true;
    vcpu->fault_resume_pc = region->pc + best * (region->isa == FAST_THUMB ? 2 : 4);
    return true;
}

static void publish_a32_link(FastVCPU *vcpu, const FastRegion *region)
{
    uint32_t pc = region->pc;
    unsigned hash = ((pc >> 2) ^ (pc >> 12)) & 255;
    FastA32LinkEntry *link = &vcpu->frame->links[hash];
    if (region->vectors) {
        link->key = 0;
        return;
    }
    link->entry = region->chain_entry;
    link->source = vcpu->running_source_target;
    link->context = vcpu->chain_serial;
    link->key = pc | ((uint64_t)region->isa << 32) |
                ((uint64_t)region->simd << 34);
}

static bool execute_region(FastVCPU *vcpu, CPUARMState *env,
                            const FastRegion *region, const void *source)
{
    vcpu->fault_resume = false;
    if (region->isa == FAST_A64) {
        return hv_vcpu_set_reg(vcpu->id, HV_REG_PC, region->entry) == HV_SUCCESS &&
               hv_vcpu_run(vcpu->id) == HV_SUCCESS &&
               vcpu->exit->reason == HV_EXIT_REASON_EXCEPTION;
    }
    vcpu->running_source_target = QEMU_ALIGN_DOWN((uintptr_t)source,
                                                  TARGET_PAGE_SIZE);

    bool flush;
    if (!select_mirror(vcpu, env, region, source, &flush) ||
        (region->stores &&
         (set_gpr(vcpu, STORE_EPOCH_PTR, vcpu->table_ipa + MIRROR_TABLE_BYTES) != HV_SUCCESS ||
          set_gpr(vcpu, STORE_EPOCH_VALUE, vcpu->running_store_epoch) != HV_SUCCESS)) ||
        (flush ? !enter_mirror(vcpu, region->entry, UINT64_MAX) :
         hv_vcpu_set_reg(vcpu->id, HV_REG_PC, region->entry) != HV_SUCCESS)) {
        return false;
    }
    vcpu->frame->chain_source = vcpu->running_source_target;
    vcpu->frame->chain_context = vcpu->chain_serial;
    vcpu->frame->chain_stores = 0;
    vcpu->frame->chain_count = 0;
    publish_a32_link(vcpu, region);
    for (;;) {
        uint64_t syndrome, addr, pc, pstate;
        const FastRegion *active = vcpu->frame->chain_count ?
            (const FastRegion *)vcpu->frame->current_region : region;
        if (!active) {
            return false;
        }
        vcpu->entered_write_region = active->stores;
        if (hv_vcpu_run(vcpu->id) != HV_SUCCESS) {
            return false;
        }
        if (vcpu->exit->reason == HV_EXIT_REASON_CANCELED && region->stores) {
            continue;
        }
        if (vcpu->exit->reason != HV_EXIT_REASON_EXCEPTION) {
            return false;
        }
        syndrome = vcpu->exit->exception.syndrome;
        if ((syndrome >> 26) == 0x3c && (syndrome & 0xffff) != MIRROR_FAULT_BRK) {
            trace_gen5w_hvf_a32_memory(env_cpu(env)->cpu_index, active->pc);
            return true;
        }
        if ((syndrome >> 26) == 0x3c) {
            if (hv_vcpu_get_sys_reg(vcpu->id, HV_SYS_REG_ESR_EL1, &syndrome) != HV_SUCCESS ||
                hv_vcpu_get_sys_reg(vcpu->id, HV_SYS_REG_FAR_EL1, &addr) != HV_SUCCESS ||
                hv_vcpu_get_sys_reg(vcpu->id, HV_SYS_REG_ELR_EL1, &pc) != HV_SUCCESS ||
                hv_vcpu_get_sys_reg(vcpu->id, HV_SYS_REG_SPSR_EL1, &pstate) != HV_SUCCESS ||
                hv_vcpu_set_reg(vcpu->id, HV_REG_CPSR, pstate) != HV_SUCCESS) {
                return false;
            }
        } else {
            addr = vcpu->exit->exception.virtual_address;
            if (hv_vcpu_get_reg(vcpu->id, HV_REG_PC, &pc) != HV_SUCCESS) {
                return false;
            }
        }
        if ((syndrome >> 26) != 0x25 ||
            pc < active->entry || pc >= active->entry + CODE_SLOT_SIZE) {
            return false;
        }
        bool write = syndrome & (1u << 6);
        if ((write && !active->stores) || !mirror_ram_page(vcpu, env, addr, write)) {
            /* A write may already have retired. Commit the prefix and let
             * TCG perform the faulting guest instruction exactly once. */
            if (active->stores && resume_guest_at_fault(vcpu, active, pc)) {
                if (vcpu->mirror_pressure) {
                    vcpu->roots[vcpu->root_index].valid = false;
                }
                trace_gen5w_hvf_a32_fallback(env_cpu(env)->cpu_index,
                                             vcpu->fault_resume_pc);
                return true;
            }
            return false;
        }
        if (!enter_mirror(vcpu, pc, addr)) {
            return false;
        }
    }
}
