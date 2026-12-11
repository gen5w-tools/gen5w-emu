"""Backport QEMU 4dea00368dc7: separate TLB and atomic alignment.

Unaligned Normal-memory accesses remain valid while Device-memory accesses
retain their architectural alignment checks. In particular, AArch32 NEON
multiple-structure loads used by Android's memcpy must not acquire a wider
alignment requirement merely because TCG coalesces their elements. Preserve
the original element alignment for Device mappings after that coalescing.
"""
from pathlib import Path


def apply(source):
    root = Path(source)
    marker = 'MO_ALIGN_TLB_ONLY = 1 << 8'

    def edit(name, before, after, count=1):
        path = root / name
        text = path.read_text()
        if text.count(before) != count:
            raise RuntimeError(f'ARM TLB alignment anchor changed: {name}')
        path.write_text(text.replace(before, after))

    def preserve_neon_element_alignment():
        path = root / 'target/arm/tcg/translate-neon.c'
        updated = '''        if ((align & ~MO_ALIGN_TLB_ONLY) == MO_ALIGN) {
            align = pow2_align(size) | (align & MO_ALIGN_TLB_ONLY);
        }
'''
        if updated in path.read_text():
            return
        edit('target/arm/tcg/translate-neon.c', '''        if (align == MO_ALIGN) {
            align = pow2_align(size);
        }
''', updated)

    if marker in (root / 'include/exec/memop.h').read_text():
        preserve_neon_element_alignment()
        return

    edit('accel/tcg/cputlb.c', '''        int a_bits = memop_alignment_bits(memop);

        /*
         * This alignment check differs from the one above, in that this is
         * based on the atomicity of the operation. The intended use case is
         * the ARM memory type field of each PTE, where access to pages with
         * Device memory type require alignment.
         */
        if (unlikely(flags & TLB_CHECK_ALIGNED)) {
            int at_bits = memop_atomicity_bits(memop);
            a_bits = MAX(a_bits, at_bits);
        }
''', '''        int a_bits = memop_tlb_alignment_bits(memop, flags & TLB_CHECK_ALIGNED);
''')
    edit('include/exec/memop.h', '''    MO_ALIGN    = MO_AMASK,

    /*
     * MO_ATOM_* describes the atomicity requirements of the operation:
''', '''    MO_ALIGN    = MO_AMASK,

    /*
     * MO_ALIGN_TLB_ONLY:
     * Apply MO_AMASK only along the TCG slow path if TLB_CHECK_ALIGNED
     * is set; otherwise unaligned access is permitted.
     * This is used by target/arm, where unaligned accesses are
     * permitted for pages marked Normal but aligned accesses are
     * required for pages marked Device.
     */
    MO_ALIGN_TLB_ONLY = 1 << 8,

    /*
     * MO_ATOM_* describes the atomicity requirements of the operation:
''')
    edit('include/exec/memop.h', '    MO_ATOM_SHIFT         = 8,',
         '    MO_ATOM_SHIFT         = 9,')
    edit('include/exec/memop.h', ''' * memop_alignment_bits:
 * @memop: MemOp value
 *
 * Extract the alignment size from the memop.
 */
static inline unsigned memop_alignment_bits(MemOp memop)
{
    unsigned a = memop & MO_AMASK;

    if (a == MO_UNALN) {
''', ''' * memop_tlb_alignment_bits:
 * @memop: MemOp value
 *
 * Extract the alignment size for use with TLB_CHECK_ALIGNED.
 */
static inline unsigned memop_tlb_alignment_bits(MemOp memop, bool tlb_check)
{
    unsigned a = memop & MO_AMASK;

    if (a == MO_UNALN || (!tlb_check && (memop & MO_ALIGN_TLB_ONLY))) {
''')
    edit('include/exec/memop.h', ''' * memop_atomicity_bits:
 * @memop: MemOp value
 *
 * Extract the atomicity size from the memop.
 */
''', ''' * memop_alignment_bits:
 * @memop: MemOp value
 *
 * Extract the alignment size from the memop.
 */
''')
    edit('include/exec/memop.h', '''static inline unsigned memop_atomicity_bits(MemOp memop)
{
    unsigned size = memop & MO_SIZE;

    switch (memop & MO_ATOM_MASK) {
    case MO_ATOM_NONE:
        size = MO_8;
        break;
    case MO_ATOM_IFALIGN_PAIR:
    case MO_ATOM_WITHIN16_PAIR:
        size = size ? size - 1 : 0;
        break;
    default:
        break;
    }
    return size;
}
''', '''static inline unsigned memop_alignment_bits(MemOp memop)
{
    return memop_tlb_alignment_bits(memop, false);
}
''')
    edit('target/arm/ptw.c', '        unsigned a_bits = memop_atomicity_bits(memop);',
         '        unsigned a_bits = memop_tlb_alignment_bits(memop, true);')
    edit('target/arm/tcg/translate-neon.c',
         '        align = s->align_mem ? MO_ALIGN : 0;',
         '        align = MO_ALIGN | (s->align_mem ? 0 : MO_ALIGN_TLB_ONLY);')
    edit('target/arm/tcg/translate.h', '''    if (s->align_mem && !(opc & MO_AMASK)) {
        opc |= MO_ALIGN;
    }
''', '''    if (!(opc & MO_AMASK)) {
        opc |= MO_ALIGN | (s->align_mem ? 0 : MO_ALIGN_TLB_ONLY);
    }
''')
    edit('target/arm/tcg/translate-a64.c', '''    if (s->align_mem) {
        mop |= (a->sz == 2 ? MO_ALIGN_4 : MO_ALIGN_8);
    }
''', '''    mop |= (a->sz == 2 ? MO_ALIGN_4 : MO_ALIGN_8);
    mop |= (s->align_mem ? 0 : MO_ALIGN_TLB_ONLY);
''', count=2)
    edit('tcg/tcg.c', '''                    const char *s_al, *s_op, *s_at;
                    MemOpIdx oi = op->args[k++];
                    MemOp mop = get_memop(oi);
                    unsigned ix = get_mmuidx(oi);

                    s_al = alignment_name[(mop & MO_AMASK) >> MO_ASHIFT];
                    s_op = ldst_name[mop & (MO_BSWAP | MO_SSIZE)];
                    s_at = atom_name[(mop & MO_ATOM_MASK) >> MO_ATOM_SHIFT];
                    mop &= ~(MO_AMASK | MO_BSWAP | MO_SSIZE | MO_ATOM_MASK);

                    /* If all fields are accounted for, print symbolically. */
                    if (!mop && s_al && s_op && s_at) {
                        col += ne_fprintf(f, ",%s%s%s,%u",
                                          s_at, s_al, s_op, ix);
''', '''                    const char *s_al, *s_tlb, *s_op, *s_at;
                    MemOpIdx oi = op->args[k++];
                    MemOp mop = get_memop(oi);
                    unsigned ix = get_mmuidx(oi);

                    s_tlb = mop & MO_ALIGN_TLB_ONLY ? "tlb+" : "";
                    s_al = alignment_name[(mop & MO_AMASK) >> MO_ASHIFT];
                    s_op = ldst_name[mop & (MO_BSWAP | MO_SSIZE)];
                    s_at = atom_name[(mop & MO_ATOM_MASK) >> MO_ATOM_SHIFT];
                    mop &= ~(MO_AMASK | MO_BSWAP | MO_SSIZE |
                             MO_ATOM_MASK | MO_ALIGN_TLB_ONLY);

                    /* If all fields are accounted for, print symbolically. */
                    if (!mop && s_al && s_op && s_at) {
                        col += ne_fprintf(f, ",%s%s%s%s,%u",
                                          s_at, s_al, s_tlb, s_op, ix);
''')
    preserve_neon_element_alignment()


if __name__ == '__main__':
    import sys
    apply(sys.argv[1])
