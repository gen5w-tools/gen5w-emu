/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * ARM and Thumb frontend for the Gen5W hardware backend. Register 15,
 * exception-producing instructions and unsupported encodings exit to TCG.
 */

enum {
    A32_OPERAND = 16,
    A32_FLAGS = 17,
    A32_NEW_FLAGS = 18,
    A32_CARRY = 20,
};

enum A32ALU {
    A32_AND, A32_EOR, A32_SUB, A32_RSB, A32_ADD, A32_ADC, A32_SBC, A32_RSC,
    A32_TST, A32_TEQ, A32_CMP, A32_CMN, A32_ORR, A32_MOV, A32_BIC, A32_MVN,
    A32_ORN,
};

static unsigned a32_temp(FastBlock *block, unsigned temp)
{
    block->region->scratch |= gpr(temp);
    return temp;
}

static void a32_read(FastBlock *block, unsigned reg)
{
    if (reg < 15) {
        block->region->regs |= gpr(reg);
    }
}

static void a32_write(FastBlock *block, unsigned reg)
{
    if (reg < 15) {
        block->region->outputs |= gpr(reg);
        block->region->regs |= gpr(reg);
    }
}

static unsigned a32_constant(FastBlock *block, uint32_t value)
{
    unsigned temp = a32_temp(block, A32_OPERAND);
    emit_address(block, temp, value);
    return temp;
}

static void a32_nz(FastBlock *block, unsigned value)
{
    unsigned before = a32_temp(block, A32_FLAGS);
    unsigned after = a32_temp(block, A32_NEW_FLAGS);

    /* Logical instructions with an unshifted operand preserve C and V. */
    emit(block, 0xd53b4200 | before);                          /* mrs NZCV */
    emit(block, 0x6a00001f | (value << 16) | (value << 5));   /* tst wN,wN */
    emit(block, 0xd53b4200 | after);                           /* mrs NZCV */
    emit(block, 0xd340fc00 | (30u << 16) | (after << 5) | after); /* lsr #30 */
    emit(block, 0xb3400400 | (34u << 16) | (after << 5) | before); /* bfi #30,#2 */
    emit(block, 0xd51b4200 | before);                          /* msr NZCV */
    block->region->reads_nzcv = true;
    block->region->writes_nzcv = true;
}

static bool a32_logical(unsigned op)
{
    return op == A32_AND || op == A32_EOR || op == A32_TST || op == A32_TEQ ||
           op >= A32_ORR;
}

static void a32_alu(FastBlock *block, unsigned op, bool setflags,
                    unsigned rd, unsigned rn, unsigned rm)
{
    static const uint32_t opcode[] = {
        [A32_AND] = 0x0a000000, [A32_EOR] = 0x4a000000,
        [A32_SUB] = 0x4b000000, [A32_RSB] = 0x4b000000,
        [A32_ADD] = 0x0b000000, [A32_ADC] = 0x1a000000,
        [A32_SBC] = 0x5a000000, [A32_RSC] = 0x5a000000,
        [A32_TST] = 0x0a000000, [A32_TEQ] = 0x4a000000,
        [A32_CMP] = 0x4b000000, [A32_CMN] = 0x0b000000,
        [A32_ORR] = 0x2a000000, [A32_MOV] = 0x2a000000,
        [A32_BIC] = 0x0a200000, [A32_MVN] = 0x2a200000,
        [A32_ORN] = 0x2a200000,
    };
    bool logical = a32_logical(op);
    unsigned dest = rd;

    if (logical && rd == 31) {
        dest = a32_temp(block, A32_NEW_FLAGS);
    }
    if (op == A32_MOV || op == A32_MVN) {
        rn = 31;
    }
    if (op == A32_RSB || op == A32_RSC) {
        unsigned swap = rn;
        rn = rm;
        rm = swap;
    }
    a32_read(block, rn);
    a32_read(block, rm);
    a32_write(block, rd);
    emit(block, opcode[op] | (setflags && !logical ? 0x20000000 : 0) |
                (rm << 16) | (rn << 5) | dest);
    if (op == A32_ADC || op == A32_SBC || op == A32_RSC) {
        block->region->reads_nzcv = true;
    }
    if (setflags && logical) {
        a32_nz(block, dest);
    } else if (setflags) {
        block->region->writes_nzcv = true;
    }
}

static void a32_alu_imm(FastBlock *block, unsigned op, bool setflags,
                        unsigned rd, unsigned rn, uint32_t imm)
{
    if (op == A32_MOV) {
        emit_address(block, rd, imm);
        a32_write(block, rd);
        if (setflags) {
            a32_nz(block, rd);
        }
        return;
    }
    if (imm < 4096 && (op == A32_ADD || op == A32_SUB ||
                       op == A32_CMN || op == A32_CMP)) {
        uint32_t opcode = op == A32_SUB || op == A32_CMP ?
                          0x51000000 : 0x11000000;
        emit(block, opcode | (setflags ? 0x20000000 : 0) |
                    (imm << 10) | (rn << 5) | rd);
        a32_read(block, rn);
        a32_write(block, rd);
        block->region->writes_nzcv |= setflags;
        return;
    }
    a32_alu(block, op, setflags, rd, rn, a32_constant(block, imm));
}

/* Replace C from one bit of the unshifted operand. The ALU's NZ update
 * then preserves that carry and the original V bit. */
static void a32_carry_from_bit(FastBlock *block, unsigned rm, unsigned bit)
{
    unsigned flags = a32_temp(block, A32_FLAGS);
    unsigned carry = a32_temp(block, A32_CARRY);
    emit(block, 0x53000000 | (bit << 16) | (bit << 10) |
                (rm << 5) | carry); /* ubfx wCarry,wRm,#bit,#1 */
    emit(block, 0xd53b4200 | flags);
    emit(block, 0xb3400000 | (35u << 16) | (carry << 5) | flags);
    emit(block, 0xd51b4200 | flags);
    block->region->reads_nzcv = true;
    block->region->writes_nzcv = true;
}

static unsigned a32_shift_imm(FastBlock *block, unsigned rm, unsigned type,
                               unsigned shift, bool carry)
{
    static const uint32_t bitfield[] = {
        0x53000000, 0x53007c00, 0x13007c00, 0x13800000,
    };
    unsigned temp = a32_temp(block, A32_OPERAND);
    uint32_t code = bitfield[type] | (rm << 5) | temp;

    a32_read(block, rm);
    if (carry) {
        unsigned bit = type == 0 ? 32 - shift : shift - 1;
        a32_carry_from_bit(block, rm, bit);
    }
    if (type == 0) {
        code |= ((32 - shift) << 16) | ((31 - shift) << 10);
    } else if (type == 3) {
        code |= (rm << 16) | (shift << 10);
    } else {
        code |= shift << 16;
    }
    emit(block, code);
    return temp;
}

static bool emit_thumb2_alu(FastBlock *block, uint32_t insn)
{
    static const int8_t operations[] = {
        A32_AND, A32_BIC, A32_ORR, A32_ORN, A32_EOR, -1, -1, -1,
        A32_ADD, -1, A32_ADC, A32_SBC, -1, A32_SUB, A32_RSB, -1,
    };
    bool immediate = (insn & 0xfa008000) == 0xf0000000;
    bool shifted = (insn & 0xfe008000) == 0xea000000;
    bool setflags = insn & (1u << 20);
    unsigned rn = extract32(insn, 16, 4), rd = extract32(insn, 8, 4);
    unsigned rm = insn & 15;
    int op = operations[extract32(insn, 21, 4)];

    if ((!immediate && !shifted) || op < 0 ||
        (shifted && (rm == 13 || rm == 15))) {
        return false;
    }
    if (rn == 15) {
        if (op != A32_ORR && op != A32_ORN) {
            return false;
        }
        op = op == A32_ORR ? A32_MOV : A32_MVN;
        rn = 31;
    }
    if (rd == 15) {
        if (!setflags) {
            return false;
        }
        switch (op) {
        case A32_AND: op = A32_TST; break;
        case A32_EOR: op = A32_TEQ; break;
        case A32_ADD: op = A32_CMN; break;
        case A32_SUB: op = A32_CMP; break;
        default: return false;
        }
        rd = 31;
    }
    if ((rn == 13 || rd == 13) &&
        op != A32_ADD && op != A32_SUB && op != A32_CMN && op != A32_CMP) {
        return false;
    }

    bool carry = setflags && a32_logical(op);
    if (immediate) {
        unsigned imm12 = (extract32(insn, 26, 1) << 11) |
                         (extract32(insn, 12, 3) << 8) | (insn & 255);
        uint32_t imm = imm12 & 255;
        if (imm12 >= 1024) {
            imm = ror32(128 | (imm12 & 127), imm12 >> 7);
            if (carry) {
                unsigned temp = a32_constant(block, imm);
                a32_carry_from_bit(block, temp, 31);
                a32_alu(block, op, setflags, rd, rn, temp);
                return true;
            }
        } else if (imm12 >> 8) {
            if (!imm) {
                return false;
            }
            static const uint32_t replicate[] = {
                0, 0x00010001, 0x01000100, 0x01010101,
            };
            imm *= replicate[imm12 >> 8];
        }
        a32_alu_imm(block, op, setflags, rd, rn, imm);
        return true;
    }

    unsigned type = extract32(insn, 4, 2);
    unsigned shift = (extract32(insn, 12, 3) << 2) | extract32(insn, 6, 2);
    if ((!shift && type) || (rd == 13 && (type || shift > 3))) {
        /* The zero encodings for LSR/ASR/RRX have special semantics. */
        return false;
    }
    if (shift) {
        rm = a32_shift_imm(block, rm, type, shift, carry);
    }
    a32_alu(block, op, setflags, rd, rn, rm);
    return true;
}

static unsigned a32_cond_skip(FastBlock *block, unsigned cond)
{
    unsigned pos = block->words;
    if (cond < 14) {
        block->region->reads_nzcv = true;
        emit(block, 0x54000000 | (cond ^ 1));
    }
    return pos;
}

static void a32_patch_skip(FastBlock *block, unsigned pos)
{
    block->code[pos] |= (block->words - pos) << 5;
}

static unsigned a32_branch(FastBlock *block, unsigned index, int target,
                           unsigned cond, unsigned return_width)
{
    unsigned skip = a32_cond_skip(block, cond);
    if (return_width) {
        uint32_t pc = block->region->pc + (index + return_width) * block->stride;
        emit_address(block, 14, pc | (block->region->isa == FAST_THUMB));
        a32_write(block, 14);
        if (!block->return_to && index + return_width < block->limit &&
            target >= 0 && target < block->limit) {
            block->return_to = index + return_width;
        }
    }
    emit_edge(block, index, target);
    if (cond < 14) {
        a32_patch_skip(block, skip);
        return 1;
    }
    return 2;
}

/*
 * Link one local BX LR when its link value still names the local call site.
 * Preserve guest flags and fall back for returns reached from other callers.
 */
static unsigned a32_return(FastBlock *block, unsigned index, unsigned cond)
{
    if (!block->return_to) {
        return 0;
    }
    unsigned skip = a32_cond_skip(block, cond);
    unsigned temp = a32_temp(block, A32_RETURN_CHECK);
    uint32_t return_pc = block->region->pc + block->return_to * block->stride;
    emit_address(block, temp, return_pc | (block->region->isa == FAST_THUMB));
    emit(block, 0x4a0e0000 | (temp << 5) | temp);
    unsigned mismatch = block->words;
    emit(block, 0x35000000 | temp); /* cbnz wTemp, fallback */
    a32_read(block, 14);
    emit_edge(block, index, block->return_to);
    a32_patch_skip(block, mismatch);
    emit_exit(block, block->region->pc + index * block->stride);
    if (cond < 14) {
        a32_patch_skip(block, skip);
        return 1;
    }
    return 2;
}

static void a32_add_offset(FastBlock *block, unsigned rd, unsigned rn, int delta)
{
    uint32_t opcode = delta < 0 ? 0x51000000 : 0x11000000;
    emit(block, opcode | (abs(delta) << 10) | (rn << 5) | rd);
}

static bool a32_load(FastBlock *block, unsigned rd, unsigned rn,
                     unsigned bytes, int delta, bool pre, bool writeback,
                     uint32_t pc)
{
    static const uint32_t ldr[] = { [1] = 0x39400000, [2] = 0x79400000,
                                    [4] = 0xb9400000 };
    unsigned address = rn;

    if (rd == 15 || (writeback && (rn == 15 || rn == rd))) {
        return false;
    }
    if (rn == 15) {
        address = a32_constant(block, pc + delta);
    } else {
        a32_read(block, rn);
        if (pre && delta) {
            address = a32_temp(block, A32_OPERAND);
            a32_add_offset(block, address, rn, delta);
        }
    }
    emit(block, ldr[bytes] | (address << 5) | rd);
    a32_write(block, rd);
    if (writeback) {
        a32_add_offset(block, rn, rn, delta);
        a32_write(block, rn);
    }
    block->region->loads = true;
    return true;
}

static void a32_store_guard(FastBlock *block, uint32_t pc)
{
    block->region->scratch |= gpr(STORE_EPOCH_PTR) | gpr(STORE_EPOCH_VALUE) |
                              gpr(STORE_GUARD_TEMP);
    emit(block, 0xc8dffc00 | (STORE_EPOCH_PTR << 5) | STORE_GUARD_TEMP); /* ldar */
    emit(block, 0xca000000 | (STORE_EPOCH_VALUE << 16) |
                (STORE_GUARD_TEMP << 5) | STORE_GUARD_TEMP);
    emit(block, 0xb4000060 | STORE_GUARD_TEMP); /* cbz past the TCG exit */
    emit_exit(block, pc);
    block->region->stores = true;
}

static void a32_guard_alignment(FastBlock *block, unsigned address,
                                unsigned size, uint32_t pc)
{
    if (size == 1) {
        return;
    }
    unsigned temp = a32_temp(block, STORE_GUARD_TEMP);
    emit(block, (size == 2 ? 0x12000000 : 0x12000400) |
                (address << 5) | temp);
    emit(block, 0x34000060 | temp);
    emit_exit(block, pc);
}

/* Keep every transfer of a multi-access instruction in one shadow page. */
static void a32_guard_page(FastBlock *block, unsigned address,
                           unsigned size, uint32_t pc)
{
    unsigned temp = a32_temp(block, STORE_GUARD_TEMP);
    a32_add_offset(block, temp, address, size - 1);
    emit(block, 0x4a000000 | (address << 16) | (temp << 5) | temp);
    emit(block, 0x53007c00 | (12u << 16) | (temp << 5) | temp);
    emit(block, 0x34000060 | temp);
    emit_exit(block, pc);
}

static bool a32_store(FastBlock *block, unsigned rt, unsigned rn,
                      unsigned bytes, int delta, bool pre, bool writeback,
                      uint32_t pc)
{
    static const uint32_t str[] = {
        [1] = 0x39000000, [2] = 0x79000000, [4] = 0xb9000000,
    };
    unsigned address = rn;
    if (rt == 15 || rn == 15 ||
        (writeback && rn == rt)) {
        return false;
    }
    a32_read(block, rt);
    a32_read(block, rn);
    if (pre && delta) {
        address = a32_temp(block, A32_OPERAND);
        a32_add_offset(block, address, rn, delta);
    }
    a32_guard_alignment(block, address, bytes, pc);
    a32_store_guard(block, pc);
    emit(block, str[bytes] | (address << 5) | rt);
    if (writeback) {
        a32_add_offset(block, rn, rn, delta);
        a32_write(block, rn);
    }
    return true;
}

static bool a32_multiple(FastBlock *block, unsigned rn, uint16_t list,
                         bool up, bool pre, bool writeback, bool load,
                         uint32_t pc)
{
    unsigned count = ctpop16(list);
    if (!count || (list & (1u << 15)) || rn == 15 ||
        (writeback && (list & (1u << rn)))) {
        return false;
    }

    unsigned address = a32_temp(block, A32_OPERAND);
    int offset = up ? (pre ? 4 : 0) : -(int)count * 4 + (pre ? 0 : 4);
    a32_read(block, rn);
    a32_add_offset(block, address, rn, offset);
    a32_guard_alignment(block, address, 4, pc);

    if (count > 1) {
        a32_guard_page(block, address, count * 4, pc);
    }
    if (!load) {
        a32_store_guard(block, pc);
    }
    for (unsigned i = 0; list;) {
        unsigned first = ctz32(list);
        list &= list - 1;
        if (list) {
            unsigned second = ctz32(list);
            list &= list - 1;
            uint32_t op = load ? 0x29400000 : 0x29000000; /* ldp/stp Wt, Wt2 */
            emit(block, op | (i << 15) | (second << 10) | (address << 5) | first);
            if (load) {
                a32_write(block, second);
            } else {
                a32_read(block, second);
            }
            i += 2;
        } else {
            uint32_t op = load ? 0xb9400000 : 0xb9000000;
            emit(block, op | (i << 10) | (address << 5) | first);
        }
        if (load) {
            a32_write(block, first);
        } else {
            a32_read(block, first);
        }
    }
    if (writeback) {
        a32_add_offset(block, rn, rn, up ? (int)count * 4 : -(int)count * 4);
        a32_write(block, rn);
    }
    block->region->loads |= load;
    return true;
}

static bool emit_arm_body(FastBlock *block, uint32_t insn, uint32_t pc)
{
    unsigned rd = extract32(insn, 12, 4), rn = extract32(insn, 16, 4);
    unsigned rm = insn & 15;
    unsigned op = extract32(insn, 21, 4);
    bool setflags = extract32(insn, 20, 1);
    bool immediate = extract32(insn, 25, 1);

    if ((insn & 0x0fffffff) == 0x0320f000) { /* NOP */
        return true;
    }
    if ((insn & 0x0fb00000) == 0x03000000) { /* MOVW/MOVT */
        if (rd == 15) {
            return false;
        }
        uint32_t imm = (rn << 12) | (insn & 0xfff);
        uint32_t opcode = insn & 0x00400000 ? 0x72a00000 : 0x52800000;
        emit(block, opcode | (imm << 5) | rd);
        a32_write(block, rd);
        return true;
    }
    if ((insn & 0x0fe0f0f0) == 0x00000090) { /* MUL/MULS */
        unsigned dest = rn, rs = extract32(insn, 8, 4);
        if (dest == 15 || rm == 15 || rs == 15) {
            return false;
        }
        emit(block, 0x1b007c00 | (rs << 16) | (rm << 5) | dest);
        a32_read(block, rm);
        a32_read(block, rs);
        a32_write(block, dest);
        if (setflags) {
            a32_nz(block, dest);
        }
        return true;
    }
    if ((insn & 0x0e500000) == 0x08000000) { /* STM, ordinary register bank */
        return a32_multiple(block, rn, insn, insn & 0x00800000,
                            insn & 0x01000000, insn & 0x00200000, false, pc);
    }
    if ((insn & 0x0e100000) == 0x04000000) { /* STR/STRB immediate */
        bool pre = insn & 0x01000000;
        bool wb = insn & 0x00200000;
        if (!pre && wb) {
            return false;
        }
        int delta = insn & 4095;
        delta = insn & 0x00800000 ? delta : -delta;
        return a32_store(block, rd, rn, insn & 0x00400000 ? 1 : 4,
                         delta, pre, wb || !pre, pc);
    }
    if ((insn & 0x0e500000) == 0x08100000) { /* LDM, ordinary register bank */
        return a32_multiple(block, rn, insn, insn & 0x00800000,
                            insn & 0x01000000, insn & 0x00200000, true, pc);
    }
    if ((insn & 0x0e100000) == 0x04100000) { /* LDR/LDRB immediate */
        bool pre = insn & 0x01000000;
        bool wb = insn & 0x00200000;
        if (!pre && wb) { /* LDRT/LDRBT use a distinct access regime. */
            return false;
        }
        int delta = insn & 4095;
        delta = insn & 0x00800000 ? delta : -delta;
        return a32_load(block, rd, rn, insn & 0x00400000 ? 1 : 4,
                        delta, pre, wb || !pre, pc + 8);
    }
    if (insn & 0x0c000000) {
        return false;
    }
    if (op >= A32_TST && op <= A32_CMN) {
        /* Unset S encodes status-register operations and miscellaneous ops. */
        if (!setflags || rd != 0) {
            return false;
        }
        rd = 31;
    }
    if (rd == 15 || rn == 15 ||
        ((op == A32_MOV || op == A32_MVN) && rn != 0)) {
        return false;
    }

    if (immediate) {
        unsigned rotate = extract32(insn, 8, 4) * 2;
        if (rotate && setflags && a32_logical(op)) {
            return false;
        }
        a32_alu_imm(block, op, setflags, rd, rn, ror32(insn & 255, rotate));
        return true;
    } else {
        unsigned shift = extract32(insn, 7, 5);
        unsigned type = extract32(insn, 5, 2);
        if ((insn & 16) || rm == 15 || (!shift && type) ||
            (shift && setflags && a32_logical(op))) {
            return false;
        }
        if (shift) {
            static const uint32_t bitfield[] = {
                0x53000000, 0x53007c00, 0x13007c00, 0x13800000,
            };
            unsigned temp = a32_temp(block, A32_OPERAND);
            uint32_t code = bitfield[type] | (rm << 5) | temp;
            if (type == 0) {
                code |= ((32 - shift) << 16) | ((31 - shift) << 10);
            } else if (type == 3) {
                code |= (rm << 16) | (shift << 10);
            } else {
                code |= shift << 16;
            }
            emit(block, code);
            a32_read(block, rm);
            rm = temp;
        }
    }
    a32_alu(block, op, setflags, rd, rn, rm);
    return true;
}

static bool emit_a32_neon_memory(FastBlock *block, uint32_t insn, uint32_t pc)
{
    unsigned type = extract32(insn, 8, 4);
    unsigned rn = extract32(insn, 16, 4);
    unsigned rm = insn & 15;
    unsigned d = (extract32(insn, 22, 1) << 4) | extract32(insn, 12, 4);
    unsigned count = type == 2 ? 2 : 1;
    bool load = insn & (1u << 21);

    /* Contiguous VLD1/VST1, with two or four D registers in whole Q pairs. */
    if (!block->region->simd || (insn & 0xff900030) != 0xf4000000 ||
        (type != 2 && type != 10) || (d & 1) || d / 2 + count > 16 ||
        rn == 15 || (rm == rn && rm < 13)) {
        return false;
    }
    a32_read(block, rn);
    a32_guard_page(block, rn, count * 16, pc);
    if (!load) {
        a32_store_guard(block, pc);
    }
    unsigned v = d / 2;
    uint32_t op = load ? 0x3dc00000 : 0x3d800000;
    for (unsigned i = 0; i < count; i++) {
        emit(block, op | (i << 10) | (rn << 5) | (v + i));
        block->region->vectors |= gpr(v + i);
        if (load) {
            block->region->vector_outputs |= gpr(v + i);
        }
    }
    if (rm == 13) {
        a32_add_offset(block, rn, rn, count * 16);
        a32_write(block, rn);
    } else if (rm != 15) {
        a32_alu(block, A32_ADD, false, rn, rn, rm);
    }
    block->region->loads |= load;
    return true;
}

static bool emit_a32_neon(FastBlock *block, uint32_t insn)
{
    static const uint32_t logic[] = {
        0x4e201c00, 0x4e601c00, 0x4ea01c00, 0x4ee01c00,
        0x6e201c00, 0x6e601c00, 0x6ea01c00, 0x6ee01c00,
    };
    unsigned vd = (extract32(insn, 22, 1) << 4) | extract32(insn, 12, 4);
    unsigned vn = (extract32(insn, 7, 1) << 4) | extract32(insn, 16, 4);
    unsigned vm = (extract32(insn, 5, 1) << 4) | (insn & 15);
    uint32_t shape = insn & 0xfe800f10;
    uint32_t opcode;

    /* The canonical CPU state stores AArch32 D pairs in AArch64 V slots. */
    if (!block->region->simd || !(insn & (1u << 6)) || ((vd | vn | vm) & 1)) {
        return false;
    }
    if (shape == 0xf2000110) {
        unsigned op = (extract32(insn, 24, 1) << 2) | extract32(insn, 20, 2);
        opcode = logic[op];
    } else if (shape == 0xf2000800) {
        opcode = 0x4e208400 | (extract32(insn, 24, 1) << 29) |
                 (extract32(insn, 20, 2) << 22);
    } else {
        return false;
    }
    vd /= 2;
    vn /= 2;
    vm /= 2;
    block->region->vectors |= gpr(vd) | gpr(vn) | gpr(vm);
    block->region->vector_outputs |= gpr(vd);
    emit(block, opcode | (vm << 16) | (vn << 5) | vd);
    return true;
}

static unsigned emit_arm(FastBlock *block, uint32_t insn, unsigned index)
{
    unsigned cond = insn >> 28;
    if (cond == 15) {
        return emit_a32_neon(block, insn) ||
               emit_a32_neon_memory(block, insn, block->region->pc + index * 4);
    }
    if ((insn & 0x0e000000) == 0x0a000000) { /* B/BL */
        int target = (int)index + 2 + sextract32(insn, 0, 24);
        return a32_branch(block, index, target, cond, (insn >> 24) & 1);
    }
    if ((insn & 0x0fffffff) == 0x012fff1e) { /* BX LR */
        return a32_return(block, index, cond);
    }
    unsigned skip = a32_cond_skip(block, cond);
    if (!emit_arm_body(block, insn, block->region->pc + index * 4)) {
        block->words = skip;
        return 0;
    }
    if (cond < 14) {
        a32_patch_skip(block, skip);
    }
    return 1;
}

static unsigned emit_thumb(FastBlock *block, uint32_t insn, unsigned width,
                           unsigned index)
{
    unsigned rd, rn, rm, op;
    if (width == 2) {
        if (emit_thumb2_alu(block, insn)) {
            return 1;
        }
        if ((insn & 0xef000000) == 0xef000000) {
            uint32_t arm = (insn & 0xe2ffffff) |
                           ((insn & (1u << 28)) >> 4) | (1u << 28);
            return emit_a32_neon(block, arm);
        }
        uint32_t pc = block->region->pc + index * 2;
        if ((insn & 0xff000000) == 0xf9000000 &&
            emit_a32_neon_memory(block, insn ^ 0x0d000000, pc)) {
            return 1;
        }
        uint32_t plain = insn & 0xfbf08000;
        if (plain == 0xf2000000 || plain == 0xf2a00000) { /* ADDW/SUBW/ADR */
            rd = extract32(insn, 8, 4);
            rn = extract32(insn, 16, 4);
            if (rd == 15 || (rd == 13 && rn != 13)) {
                return 0;
            }
            unsigned imm = (extract32(insn, 26, 1) << 11) |
                           (extract32(insn, 12, 3) << 8) | (insn & 255);
            int delta = plain == 0xf2000000 ? imm : -imm;
            if (rn == 15) {
                emit_address(block, rd, (uint32_t)(QEMU_ALIGN_DOWN(pc + 4, 4) + delta));
            } else {
                a32_add_offset(block, rd, rn, delta);
                a32_read(block, rn);
            }
            a32_write(block, rd);
            return 1;
        }
        uint32_t branch = insn & 0xf800d000;
        if (branch == 0xf0008000 && extract32(insn, 22, 4) < 14) {
            unsigned imm = (extract32(insn, 26, 1) << 19) |
                           (extract32(insn, 11, 1) << 18) |
                           (extract32(insn, 13, 1) << 17) |
                           (extract32(insn, 16, 6) << 11) | (insn & 2047);
            return a32_branch(block, index, (int)index + 2 +
                              sextract32(imm, 0, 20), extract32(insn, 22, 4), 0);
        }
        /* BL/B.W (immediate). BLX changes instruction set and exits to TCG. */
        if (branch == 0xf000d000 || branch == 0xf0009000) {
            unsigned s = extract32(insn, 26, 1);
            unsigned i1 = !(extract32(insn, 13, 1) ^ s);
            unsigned i2 = !(extract32(insn, 11, 1) ^ s);
            unsigned imm = (s << 23) | (i1 << 22) | (i2 << 21) |
                           (extract32(insn, 16, 10) << 11) | (insn & 2047);
            return a32_branch(block, index, (int)index + 2 +
                              sextract32(imm, 0, 24), 14,
                              branch == 0xf000d000 ? 2 : 0);
        }
        uint32_t move = insn & 0xfbf08000;
        if (move == 0xf2400000 || move == 0xf2c00000) {
            rd = extract32(insn, 8, 4);
            if (rd >= 13 && rd != 14) {
                return 0;
            }
            unsigned imm = (extract32(insn, 16, 4) << 12) |
                           (extract32(insn, 26, 1) << 11) |
                           (extract32(insn, 12, 3) << 8) | (insn & 255);
            emit(block, (move == 0xf2400000 ? 0x52800000 : 0x72a00000) |
                        (imm << 5) | rd);
            a32_write(block, rd);
            return 1;
        }
        uint32_t store = insn & 0xfff00000;
        unsigned rt = extract32(insn, 12, 4), base = extract32(insn, 16, 4);
        if (store == 0xf8c00000 || store == 0xf8800000 || store == 0xf8a00000) {
            unsigned size = store == 0xf8c00000 ? 4 : store == 0xf8a00000 ? 2 : 1;
            return a32_store(block, rt, base, size, insn & 4095, true, false, pc);
        }
        if ((store == 0xf8400000 || store == 0xf8000000 || store == 0xf8200000) &&
            (insn & 0x0900) == 0x0900) { /* signed immediate with writeback */
            unsigned size = store == 0xf8400000 ? 4 : store == 0xf8200000 ? 2 : 1;
            int offset = insn & 255;
            return a32_store(block, rt, base, size, insn & 0x0200 ? offset : -offset,
                             insn & 0x0400, true, pc);
        }
        uint32_t multiple = insn & 0xffc00000;
        if (multiple == 0xe8800000 || multiple == 0xe9000000) {
            uint16_t list = insn;
            if (ctpop16(list) < 2 || (list & 0xa000)) {
                return 0;
            }
            bool up = multiple == 0xe8800000;
            return a32_multiple(block, base, list, up, !up, insn & 0x00200000,
                                insn & 0x00100000, pc);
        }
        uint32_t load = insn & 0xfff00000;
        if ((load == 0xf8500000 || load == 0xf8100000 || load == 0xf8300000) &&
            (insn & 0x0900) == 0x0900 && base != 15) {
            unsigned size = load == 0xf8500000 ? 4 : load == 0xf8300000 ? 2 : 1;
            int offset = insn & 255;
            return a32_load(block, rt, base, size, insn & 0x0200 ? offset : -offset,
                            insn & 0x0400, true, pc);
        }
        if (load == 0xf8d00000 || load == 0xf8900000 || load == 0xf8b00000) {
            uint32_t pc = QEMU_ALIGN_DOWN(block->region->pc + index * 2 + 4, 4);
            unsigned size = load == 0xf8d00000 ? 4 : load == 0xf8b00000 ? 2 : 1;
            return a32_load(block, extract32(insn, 12, 4), extract32(insn, 16, 4),
                            size, insn & 4095, true, false, pc);
        }
        return 0;
    }
    if ((insn & 0xf000) == 0xd000 && extract32(insn, 8, 4) < 14) {
        return a32_branch(block, index, (int)index + 2 +
                          sextract32(insn, 0, 8), extract32(insn, 8, 4), 0);
    }
    if ((insn & 0xf800) == 0xe000) {
        return a32_branch(block, index, (int)index + 2 +
                          sextract32(insn, 0, 11), 14, 0);
    }
    if ((insn & 0xf500) == 0xb100) { /* CBZ/CBNZ */
        unsigned skip = block->words;
        unsigned reg = insn & 7;
        unsigned delta = extract32(insn, 3, 5) | (extract32(insn, 9, 1) << 5);
        emit(block, 0x34000000 | (!(insn & 0x0800) << 24) | reg);
        a32_read(block, reg);
        emit_edge(block, index, index + 2 + delta);
        a32_patch_skip(block, skip);
        return 1;
    }
    uint16_t store = insn & 0xf800;
    uint32_t pc = block->region->pc + index * 2;
    if (store == 0xc000) {
        return a32_multiple(block, extract32(insn, 8, 3), insn & 255,
                            true, false, true, false, pc);
    }
    if (store == 0x6000 || store == 0x7000 || store == 0x8000) {
        unsigned size = store == 0x6000 ? 4 : store == 0x8000 ? 2 : 1;
        return a32_store(block, insn & 7, extract32(insn, 3, 3), size,
                         extract32(insn, 6, 5) * size, true, false, pc);
    }
    if (store == 0x9000) {
        return a32_store(block, extract32(insn, 8, 3), 13, 4,
                         (insn & 255) * 4, true, false, pc);
    }
    if ((insn & 0xf800) == 0xc800) { /* LDMIA (Thumb) */
        rn = extract32(insn, 8, 3);
        return a32_multiple(block, rn, insn & 255, true, false,
                            !(insn & (1u << rn)), true, pc);
    }
    if ((insn & 0xfe00) == 0xb400) { /* PUSH */
        return a32_multiple(block, 13, (insn & 255) | ((insn & 256) << 6),
                            false, true, true, false, pc);
    }
    if ((insn & 0xff00) == 0xbc00) { /* POP without PC */
        return a32_multiple(block, 13, insn & 255, true, false, true, true, pc);
    }
    if (insn == 0x4770) { /* BX LR */
        return a32_return(block, index, 14);
    }
    if ((insn & 0xfc00) == 0x4400) {
        unsigned form = extract32(insn, 8, 2);
        rn = (insn & 7) | ((insn >> 4) & 8);
        rm = extract32(insn, 3, 4);
        if (form == 3 || rn == 15) {
            return 0;
        }
        if (rm == 15) {
            rm = a32_constant(block, pc + 4);
        }
        static const unsigned ops[] = { A32_ADD, A32_CMP, A32_MOV };
        a32_alu(block, ops[form], form == 1, form == 1 ? 31 : rn, rn, rm);
        return 1;
    }
    uint16_t load = insn & 0xf800;
    if (load == 0x6800 || load == 0x7800 || load == 0x8800) {
        unsigned size = load == 0x6800 ? 4 : load == 0x8800 ? 2 : 1;
        return a32_load(block, insn & 7, extract32(insn, 3, 3), size,
                        extract32(insn, 6, 5) * size, true, false, 0);
    }
    if (load == 0x4800 || load == 0x9800) {
        uint32_t pc = QEMU_ALIGN_DOWN(block->region->pc + index * 2 + 4, 4);
        return a32_load(block, extract32(insn, 8, 3), load == 0x4800 ? 15 : 13,
                        4, (insn & 255) * 4, true, false, pc);
    }
    if ((insn & 0xe000) == 0x2000) {
        static const unsigned ops[] = { A32_MOV, A32_CMP, A32_ADD, A32_SUB };
        op = ops[extract32(insn, 11, 2)];
        rn = extract32(insn, 8, 3);
        rd = op == A32_CMP ? 31 : rn;
        a32_alu_imm(block, op, true, rd, rn, insn & 255);
        return 1;
    } else if ((insn & 0xf800) == 0x1800) {
        op = insn & 0x0200 ? A32_SUB : A32_ADD;
        rd = insn & 7;
        rn = extract32(insn, 3, 3);
        rm = extract32(insn, 6, 3);
        if (insn & 0x0400) {
            a32_alu_imm(block, op, true, rd, rn, rm);
            return 1;
        }
    } else if ((insn & 0xffc0) == 0) { /* LSL #0 / MOVS */
        op = A32_MOV;
        rd = insn & 7;
        rn = 31;
        rm = extract32(insn, 3, 3);
    } else if ((insn & 0xfc00) == 0x4000) {
        op = extract32(insn, 6, 4);
        rn = insn & 7;
        rm = extract32(insn, 3, 3);
        rd = rn;
        if (op >= A32_TST && op <= A32_CMN) {
            rd = 31;
        }
        switch (op) {
        case 2: case 3: case 4: case 7: /* register shifts */
            return 0;
        case 9: /* RSBS with zero */
            op = A32_RSB;
            rd = rn;
            rn = rm;
            rm = 31;
            break;
        case 13: /* MULS */
            emit(block, 0x1b007c00 | (rm << 16) | (rn << 5) | rd);
            a32_read(block, rm);
            a32_write(block, rd);
            a32_nz(block, rd);
            return 1;
        }
    } else if (insn == 0xbf00) { /* NOP */
        return 1;
    } else {
        return 0;
    }
    a32_alu(block, op, true, rd, rn, rm);
    return 1;
}
