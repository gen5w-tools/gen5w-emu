"""Compile and run the Mali-400 job executor: hand-built geometry and fragment jobs, then garbage."""
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

SOURCE = r'''
#include <assert.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define UTGARD_GP_BUDGET 4096
#define UTGARD_PP_BUDGET (1u << 14)
#define UTGARD_PP_SPAN 64
#ifndef GARBAGE
#define GARBAGE 3000
#endif
#include "gen5w-utgard.h"

/* RAM at PA: two pages of page table, 14 mapped backwards from VA, one for a second page directory. */
#define PA 0x80000000u
#define VA 0x10000000u
static uint8_t ram[17 * 0x1000];
static UtgardExec e;

static bool io(void *opaque, uint64_t pa, void *data, size_t size, bool write) {
    if (pa < PA || pa - PA > sizeof(ram) || size > sizeof(ram) - (pa - PA)) return false;
    if (write) memcpy(ram + (pa - PA), data, size); else memcpy(data, ram + (pa - PA), size);
    return true;
}
static uint8_t *at(uint32_t va) { return ram + (15 - ((va - VA) >> 12)) * 0x1000 + (va & 0xfff); }
static void put32(uint32_t va, uint32_t v) { for (unsigned i = 0; i < 4; i++) at(va)[i] = v >> (i * 8); }
static void putf(uint32_t va, float f) { uint32_t u; memcpy(&u, &f, 4); put32(va, u); }
static float getf(uint32_t va) { return utgard_f32(at(va)); }
static void cmd(uint32_t *va, uint32_t a, uint32_t b) { put32(*va, a); put32(*va + 4, b); *va += 8; }
/* UtgardParallel: each part of a fragment job on a thread of its own. */
struct call { void (*fn)(void *, unsigned); void *arg; unsigned i; };
static void *call(void *c) { struct call *x = c; x->fn(x->arg, x->i); return NULL; }
static unsigned split;          /* fragment jobs drawn in parts so far */
static void threads(void *opaque, void (*fn)(void *, unsigned), void *arg, unsigned n) {
    pthread_t t[8];
    struct call c[8];
    assert(n > 1 && n <= 8);
    split++;
    for (unsigned i = 0; i < n; i++) {
        c[i] = (struct call){ fn, arg, i };
        if (pthread_create(&t[i], NULL, call, &c[i])) abort();
    }
    for (unsigned i = 0; i < n; i++) pthread_join(t[i], NULL);
}
static uint32_t seed = 0x2545f491;
static unsigned several;        /* fragment jobs that drew in more than one part, and as in one */
static uint32_t rnd(void) { seed ^= seed << 13; seed ^= seed >> 17; seed ^= seed << 5; return seed; }

/* One instruction, fields in gpir_codegen_instr order. Sources: 0 attribute x,
 * 1 attribute y, 4 register x, 12..14 uniform x..z, 16/17 previous adder 0/1,
 * 18/19 previous multiplier 0/1, 21 unused, 22 identity or previous complex,
 * 24 adder 0 and 26 multiplier 0 of two instructions back. */
typedef struct {
    unsigned mul[4], mul_neg[2], acc[4], acc_neg[4], load, load_offset, reg0, reg0_attribute, reg1;
    unsigned temporary[2], branch, target_lo, store[4], acc_op, complex_op, addr0, varying0, addr1;
    unsigned varying1, mul_op, pass_op, complex_src, pass_src, unknown, target;
} Instr;
static Instr nop(void) {
    Instr i = { .mul = { 21, 21, 21, 21 }, .acc = { 21, 21, 21, 21 }, .load_offset = 7,
                .store = { 7, 7, 7, 7 }, .pass_op = 2, .complex_src = 21, .pass_src = 21,
                .reg0_attribute = 1, .target_lo = 1 };
    return i;
}
static void field(uint8_t *raw, unsigned *bit, unsigned width, unsigned v) {
    for (unsigned i = 0; i < width; i++, (*bit)++) raw[*bit >> 3] |= ((v >> i) & 1) << (*bit & 7);
}
static void emit(uint32_t va, Instr i) {
    uint8_t *raw = at(va);
    unsigned bit = 0;
    memset(raw, 0, 16);
    for (unsigned k = 0; k < 4; k++) field(raw, &bit, 5, i.mul[k]);
    for (unsigned k = 0; k < 2; k++) field(raw, &bit, 1, i.mul_neg[k]);
    for (unsigned k = 0; k < 4; k++) field(raw, &bit, 5, i.acc[k]);
    for (unsigned k = 0; k < 4; k++) field(raw, &bit, 1, i.acc_neg[k]);
    field(raw, &bit, 9, i.load); field(raw, &bit, 3, i.load_offset);
    field(raw, &bit, 4, i.reg0); field(raw, &bit, 1, i.reg0_attribute); field(raw, &bit, 4, i.reg1);
    for (unsigned k = 0; k < 2; k++) field(raw, &bit, 1, i.temporary[k]);
    field(raw, &bit, 1, i.branch); field(raw, &bit, 1, i.target_lo);
    for (unsigned k = 0; k < 4; k++) field(raw, &bit, 3, i.store[k]);
    field(raw, &bit, 3, i.acc_op); field(raw, &bit, 4, i.complex_op);
    field(raw, &bit, 4, i.addr0); field(raw, &bit, 1, i.varying0);
    field(raw, &bit, 4, i.addr1); field(raw, &bit, 1, i.varying1);
    field(raw, &bit, 3, i.mul_op); field(raw, &bit, 3, i.pass_op);
    field(raw, &bit, 5, i.complex_src); field(raw, &bit, 5, i.pass_src);
    field(raw, &bit, 4, i.unknown); field(raw, &bit, 8, i.target);
    assert(bit == 128);
}

enum { DIR = PA, TABLE = PA + 0x1000,
       SHADER = VA, UNIFORMS = VA + 0x1000, TABLES = VA + 0x1100, VS = VA + 0x1200, PLBU = VA + 0x1400,
       ARRAY = VA + 0x1600, ATTR = VA + 0x1ff4 /* crosses a page */, POS = VA + 0x3000, VARY = VA + 0x3100 };

static void job(uint32_t count) {
    uint32_t regs[4] = { VS, VS, PLBU, PLBU };
    cmd(&regs[1], UNIFORMS, 0x30000000 | 0x20 << 12);
    cmd(&regs[1], SHADER, 0x40000000 | 7 * 16 << 12);
    cmd(&regs[1], TABLES, 0x20000000 | 1 << 17);
    cmd(&regs[1], TABLES + 0x40, 0x20000008 | 2 << 17);
    cmd(&regs[1], count << 24, count >> 8);
    cmd(&regs[3], ARRAY, 0x28000000 | 1);
    cmd(&regs[3], 0x44f00000, 0x10000108);          /* viewport right = 1920 */
    cmd(&regs[3], VA + 0x1700, 0x80000000 | POS >> 4);
    cmd(&regs[3], count << 24, 6 << 16 | count >> 8);
    cmd(&regs[3], 0, 0x50000000);
    utgard_gp_job(&e, DIR, regs, 3);
}

/* Directory entry for VA >> 22, then 14 pages mapped in reverse order. */
static void map(void) {
    memset(ram, 0, 0x2000);
    for (unsigned k = 0; k < 4; k++) ram[(VA >> 22) * 4 + k] = (TABLE | 1) >> (k * 8);
    for (unsigned p = 0; p < 14; p++) {
        uint32_t entry = (PA + (15 - p) * 0x1000) | 1;
        for (unsigned k = 0; k < 4; k++) ram[0x1000 + p * 4 + k] = entry >> (k * 8);
    }
}

/*
 * Fragment jobs. An object below stays inside one page unless it says
 * otherwise, because the pages are not contiguous in `ram`.
 */
enum { F_PLBU = VA + 0x5000, F_ARRAY = VA + 0x5400, F_RSW = VA + 0x5500, F_UNIFORMS = VA + 0x5a00,
       F_TEXTURES = VA + 0x5b00, F_POS = VA + 0x5c00, F_VARY = VA + 0x5e00, F_LIST = VA + 0x6000,
       F_SHADER = VA + 0x6800, F_TEXELS = VA + 0x7000, F_WB0 = VA + 0x8000, F_WB1 = VA + 0x9000,
       F_BLOCKS = VA + 0xa000, F_ZERO = VA + 0xb000 /* index bytes, all zero */, F_ARRAYS = VA + 0xbc00,
       F_LONG = VA + 0xc000, F_ACROSS = VA + 0xcffc /* a vec4 on two pages */, DIR2 = PA + 0x10000 };
#define OPAQUE        0xfc3b1ad2u   /* source only */
#define PREMULTIPLIED 0xfc8bc2d2u   /* source + destination * (1 - source alpha) */
#define ADDITIVE      (2u | 2u << 3 | 0xbu << 6 | 0xbu << 11 | 0xbu << 16 | 0xbu << 20 | 0xfu << 28)

static void setbits(uint8_t *raw, unsigned bit, unsigned width, unsigned v) {
    for (unsigned k = 0; k < width; k++, bit++)
        raw[bit >> 3] = (raw[bit >> 3] & ~(1u << (bit & 7))) | ((v >> k) & 1) << (bit & 7);
}
static uint32_t float_bits(float f) { uint32_t u; memcpy(&u, &f, 4); return u; }
/* Where a 16x16 block keeps pixel x, y: the bits of x ^ y and of y alternate. */
static unsigned interleave(unsigned x, unsigned y) {
    unsigned v = 0;
    for (unsigned b = 0; b < 4; b++) v |= (((x ^ y) >> b) & 1) << (b * 2) | ((y >> b) & 1) << (b * 2 + 1);
    return v;
}

/* Fragment shader instructions: the control word, then the fields
 * (ppir_codegen_field_*), which the calls below add in field order. Sources
 * 14 and 15 are the texel and the uniform or temporary the instruction loaded. */
static uint8_t ins[128];
static unsigned ins_bit, ins_fields;
static void pp_bits(unsigned width, unsigned v) { field(ins, &ins_bit, width, v); }
static void pp_begin(void) { memset(ins, 0, sizeof(ins)); ins_bit = 32; ins_fields = 0; }
static uint32_t pp_end(uint32_t va, bool stop) {    /* returns where the next instruction goes */
    unsigned words = (ins_bit + 31) / 32, ctrl = words | stop << 5 | ins_fields << 7;
    for (unsigned k = 0; k < 4; k++) ins[k] = ctrl >> (k * 8);
    memcpy(at(va), ins, words * 4);
    return va + words * 4;
}
static void pp_varying(unsigned slot) {     /* two floats, to the sampler only */
    ins_fields |= 1 << 0;
    pp_bits(5, 0); pp_bits(2, 1); pp_bits(3, 0); pp_bits(4, 15); pp_bits(4, 0); pp_bits(6, slot * 2);
    pp_bits(4, 15); pp_bits(6, 0);
}
static void pp_sampler(unsigned index) { ins_fields |= 1 << 1; pp_bits(30, 0); pp_bits(12, index); pp_bits(20, 0); }
static void pp_load(unsigned source, unsigned index) {      /* a vec4: source 0 uniforms, 3 temporaries */
    ins_fields |= 1 << 2; pp_bits(2, source); pp_bits(8, 0); pp_bits(2, 2); pp_bits(13, 0); pp_bits(16, index);
}
static void pp_vec4(unsigned unit, unsigned a, unsigned b, unsigned op) {   /* 3 multiply, 5 add: $0 = a op b */
    ins_fields |= 1 << unit;
    pp_bits(4, a); pp_bits(8, 0xe4); pp_bits(2, 0); pp_bits(4, b); pp_bits(8, 0xe4); pp_bits(2, 0);
    pp_bits(4, 0); pp_bits(4, 15); pp_bits(2, 0); pp_bits(5, op);
    if (unit == 5) pp_bits(1, 0);
}
static void pp_store(unsigned index) {      /* $0 to a vec4 temporary */
    ins_fields |= 1 << 8; pp_bits(10, 0); pp_bits(2, 2); pp_bits(13, 0); pp_bits(16, index);
}
static void pp_branch(unsigned kind) {      /* always taken, to itself */
    ins_fields |= 1 << 9;
    pp_bits(4, kind); pp_bits(12, 0); pp_bits(3, 7); pp_bits(22, 0); pp_bits(27, 0); pp_bits(5, 0);
}

/* Render state `n` runs shader `n`. */
static uint32_t state(unsigned n) { return F_RSW + n * 0x40; }
static uint32_t shader(unsigned n) { return F_SHADER + n * 0x40; }
static void rsw(unsigned n, uint32_t blend, bool textured) {
    uint32_t w[16] = { 0, 0, blend, 0x3e, 0xffff0000, 0xff000007, 0xff000007, 0, 0xf007, shader(n) | 1,
                       textured, F_UNIFORMS | 3, F_TEXTURES, textured ? 1 << 14 | 0xa1 : 0x80, 0, F_VARY };
    for (unsigned k = 0; k < 16; k++) put32(state(n) + k * 4, w[k]);
}
static void vertex(unsigned n, float x, float y, float u, float v) {
    putf(F_POS + n * 16, x); putf(F_POS + n * 16 + 4, y); putf(F_POS + n * 16 + 8, 0);
    putf(F_POS + n * 16 + 12, 1);
    putf(F_VARY + n * 8, u); putf(F_VARY + n * 8 + 4, v);
}

/* A frame: a tiling list of draws, each with its render state and first
 * vertex, in a viewport from `low` to `high` both ways. */
static uint32_t plbu, frame_array = F_ARRAY, frame_blocks = F_BLOCKS, directory = DIR;
static void frame_begin(float low, float high) {
    plbu = F_PLBU;
    put32(frame_array, frame_blocks); put32(frame_array + 4, frame_blocks + 8);
    cmd(&plbu, frame_array, 0x28000000 | 1);
    cmd(&plbu, float_bits(low), 0x10000107); cmd(&plbu, float_bits(high), 0x10000108);
    cmd(&plbu, float_bits(low), 0x10000105); cmd(&plbu, float_bits(high), 0x10000106);
}
static void draw(uint32_t rsw_va, unsigned first, unsigned mode, unsigned count) {
    cmd(&plbu, rsw_va, 0x80000000 | (F_POS + first * 16) >> 4);
    cmd(&plbu, count << 24, mode << 16 | count >> 8);
}
static void frame_end(void) {
    uint32_t regs[4] = { 0, 0, F_PLBU, 0 };
    cmd(&plbu, 0, 0x50000000);
    regs[3] = plbu;
    utgard_gp_job(&e, DIR, regs, 2);
}

/* Frame registers: the clear colour, and unit 0 writing rows of `pitch` * 8 bytes. */
static uint32_t pp[256];
static void target(uint32_t clear, unsigned pitch) {
    memset(pp, 0, sizeof(pp));
    pp[6] = clear; pp[64] = 2; pp[65] = F_WB0; pp[66] = 3; pp[69] = pitch;
}
/* A fragment job on `n` tiles (x, y pairs) whose polygon lists are at `block`. */
static void render_list(unsigned n, const uint8_t *tiles, uint32_t block) {
    uint32_t va = F_LIST;
    for (unsigned k = 0; k < n; k++) {
        cmd(&va, 0, 0xb8000000 | tiles[k * 2] | tiles[k * 2 + 1] << 8);
        cmd(&va, 0xe0000002 | block >> 3, 0xb0000000);
    }
    cmd(&va, 0, 0xbc000000);
    memset(at(F_WB0), 0xaa, 0x1000); memset(at(F_WB1), 0xaa, 0x1000);
    pp[0] = F_LIST;
}
static void fragment(unsigned n, const uint8_t *tiles, uint32_t block) {
    render_list(n, tiles, block);
    utgard_pp_job(&e, directory, pp);
}
static bool near(unsigned a, unsigned b) { return a == b || a + 1 == b || b + 1 == a; }
static bool pixel(unsigned x, unsigned y, const char *bytes) {     /* unit 0, one tile wide */
    return !memcmp(at(F_WB0 + y * 64 + x * 4), bytes, 4);
}
static unsigned waiting(void) {             /* frames no fragment job has taken yet */
    unsigned n = 0;
    for (unsigned k = 0; k < UTGARD_FRAMES; k++) n += e.frames[k].valid && !e.frames[k].rendered;
    return n;
}
/* Run a one tile job that must end with an "unsupported" naming `what`. */
static void refused(const char *what) {
    static const uint8_t one[] = { 0, 0 };
    unsigned was = split;
    fragment(1, one, F_BLOCKS);
    assert(!e.m.fault && e.unsupported && strstr(e.unsupported, what));
    assert(split == was);                   /* one row of tiles is one part, on the calling thread */
    e.unsupported = NULL;
}

/*
 * The 32x32 picture: a textured square at 8,8, its green halved by the
 * uniform, under a half transparent triangle over the top left half. Unit 0
 * holds rows inside the bounding box `left`..27, 0..29, unit 1 blocks with red
 * and blue swapped; the fourth tile and what is outside the box are untouched.
 */
static void picture(unsigned left) {
    for (unsigned y = 0; y < 32; y++) {
        for (unsigned x = 0; x < 32; x++) {
            const uint8_t *rows = at(F_WB0 + y * 128 + x * 4);
            const uint8_t *blocks = at(F_WB1 + ((y >> 4) * 2 + (x >> 4)) * 1024 + interleave(x & 15, y & 15) * 4);
            uint8_t c[4] = { 0x10, 0x20, 0x30, 0x40 };
            bool named = x < 16 || y < 16;

            if (x >= 8 && x < 24 && y >= 8 && y < 24) {
                unsigned tx = x - 8, ty = y - 8;
                c[0] = tx * 16 + ty; c[1] = (tx * 7 + ty * 3) & 0x7f; c[2] = 255 - (tx * 16 + ty); c[3] = 0x80 + tx;
            }
            if (x + y <= 30) {
                for (unsigned k = 0; k < 3; k++) c[k] = (c[k] >> 1) + 64;
                c[3] = (c[3] >> 1) + 128;
            }
            if (!named || x < left || x > 27 || y > 29) {
                assert(!memcmp(rows, "\xaa\xaa\xaa\xaa", 4));
            } else if (x + y != 31) {               /* centres on the long edge: either way */
                assert(rows[0] == c[2] && rows[1] == c[1] && rows[2] == c[0] && near(rows[3], c[3]));
            }
            if (!named) {
                assert(!memcmp(blocks, "\xaa\xaa\xaa\xaa", 4));
            } else if (x + y != 31) {
                assert(blocks[0] == c[0] && blocks[1] == c[1] && blocks[2] == c[2] && near(blocks[3], c[3]));
            }
        }
    }
}

static const uint8_t column[] = { 0, 0, 0, 1, 0, 2, 0, 3, 0, 4, 0, 5, 0, 6, 0, 7 };     /* eight tiles, one above the other */

/* The texel a coordinate outside a 16 texel texture stands for: 1 clamps to the edge, 0 repeats, 4 mirrors. */
static unsigned wrapped(int t, unsigned mode) {
    if (mode == 1) return t < 0 ? 0 : t > 15 ? 15 : t;
    return mode == 4 && (t & 16) ? 15 - (t & 15) : t & 15;
}

static void fragment_jobs(void) {
    static const uint8_t one[] = { 0, 0 }, three[] = { 0, 0, 1, 0, 0, 1 }, corners[] = { 0, 0, 255, 255 };
    static uint8_t rows_before[0x1000];
    static const uint16_t uniforms[12] = { 0x3c00, 0x3800, 0x3c00, 0x3c00,     /* 0: 1, 0.5, 1, 1 */
                                           0x3400, 0x3400, 0x3400, 0x3800,     /* 1: 0.25 x 3, 0.5 */
                                           0x3400, 0x3400, 0x3400, 0x3400 };   /* 2: 0.25 x 4 */
    static const uint16_t across[4] = { 0x3c00, 0x3800, 0x3400, 0x3c00 };      /* 1, 0.5, 0.25, 1 */
    uint8_t *desc = at(F_TEXTURES + 0x40);
    uint32_t before, next;

    pp_begin(); pp_varying(0); pp_sampler(0); pp_load(0, 0); pp_vec4(3, 14, 15, 0); pp_end(shader(0), true);
    pp_begin(); pp_load(0, 1); pp_vec4(5, 15, 15, 31); pp_end(shader(1), true);
    pp_begin(); pp_load(0, 2); pp_vec4(5, 15, 15, 31); pp_end(shader(2), true);
    pp_begin(); pp_branch(3); pp_end(shader(3), true);          /* discard */
    pp_begin(); pp_branch(0); pp_end(shader(4), true);          /* jump */
    /* 5 is F_LONG. 6: uniform 1 into temporary 2, uniform 0 into $0, the temporary back into $0 */
    pp_begin(); pp_load(0, 1); pp_vec4(5, 15, 15, 31); pp_store(2); next = pp_end(shader(6), false);
    pp_begin(); pp_load(0, 0); pp_vec4(5, 15, 15, 31); next = pp_end(next, false);
    pp_begin(); pp_load(3, 2); pp_vec4(5, 15, 15, 31); pp_end(next, true);
    pp_begin(); pp_load(0, 1); pp_vec4(5, 15, 15, 31); pp_store(0x4000); pp_end(shader(7), true);
    pp_begin(); pp_load(3, 0xc000); pp_vec4(5, 15, 15, 31); pp_end(shader(8), true);
    pp_begin(); pp_varying(0); pp_sampler(100); pp_load(0, 0); pp_vec4(3, 14, 15, 0); pp_end(shader(9), true);
    pp_begin(); pp_varying(31); pp_sampler(0); pp_load(0, 0); pp_vec4(3, 14, 15, 0); pp_end(shader(10), true);
    pp_begin(); pp_load(0, 0); pp_vec4(5, 15, 15, 31); pp_end(shader(11), true);
    rsw(0, OPAQUE, true);                   /* texture * uniform 0 */
    rsw(1, PREMULTIPLIED, false);           /* uniform 1 */
    rsw(2, ADDITIVE, false);                /* uniform 2 */
    for (unsigned n = 3; n < 12; n++) rsw(n, OPAQUE, n == 9 || n == 10);
    for (unsigned k = 0; k < 600; k++) put32(F_LONG + k * 4, 1);    /* 600 instructions, no end */
    put32(state(5) + 36, F_LONG | 1);
    put32(F_UNIFORMS, F_UNIFORMS + 0x40);
    for (unsigned k = 0; k < 12; k++) {
        at(F_UNIFORMS + 0x40 + k * 2)[0] = uniforms[k]; at(F_UNIFORMS + 0x40 + k * 2)[1] = uniforms[k] >> 8;
    }
    put32(F_UNIFORMS + 0x10, F_ACROSS);     /* state 11: its uniforms are on two pages */
    put32(state(11) + 44, (F_UNIFORMS + 0x10) | 3);
    for (unsigned k = 0; k < 4; k++) {
        at(F_ACROSS + k * 2)[0] = across[k]; at(F_ACROSS + k * 2)[1] = across[k] >> 8;
    }
    /* A 16x16 texture, four bytes R G B A, stored as one block, sampled to the nearest texel. */
    put32(F_TEXTURES, F_TEXTURES + 0x40);
    memset(desc, 0, 64);
    setbits(desc, 0, 6, 0x16); setbits(desc, 7, 1, 1); setbits(desc, 75, 2, 3); setbits(desc, 77, 6, 011);
    setbits(desc, 86, 13, 16); setbits(desc, 99, 13, 16); setbits(desc, 205, 2, 3);
    setbits(desc, 222, 26, F_TEXELS >> 6);
    for (unsigned y = 0; y < 16; y++) {
        for (unsigned x = 0; x < 16; x++) {
            uint8_t *t = at(F_TEXELS + interleave(x, y) * 4);
            t[0] = x * 16 + y; t[1] = 2 * ((x * 7 + y * 3) & 0x7f); t[2] = 255 - (x * 16 + y); t[3] = 0x80 + x;
        }
    }
    /* vertices: 0..3 the textured square, 4..7 one tile, 8..10 the same tile as three corners,
     * 12..15 far around any frame, 16..18 the top left half of 32x32 */
    vertex(0, 8, 8, 0, 0); vertex(1, 8, 24, 0, 1); vertex(2, 24, 24, 1, 1); vertex(3, 24, 8, 1, 0);
    vertex(4, 0, 0, 0, 0); vertex(5, 0, 16, 0, 0); vertex(6, 16, 16, 0, 0); vertex(7, 16, 0, 0, 0);
    vertex(8, 16, 0, 0, 0); vertex(9, 0, 0, 0, 0); vertex(10, 0, 16, 0, 0);
    vertex(12, -5000, -5000, 0, 0); vertex(13, -5000, 9000, 0, 0); vertex(14, 9000, 9000, 0, 0);
    vertex(15, 9000, -5000, 0, 0);
    vertex(16, 0, 0, 0, 0); vertex(17, 32, 0, 0, 0); vertex(18, 0, 32, 0, 0);
    e.unsupported = NULL;

    /* Coverage: a fan of two triangles, then a rectangle from three corners (mode 15), each
     * adding 0.25 to one tile. Every pixel is hit once by each: 64, then 128. */
    target(0, 8);
    frame_begin(0, 16); draw(state(2), 4, 6, 4); draw(state(2), 8, 15, 3); frame_end();
    before = e.fragments;
    fragment(1, one, F_BLOCKS);
    assert(!e.m.fault && !e.unsupported && e.fragments - before == 512);
    for (unsigned k = 0; k < 16 * 16 * 4; k++) assert(at(F_WB0)[k] == 128);

    /* A discarding shader leaves the clear colour: memory order B G R A. */
    target(0x40302010, 8);
    frame_begin(0, 16); draw(state(3), 4, 6, 4); frame_end();
    before = e.fragments;
    fragment(1, one, F_BLOCKS);
    assert(!e.m.fault && !e.unsupported && e.fragments == before);
    for (unsigned k = 0; k < 16 * 16; k++) assert(pixel(k & 15, k >> 4, "\x30\x20\x10\x40"));

    /* The picture on three of four tiles, then again with the box cut on the left: one tile
     * is left of the box altogether. */
    target(0x40302010, 16);
    pp[10] = 27; pp[11] = 29; pp[70] = 2;
    pp[128] = 2; pp[129] = F_WB1; pp[130] = 3; pp[132] = 2; pp[133] = 2; pp[134] = 4;
    frame_begin(0, 32); draw(state(0), 0, 6, 4); draw(state(1), 16, 4, 3); frame_end();
    fragment(3, three, F_BLOCKS);
    assert(!e.m.fault && !e.unsupported);
    picture(0);
    memcpy(rows_before, at(F_WB0), 0x1000);     /* and unit 0 with red and blue the other way round */
    pp[70] = 2 | 4;
    fragment(3, three, F_BLOCKS);
    for (unsigned k = 0; k < 0x1000; k += 4) {
        const uint8_t *now = at(F_WB0 + k), *was = rows_before + k;
        assert(now[0] == was[2] && now[1] == was[1] && now[2] == was[0] && now[3] == was[3]);
    }
    pp[70] = 2;
    pp[10] = 20 << 16 | 27;
    fragment(3, three, F_BLOCKS);
    assert(!e.m.fault && !e.unsupported);
    picture(20);
    /* Texels change between jobs: none may come from the job before. Texel 15,1 shows at
     * 23,9 and texel 1,15 at 9,23, which is another part's row when the job has two. */
    pp[10] = 27;
    memcpy(at(F_TEXELS + interleave(15, 1) * 4), "\x0a\x14\x1e\xff", 4);
    memcpy(at(F_TEXELS + interleave(1, 15) * 4), "\x0a\x14\x1e\xff", 4);
    fragment(3, three, F_BLOCKS);
    assert(!e.m.fault && !e.unsupported && !memcmp(at(F_WB0 + 9 * 128 + 23 * 4), "\x1e\x0a\x0a\xff", 4) &&
           !memcmp(at(F_WB0 + 23 * 128 + 9 * 4), "\x1e\x0a\x0a\xff", 4));
    for (unsigned k = 0; k < 2; k++) {
        unsigned x = k ? 1 : 15, y = k ? 15 : 1;
        uint8_t *texel = at(F_TEXELS + interleave(x, y) * 4);
        texel[0] = x * 16 + y; texel[1] = 2 * ((x * 7 + y * 3) & 0x7f); texel[2] = 255 - (x * 16 + y); texel[3] = 0x80 + x;
    }

    /* Texels outside the texture: one tile whose coordinates run from -0.5 to 0.5 across and
     * from 0.5 to 1.5 down, so its pixels ask for texels -8..7 and 8..23, in each wrap mode.
     * (Varyings count from the first vertex of the array, whatever vertex a draw starts at.) */
    vertex(0, 0, 0, -0.5f, 0.5f); vertex(1, 0, 16, -0.5f, 1.5f); vertex(2, 16, 16, 0.5f, 1.5f); vertex(3, 16, 0, 0.5f, 0.5f);
    for (unsigned mode = 0; mode < 3; mode++) {
        static const uint8_t code[] = { 1, 0, 4 };

        setbits(desc, 77, 6, code[mode] * 011);
        target(0, 8);
        frame_begin(0, 16); draw(state(0), 0, 6, 4); frame_end();
        fragment(1, one, F_BLOCKS);
        assert(!e.m.fault && !e.unsupported);
        for (unsigned k = 0; k < 256; k++) {
            unsigned tx = wrapped((int)(k & 15) - 8, code[mode]), ty = wrapped((k >> 4) + 8, code[mode]);
            const uint8_t *shown = at(F_WB0 + k * 4);

            assert(shown[0] == 255 - (tx * 16 + ty) && shown[1] == ((tx * 7 + ty * 3) & 0x7f) &&
                   shown[2] == tx * 16 + ty && near(shown[3], 0x80 + tx));
        }
    }
    setbits(desc, 77, 6, 011);
    vertex(0, 8, 8, 0, 0); vertex(1, 8, 24, 0, 1); vertex(2, 24, 24, 1, 1); vertex(3, 24, 8, 1, 0);

    /* A texture without rows, and a sampler the state does not have, are not sampled: black,
     * opaque, next to the clear colour. */
    target(0x40302010, 8);
    setbits(desc, 99, 13, 0);
    frame_begin(0, 16); draw(state(0), 0, 6, 4); frame_end();
    fragment(1, one, F_BLOCKS);
    assert(!e.m.fault && !e.unsupported && pixel(8, 8, "\0\0\0\xff") && pixel(0, 0, "\x30\x20\x10\x40"));
    setbits(desc, 99, 13, 16);
    frame_begin(0, 16); draw(state(9), 0, 6, 4); frame_end();
    fragment(1, one, F_BLOCKS);
    assert(!e.m.fault && !e.unsupported && pixel(8, 8, "\0\0\0\xff") && pixel(0, 0, "\x30\x20\x10\x40"));
    /* A varying the vertex record does not have reads as zero: the first texel everywhere. */
    frame_begin(0, 16); draw(state(10), 0, 6, 4); frame_end();
    refused("varying");
    assert(pixel(8, 8, "\xff\0\0\x80") && pixel(15, 15, "\xff\0\0\x80"));

    /* Temporaries: a value stored and read back; then a store and a load outside them. */
    frame_begin(0, 16); draw(state(6), 4, 6, 4); frame_end();
    fragment(1, one, F_BLOCKS);
    assert(!e.m.fault && !e.unsupported && pixel(0, 0, "\x40\x40\x40\x80") && pixel(15, 15, "\x40\x40\x40\x80"));
    frame_begin(0, 16); draw(state(7), 4, 6, 4); frame_end();
    refused("temporary");
    assert(pixel(3, 9, "\x40\x40\x40\x80"));
    frame_begin(0, 16); draw(state(8), 4, 6, 4); frame_end();
    refused("temporary");
    assert(pixel(3, 9, "\0\0\0\0"));

    /* Uniforms that lie on two pages. */
    frame_begin(0, 16); draw(state(11), 4, 6, 4); frame_end();
    fragment(1, one, F_BLOCKS);
    assert(!e.m.fault && !e.unsupported && pixel(3, 9, "\x40\x80\xff\xff"));

    /* A viewport and a square far larger than the frame: each pixel of the named tiles once. */
    target(0, 16);
    frame_begin(-4096, 8192); draw(state(2), 12, 6, 4); frame_end();
    before = e.fragments;
    fragment(3, three, F_BLOCKS);
    assert(!e.m.fault && !e.unsupported && e.fragments - before == 768);
    for (unsigned k = 0; k < 32 * 32; k++) {
        assert(at(F_WB0)[k * 4] == ((k & 31) < 16 || k >> 5 < 16 ? 64 : 0xaa));
    }

    /* Limits. A shader that jumps to itself, and one of 600 instructions. */
    target(0, 8);
    frame_begin(0, 16); draw(state(4), 4, 6, 4); frame_end();
    refused("limit");
    assert(!e.budget);                      /* each instruction a fragment runs is work */
    frame_begin(0, 16); draw(state(5), 4, 6, 4); frame_end();
    refused("too long");
    /* 1000 triangles without area, their vertices fetched through an index buffer. */
    frame_begin(0, 16);
    cmd(&plbu, F_ZERO, 0x10000101);
    cmd(&plbu, state(2), 0x80000000 | (F_POS + 4 * 16) >> 4);
    cmd(&plbu, (3000u & 0xff) << 24, 4 << 16 | 0x200000 | 3000 >> 8);
    frame_end();
    refused("budget");
    /* Polygon lists no frame owns, and a frame of another address space: nothing is written. */
    fragment(1, one, F_BLOCKS + 0x4000);
    assert(e.unsupported && at(F_WB0)[0] == 0xaa);
    e.unsupported = NULL;
    memcpy(ram + (DIR2 - PA), ram, 0x1000);
    directory = DIR2;
    fragment(1, one, F_BLOCKS);
    assert(e.unsupported && at(F_WB0)[0] == 0xaa);
    e.unsupported = NULL;
    directory = DIR;

    /* Frames wait for their fragment job while more frames than the table holds come and go. */
    frame_begin(0, 16); draw(state(2), 4, 6, 4); frame_end();
    before = waiting();
    assert(before >= 2);                    /* this one and one of the geometry jobs above */
    for (unsigned k = 0; k < UTGARD_FRAMES + 4; k++) {
        frame_array = F_ARRAYS + k * 8; frame_blocks = F_BLOCKS + 0x400 + k * 0x20;     /* 32 byte blocks */
        frame_begin(0, 16); draw(state(2), 4, 6, 4); frame_end();
        fragment(1, one, frame_blocks);
        assert(!e.m.fault && !e.unsupported && pixel(15, 15, "\x40\x40\x40\x40"));
    }
    frame_array = F_ARRAY; frame_blocks = F_BLOCKS;
    assert(waiting() == before);
    fragment(1, one, F_BLOCKS);
    assert(!e.m.fault && !e.unsupported && pixel(15, 15, "\x40\x40\x40\x40") && waiting() == before - 1);

    /* A target outside the mapping: the job stops. */
    frame_begin(0, 16); draw(state(2), 4, 6, 4); frame_end();
    pp[65] = VA + 0xe000;
    fragment(1, one, F_BLOCKS);
    assert(e.m.fault && e.m.fault_va == VA + 0xe000);

    /* 4096 pixels each way and two tiles named: scanning the rows costs work too. No unit writes. */
    target(0, 8);
    pp[64] = 0;
    frame_begin(-4096, 8192); draw(state(2), 12, 6, 4); frame_end();
    fragment(2, corners, F_BLOCKS);
    assert(!e.m.fault && e.unsupported && strstr(e.unsupported, "budget"));
    e.unsupported = NULL;

    /* A frame of one tile by eight, for jobs in parts: the textured square on tiles 3 to 5,
     * under 0.25 added everywhere. A part that drew a row twice, or not at all, shows. */
    target(0, 8);
    vertex(20, 0, 0, 0, 0); vertex(21, 0, 128, 0, 0); vertex(22, 16, 128, 0, 0); vertex(23, 16, 0, 0, 0);
    vertex(24, 0, 40, 0, 0); vertex(25, 0, 88, 0, 1); vertex(26, 16, 88, 1, 1); vertex(27, 16, 40, 1, 0);
    frame_begin(0, 128); draw(state(0), 24, 6, 4); draw(state(2), 20, 6, 4); frame_end();
    before = e.fragments;
    memset(e.pp_seen, 0, sizeof(e.pp_seen));
    fragment(8, column, F_BLOCKS);
    assert(!e.m.fault && !e.unsupported && e.fragments - before == 16 * 48 + 16 * 128);
    assert(e.pp_seen[0] && e.pp_seen[1]);       /* a multiply and an add were met */
    for (unsigned y = 0; y < 128; y++) {
        for (unsigned x = 0; x < 16; x++) {
            const uint8_t *c = at(F_WB0 + y * 64 + x * 4);      /* the rows go on into F_WB1's page */
            unsigned ty = (2 * (y - 40) + 1) * 16 / 96;         /* 48 rows show the 16 of the texture */

            unsigned red = x * 16 + ty + 64;

            if (y < 40 || y >= 88) assert(c[0] == 64 && c[1] == 64 && c[2] == 64 && c[3] == 64);
            else assert(c[2] == (red < 255 ? red : 255) && c[1] == ((x * 7 + ty * 3) & 0x7f) + 64);
        }
    }

    /* A draw above the frame whose shader cannot run: no part draws it, the job still says so. */
    vertex(28, 0, -100, 0, 0); vertex(29, 0, -50, 0, 0); vertex(30, 16, -50, 0, 0); vertex(31, 16, -100, 0, 0);
    frame_begin(0, 128); draw(state(2), 20, 6, 4); draw(state(5), 28, 6, 4); frame_end();
    fragment(8, column, F_BLOCKS);
    assert(!e.m.fault && e.unsupported && strstr(e.unsupported, "too long") && pixel(3, 100, "\x40\x40\x40\x40"));
    e.unsupported = NULL;

    /* A list of four indices: one triangle, and an index left over whose vertex is nowhere. */
    memcpy(at(VA + 0xbf00), "\x14\0\x15\0\x16\0\xff\xff", 8);
    frame_begin(0, 128);
    cmd(&plbu, 0x400, 0x1000010b); cmd(&plbu, VA + 0xbf00, 0x10000101);
    cmd(&plbu, state(2), 0x80000000 | F_POS >> 4);
    cmd(&plbu, 4u << 24, 4 << 16 | 0x200000);
    frame_end();
    fragment(8, column, F_BLOCKS);
    assert(!e.m.fault && !e.unsupported && pixel(2, 100, "\x40\x40\x40\x40") && pixel(13, 20, "\0\0\0\0"));

    /* More vertices than a job looks up the rows of draws for: the draws after them are drawn all the same. */
    frame_begin(0, 128);
    for (unsigned k = 0; k < UTGARD_PP_SPAN / 4 + 1; k++) draw(state(2), 28, 6, 4);     /* above the frame */
    draw(state(2), 20, 6, 4);
    frame_end();
    fragment(8, column, F_BLOCKS);
    assert(!e.m.fault && !e.unsupported && pixel(3, 100, "\x40\x40\x40\x40") && pixel(12, 5, "\x40\x40\x40\x40"));
    if (e.parts > 1) {      /* the look-up stopped at its limit: the last draw counts as every row */
        assert(e.pp.span[0][0] != INT_MIN && e.pp.span[UTGARD_PP_SPAN / 4 + 1][0] == INT_MIN);
    }

    /* 24 layers on the lower half: more work than the budget, none of it in the first rows. */
    vertex(24, 0, 64, 0, 0); vertex(25, 0, 128, 0, 0); vertex(26, 16, 128, 0, 0); vertex(27, 16, 64, 0, 0);
    frame_begin(0, 128);
    for (unsigned k = 0; k < 24; k++) draw(state(2), 24, 6, 4);
    frame_end();
    fragment(8, column, F_BLOCKS);
    assert(!e.m.fault && !e.budget && e.unsupported && strstr(e.unsupported, "budget"));
    e.unsupported = NULL;
}

/* What the named tiles of the last fragment job show. */
static uint64_t shown(void) {
    uint64_t h = 1469598103934665603ull;
    for (uint32_t ty = 0; ty < e.pp.height / 16; ty++) {
        for (uint32_t tx = 0; tx < e.pp.width / 16; tx++) {
            if (!utgard_pp_tile(e.pp.tiles, tx, ty)) continue;
            for (unsigned y = 0; y < 16; y++) {
                const uint8_t *row = e.pp.color + ((size_t)(ty * 16 + y) * e.pp.width + tx * 16) * 4;
                for (unsigned k = 0; k < 64; k++) h = (h ^ row[k]) * 1099511628211ull;
            }
        }
    }
    return h;
}
/* The fragment job in `pp` in one part, then again in `parts` from the same memory and frames. */
static void both_ways(unsigned parts) {
    static uint8_t before[sizeof(ram)], after[sizeof(ram)];
    struct { bool rendered; uint32_t stamp; } frames[UTGARD_FRAMES];
    uint32_t stamp = e.stamp, fragments = e.fragments, drawn, budget;
    const char *unsupported;
    uint64_t picture;
    bool fault;

    memcpy(before, ram, sizeof(ram));
    for (unsigned k = 0; k < UTGARD_FRAMES; k++) {
        frames[k].rendered = e.frames[k].rendered; frames[k].stamp = e.frames[k].stamp;
    }
    e.parts = 1;
    utgard_pp_job(&e, directory, pp);
    fault = e.m.fault; unsupported = e.unsupported; budget = e.budget;
    drawn = e.fragments - fragments; picture = shown();
    memcpy(after, ram, sizeof(ram));

    memcpy(ram, before, sizeof(ram));
    for (unsigned k = 0; k < UTGARD_FRAMES; k++) {
        e.frames[k].rendered = frames[k].rendered; e.frames[k].stamp = frames[k].stamp;
    }
    e.stamp = stamp;
    e.parts = parts;
    utgard_pp_job(&e, directory, pp);
    /* Each part has a budget of its own, and goes on when another stops: only a job that
     * ended in one part without either must end the same way in several. */
    if (!budget) return;
    assert(e.m.fault == fault);
    if (!fault) {
        unsigned drew = 0;

        assert(e.budget && e.fragments - fragments == 2 * drawn && shown() == picture &&
               !memcmp(ram, after, sizeof(ram)) && !e.unsupported == !unsupported);
        for (unsigned k = 0; k < parts && k < e.pp.height / 16; k++) drew += e.pp.part[k].fragments != 0;
        several += drew > 1;
    }
}

/*
 * Jobs in parts: a frame of one tile by eight with some tiles left out, a
 * viewport that may cut rows off, and one to three draws of the shapes above
 * and of four corners of its own: a fan or a strip, textured, laid over or
 * added, or three of them as a rectangle. Order matters to the blended ones,
 * and most draws cross the rows where one part ends.
 */
static void parts_jobs(void) {
    static const struct { uint8_t state, first, mode, count; } shapes[] = {
        { 2, 20, 6, 4 }, { 0, 24, 6, 4 }, { 1, 16, 4, 3 }, { 2, 12, 6, 4 }, { 0, 0, 6, 4 },
        { 0, 28, 6, 4 }, { 1, 28, 6, 4 }, { 2, 28, 6, 4 }, { 1, 28, 5, 4 }, { 2, 28, 15, 3 },
    };

    for (unsigned n = 0; n < 400; n++) {
        uint8_t tiles[16];
        unsigned ntiles = 0;

        for (unsigned k = 0; k < 8; k++) {
            if (rnd() & 7) { tiles[ntiles * 2] = 0; tiles[ntiles * 2 + 1] = k; ntiles++; }
        }
        for (unsigned k = 28; k < 32; k++) {
            vertex(k, (int)(rnd() % 40) - 12, (int)(rnd() % 160) - 16, (rnd() & 15) / 15.0f, (rnd() & 15) / 15.0f);
        }
        target(rnd(), 8);
        frame_begin(0, 128);
        if (rnd() & 1) {
            cmd(&plbu, float_bits(rnd() % 64), 0x10000105); cmd(&plbu, float_bits(64 + rnd() % 65), 0x10000106);
        }
        for (unsigned k = 0, draws = 1 + rnd() % 3; k < draws; k++) {
            unsigned s = rnd() % (sizeof(shapes) / sizeof(shapes[0]));
            draw(state(shapes[s].state), shapes[s].first, shapes[s].mode, shapes[s].count);
        }
        frame_end();
        render_list(ntiles, tiles, F_BLOCKS);
        both_ways(2 + n % 7);
        assert(!e.m.fault && !e.unsupported);
    }
    assert(several > 200);

    /* Two layers that meet below each row in turn, every row of tiles a part: each pixel is drawn once. */
    for (unsigned edge = 1; edge < 128; edge++) {
        vertex(20, 0, 0, 0, 0); vertex(21, 0, edge, 0, 0); vertex(22, 16, edge, 0, 0); vertex(23, 16, 0, 0, 0);
        vertex(24, 0, edge, 0, 0); vertex(25, 0, 128, 0, 0); vertex(26, 16, 128, 0, 0); vertex(27, 16, edge, 0, 0);
        target(0, 8);
        frame_begin(0, 128); draw(state(2), 20, 6, 4); draw(state(2), 24, 6, 4); frame_end();
        render_list(8, column, F_BLOCKS);
        both_ways(8);
        assert(!e.m.fault && !e.unsupported);
        for (unsigned k = 0; k < 16 * 128 * 4; k++) assert(*at(F_WB0 + k) == 64);
    }
}

int main(void) {
    Instr i;

    e.m.io = io;
    map();

    /* 0: m0 = u0.x * a.x, m1 = u0.y * a.y, pass = u0.z -> $1.x (readable from instruction 3) */
    i = nop(); i.mul[0] = 12; i.mul[1] = 0; i.mul[2] = 13; i.mul[3] = 1; i.pass_src = 14;
    i.store[0] = 4; i.addr0 = 1; emit(SHADER, i);
    /* 1: a0 = m0 + m1 -> temporary u1.z (slot 5, readable from instruction 5) */
    i = nop(); i.acc[0] = 18; i.acc[1] = 19; i.load = 1; i.complex_op = 12; i.complex_src = 14;
    i.store[0] = 0; i.temporary[0] = 1; i.unknown = 12; emit(SHADER + 16, i);
    /* 2: a1 = a0 + $1.x (still 0) -> v1.x; first half of 1 / a0 */
    i = nop(); i.acc[2] = 16; i.acc[3] = 4; i.reg1 = 1; i.store[0] = 1; i.addr0 = 1; i.varying0 = 1;
    i.complex_op = 5; i.complex_src = 16; i.mul_op = 3; i.mul[0] = 16; i.mul[1] = 16; emit(SHADER + 32, i);
    /* 3: a0 = (a0 of 1) + $1.x (now 10) -> v1.y; second half of 1 / a0 */
    i = nop(); i.acc[0] = 24; i.acc[1] = 4; i.reg1 = 1; i.store[1] = 0; i.addr0 = 1; i.varying0 = 1;
    i.mul_op = 1; i.mul[0] = 22; i.mul[1] = 18; i.mul[2] = 22; i.mul[3] = 24; emit(SHADER + 48, i);
    /* 4: nothing; the reciprocal is two instructions away */
    emit(SHADER + 64, nop());
    /* 5: v0 = (a.x, a.y, -, clamp(1 / a0, u1.x, u1.y)) */
    i = nop(); i.acc[0] = 0; i.acc[1] = 22; i.acc_neg[1] = 1; i.acc[2] = 1; i.acc[3] = 22; i.acc_neg[3] = 1;
    i.load = 1; i.pass_op = 6; i.pass_src = 26; i.store[0] = 0; i.store[1] = 1; i.store[3] = 4;
    i.varying0 = i.varying1 = 1; emit(SHADER + 80, i);
    /* 6: v0.z = the temporary */
    i = nop(); i.load = 5; i.acc[0] = 12; i.acc[1] = 22; i.acc_neg[1] = 1; i.store[2] = 0;
    i.varying1 = 1; emit(SHADER + 96, i);

    putf(UNIFORMS, 2); putf(UNIFORMS + 4, 3); putf(UNIFORMS + 8, 10);
    putf(UNIFORMS + 16, 0.2f); putf(UNIFORMS + 20, 1); putf(UNIFORMS + 24, 5);
    put32(TABLES, ATTR); put32(TABLES + 4, 8 << 11 | 1);            /* two floats, stride 8 */
    put32(TABLES + 0x40, POS); put32(TABLES + 0x44, 0x8020);        /* gl_Position */
    put32(TABLES + 0x48, VARY); put32(TABLES + 0x4c, 8 << 11 | 1);
    putf(ATTR, 1); putf(ATTR + 4, 2); putf(ATTR + 8, 0.5f); putf(ATTR + 12, 0);
    put32(ARRAY, VA + 0x4000); put32(ARRAY + 4, VA + 0x4200);

    job(2);
    assert(!e.m.fault && !e.unsupported && e.vertices == 2);
    assert(getf(POS) == 1 && getf(POS + 4) == 2 && getf(POS + 8) == 8 &&
           getf(POS + 12) == 0.2f);     /* 1/8 clamped up */
    assert(getf(POS + 16) == 0.5f && getf(POS + 20) == 0 && getf(POS + 24) == 1 &&
           getf(POS + 28) == 1);
    assert(getf(VARY) == 8 && getf(VARY + 4) == 18 && getf(VARY + 8) == 1 && getf(VARY + 12) == 11);

    UtgardFrame *f = &e.frames[0];
    assert(f->valid && f->ndraws == 1 && f->array == ARRAY && f->block_min == VA + 0x4000 &&
           f->block_max == VA + 0x4200);
    assert(f->draws[0].mode == 6 && f->draws[0].count == 2 && f->draws[0].positions == POS &&
           f->draws[0].rsw == VA + 0x1700 && f->draws[0].viewport[1] == 1920);
    job(2);                             /* same frame until a fragment job took it */
    assert(f->ndraws == 2);
    f->rendered = true;
    job(2);
    assert(f->ndraws == 1 && !f->rendered && !e.frames[1].valid);

    put32(TABLES, VA + 0xe000);         /* attributes outside the mapping: the job stops */
    job(2);
    assert(e.m.fault && e.m.fault_va == VA + 0xe000 && e.vertices == 6);

    put32(TABLES, ATTR);                /* a shader that branches to itself: the budget ends it */
    i = nop(); i.pass_src = 12; i.branch = 1; i.unknown = 13; emit(SHADER, i);
    job(2);
    assert(!e.m.fault && e.unsupported && e.vertices == 7);

    for (unsigned n = 0, had = f->ndraws; n < UTGARD_DRAWS; n++) {      /* a full frame counts the rest */
        uint32_t regs[4] = { 0, 0, PLBU, PLBU + 40 };

        utgard_gp_job(&e, DIR, regs, 2);
        assert(f->ndraws == (had + n + 1 < UTGARD_DRAWS ? had + n + 1 : UTGARD_DRAWS) &&
               f->ndraws + f->dropped == had + n + 1);
    }

    fragment_jobs();
    e.parallel = threads;               /* and again, each job in up to five parts */
    e.parts = 5;
    fragment_jobs();
    parts_jobs();

    /*
     * Garbage jobs. Memory is full of pointers into the mapping, small numbers,
     * command words and noise. Three geometry jobs in four still reach the
     * shader with it and then run on into the noise, the fourth starts
     * anywhere; one in eight runs behind a damaged page table. A fragment job
     * follows each on the frame that left: its render state points at mapped
     * noise for the shader, uniforms and varyings, six vertices are on screen
     * and eight textures have mapped texels. The sanitizers stop the test if
     * the executor leaves its own arrays or `ram`. Each fragment job runs in
     * one part and then in several: but for a job that ran out of budget, the
     * picture and the memory it leaves must be the same.
     */
    for (unsigned n = 0; n < GARBAGE; n++) {
        uint32_t regs[4] = { VA + 0xc000, VA + 0xc000, VA + 0xc800, VA + 0xc800 };

        map();
        for (unsigned k = 0x2000; k < sizeof(ram); k += 4) {
            uint32_t w = rnd();

            switch (w & 3) {
            case 0: w = VA + (w >> 8) % 0xe000; break;
            case 1: w = (w >> 8) & 0xfff; break;
            case 2: w = (w >> 2) % 9 << 28 | (rnd() & 0xfffffff); break;
            }
            for (unsigned b = 0; b < 4; b++) ram[k + b] = w >> (b * 8);
        }
        for (unsigned k = 0; k < 32; k++) {     /* 16 attributes, 16 varyings: mapped, short strides */
            put32(VA + 0xd000 + k * 8, VA + rnd() % 0xb000);
            put32(VA + 0xd004 + k * 8, (rnd() & 0x7ff) | rnd() % 64 << 11);
        }
        cmd(&regs[1], VA + 0x4000, 0x30000000 | (rnd() & 0x7fff) << 12);
        cmd(&regs[1], VA, 0x40000000 | (rnd() & 0x1fff) << 12);
        cmd(&regs[1], VA + 0xd000, 0x20000000 | rnd() % 20 << 17);
        cmd(&regs[1], VA + 0xd080, 0x20000008 | rnd() % 20 << 17);
        cmd(&regs[1], rnd() << 24, rnd() & 3);
        cmd(&regs[3], VA + 0x5000, 0x28000000 | (rnd() & 0x1fff));
        cmd(&regs[3], float_bits(-(float)(rnd() % 300)), 0x10000107);       /* a viewport around the frame */
        cmd(&regs[3], float_bits(rnd() % 6000), 0x10000108);
        cmd(&regs[3], float_bits(-(float)(rnd() % 300)), 0x10000105);
        cmd(&regs[3], float_bits(rnd() % 6000), 0x10000106);
        cmd(&regs[3], VA + rnd() % 0xd000, 0x10000101);
        cmd(&regs[3], rnd() & 0x400, 0x1000010b);
        cmd(&regs[3], VA + 0x8000, 0x80000000 | (VA + 0x9000) >> 4);
        cmd(&regs[3], rnd() << 24, (rnd() & 3 ? 4 + rnd() % 3 : 15) << 16 | (rnd() & 1) << 21 | (rnd() & 3));
        if (n % 4 == 3) {
            for (unsigned k = 0; k < 4; k++) regs[k] = VA + rnd() % 0xe000;
        } else {
            regs[1] += rnd() % 64 * 8; regs[3] += rnd() % 64 * 8;
        }
        if (!(n & 7)) {
            for (unsigned k = 0; k < 4; k++) ram[rnd() % 0x2000] = rnd();
        }
        utgard_gp_job(&e, DIR, regs, rnd() & 7 ? 3 : rnd() & 3);

        {
            static const uint8_t formats[] = { 0x16, 0x17, 0x0e, 0x11, 0x09, 0x0a, 0x0b };
            uint32_t list = VA + 0xb000, state = VA + 0x8000, block = 0, newest = 0;

            put32(state + 36, ((VA + rnd() % 0xd000) & ~0x1fu) | (rnd() & 0x1f));
            put32(state + 44, VA + 0xa000);
            put32(VA + 0xa000, VA + rnd() % 0xd000);
            put32(state + 48, VA + 0xa040);
            put32(state + 52, rnd() & 1 ? rnd() & 0x3ffff : rnd());
            put32(state + 60, VA + rnd() % 0xd000);
            for (unsigned k = 0; k < 8; k++) {
                put32(VA + 0xa040 + k * 4, VA + 0xa100 + k * 64);
                setbits(at(VA + 0xa100 + k * 64), 222, 26, (VA + rnd() % 0xc000) >> 6);
                if (rnd() & 1) setbits(at(VA + 0xa100 + k * 64), 0, 6, formats[rnd() % 7]);
            }
            for (unsigned k = 0; k < 6 * 4; k++) {
                putf(VA + 0x9000 + k * 4, k % 4 < 2 ? rnd() % 160 : rnd() & 3 ? 1 : 0.25f);
            }
            for (unsigned k = 0; k < UTGARD_FRAMES; k++) {      /* the newest frame's polygon lists */
                if (e.frames[k].valid && e.frames[k].stamp >= newest) {
                    newest = e.frames[k].stamp;
                    block = e.frames[k].block_min / 2 + e.frames[k].block_max / 2;
                }
            }
            for (unsigned k = 0; k < 256; k++) pp[k] = rnd() & 1 ? rnd() : VA + rnd() % 0xe000;
            for (unsigned k = 0, tiles = rnd() % 12; k < tiles; k++) {
                unsigned span = rnd() % 64 ? 7 : 255;

                cmd(&list, 0, 0xb8000000 | (rnd() & span) | (rnd() & span) << 8);
                cmd(&list, 0xe0000002 | block >> 3, 0xb0000000);
            }
            if (rnd() & 7) cmd(&list, 0, 0xbc000000);
            pp[0] = n % 5 ? VA + 0xb000 : VA + rnd() % 0xe000;
            for (unsigned k = 1; k <= 3; k++) {
                pp[64 * k] = rnd() % 4; pp[64 * k + 1] = VA + rnd() % 0xe000;
                pp[64 * k + 2] = rnd() & 7 ? 3 : rnd() % 8; pp[64 * k + 3] = rnd() & 7 ? 0 : rnd() % 4;
                pp[64 * k + 4] = rnd() % 3; pp[64 * k + 5] = rnd() & 0x3ff; pp[64 * k + 6] = rnd() & 7;
            }
            both_ways(2 + n % 7);
        }
    }
    puts("ok");
    return 0;
}
'''


class UtgardExecutorTests(unittest.TestCase):
    def run_jobs(self, *flags):
        with tempfile.TemporaryDirectory(prefix='gen5w-utgard-') as tmp:
            path = Path(tmp) / 'test.c'
            path.write_text(SOURCE)
            executable = Path(tmp) / 'test'
            subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra',
                            '-Wno-unused-parameter', '-Werror', *flags, '-I',
                            str(ROOT / 'runtime/qemu/hw/arm'), str(path), '-o', str(executable),
                            '-lm', '-lpthread'],
                           check=True, capture_output=True)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout.strip(), 'ok')

    def test_jobs(self):
        self.run_jobs('-fsanitize=address,undefined', '-fno-sanitize-recover=undefined')

    def test_parts_do_not_race(self):
        """The parts of a fragment job run on threads: none may touch what another writes."""
        self.run_jobs('-fsanitize=thread', '-DGARBAGE=300')


if __name__ == '__main__':
    unittest.main()
