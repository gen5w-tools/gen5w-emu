"""Allow opted-in MMIO reads to complete without a TB split or the BQL."""
from pathlib import Path


def apply(source):
    root = Path(source)
    edits = (
        ('include/system/memory.h', 'struct MemoryRegionOps {\n',
         '''struct MemoryRegionOps {
    /* Optional aligned little-endian 32-bit read using only thread-safe
     * state. These reads have no side effects and can run anywhere in a TB.
     * Returning false retries through the ordinary BQL path. */
    bool (*try_read_u32)(void *opaque, hwaddr addr, uint32_t *value);
'''),
        ('include/system/memory.h', 'MemTxResult memory_region_dispatch_read(MemoryRegion *mr,',
         '''bool memory_region_try_read_u32(MemoryRegion *mr, hwaddr addr,
                                uint32_t *value);
MemTxResult memory_region_dispatch_read(MemoryRegion *mr,'''),
        ('system/physmem.c', 'static MemTxResult subpage_read(void *opaque, hwaddr addr, uint64_t *data,',
         '''/* Called with the TCG vCPU's RCU read lock held. */
bool memory_region_try_read_u32(MemoryRegion *mr, hwaddr addr, uint32_t *value)
{
    if (mr->subpage) {
        subpage_t *subpage = container_of(mr, subpage_t, iomem);
        hwaddr phys = subpage->base + addr;
        MemoryRegionSection *section = address_space_lookup_region(
            flatview_to_dispatch(subpage->fv), phys, true);

        if (!section_covers_addr(section, phys + 3)) {
            return false;
        }
        addr = phys - section->offset_within_address_space +
               section->offset_within_region;
        mr = section->mr;
    }
    return mr->ops && mr->ops->try_read_u32 &&
           !(addr & 3) && mr->ops->try_read_u32(mr->opaque, addr, value);
}

static MemTxResult subpage_read(void *opaque, hwaddr addr, uint64_t *data,'''),
        ('accel/tcg/cputlb.c', '#include "exec/cputlb.h"\n',
         '#include "exec/cputlb.h"\n#include "exec/icount.h"\n'),
    )
    for name, before, after in edits:
        path = root / name
        original = path.read_text()
        if after in original:
            continue
        if before == 'MemTxResult memory_region_dispatch_read(MemoryRegion *mr,' and \
                'memory_region_try_noop_write_u32' in original:
            continue
        if name == 'system/physmem.c' and 'memory_region_resolve_u32(' in original:
            continue
        # Upgrade the callback declaration in an already prepared tree.
        if before == 'struct MemoryRegionOps {\n':
            legacy = '''    /* Optional aligned little-endian 32-bit read using only thread-safe
     * state. Returning false retries through the ordinary BQL path. */
    bool (*try_read_u32)(void *opaque, hwaddr addr, uint32_t *value);
'''
            if legacy in original:
                before += legacy
        if original.count(before) != 1:
            raise RuntimeError(f'timer polling patch anchor changed: {name}')
        path.write_text(original.replace(before, after, 1))

    path = root / 'accel/tcg/cputlb.c'
    original = path.read_text()
    if 'static void io_check_recompile(' in original:
        return
    start = '''static MemoryRegionSection *
io_prepare(hwaddr *out_offset, CPUState *cpu, hwaddr xlat,'''
    check = '''    cpu->mem_io_pc = retaddr;
    if (!cpu->neg.can_do_io) {
        cpu_io_recompile(cpu, retaddr);
    }
'''
    prepare = '''    attrs = full->attrs;
    section = io_prepare(&mr_offset, cpu, full->xlat_section, attrs, addr, ra);
    mr = section->mr;
'''
    fast_read = '''
    uint32_t value;
    if (size == 4 && !(addr & 3) && !icount_enabled() &&
        memory_region_try_read_u32(mr, mr_offset, &value)) {
        return (ret_be << 32) | bswap32(value);
    }
'''
    lock = '''
    BQL_LOCK_GUARD();
    return int_ld_mmio_beN(cpu, full, ret_be, addr, size, mmu_idx,
                           type, ra, mr, mr_offset);'''
    before = prepare + fast_read + lock
    if before not in original:
        before = prepare + lock
    if any(original.count(anchor) != 1 for anchor in (start, check, before)):
        raise RuntimeError('timer polling patch: MMIO load preparation changed')
    updated = original.replace(check, '    io_check_recompile(cpu, retaddr);\n', 1)
    updated = updated.replace(start, '''static void io_check_recompile(CPUState *cpu, uintptr_t retaddr)
{
''' + check + '''}

''' + start, 1)
    fast_read = fast_read.replace(
        '    if (size == 4',
        '    /* Side-effect-free polling does not need a TB boundary. */\n'
        '    if (type == MMU_DATA_LOAD && size == 4', 1)
    updated = updated.replace(before, '''    attrs = full->attrs;
    section = iotlb_to_section(cpu, full->xlat_section, attrs);
    mr_offset = (full->xlat_section & TARGET_PAGE_MASK) + addr;
    mr = section->mr;
''' + fast_read + '''
    io_check_recompile(cpu, ra);''' + lock, 1)
    path.write_text(updated)


def apply_noop_writes(source):
    root = Path(source)

    def edit(name, before, after):
        path = root / name
        original = path.read_text()
        if after in original:
            return
        if original.count(before) != 1:
            raise RuntimeError(f'no-op MMIO patch anchor changed: {name}')
        path.write_text(original.replace(before, after, 1))

    edit('include/system/memory.h',
         '    bool (*try_read_u32)(void *opaque, hwaddr addr, uint32_t *value);',
         '''    bool (*try_read_u32)(void *opaque, hwaddr addr, uint32_t *value);
    /* Complete an already-effective write without mutating device state. */
    bool (*try_noop_write_u32)(void *opaque, hwaddr addr, uint32_t value);''')
    # Keep the existing read hook anchor intact when the overlay is reapplied.
    if 'memory_region_try_noop_write_u32(' not in (root / 'include/system/memory.h').read_text():
        edit('include/system/memory.h', 'MemTxResult memory_region_dispatch_read(MemoryRegion *mr,',
             '''bool memory_region_try_noop_write_u32(MemoryRegion *mr, hwaddr addr, uint32_t value);
MemTxResult memory_region_dispatch_read(MemoryRegion *mr,''')
    edit('system/physmem.c', '''/* Called with the TCG vCPU's RCU read lock held. */
bool memory_region_try_read_u32(MemoryRegion *mr, hwaddr addr, uint32_t *value)
{''', '''/* Called with the TCG vCPU's RCU read lock held. */
static MemoryRegion *memory_region_resolve_u32(MemoryRegion *mr, hwaddr *offset)
{
    hwaddr addr = *offset;''')
    edit('system/physmem.c', '''    return mr->ops && mr->ops->try_read_u32 &&
           !(addr & 3) && mr->ops->try_read_u32(mr->opaque, addr, value);
}''', '''    *offset = addr;
    return mr;
}

bool memory_region_try_read_u32(MemoryRegion *mr, hwaddr addr, uint32_t *value)
{
    mr = memory_region_resolve_u32(mr, &addr);
    return mr && mr->ops && mr->ops->try_read_u32 &&
           !(addr & 3) && mr->ops->try_read_u32(mr->opaque, addr, value);
}

bool memory_region_try_noop_write_u32(MemoryRegion *mr, hwaddr addr, uint32_t value)
{
    mr = memory_region_resolve_u32(mr, &addr);
    return mr && mr->ops && mr->ops->try_noop_write_u32 &&
           !(addr & 3) && mr->ops->try_noop_write_u32(mr->opaque, addr, value);
}''')
    # A four-byte access may straddle two subpage regions.
    path = root / 'system/physmem.c'
    original = path.read_text()
    start = original.index('static MemoryRegion *memory_region_resolve_u32')
    end = original.index('bool memory_region_try_read_u32', start)
    body = original[start:end].replace('return false;', 'return NULL;')
    if body != original[start:end]:
        path.write_text(original[:start] + body + original[end:])

    edit('accel/tcg/cputlb.c', '''    section = io_prepare(&mr_offset, cpu, full->xlat_section, attrs, addr, ra);
    mr = section->mr;

    BQL_LOCK_GUARD();
    return int_st_mmio_leN''', '''    section = iotlb_to_section(cpu, full->xlat_section, attrs);
    mr_offset = (full->xlat_section & TARGET_PAGE_MASK) + addr;
    mr = section->mr;
    if (size == 4 && !(addr & 3) && !icount_enabled() &&
        !cpu_plugin_mem_cbs_enabled(cpu) &&
        memory_region_try_noop_write_u32(mr, mr_offset, val_le)) {
        return val_le >> 32;
    }

    io_check_recompile(cpu, ra);
    BQL_LOCK_GUARD();
    return int_st_mmio_leN''')
