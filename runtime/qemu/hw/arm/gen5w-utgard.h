/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * Mali-400 MP "Utgard" job execution for the tcc897x board.
 *
 * The geometry processor runs the vertex shader command list and records the
 * draws of the tiling (PLBU) command list. The fragment processor rasterises
 * those draws into the tiles its render list names and writes them back.
 *
 * Layouts: Mesa's Lima driver (src/gallium/drivers/lima: lima_gpu.h,
 * lima_draw.c, lima_job.c, lima_texture.h, ir/gp/codegen.h, ir/gp/scheduler.c,
 * ir/pp/codegen.h) and the ARM mali400 kernel driver r7p0 (mali_mmu.c). No
 * host pointer originates in guest data.
 */
#ifndef GEN5W_UTGARD_H
#define GEN5W_UTGARD_H

#include <limits.h>
#include <math.h>
#include <stdlib.h>

/*
 * The embedding device supplies checked physical RAM access. With
 * UtgardParallel its reads come from several threads at once; writes only
 * come from the thread that started the job.
 */
typedef bool (*UtgardPhysicalIO)(void *opaque, uint64_t pa, void *data,
                                 size_t size, bool write);

/*
 * Optional: call fn(arg, 0) .. fn(arg, n - 1), on other threads too, and
 * return when every call has returned.
 */
typedef void (*UtgardParallel)(void *opaque, void (*fn)(void *arg, unsigned i),
                               void *arg, unsigned n);

#define UTGARD_GP_INSTRS    512     /* a branch target has 9 bits */
#define UTGARD_GP_MEM       1024    /* uniform and temporary vec4 slots */
#ifndef UTGARD_GP_BUDGET
/* Instructions one job may run (a vertex costs 16 more): a guest cannot hold
 * the caller forever with a huge draw or a shader that never ends. */
#define UTGARD_GP_BUDGET    (1u << 26)
#endif
#define UTGARD_LIST_WORDS   (1u << 18)
#define UTGARD_DRAWS        2048
#define UTGARD_FRAMES       32      /* frames between their geometry and fragment jobs */
#define UTGARD_BLOCKS       4096

#define UTGARD_PP_INSTRS    512
#define UTGARD_PP_WORDS     32      /* an instruction's length has 5 bits */
#define UTGARD_PP_TEMPS     64      /* vec4 slots a fragment may store to */
#define UTGARD_PP_TEXTURES  16
#define UTGARD_PP_VARYINGS  12
#define UTGARD_PP_PAGES     64      /* texel and uniform page cache */
#define UTGARD_PP_STEPS     4096    /* instructions one fragment may run */
#ifndef UTGARD_PP_SPAN
/* Vertices a job in parts reads to find the rows of its draws; the draws after
 * them are walked by every part. */
#define UTGARD_PP_SPAN      (1u << 16)
#endif
#ifndef UTGARD_PP_BUDGET
/* Work one fragment job may do: 1 a pixel tested or an instruction run, 64 a triangle. */
#define UTGARD_PP_BUDGET    (1u << 28)
#endif

typedef struct UtgardGPInstr {
    uint8_t mul_src[4], acc_src[4];     /* unit 0 first and second, unit 1 first and second */
    bool mul_neg[2], acc_neg[4];
    uint16_t load_addr, branch_target;
    uint8_t load_offset, reg0, reg1;
    bool reg0_attribute, branch;
    uint8_t store_src[4], store_addr[2];    /* x and y go to store 0, z and w to store 1 */
    bool store_temporary[2], store_varying[2];
    uint8_t acc_op, complex_op, mul_op, pass_op, complex_src, pass_src;
} UtgardGPInstr;

typedef struct UtgardPPArg {
    uint8_t src, swizzle;               /* vec4 register; a scalar is register << 2 | component */
    bool absolute, negate;
} UtgardPPArg;

typedef struct UtgardPPUnit {
    UtgardPPArg arg[2];
    uint8_t dest, mask, modifier, op;
    bool write, mul_in, vector, arg1;   /* vector, arg1: the combine unit's two layouts */
} UtgardPPUnit;

typedef struct UtgardPPInstr {
    uint16_t fields;                    /* bit per unit present, in the order the units run */
    bool stop;
    float constant[2][4];
    struct {
        UtgardPPArg reg;
        uint8_t source, perspective, slot, comp, count, dest, mask;
    } varying;
    uint16_t sampler;
    struct {
        float value[4];                 /* loaded at decode unless the index is computed */
        int16_t index;
        uint8_t alignment, offset_reg;
        bool temporary, offset;
    } uniform;
    UtgardPPUnit unit[5];               /* vec4 multiply, float multiply, vec4 add, float add, combine */
    struct {
        int16_t index;
        uint8_t source, alignment, offset_reg, dest;
        bool offset, fb_read;
    } store;
    struct {
        int32_t target;                 /* instruction number, negative: end of shader */
        uint8_t kind, cond, arg[2];
    } branch;
} UtgardPPInstr;

typedef struct UtgardTexture {
    uint32_t va, width, height, pitch;  /* pitch: bytes per row, or 16x16 blocks per row */
    uint8_t format, bytes, wrap[2];
    bool valid, swap, linear, blocks, unnormalised;
} UtgardTexture;

typedef struct UtgardVertex {
    float pos[4], vary[UTGARD_PP_VARYINGS + 1][4];  /* the extra slot stays zero */
} UtgardVertex;

typedef struct UtgardDraw {
    uint32_t rsw, positions, indices;   /* render state, gl_Position array, index buffer */
    uint32_t start, count, setup;       /* setup: PRIMITIVE_SETUP word (culling, index size) */
    uint32_t scissor[2];                /* SCISSORS command words, both zero when not set */
    float viewport[4];                  /* left, right, bottom, top */
    uint8_t mode;
    bool indexed;
} UtgardDraw;

/* The draws of one frame, from its geometry jobs until a fragment job takes them. */
typedef struct UtgardFrame {
    uint32_t dte, array;                /* key: page directory and PLBU pointer array */
    uint32_t block_min, block_max;      /* polygon list blocks the array points to */
    uint32_t stamp;                     /* order: when it started, then when a fragment job took it */
    bool valid, rendered;
    uint32_t ndraws, dropped;
    UtgardDraw draws[UTGARD_DRAWS];
} UtgardFrame;

/* Guest memory as a job sees it: through the job's page directory. */
typedef struct UtgardMem {
    UtgardPhysicalIO io;
    void *opaque;
    uint32_t dte;                       /* page directory of the running job */
    struct { uint32_t page, pa; } tlb[64];
    bool fault;
    uint32_t fault_va;
} UtgardMem;

/*
 * One part of a fragment job: a band of pixel rows, with all that drawing the
 * frame into it changes. Parts write nothing they share, so each can run on
 * a thread of its own.
 */
typedef struct UtgardPP {
    UtgardMem m;
    const char *unsupported;
    uint32_t seen[3], fragments, budget;    /* as in UtgardExec, for this part */
    /* The job: read only here, but for this part's rows of the colour buffer. */
    const UtgardFrame *frame;
    const uint8_t *tiles;               /* bit per tile the render list names */
    uint32_t width, height;             /* of those tiles, in pixels */
    uint8_t *color;                     /* width x height, R G B A */
    uint8_t fill[4];                    /* the clear colour */
    int rows[2];                        /* first pixel row, and the one after the last */
    bool lead;                          /* sets up every draw, also one that misses its rows */
    const int (*span)[2];               /* rows each draw can touch; none when the job has one part */
    /* The draw being rasterised. */
    UtgardPPInstr prog[UTGARD_PP_INSTRS];
    uint16_t word[UTGARD_PP_INSTRS];    /* where each instruction starts in the shader */
    unsigned ninstr, nvary, color_reg;
    bool temporaries, opaque;
    uint32_t uniforms, varyings, stride;
    struct { uint8_t offset, comps; bool half; } vary[UTGARD_PP_VARYINGS];
    UtgardTexture tex[UTGARD_PP_TEXTURES + 1];  /* the extra one stays invalid */
    uint8_t func[2], factor[4], mask;   /* blend equations; source and destination factors */
    float constant[4];
    int clip[4];                        /* left, right, top, bottom in pixels */
    float temp[UTGARD_PP_TEMPS * 4];
    struct { uint32_t page; uint8_t data[0x1000]; } cache[UTGARD_PP_PAGES];
    uint8_t straddle[8];
} UtgardPP;

typedef struct UtgardExec {
    UtgardMem m;                        /* io and opaque: the embedder sets them */
    UtgardParallel parallel;            /* optional, with `parts` */
    unsigned parts;                     /* bands a fragment job is cut into; 0 and 1: one */
    const char *unsupported;            /* Host diagnosis only, never a guest status. */
    /*
     * Host diagnosis: vertex shader operations met so far. Bit = operation
     * number, plus 0 adder, 8 multiplier, 16 complex, 32 pass; 40 branch,
     * 41 temporary store, 42 load offset.
     */
    uint64_t gp_seen;
    /*
     * Host diagnosis: fragment shader operations met so far. [0] multiply
     * unit and [1] add unit operation numbers; [2] combine operations, plus
     * 16 scalar times vector, 17 coordinates from a register, 18 uniform at
     * a computed index, 19 temporary load, 20 temporary store, 21 framebuffer
     * read, 22 jump, 23 conditional end, 24 discard, 25 projective divide.
     */
    uint32_t pp_seen[3];
    uint32_t vertices, draws, fragments, budget, stamp;
    UtgardFrame frames[UTGARD_FRAMES];
    struct {
        UtgardGPInstr prog[UTGARD_GP_INSTRS];
        float mem[UTGARD_GP_MEM][4];        /* the uniform block, then temporaries */
        float reg[16][4], attr[16][4], vary[16][4];
        int addr[4];
        struct { uint32_t when, index; uint8_t kind, comp; float value; } pending[64];
        unsigned npending;
    } gp;
    struct {
        uint8_t tiles[256 * 32];            /* bit per tile the render list names */
        uint32_t width, height;             /* of those tiles, in pixels */
        uint8_t *color;                     /* width x height, R G B A */
        size_t color_size;
        UtgardPP *part;
        unsigned nparts;                    /* parts allocated */
        int span[UTGARD_DRAWS][2];          /* a job in parts: first row of each draw, one after its last */
    } pp;
    uint8_t scratch[UTGARD_GP_MEM * 16];
} UtgardExec;

_Static_assert(UTGARD_GP_INSTRS * 16 <= UTGARD_GP_MEM * 16 &&
               UTGARD_BLOCKS * 4 <= UTGARD_GP_MEM * 16 &&
               4096 * 4 <= UTGARD_GP_MEM * 16, "scratch too small");

static uint32_t utgard_u32(const uint8_t *p)
{
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 |
           (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static float utgard_f32(const uint8_t *p)
{
    uint32_t u = utgard_u32(p);
    float f;

    memcpy(&f, &u, sizeof(f));
    return f;
}

static void utgard_put_f32(uint8_t *p, float f)
{
    uint32_t u;

    memcpy(&u, &f, sizeof(u));
    for (unsigned i = 0; i < 4; i++) { p[i] = u >> (i * 8); }
}

/* Two-level table, 4 KiB pages, entry bit 0 = present (mali_mmu.c). */
static bool utgard_translate(UtgardMem *m, uint32_t va, uint32_t *pa)
{
    unsigned slot = (va >> 12) & 63;
    uint32_t page = va & ~0xfffu;

    if (m->tlb[slot].page != (page | 1)) {
        uint8_t raw[4];
        uint32_t entry;

        if (!m->io(m->opaque, (uint64_t)m->dte + (va >> 22) * 4, raw, 4, false) ||
            !((entry = utgard_u32(raw)) & 1) ||
            !m->io(m->opaque, (uint64_t)(entry & ~0xfffu) + ((va >> 12) & 0x3ff) * 4,
                   raw, 4, false) ||
            !((entry = utgard_u32(raw)) & 1)) {
            return false;
        }
        m->tlb[slot].page = page | 1;
        m->tlb[slot].pa = entry & ~0xfffu;
    }
    *pa = m->tlb[slot].pa | (va & 0xfff);
    return true;
}

static bool utgard_rw(UtgardMem *m, uint32_t va, void *data, uint32_t size, bool write)
{
    uint8_t *p = data;

    while (size) {
        uint32_t pa, take = 0x1000 - (va & 0xfff);

        if (take > size) { take = size; }
        if (!utgard_translate(m, va, &pa) || !m->io(m->opaque, pa, p, take, write)) {
            /* ponytail: the job just stops; no MMU page fault interrupt is raised. */
            if (!m->fault) { m->fault = true; m->fault_va = va; }
            return false;
        }
        va += take; p += take; size -= take;
    }
    return true;
}

static unsigned utgard_bits(const uint8_t *raw, unsigned *bit, unsigned width)
{
    unsigned v = 0;

    for (unsigned i = 0; i < width; i++, (*bit)++) {
        v |= ((raw[*bit >> 3] >> (*bit & 7)) & 1u) << i;
    }
    return v;
}

/* 128 bits, fields in gpir_codegen_instr order, least significant bit first. */
static void utgard_gp_decode(const uint8_t *raw, UtgardGPInstr *in)
{
    unsigned bit = 0, lo;

    for (unsigned i = 0; i < 4; i++) { in->mul_src[i] = utgard_bits(raw, &bit, 5); }
    for (unsigned i = 0; i < 2; i++) { in->mul_neg[i] = utgard_bits(raw, &bit, 1); }
    for (unsigned i = 0; i < 4; i++) { in->acc_src[i] = utgard_bits(raw, &bit, 5); }
    for (unsigned i = 0; i < 4; i++) { in->acc_neg[i] = utgard_bits(raw, &bit, 1); }
    in->load_addr = utgard_bits(raw, &bit, 9);
    in->load_offset = utgard_bits(raw, &bit, 3);
    in->reg0 = utgard_bits(raw, &bit, 4);
    in->reg0_attribute = utgard_bits(raw, &bit, 1);
    in->reg1 = utgard_bits(raw, &bit, 4);
    for (unsigned i = 0; i < 2; i++) { in->store_temporary[i] = utgard_bits(raw, &bit, 1); }
    in->branch = utgard_bits(raw, &bit, 1);
    lo = utgard_bits(raw, &bit, 1);
    for (unsigned i = 0; i < 4; i++) { in->store_src[i] = utgard_bits(raw, &bit, 3); }
    in->acc_op = utgard_bits(raw, &bit, 3);
    in->complex_op = utgard_bits(raw, &bit, 4);
    for (unsigned i = 0; i < 2; i++) {
        in->store_addr[i] = utgard_bits(raw, &bit, 4);
        in->store_varying[i] = utgard_bits(raw, &bit, 1);
    }
    in->mul_op = utgard_bits(raw, &bit, 3);
    in->pass_op = utgard_bits(raw, &bit, 3);
    in->complex_src = utgard_bits(raw, &bit, 5);
    in->pass_src = utgard_bits(raw, &bit, 5);
    bit += 4;                           /* unknown_1: 12 with a temporary store, 13 with a branch */
    in->branch_target = utgard_bits(raw, &bit, 8) + (lo ? 0 : 0x100);
}

enum { UTGARD_GP_REG, UTGARD_GP_TEMP, UTGARD_GP_ADDR };

static void utgard_gp_later(UtgardExec *e, unsigned kind, unsigned index, unsigned comp,
                            float value, uint32_t when)
{
    if (e->gp.npending < sizeof(e->gp.pending) / sizeof(e->gp.pending[0])) {
        e->gp.pending[e->gp.npending].when = when;
        e->gp.pending[e->gp.npending].kind = kind;
        e->gp.pending[e->gp.npending].index = index;
        e->gp.pending[e->gp.npending].comp = comp;
        e->gp.pending[e->gp.npending++].value = value;
    }
}

static void utgard_gp_commit(UtgardExec *e, uint32_t now)
{
    unsigned keep = 0;

    for (unsigned i = 0; i < e->gp.npending; i++) {
        unsigned index = e->gp.pending[i].index, comp = e->gp.pending[i].comp;
        float value = e->gp.pending[i].value;

        if (e->gp.pending[i].when > now) {
            e->gp.pending[keep++] = e->gp.pending[i];
        } else if (e->gp.pending[i].kind == UTGARD_GP_REG) {
            e->gp.reg[index][comp] = value;
        } else if (e->gp.pending[i].kind == UTGARD_GP_ADDR) {
            e->gp.addr[index] = lrintf(value);
        } else if (index < UTGARD_GP_MEM) {
            e->gp.mem[index][comp] = value;
        }
    }
    e->gp.npending = keep;
}

/*
 * One vertex. Each instruction drives six units at once (two adders, two
 * multipliers, complex, pass); a unit reads registers, attributes, one
 * uniform, or the results of the previous two instructions. A register store
 * is readable three instructions later and a temporary four (scheduler.c).
 * Temporaries share the uniform address space: the vendor compiler puts them
 * after the uniform block and keeps their slot numbers in it as constants.
 * That memory is loaded once per draw, so a temporary lasts until the next one.
 */
static void utgard_gp_vertex(UtgardExec *e, unsigned ninstr)
{
    float p1[7] = { 0 }, p2[7] = { 0 }, last_reg0[4] = { 0 };
    unsigned pc = 0;

    e->gp.npending = 0;
    memset(e->gp.reg, 0, sizeof(e->gp.reg));
    memset(e->gp.vary, 0, sizeof(e->gp.vary));
    memset(e->gp.addr, 0, sizeof(e->gp.addr));

    for (uint32_t t = 0; pc < ninstr; t++) {
        const UtgardGPInstr *in = &e->gp.prog[pc++];
        /* Results by store source number: adder 0 1, multiplier 0 1, pass, unknown, complex. */
        float cur[7] = { 0 }, v[32] = { 0 }, a0, b0, a1, b1, x;
        unsigned at = in->load_addr;

        if (!e->budget) { return; }
        e->budget--;
        utgard_gp_commit(e, t);

        /* Operand numbering: gpir_codegen_src. */
        memcpy(v, in->reg0_attribute ? e->gp.attr[in->reg0] : e->gp.reg[in->reg0], 16);
        memcpy(v + 4, e->gp.reg[in->reg1], 16);
        if (in->load_offset >= 1 && in->load_offset <= 3) {
            at += e->gp.addr[in->load_offset];
        }
        if (at < UTGARD_GP_MEM) { memcpy(v + 12, e->gp.mem[at], 16); }
        memcpy(v + 16, p1, 5 * sizeof(float));
        v[22] = p1[6];
        v[23] = p2[4];
        memcpy(v + 24, p2, 4 * sizeof(float));
        memcpy(v + 28, last_reg0, 16);

        for (unsigned u = 0; u < 2; u++) {
            unsigned second = in->acc_src[u * 2 + 1];
            float y = second == 22 ? 0.0f : v[second];  /* 22 as a second operand: identity */

            x = v[in->acc_src[u * 2]];
            if (in->acc_neg[u * 2]) { x = -x; }
            if (in->acc_neg[u * 2 + 1]) { y = -y; }
            switch (in->acc_op) {
            case 0: cur[u] = x + y; break;
            case 1: cur[u] = floorf(x); break;
            case 2: cur[u] = x > 0.0f ? 1.0f : x < 0.0f ? -1.0f : 0.0f; break;
            case 4: cur[u] = x >= y; break;
            case 5: cur[u] = x < y; break;
            case 6: cur[u] = fminf(x, y); break;
            case 7: cur[u] = fmaxf(x, y); break;
            default:
                if (in->acc_src[u * 2] != 21) { e->unsupported = "adder operation"; }
                break;
            }
        }

        a0 = v[in->mul_src[0]]; b0 = in->mul_src[1] == 22 ? 1.0f : v[in->mul_src[1]];
        a1 = v[in->mul_src[2]]; b1 = in->mul_src[3] == 22 ? 1.0f : v[in->mul_src[3]];
        switch (in->mul_op) {
        case 0:
        case 3:     /* complex2 on multiplier 0: only complex1 reads it, see below */
            cur[2] = in->mul_neg[0] ? -(a0 * b0) : a0 * b0;
            cur[3] = in->mul_neg[1] ? -(a1 * b1) : a1 * b1;
            break;
        case 1:
            /*
             * complex1 finishes rcp, rsqrt, exp2 and log2 from the complex
             * unit's first estimate (its first operand). The complex unit
             * here is exact already, so that estimate is the answer.
             */
            cur[2] = cur[3] = a0;
            break;
        case 4: cur[2] = cur[3] = b0 != 0.0f ? a1 : a0; break;     /* select */
        default: e->unsupported = "multiplier operation"; break;
        }

        x = v[in->complex_src];
        switch (in->complex_op) {
        case 0: break;
        case 2: cur[6] = exp2f(x); break;
        case 3: cur[6] = log2f(x); break;
        case 4: cur[6] = 1.0f / sqrtf(x); break;
        case 5: cur[6] = 1.0f / x; break;
        case 9: cur[6] = x; break;
        case 12:    /* also the address of this instruction's temporary stores */
            cur[6] = x;
            e->gp.addr[0] = lrintf(x);
            break;
        case 13: case 14: case 15:
            /*
             * ponytail: the load offset registers are assumed to follow the
             * temporary timing; no captured shader uses them. Check against
             * one that does.
             */
            cur[6] = x;
            utgard_gp_later(e, UTGARD_GP_ADDR, in->complex_op - 12, 0, x, t + 4);
            break;
        default: e->unsupported = "complex operation"; break;
        }

        x = v[in->pass_src];
        switch (in->pass_op) {
        case 2: case 4: case 5: cur[4] = x; break;  /* move; exp2 and log2 fix-ups are identity here */
        case 6: cur[4] = fminf(fmaxf(x, v[12]), v[13]); break;    /* clamp to the loaded x..y */
        default:
            if (in->pass_src != 21) { e->unsupported = "pass operation"; }
            break;
        }

        for (unsigned c = 0; c < 4; c++) {
            unsigned half = c >> 1, from = in->store_src[c];

            if (from == 7) { continue; }
            if (in->store_temporary[half]) {
                utgard_gp_later(e, UTGARD_GP_TEMP, e->gp.addr[0], c, cur[from], t + 4);
            } else if (in->store_varying[half]) {
                e->gp.vary[in->store_addr[half]][c] = cur[from];
            } else {
                utgard_gp_later(e, UTGARD_GP_REG, in->store_addr[half], c, cur[from], t + 3);
            }
        }
        /* ponytail: taken when the pass result is not zero, as Lima emits it; unverified. */
        if (in->branch && cur[4] != 0.0f) { pc = in->branch_target; }

        memcpy(p2, p1, sizeof(p2));
        memcpy(p1, cur, sizeof(p1));
        memcpy(last_reg0, v, 16);
    }
}

/* Attribute component types: enum lima_attrib_type. */
static unsigned utgard_attribute_size(unsigned type)
{
    return type >= 6 && type <= 9 ? 1 : (type >= 3 && type <= 5) || type == 10 || type == 11 ? 2 : 4;
}

static float utgard_attribute(const uint8_t *p, unsigned type)
{
    int16_t s16 = p[0] | p[1] << 8;

    switch (type) {
    case 0x000: return utgard_f32(p);
    case 0x001: return (int32_t)utgard_u32(p);
    case 0x002: return utgard_u32(p);
    case 0x004: return s16;
    case 0x005: return (uint16_t)s16;
    case 0x006: return (int8_t)p[0];
    case 0x007: return p[0];
    case 0x008: return (2.0f * (int8_t)p[0] + 1.0f) / 255.0f;
    case 0x009: return p[0] / 255.0f;
    case 0x00a: return (2.0f * s16 + 1.0f) / 65535.0f;
    case 0x00b: return (uint16_t)s16 / 65535.0f;
    case 0x101: return (int32_t)utgard_u32(p) / 65536.0f;
    default: return 0.0f;   /* half float, normalised 32 bit: not seen yet */
    }
}

typedef struct UtgardVS {
    uint32_t uniforms, uniforms_size, shader, shader_size;
    uint32_t attributes, varyings, nattr, nvary;
} UtgardVS;

/* Shade `count` vertices: attributes in, gl_Position and varyings out. */
static void utgard_gp_draw(UtgardExec *e, const UtgardVS *vs, uint32_t count)
{
    unsigned ninstr = vs->shader_size / 16, nattr = vs->nattr, nvary = vs->nvary;
    uint32_t size = vs->uniforms_size;
    uint8_t tables[2][16 * 8], raw[16] = { 0 };

    if (ninstr > UTGARD_GP_INSTRS) { ninstr = UTGARD_GP_INSTRS; }
    if (size > sizeof(e->scratch)) { size = sizeof(e->scratch); }
    if (nattr > 16) { nattr = 16; }
    if (nvary > 16) { nvary = 16; }
    if (!utgard_rw(&e->m, vs->shader, e->scratch, ninstr * 16, false)) { return; }
    for (unsigned i = 0; i < ninstr; i++) {
        UtgardGPInstr *in = &e->gp.prog[i];
        uint8_t src[10];

        utgard_gp_decode(e->scratch + i * 16, in);
        memcpy(src, in->mul_src, 4);
        memcpy(src + 4, in->acc_src, 4);
        src[8] = in->complex_src; src[9] = in->pass_src;
        for (unsigned k = 0; k < 10; k++) {
            if (src[k] >= 8 && src[k] <= 11) { e->unsupported = "vertex shader operand"; }
        }
        for (unsigned c = 0; c < 4; c++) {
            if (in->store_src[c] == 5) { e->unsupported = "vertex shader store source"; }
        }
        if (in->acc_src[0] != 21 || in->acc_src[2] != 21) { e->gp_seen |= 1ull << in->acc_op; }
        e->gp_seen |= 1ull << (8 + in->mul_op);
        if (in->complex_src != 21) { e->gp_seen |= 1ull << (16 + in->complex_op); }
        if (in->pass_src != 21) { e->gp_seen |= 1ull << (32 + in->pass_op); }
        e->gp_seen |= (uint64_t)in->branch << 40 |
                      (uint64_t)(in->store_temporary[0] || in->store_temporary[1]) << 41 |
                      (uint64_t)(in->load_offset >= 1 && in->load_offset <= 3) << 42;
    }
    memset(e->gp.mem, 0, sizeof(e->gp.mem));
    if (!utgard_rw(&e->m, vs->uniforms, e->scratch, size, false) ||
        !utgard_rw(&e->m, vs->attributes, tables[0], nattr * 8, false) ||
        !utgard_rw(&e->m, vs->varyings, tables[1], nvary * 8, false)) {
        return;
    }
    for (unsigned i = 0; i < size / 4; i++) {
        e->gp.mem[i / 4][i % 4] = utgard_f32(e->scratch + i * 4);
    }

    for (uint32_t n = 0; n < count; n++) {
        if (e->budget < 16) {
            e->budget = 0;
            e->unsupported = "geometry job over the instruction budget";
            return;
        }
        e->budget -= 16;
        for (unsigned i = 0; i < nattr; i++) {
            /* Descriptor: address, then stride << 11 | type << 2 | components - 1. */
            uint32_t info = utgard_u32(tables[0] + i * 8 + 4);
            unsigned type = (info >> 2) & 0x1ff, comps = (info & 3) + 1;
            unsigned bytes = utgard_attribute_size(type);
            float *out = e->gp.attr[i];

            out[0] = out[1] = out[2] = 0.0f; out[3] = 1.0f;
            if (type == 3 || type > 11) { e->unsupported = "attribute type"; }
            if (!utgard_rw(&e->m, utgard_u32(tables[0] + i * 8) + n * (info >> 11),
                           raw, comps * bytes, false)) {
                return;
            }
            for (unsigned c = 0; c < comps; c++) {
                out[c] = utgard_attribute(raw + c * bytes, type);
            }
        }
        utgard_gp_vertex(e, ninstr);
        for (unsigned i = 0; i < nvary; i++) {
            /* Same descriptor; 0x20 marks gl_Position (4 floats), 0x21 gl_PointSize (1). */
            uint32_t info = utgard_u32(tables[1] + i * 8 + 4);
            unsigned kind = info & 0x7ff;
            unsigned comps = kind == 0x20 ? 4 : kind == 0x21 ? 1 : (info & 3) + 1;

            if (kind != 0x20 && kind != 0x21 && (kind >> 2)) {
                e->unsupported = "varying type";    /* 3 = half float: not seen yet */
            }
            for (unsigned c = 0; c < comps; c++) {
                utgard_put_f32(raw + c * 4, e->gp.vary[i][c]);
            }
            if (!utgard_rw(&e->m, utgard_u32(tables[1] + i * 8) + n * (info >> 11),
                           raw, comps * 4, true)) {
                return;
            }
        }
        e->vertices++;
    }
}

/* Vertex shader command list: VS_CMD_* in lima_gpu.h. */
static void utgard_vs_list(UtgardExec *e, uint32_t start, uint32_t end)
{
    UtgardVS vs = { 0 };
    uint8_t raw[8];

    if (end < start) { return; }
    if (end - start > UTGARD_LIST_WORDS * 4) { end = start + UTGARD_LIST_WORDS * 4; }
    for (uint32_t va = start; va + 8 <= end && va >= start; va += 8) {
        uint32_t a, b;

        if (!utgard_rw(&e->m, va, raw, 8, false)) { return; }
        a = utgard_u32(raw); b = utgard_u32(raw + 4);
        switch (b >> 28) {
        case 0:     /* draw */
            utgard_gp_draw(e, &vs, (a >> 24) | (b & 0xffff) << 8);
            if (e->m.fault) { return; }
            break;
        case 1: break;      /* shader info (prefetch), counts: the address commands carry them */
        case 2:
            if (b & 8) { vs.varyings = a; vs.nvary = (b >> 17) & 0x7ff; }
            else { vs.attributes = a; vs.nattr = (b >> 17) & 0x7ff; }
            break;
        case 3: vs.uniforms = a; vs.uniforms_size = (b >> 12) & 0xffff; break;
        case 4: vs.shader = a; vs.shader_size = (b >> 12) & 0xffff; break;
        case 5: case 6: break;  /* semaphores against the tiling list: both lists run in turn here */
        default: e->unsupported = "vertex list command"; break;
        }
    }
}

/* The frame a tiling list adds to: the same pointer array until a fragment job took it. */
static UtgardFrame *utgard_frame(UtgardExec *e, uint32_t array, uint32_t nblocks)
{
    UtgardFrame *f = NULL;

    for (unsigned i = 0; i < UTGARD_FRAMES; i++) {
        if (e->frames[i].valid && e->frames[i].dte == e->m.dte && e->frames[i].array == array) {
            f = &e->frames[i];
            /*
             * ponytail: a frame dropped before its fragment job leaks its
             * draws into the next frame on this array. Mark the array in
             * guest memory if that shows up.
             */
            if (!f->rendered) { return f; }
        }
    }
    if (!f) {       /* a free slot, else the frame longest done, else the one waiting longest */
        for (unsigned i = 0; i < UTGARD_FRAMES; i++) {
            UtgardFrame *c = &e->frames[i];

            if (!f || (f->valid && (!c->valid || (c->rendered && !f->rendered) ||
                                    (c->rendered == f->rendered && (int32_t)(c->stamp - f->stamp) < 0)))) {
                f = c;
            }
        }
        if (f->valid && !f->rendered) { e->unsupported = "more frames waiting for a fragment job than the table holds"; }
    }
    f->valid = true; f->rendered = false;
    f->dte = e->m.dte; f->array = array;
    f->stamp = ++e->stamp;
    f->ndraws = f->dropped = 0;
    f->block_min = UINT32_MAX; f->block_max = 0;
    if (nblocks > UTGARD_BLOCKS) { nblocks = UTGARD_BLOCKS; }
    if (utgard_rw(&e->m, array, e->scratch, nblocks * 4, false)) {
        for (unsigned i = 0; i < nblocks; i++) {
            uint32_t block = utgard_u32(e->scratch + i * 4);

            if (block < f->block_min) { f->block_min = block; }
            if (block > f->block_max) { f->block_max = block; }
        }
    }
    return f;
}

/*
 * Tiling command list: PLBU_CMD_* in lima_gpu.h. The hardware sorts each
 * primitive into per-tile polygon lists in a format only the fragment
 * processor reads; here the draws are kept whole for it instead.
 */
static void utgard_plbu_list(UtgardExec *e, uint32_t start, uint32_t end)
{
    UtgardFrame *frame = NULL;
    UtgardDraw d = { 0 };
    uint8_t raw[8];

    if (end < start) { return; }
    if (end - start > UTGARD_LIST_WORDS * 4) { end = start + UTGARD_LIST_WORDS * 4; }
    for (uint32_t va = start; va + 8 <= end && va >= start; va += 8) {
        uint32_t a, b;

        if (!utgard_rw(&e->m, va, raw, 8, false)) { return; }
        a = utgard_u32(raw); b = utgard_u32(raw + 4);
        switch (b >> 28) {
        case 0:
            d.start = a & 0xffffff;
            d.count = (a >> 24) | (b & 0xffff) << 8;
            d.mode = (b >> 16) & 0x1f;
            d.indexed = b & 0x200000;
            e->draws++;
            if (!frame) {
                e->unsupported = "draw before the tile list array";
            } else if (frame->ndraws < UTGARD_DRAWS) {
                frame->draws[frame->ndraws++] = d;
            } else {
                frame->dropped++;
            }
            break;
        case 1:
            switch (b & 0xfff) {
            case 0x100: d.positions = a; break;
            case 0x101: d.indices = a; break;
            case 0x105: d.viewport[2] = utgard_f32(raw); break;
            case 0x106: d.viewport[3] = utgard_f32(raw); break;
            case 0x107: d.viewport[0] = utgard_f32(raw); break;
            case 0x108: d.viewport[1] = utgard_f32(raw); break;
            case 0x10b: d.setup = a; break;
            default: break;     /* point size, tile grid, depth range: nothing reads them yet */
            }
            break;
        case 2: frame = utgard_frame(e, a, (b & 0xffffff) + 1); break;
        case 3: case 6: break;  /* block stride, semaphores */
        case 5: return;         /* end of list */
        case 7: d.scissor[0] = a; d.scissor[1] = b; break;
        case 8: d.rsw = a; d.positions = (b & 0x0fffffff) << 4; break;
        default: e->unsupported = "tiling list command"; break;
        }
    }
}

/* `regs`: VS list start and end, PLBU list start and end; `start`: command bits 0 and 1. */
static void utgard_gp_job(UtgardExec *e, uint32_t dte, const uint32_t *regs, uint32_t start)
{
    e->m.dte = dte;
    e->m.fault = false;
    e->unsupported = NULL;
    e->budget = UTGARD_GP_BUDGET;
    memset(e->m.tlb, 0, sizeof(e->m.tlb));
    if (start & 1) { utgard_vs_list(e, regs[0], regs[1]); }
    if ((start & 2) && !e->m.fault) { utgard_plbu_list(e, regs[2], regs[3]); }
}

/*
 * Fragment processor.
 *
 * A fragment job names the tiles to render (its render list) and where their
 * colour goes (write-back units). The hardware reads per-tile polygon lists
 * the geometry job built; here the frame's recorded draws are rasterised
 * whole and only the named tiles are kept. Each draw points to a render
 * state block (struct lima_render_state): blending, the fragment shader, its
 * uniforms and textures, and the varyings of every vertex.
 *
 * Not modelled, each reported once through `unsupported`: depth, stencil and
 * alpha tests, face culling, lines and points, mipmaps (level 0 is sampled),
 * cube maps, derivatives, gl_FragCoord, gl_PointCoord and gl_FrontFacing.
 */
static const uint8_t utgard_spread[16] = {      /* the bits of a nibble, one position apart */
    0, 1, 4, 5, 16, 17, 20, 21, 64, 65, 68, 69, 80, 81, 84, 85
};

static float utgard_f16(unsigned h)
{
    unsigned exponent = (h >> 10) & 31, mantissa = h & 0x3ff;
    float f = exponent == 0 ? ldexpf(mantissa, -24) :
              exponent == 31 ? (mantissa ? NAN : INFINITY) :
              ldexpf(mantissa + 1024.0f, (int)exponent - 25);

    return h & 0x8000 ? -f : f;
}

/* Whether the job's render list names the tile. */
static bool utgard_pp_tile(const uint8_t *tiles, uint32_t tx, uint32_t ty)
{
    return (tiles[ty * 32 + (tx >> 3)] >> (tx & 7)) & 1;
}

/* Take `work` from the job's budget; false, and nothing left, when it does not have that much. */
static bool utgard_pp_spend(UtgardPP *p, uint32_t work)
{
    if (p->budget < work) {
        p->budget = 0;
        return false;
    }
    p->budget -= work;
    return true;
}

/* NaN and huge values collapse first, so the conversion is defined. */
static int utgard_pp_int(float x)
{
    return (int)lrintf(fminf(fmaxf(x, -65536.0f), 65536.0f));
}

/* A window coordinate in sixteenths of a pixel. */
static int64_t utgard_pp_snap(float v)
{
    /* ponytail: vertices are pulled in to +-65536 pixels instead of being clipped */
    return lrintf(fminf(fmaxf(v, -65536.0f), 65536.0f) * 16.0f);
}

/* Guest bytes for texels and uniforms, through a small page cache. */
static const uint8_t *utgard_pp_bytes(UtgardPP *p, uint32_t va, unsigned size)
{
    static const uint8_t zero[8];
    unsigned slot = (va >> 12) % UTGARD_PP_PAGES;
    uint32_t page = va & ~0xfffu;

    if ((va & 0xfff) + size > 0x1000) {     /* across two pages: rare, not cached */
        memset(p->straddle, 0, sizeof(p->straddle));
        utgard_rw(&p->m, va, p->straddle, size, false);
        return p->straddle;
    }
    if (p->cache[slot].page != (page | 1)) {
        p->cache[slot].page = 0;
        if (!utgard_rw(&p->m, page, p->cache[slot].data, 0x1000, false)) {
            return zero;
        }
        p->cache[slot].page = page | 1;
    }
    return p->cache[slot].data + (va & 0xfff);
}

/* Uniforms are half floats; `index` counts floats, pairs or vec4s by `alignment` 0, 1, 2. */
static void utgard_pp_uniform(UtgardPP *p, int index, unsigned alignment, float *out)
{
    unsigned count = 1u << alignment;
    const uint8_t *b;

    memset(out, 0, 4 * sizeof(float));
    if (!p->uniforms) { return; }
    b = utgard_pp_bytes(p, p->uniforms + (uint32_t)index * count * 2, count * 2);
    for (unsigned c = 0; c < count; c++) {
        out[c] = utgard_f16(b[c * 2] | b[c * 2 + 1] << 8);
    }
}

/* Texture descriptor: struct lima_tex_desc, 64 bytes. */
static void utgard_pp_texture(UtgardPP *p, uint32_t va, UtgardTexture *t)
{
    uint8_t raw[64];
    unsigned bit = 0, stride, layout;
    bool has_stride;

    memset(t, 0, sizeof(*t));
    if (!va || !utgard_rw(&p->m, va, raw, sizeof(raw), false)) { return; }
    t->format = utgard_bits(raw, &bit, 6);
    bit = 7;   t->swap = utgard_bits(raw, &bit, 1);
    bit = 16;  stride = utgard_bits(raw, &bit, 15);
    bit = 39;  t->unnormalised = utgard_bits(raw, &bit, 1);
    bit = 41;  if (utgard_bits(raw, &bit, 1)) { p->unsupported = "cube map texture"; }
    bit = 72;  has_stride = utgard_bits(raw, &bit, 1);
    /* ponytail: one filter for both directions (the magnification one) and no mipmaps */
    bit = 76;  t->linear = !utgard_bits(raw, &bit, 1);
    t->wrap[0] = utgard_bits(raw, &bit, 3);
    t->wrap[1] = utgard_bits(raw, &bit, 3);
    bit = 86;  t->width = utgard_bits(raw, &bit, 13);
    t->height = utgard_bits(raw, &bit, 13);
    bit = 205; layout = utgard_bits(raw, &bit, 2);
    bit = 222; t->va = (uint32_t)utgard_bits(raw, &bit, 26) << 6;
    t->bytes = t->format == 0x16 || t->format == 0x17 ? 4 :
               t->format == 0x0e || t->format == 0x11 ? 2 :
               t->format >= 0x09 && t->format <= 0x0b ? 1 : 0;
    t->blocks = layout == 3;
    t->pitch = t->blocks ? (t->width + 15) / 16 : has_stride ? stride : t->width * t->bytes;
    if (!t->bytes) {
        p->unsupported = "texture format";
    } else if (layout != 0 && layout != 3) {
        p->unsupported = "texture layout";
    } else {
        t->valid = t->width && t->height;
    }
}

static int utgard_pp_wrap(int v, int size, unsigned mode)
{
    if ((unsigned)v < (unsigned)size) { return v; }     /* inside: every mode leaves it, and no division */
    if (mode == 0 || mode == 4) {       /* repeat, mirrored repeat */
        int period = mode == 4 ? size * 2 : size;

        v %= period;
        if (v < 0) { v += period; }
        return v < size ? v : period - 1 - v;
    }
    return v < 0 ? 0 : v >= size ? size - 1 : v;    /* clamp to edge; no border colour */
}

/* Texel formats: LIMA_TEXEL_FORMAT_*. */
static void utgard_pp_texel(UtgardPP *p, const UtgardTexture *t, int x, int y, float *out)
{
    const float k = 1.0f / 255.0f;
    const uint8_t *b;
    uint32_t at;
    unsigned v;

    x = utgard_pp_wrap(x, t->width, t->wrap[0]);
    y = utgard_pp_wrap(y, t->height, t->wrap[1]);
    /* In a 16x16 block the bits of x ^ y and of y alternate (the "u-interleaved" order). */
    at = t->blocks ? ((((uint32_t)y >> 4) * t->pitch + ((uint32_t)x >> 4)) * 256 +
                      utgard_spread[(x ^ y) & 15] + utgard_spread[y & 15] * 2) * t->bytes
                   : (uint32_t)y * t->pitch + (uint32_t)x * t->bytes;
    b = utgard_pp_bytes(p, t->va + at, t->bytes);
    switch (t->format) {
    case 0x09: out[0] = out[1] = out[2] = b[0] * k; out[3] = 1.0f; break;       /* luminance */
    case 0x0a: out[0] = out[1] = out[2] = 0.0f; out[3] = b[0] * k; break;       /* alpha */
    case 0x0b: out[0] = out[1] = out[2] = out[3] = b[0] * k; break;             /* intensity */
    case 0x11: out[0] = out[1] = out[2] = b[0] * k; out[3] = b[1] * k; break;   /* luminance, alpha */
    case 0x0e:                                                                  /* 5 6 5 */
        v = b[0] | b[1] << 8;
        out[t->swap ? 2 : 0] = (v >> 11) / 31.0f;
        out[1] = ((v >> 5) & 63) / 63.0f;
        out[t->swap ? 0 : 2] = (v & 31) / 31.0f;
        out[3] = 1.0f;
        break;
    default:            /* 0x16, 0x17: four bytes, B G R A unless swapped; 0x17 has no alpha */
        out[0] = b[t->swap ? 0 : 2] * k;
        out[1] = b[1] * k;
        out[2] = b[t->swap ? 2 : 0] * k;
        out[3] = t->format == 0x17 ? 1.0f : b[3] * k;
        break;
    }
}

static void utgard_pp_sample(UtgardPP *p, const UtgardTexture *t, const float *coord, float *out)
{
    float u, v, fu, fv, near[3][4];

    if (!t->valid) {
        out[0] = out[1] = out[2] = 0.0f; out[3] = 1.0f;
        return;
    }
    /* NaN and anything far outside collapse here, so the conversions below are defined */
    u = fminf(fmaxf(coord[0] * (t->unnormalised ? 1.0f : t->width), -65536.0f), 65536.0f);
    v = fminf(fmaxf(coord[1] * (t->unnormalised ? 1.0f : t->height), -65536.0f), 65536.0f);
    if (!t->linear) {
        utgard_pp_texel(p, t, (int)floorf(u), (int)floorf(v), out);
        return;
    }
    u -= 0.5f; v -= 0.5f;
    fu = floorf(u); fv = floorf(v);
    u -= fu; v -= fv;
    utgard_pp_texel(p, t, (int)fu, (int)fv, out);
    if (u == 0.0f && v == 0.0f) { return; }     /* on a texel centre */
    utgard_pp_texel(p, t, (int)fu + 1, (int)fv, near[0]);
    utgard_pp_texel(p, t, (int)fu, (int)fv + 1, near[1]);
    utgard_pp_texel(p, t, (int)fu + 1, (int)fv + 1, near[2]);
    for (unsigned c = 0; c < 4; c++) {
        out[c] = (out[c] * (1.0f - u) + near[0][c] * u) * (1.0f - v) +
                 (near[1][c] * (1.0f - u) + near[2][c] * u) * v;
    }
}

static UtgardPPArg utgard_pp_arg(const uint8_t *raw, unsigned *bit, bool vector)
{
    UtgardPPArg a = { 0 };

    a.src = utgard_bits(raw, bit, vector ? 4 : 6);
    if (vector) { a.swizzle = utgard_bits(raw, bit, 8); }
    a.absolute = utgard_bits(raw, bit, 1);
    a.negate = utgard_bits(raw, bit, 1);
    return a;
}

/*
 * One instruction: a control word (ppir_codegen_ctrl), then the fields its
 * `fields` bits name, packed in order (ppir_codegen_field_*). `raw` holds
 * UTGARD_PP_WORDS words, zero after the instruction's own.
 */
static void utgard_pp_decode(UtgardPP *p, const uint8_t *raw, UtgardPPInstr *in)
{
    static const uint8_t width[12] = { 34, 62, 41, 43, 30, 44, 31, 30, 41, 73, 64, 64 };
    uint32_t ctrl = utgard_u32(raw);
    unsigned next = 32;

    memset(in, 0, sizeof(*in));
    in->fields = (ctrl >> 7) & 0xfff;
    in->stop = ctrl & 0x20;
    for (unsigned f = 0; f < 12; f++) {
        unsigned bit = next, a, b;

        if (!((in->fields >> f) & 1)) { continue; }
        next += width[f];
        switch (f) {
        case 0:
            in->varying.perspective = utgard_bits(raw, &bit, 2);
            in->varying.source = utgard_bits(raw, &bit, 2);
            if (in->varying.source == 1) {      /* coordinates computed in a register */
                bit += 2;
                if (utgard_bits(raw, &bit, 1)) { p->unsupported = "normalised texture coordinate"; }
                bit += 3;
                in->varying.reg.src = utgard_bits(raw, &bit, 4);
                in->varying.reg.negate = utgard_bits(raw, &bit, 1);
                in->varying.reg.absolute = utgard_bits(raw, &bit, 1);
                in->varying.reg.swizzle = utgard_bits(raw, &bit, 8);
                p->seen[2] |= 1u << 17;
            } else {
                bit += 1;
                a = utgard_bits(raw, &bit, 2);          /* 0 float, 1 pair, 3 vec4 */
                bit += 3;
                if (utgard_bits(raw, &bit, 4) != 15) { p->unsupported = "varying index register"; }
                bit += 4;
                b = utgard_bits(raw, &bit, 6);
                in->varying.count = a == 0 ? 1 : a == 1 ? 2 : 4;
                in->varying.slot = a == 0 ? b >> 2 : a == 1 ? b >> 1 : b;
                in->varying.comp = a == 0 ? b & 3 : a == 1 ? (b & 1) * 2 : 0;
                if (in->varying.source) {
                    p->unsupported = "gl_FragCoord, gl_PointCoord, gl_FrontFacing or cube map lookup";
                }
                if (in->varying.slot >= p->nvary) {
                    p->unsupported = "varying outside the vertex record";
                    in->varying.slot = UTGARD_PP_VARYINGS;
                }
            }
            if (in->varying.perspective >= 2) { p->seen[2] |= 1u << 25; }
            in->varying.dest = utgard_bits(raw, &bit, 4);
            in->varying.mask = utgard_bits(raw, &bit, 4);
            break;
        case 1:
            bit += 24;          /* level of detail bias and how it applies: level 0 only here */
            if (utgard_bits(raw, &bit, 5)) { p->unsupported = "cube map lookup"; }
            if (utgard_bits(raw, &bit, 1)) { p->unsupported = "sampler index register"; }
            a = utgard_bits(raw, &bit, 12);
            in->sampler = a < UTGARD_PP_TEXTURES ? a : UTGARD_PP_TEXTURES;
            break;
        case 2:
            a = utgard_bits(raw, &bit, 2);
            in->uniform.temporary = a == 3;
            if (a != 0 && a != 3) { p->unsupported = "uniform source"; }
            bit += 8;
            a = utgard_bits(raw, &bit, 2);
            in->uniform.alignment = a > 2 ? 2 : a;
            bit += 6;
            in->uniform.offset_reg = utgard_bits(raw, &bit, 6);
            in->uniform.offset = utgard_bits(raw, &bit, 1);
            in->uniform.index = (int16_t)utgard_bits(raw, &bit, 16);
            if (in->uniform.temporary) {
                p->temporaries = true;
                p->seen[2] |= 1u << 19;
            } else if (in->uniform.offset) {
                p->seen[2] |= 1u << 18;
            } else {
                utgard_pp_uniform(p, in->uniform.index, in->uniform.alignment, in->uniform.value);
            }
            break;
        case 3: case 4: case 5: case 6: {
            UtgardPPUnit *u = &in->unit[f - 3];
            bool vector = f == 3 || f == 5;

            u->arg[0] = utgard_pp_arg(raw, &bit, vector);
            u->arg[1] = utgard_pp_arg(raw, &bit, vector);
            u->dest = utgard_bits(raw, &bit, vector ? 4 : 6);
            if (vector) { u->mask = utgard_bits(raw, &bit, 4); }
            else { u->write = utgard_bits(raw, &bit, 1); }
            u->modifier = utgard_bits(raw, &bit, 2);
            u->op = utgard_bits(raw, &bit, 5);
            if (f >= 5) { u->mul_in = utgard_bits(raw, &bit, 1); }
            p->seen[f >= 5] |= 1u << u->op;
            if (f < 5 ? u->op > 17 && u->op != 31
                      : (u->op > (vector ? 17 : 15) && u->op != 23 && u->op != 31)) {
                p->unsupported = f < 5 ? "fragment shader multiply operation" :
                                 u->op == 20 || u->op == 21 ? "fragment shader derivative" :
                                 "fragment shader add operation";
            }
            break;
        }
        case 7: {
            UtgardPPUnit *u = &in->unit[4];

            u->vector = utgard_bits(raw, &bit, 1);
            u->arg1 = utgard_bits(raw, &bit, 1);
            u->op = utgard_bits(raw, &bit, 4);
            u->arg[1].absolute = utgard_bits(raw, &bit, 1);
            u->arg[1].negate = utgard_bits(raw, &bit, 1);
            u->arg[1].src = utgard_bits(raw, &bit, 6);
            u->arg[0].absolute = utgard_bits(raw, &bit, 1);
            u->arg[0].negate = utgard_bits(raw, &bit, 1);
            u->arg[0].src = utgard_bits(raw, &bit, 6);
            u->modifier = utgard_bits(raw, &bit, 2);
            u->dest = utgard_bits(raw, &bit, 6);
            u->write = true;
            if (u->vector) {    /* the same bits as a vec4 destination and second operand */
                bit = next - 28;
                u->arg[1].swizzle = utgard_bits(raw, &bit, 8);
                u->arg[1].src = utgard_bits(raw, &bit, 4);
                u->arg[1].absolute = u->arg[1].negate = false;
                bit += 8;
                u->mask = utgard_bits(raw, &bit, 4);
                u->dest = utgard_bits(raw, &bit, 4);
                u->modifier = 0;
            }
            if (u->vector && u->arg1) {
                p->seen[2] |= 1u << 16;
            } else {
                p->seen[2] |= 1u << u->op;
                if (u->arg1 || u->op > 7) { p->unsupported = "fragment shader combine operation"; }
            }
            break;
        }
        case 8:
            a = utgard_bits(raw, &bit, 10);
            if (((a >> 1) & 0x1f) == 7) {
                in->store.fb_read = true;
                in->store.dest = a >> 6;
                p->seen[2] |= 1u << 21;
                if (!(a & 1)) { p->unsupported = "framebuffer depth read"; }
            } else {
                in->store.source = a >> 4;
                a = utgard_bits(raw, &bit, 2);
                in->store.alignment = a > 2 ? 2 : a;
                bit += 6;
                in->store.offset_reg = utgard_bits(raw, &bit, 6);
                in->store.offset = utgard_bits(raw, &bit, 1);
                in->store.index = (int16_t)utgard_bits(raw, &bit, 16);
                p->temporaries = true;
                p->seen[2] |= 1u << 20;
            }
            break;
        case 9:
            /*
             * Kind 0 jumps and 3 is Lima's discard. 1 with no target ends the
             * vendor compiler's shaders early, the fragment kept. Read here
             * as bit 0 "end" and bit 1 "and drop the fragment".
             */
            in->branch.kind = utgard_bits(raw, &bit, 4);
            in->branch.arg[1] = utgard_bits(raw, &bit, 6);
            in->branch.arg[0] = utgard_bits(raw, &bit, 6);
            in->branch.cond = utgard_bits(raw, &bit, 1) << 2;       /* greater */
            in->branch.cond |= utgard_bits(raw, &bit, 1) << 1;      /* equal */
            in->branch.cond |= utgard_bits(raw, &bit, 1);           /* less */
            bit += 22;
            /* 27 bits, signed, in words from this instruction */
            in->branch.target = (int32_t)(utgard_bits(raw, &bit, 27) ^ 0x4000000) - 0x4000000;
            p->seen[2] |= 1u << (in->branch.kind & 2 ? 24 : in->branch.kind & 1 ? 23 : 22);
            if (in->branch.kind != 0 && in->branch.kind != 1 && in->branch.kind != 3) {
                p->unsupported = "fragment shader branch kind";
            }
            break;
        default:
            for (unsigned c = 0; c < 4; c++) {
                in->constant[f - 10][c] = utgard_f16(utgard_bits(raw, &bit, 16));
            }
            break;
        }
    }
}

/* Decode the fragment shader at `va`; false if there is nothing to run. */
static bool utgard_pp_shader(UtgardPP *p, uint32_t va)
{
    int32_t at = 0, far = 0;
    unsigned n = 0;

    p->temporaries = false;
    p->ninstr = 0;
    for (;;) {
        uint8_t raw[UTGARD_PP_WORDS * 4] = { 0 };
        UtgardPPInstr *in = &p->prog[n];
        unsigned count;

        if (n == UTGARD_PP_INSTRS) {
            p->unsupported = "fragment shader too long";
            return false;
        }
        if (!utgard_rw(&p->m, va + (uint32_t)at * 4, raw, 4, false)) { return false; }
        count = raw[0] & 0x1f;
        if (!count) { break; }
        if (!utgard_rw(&p->m, va + (uint32_t)at * 4 + 4, raw + 4, (count - 1) * 4, false)) { return false; }
        utgard_pp_decode(p, raw, in);
        p->word[n++] = at;
        if (in->fields & 0x200) {
            in->branch.target += at;
            if (!in->branch.kind && in->branch.target > far &&
                in->branch.target < UTGARD_PP_INSTRS * UTGARD_PP_WORDS) {
                far = in->branch.target;
            }
        }
        if (in->stop && far <= at) { break; }   /* the end, unless a jump goes past it */
        at += count;
    }
    for (unsigned i = 0; i < n; i++) {
        int32_t found = -1;

        if (!(p->prog[i].fields & 0x200)) { continue; }
        for (unsigned k = 0; k < n; k++) {
            if (p->word[k] == p->prog[i].branch.target) { found = k; }
        }
        if (found < 0 && !p->prog[i].branch.kind) { p->unsupported = "fragment shader jump target"; }
        p->prog[i].branch.target = found;
    }
    p->ninstr = n;
    return n != 0;
}

static void utgard_pp_operand(float reg[16][4], const UtgardPPArg *a, unsigned n, float *out)
{
    if (n == 4 && a->swizzle == 0xe4 && !a->absolute && !a->negate) {  /* the register as it is */
        memcpy(out, reg[a->src], 4 * sizeof(float));
        return;
    }
    for (unsigned c = 0; c < n; c++) {
        float x = n == 1 ? reg[a->src >> 2][a->src & 3] : reg[a->src][(a->swizzle >> (c * 2)) & 3];

        if (a->absolute) { x = fabsf(x); }
        out[c] = a->negate ? -x : x;
    }
}

/* Multiply unit: ppir_codegen_vec4_mul_op. 0..7 multiply and scale by a power of two. */
static void utgard_pp_mul(unsigned op, unsigned n, const float *a, const float *b, float *r)
{
    if (op == 0 || op == 31) {      /* multiply and move: most of what shaders do */
        for (unsigned c = 0; c < n; c++) { r[c] = op ? a[c] : a[c] * b[c]; }
        return;
    }
    for (unsigned c = 0; c < n; c++) {
        float x = a[c], y = b[c];

        switch (op) {
        case 0: r[c] = x * y; break;
        case 8: r[c] = x == 0.0f; break;
        case 9: r[c] = x != 0.0f && y != 0.0f; break;
        case 10: r[c] = x != 0.0f || y != 0.0f; break;
        case 11: r[c] = (x != 0.0f) != (y != 0.0f); break;
        case 12: r[c] = x != y; break;
        case 13: r[c] = x > y; break;
        case 14: r[c] = x >= y; break;
        case 15: r[c] = x == y; break;
        case 16: r[c] = fminf(x, y); break;
        case 17: r[c] = fmaxf(x, y); break;
        case 31: r[c] = x; break;
        /* ponytail: the scale is read as a signed 3 bit shift (Lima's shift_to_op); 4 is unseen */
        default: r[c] = op < 8 ? ldexpf(x * y, op < 4 ? (int)op : (int)op - 8) : 0.0f; break;
        }
    }
}

/* Add unit: ppir_codegen_vec4_acc_op. `cond` is the float multiply result, for select. */
static void utgard_pp_acc(unsigned op, unsigned n, const float *a, const float *b, float cond,
                          float *r)
{
    float sum = a[0] + a[1] + a[2] + (op == 17 ? a[3] : 0.0f);

    if (op == 0 || op == 31) {      /* add and move */
        for (unsigned c = 0; c < n; c++) { r[c] = op ? a[c] : a[c] + b[c]; }
        return;
    }
    for (unsigned c = 0; c < n; c++) {
        float x = a[c], y = b[c];

        switch (op) {
        case 0: r[c] = x + y; break;
        case 4: r[c] = x - floorf(x); break;
        case 8: r[c] = x != y; break;
        case 9: r[c] = x > y; break;
        case 10: r[c] = x >= y; break;
        case 11: r[c] = x == y; break;
        case 12: r[c] = floorf(x); break;
        case 13: r[c] = ceilf(x); break;
        case 14: r[c] = fminf(x, y); break;
        case 15: r[c] = fmaxf(x, y); break;
        case 16: case 17: r[c] = sum; break;
        case 23: r[c] = cond != 0.0f ? x : y; break;
        case 31: r[c] = x; break;
        default: r[c] = op < 8 ? ldexpf(x + y, op < 4 ? (int)op : (int)op - 8) : 0.0f; break;
        }
    }
}

/* Apply the output modifier and store; the modified value is also what the next unit takes. */
static void utgard_pp_result(float reg[16][4], const UtgardPPUnit *u, unsigned n, float *r)
{
    if (n == 4 && !u->modifier && u->mask == 15) {
        memcpy(reg[u->dest & 15], r, 4 * sizeof(float));
        return;
    }
    for (unsigned c = 0; c < n; c++) {
        float x = r[c];

        r[c] = x = u->modifier == 1 ? fminf(fmaxf(x, 0.0f), 1.0f) :
                   u->modifier == 2 ? fmaxf(x, 0.0f) :
                   u->modifier == 3 ? nearbyintf(x) : x;
        if (n == 1) {
            if (u->write) { reg[u->dest >> 2][u->dest & 3] = x; }
        } else if ((u->mask >> c) & 1) {
            reg[u->dest & 15][c] = x;
        }
    }
}

/* A temporary, or a uniform at a computed index: the loads not done at decode. */
static void utgard_pp_load(UtgardPP *p, const UtgardPPInstr *in, float reg[16][4])
{
    unsigned count = 1u << in->uniform.alignment;
    int index = in->uniform.index;

    if (in->uniform.offset) {
        index += utgard_pp_int(reg[in->uniform.offset_reg >> 2][in->uniform.offset_reg & 3]);
    }
    if (!in->uniform.temporary) {
        utgard_pp_uniform(p, index, in->uniform.alignment, reg[15]);
        return;
    }
    memset(reg[15], 0, sizeof(reg[15]));
    if (index >= 0 && (unsigned)index * count + count <= UTGARD_PP_TEMPS * 4) {
        memcpy(reg[15], &p->temp[(unsigned)index * count], count * sizeof(float));
    } else {
        p->unsupported = "fragment temporary address";
    }
}

static void utgard_pp_store(UtgardPP *p, const UtgardPPInstr *in, float reg[16][4])
{
    unsigned count = 1u << in->store.alignment, source = in->store.source;
    int index = in->store.index;

    if (in->store.offset) {
        index += utgard_pp_int(reg[in->store.offset_reg >> 2][in->store.offset_reg & 3]);
    }
    if (index < 0 || (unsigned)index * count + count > UTGARD_PP_TEMPS * 4) {
        p->unsupported = "fragment temporary address";
        return;
    }
    for (unsigned c = 0; c < count; c++) {
        p->temp[(unsigned)index * count + c] = reg[source >> 2][count == 1 ? source & 3 : c];
    }
}

/*
 * One fragment: false when the shader drops it. Registers 0..5 are the
 * shader's; 12 and 13 hold the instruction's constants, 14 the last texel
 * and 15 the last uniform or temporary loaded. The units of an instruction
 * run in field order, each seeing what the ones before it wrote.
 */
static bool utgard_pp_fragment(UtgardPP *p, float (*vary)[UTGARD_PP_VARYINGS + 1][4],
                               const uint8_t *dst, float *out)
{
    float reg[16][4] = { { 0 } }, coord[4] = { 0 };
    unsigned pc = 0;

    if (p->temporaries) { memset(p->temp, 0, sizeof(p->temp)); }
    for (unsigned steps = 0; pc < p->ninstr; steps++) {
        const UtgardPPInstr *in = &p->prog[pc++];
        float mul[2][4] = { { 0 } }, a[4] = { 0 }, b[4] = { 0 }, r[4] = { 0 };

        if (steps == UTGARD_PP_STEPS) {
            p->unsupported = "fragment shader over the instruction limit";
            return false;
        }
        if (!utgard_pp_spend(p, 1)) { return false; }
        if (in->fields & 0x400) { memcpy(reg[12], in->constant[0], sizeof(reg[12])); }
        if (in->fields & 0x800) { memcpy(reg[13], in->constant[1], sizeof(reg[13])); }
        if (in->fields & 0x001) {
            memset(coord, 0, sizeof(coord));
            if (in->varying.source == 1) {
                utgard_pp_operand(reg, &in->varying.reg, 4, coord);
            } else {
                memcpy(coord, &(*vary)[in->varying.slot][in->varying.comp],
                       in->varying.count * sizeof(float));
            }
            if (in->varying.perspective >= 2) {     /* divide by z or by w */
                float q = coord[in->varying.perspective];

                coord[0] /= q; coord[1] /= q;
            }
            for (unsigned c = 0; c < 4 && in->varying.dest != 15; c++) {    /* 15: sampler only */
                if ((in->varying.mask >> c) & 1) { reg[in->varying.dest][c] = coord[c]; }
            }
        }
        if (in->fields & 0x002) { utgard_pp_sample(p, &p->tex[in->sampler], coord, reg[14]); }
        if (in->fields & 0x004) {
            if (in->uniform.temporary || in->uniform.offset) {
                utgard_pp_load(p, in, reg);
            } else {
                memcpy(reg[15], in->uniform.value, sizeof(reg[15]));
            }
        }
        for (unsigned k = 0; k < 4; k++) {      /* vec4 multiply, float multiply, vec4 add, float add */
            const UtgardPPUnit *u = &in->unit[k];
            unsigned n = k & 1 ? 1 : 4;
            float *res = k < 2 ? mul[k] : r;

            if (!((in->fields >> (3 + k)) & 1)) { continue; }
            if (u->mul_in) { memcpy(a, mul[k - 2], sizeof(a)); }
            else { utgard_pp_operand(reg, &u->arg[0], n, a); }
            if (u->op != 31) { utgard_pp_operand(reg, &u->arg[1], n, b); }      /* 31: move */
            if (k < 2) { utgard_pp_mul(u->op, n, a, b, res); }
            else { utgard_pp_acc(u->op, n, a, b, mul[1][0], res); }
            utgard_pp_result(reg, u, n, res);
        }
        if (in->fields & 0x080) {       /* combine: ppir_codegen_combine_scalar_op */
            const UtgardPPUnit *u = &in->unit[4];
            float x;

            utgard_pp_operand(reg, &u->arg[0], 1, a);
            x = a[0];
            if (u->vector && u->arg1) {         /* scalar times vector */
                utgard_pp_operand(reg, &u->arg[1], 4, b);
                for (unsigned c = 0; c < 4; c++) { r[c] = x * b[c]; }
            } else {
                switch (u->op) {
                case 0: x = 1.0f / x; break;
                case 2: x = sqrtf(x); break;
                case 3: x = 1.0f / sqrtf(x); break;
                case 4: x = exp2f(x); break;
                case 5: x = log2f(x); break;
                case 6: x = sinf(x * 6.2831853f); break;    /* the angle is in turns */
                case 7: x = cosf(x * 6.2831853f); break;
                default: break;                             /* 1: move */
                }
                r[0] = r[1] = r[2] = r[3] = x;
            }
            utgard_pp_result(reg, u, u->vector ? 4 : 1, r);
        }
        if (in->fields & 0x100) {
            if (in->store.fb_read) {
                for (unsigned c = 0; c < 4; c++) { reg[in->store.dest][c] = dst[c] / 255.0f; }
            } else {
                utgard_pp_store(p, in, reg);
            }
        }
        if (in->fields & 0x200) {
            float x = reg[in->branch.arg[0] >> 2][in->branch.arg[0] & 3];
            float y = reg[in->branch.arg[1] >> 2][in->branch.arg[1] & 3];

            if (in->branch.cond == 7 || ((in->branch.cond & 1) && x < y) ||
                ((in->branch.cond & 2) && x == y) || ((in->branch.cond & 4) && x > y)) {
                if (in->branch.kind & 2) { return false; }
                if ((in->branch.kind & 1) || in->branch.target < 0) { break; }
                pc = in->branch.target;
                continue;
            }
        }
        if (in->stop) { break; }
    }
    memcpy(out, reg[p->color_reg], 4 * sizeof(float));
    return true;
}

/* Blend factor: bits 0..2 source, destination, constant, zero, saturate; 8 inverts; 16 takes alpha. */
static void utgard_pp_factor(unsigned code, const float *s, const float *d, const float *k,
                             float *out)
{
    const float *from = (code & 7) == 0 ? s : (code & 7) == 1 ? d : k;

    for (unsigned c = 0; c < 4; c++) {
        float x = (code & 7) == 3 ? 0.0f :
                  (code & 7) == 4 ? (c < 3 ? fminf(s[3], 1.0f - d[3]) : 1.0f) :
                  from[code & 0x10 ? 3 : c];

        out[c] = code & 8 ? 1.0f - x : x;
    }
}

/* Blend the shader's colour into the pixel: lima_calculate_alpha_blend. */
static void utgard_pp_write(UtgardPP *p, uint8_t *dst, const float *color)
{
    float s[4], d[4], f[4][4];

    for (unsigned c = 0; c < 4; c++) {
        s[c] = fminf(fmaxf(color[c], 0.0f), 1.0f);
        d[c] = dst[c] / 255.0f;
    }
    if (!p->opaque) {
        for (unsigned i = 0; i < 4; i++) { utgard_pp_factor(p->factor[i], s, d, p->constant, f[i]); }
        for (unsigned c = 0; c < 4; c++) {
            unsigned alpha = c == 3, func = p->func[alpha];
            float x = s[c] * f[alpha * 2][c], y = d[c] * f[alpha * 2 + 1][c];

            x = func == 2 ? x + y : func == 0 ? x - y : func == 1 ? y - x :
                func == 4 ? fminf(s[c], d[c]) : fmaxf(s[c], d[c]);
            s[c] = fminf(fmaxf(x, 0.0f), 1.0f);
        }
    }
    for (unsigned c = 0; c < 4; c++) {
        if ((p->mask >> c) & 1) { dst[c] = (uint8_t)(s[c] * 255.0f + 0.5f); }
    }
}

/*
 * Rasterise one triangle into the named tiles: pixel centres, top-left rule,
 * vertices snapped to 1/16 pixel. gl_Position holds x, y, z and 1/w in
 * window space, row 0 being the first row in memory.
 */
static void utgard_pp_triangle(UtgardPP *p, const UtgardVertex *v)
{
    float vary[UTGARD_PP_VARYINGS + 1][4] = { { 0 } }, color[4];
    unsigned o[3] = { 0, 1, 2 };
    int64_t x[3], y[3], dx[3], dy[3], area, lo[2], hi[2];
    int bias[3], x0, x1, y0, y1;
    bool perspective = v[0].pos[3] != v[1].pos[3] || v[1].pos[3] != v[2].pos[3];
    double inverse;

    for (unsigned i = 0; i < 3; i++) {
        x[i] = utgard_pp_snap(v[i].pos[0]);
        y[i] = utgard_pp_snap(v[i].pos[1]);
    }
    area = (x[1] - x[0]) * (y[2] - y[0]) - (x[2] - x[0]) * (y[1] - y[0]);
    if (!area) { return; }
    if (area < 0) { o[1] = 2; o[2] = 1; area = -area; }
    inverse = 1.0 / (double)area;
    for (unsigned i = 0; i < 3; i++) {      /* edge i faces vertex o[i]; inside is positive */
        unsigned from = o[(i + 1) % 3], to = o[(i + 2) % 3];

        dx[i] = x[to] - x[from]; dy[i] = y[to] - y[from];
        bias[i] = dy[i] < 0 || (!dy[i] && dx[i] > 0) ? 0 : -1;  /* a pixel on a top or left edge is in */
    }
    lo[0] = hi[0] = x[0]; lo[1] = hi[1] = y[0];
    for (unsigned i = 1; i < 3; i++) {
        if (x[i] < lo[0]) { lo[0] = x[i]; }
        if (x[i] > hi[0]) { hi[0] = x[i]; }
        if (y[i] < lo[1]) { lo[1] = y[i]; }
        if (y[i] > hi[1]) { hi[1] = y[i]; }
    }
    /* pixels whose centre lies in the bounding box, cut to the viewport, scissor and frame */
    lo[0] = (lo[0] + 7) >> 4; hi[0] = ((hi[0] - 8) >> 4) + 1;
    lo[1] = (lo[1] + 7) >> 4; hi[1] = ((hi[1] - 8) >> 4) + 1;
    x0 = lo[0] > p->clip[0] ? lo[0] : p->clip[0];
    x1 = hi[0] < p->clip[1] ? hi[0] : p->clip[1];
    y0 = lo[1] > p->clip[2] ? lo[1] : p->clip[2];
    y1 = hi[1] < p->clip[3] ? hi[1] : p->clip[3];
    if (x0 >= x1) { return; }

    for (int py = y0; py < y1 && !p->m.fault; py++) {
        int64_t w[3];
        bool inside = false;

        if (!utgard_pp_spend(p, x1 - x0)) { return; }       /* scanning a row is work too */
        for (unsigned i = 0; i < 3; i++) {
            unsigned from = o[(i + 1) % 3];

            w[i] = dx[i] * (py * 16 + 8 - y[from]) - dy[i] * (x0 * 16 + 8 - x[from]);
        }
        for (int px = x0; px < x1; px++, w[0] -= dy[0] * 16, w[1] -= dy[1] * 16, w[2] -= dy[2] * 16) {
            uint8_t *dst = p->color + ((size_t)py * p->width + px) * 4;
            float l[3], sum;

            if (((w[0] + bias[0]) | (w[1] + bias[1]) | (w[2] + bias[2])) < 0) {
                if (inside) { break; }      /* past the far edge of this row */
                continue;
            }
            inside = true;
            if (!utgard_pp_tile(p->tiles, px >> 4, py >> 4)) { continue; }
            for (unsigned i = 0; i < 3; i++) {
                l[i] = (float)((double)w[i] * inverse);
                if (perspective) { l[i] *= v[o[i]].pos[3]; }
            }
            sum = l[0] + l[1] + l[2];
            for (unsigned k = 0; k < p->nvary; k++) {
                for (unsigned c = 0; c < p->vary[k].comps; c++) {
                    vary[k][c] = (l[0] * v[o[0]].vary[k][c] + l[1] * v[o[1]].vary[k][c] +
                                  l[2] * v[o[2]].vary[k][c]) / sum;
                }
            }
            if (utgard_pp_fragment(p, &vary, dst, color)) {
                utgard_pp_write(p, dst, color);
                p->fragments++;
            }
            if (!p->budget) { return; }
        }
    }
}

/* gl_Position of the draw's i-th vertex, and which record of the vertex arrays that is. */
static bool utgard_pp_position(UtgardMem *m, const UtgardDraw *d, uint32_t i, float *pos, uint32_t *slot)
{
    uint8_t raw[16];

    *slot = i;
    if (d->indexed) {
        unsigned size = d->setup & 0x400 ? 2 : 1;       /* PRIMITIVE_SETUP: index size << 9 */

        if (!utgard_rw(m, d->indices + i * size, raw, size, false)) { return false; }
        *slot = (raw[0] | (size == 2 ? raw[1] << 8 : 0)) - d->start;
    }
    if (!utgard_rw(m, d->positions + *slot * 16, raw, 16, false)) { return false; }
    for (unsigned c = 0; c < 4; c++) { pos[c] = utgard_f32(raw + c * 4); }
    return true;
}

/*
 * The first pixel row and the one after the last that a triangle with these
 * corners can touch, as utgard_pp_triangle finds them; `lo` above `hi` when
 * there is no corner.
 */
static void utgard_pp_rows(int64_t lo, int64_t hi, int *rows)
{
    rows[0] = lo > hi ? INT_MAX : (int)((lo + 7) >> 4);
    rows[1] = lo > hi ? INT_MIN : (int)(((hi - 8) >> 4) + 1);
}

/* Whether the triangle, or with `rectangle` the two of mode 15, has no row in the clip. */
static bool utgard_pp_outside(const UtgardPP *p, const UtgardVertex *v, bool rectangle)
{
    int64_t lo = INT64_MAX, hi = INT64_MIN;
    int rows[2];

    for (unsigned i = 0; i < 3u + rectangle; i++) {
        int64_t y = utgard_pp_snap(i < 3 ? v[i].pos[1] : v[0].pos[1] + v[2].pos[1] - v[1].pos[1]);

        if (y < lo) { lo = y; }
        if (y > hi) { hi = y; }
    }
    utgard_pp_rows(lo, hi, rows);
    return rows[0] >= p->clip[3] || rows[1] <= p->clip[2];
}

/* The varyings of the vertex in record `slot`. */
static bool utgard_pp_varyings(UtgardPP *p, uint32_t slot, UtgardVertex *v)
{
    uint8_t raw[0x1f * 8 + 16] = { 0 };

    memset(v->vary, 0, sizeof(v->vary));
    if (!p->nvary) { return true; }
    if (!utgard_rw(&p->m, p->varyings + slot * p->stride, raw, p->stride, false)) { return false; }
    for (unsigned k = 0; k < p->nvary; k++) {
        for (unsigned c = 0; c < p->vary[k].comps; c++) {
            const uint8_t *b = raw + p->vary[k].offset + c * (p->vary[k].half ? 2 : 4);

            v->vary[k][c] = p->vary[k].half ? utgard_f16(b[0] | b[1] << 8) : utgard_f32(b);
        }
    }
    return true;
}

/* One draw: its render state (struct lima_render_state), then its triangles. */
static void utgard_pp_draw(UtgardPP *p, const UtgardDraw *d)
{
    const int *span = p->span ? p->span[d - p->frame->draws] : NULL;
    uint8_t raw[64];
    uint32_t rsw[16], blend, nsamplers, off = 0;
    float left, right, top, bottom;

    if (d->mode != 15 && (d->mode < 4 || d->mode > 6)) {
        p->unsupported = d->mode < 4 ? "line or point primitive" : "primitive mode";
        return;
    }
    if (!utgard_rw(&p->m, d->rsw, raw, sizeof(raw), false)) { return; }
    for (unsigned i = 0; i < 16; i++) { rsw[i] = utgard_u32(raw + i * 4); }
    if ((rsw[3] & 0xf) != 0xe) { p->unsupported = "depth test"; }           /* not "always, no write" */
    if ((rsw[5] & 0xfff) != 7 || (rsw[6] & 0xfff) != 7) { p->unsupported = "stencil test"; }
    if ((rsw[8] & 7) != 7) { p->unsupported = "alpha test"; }
    if (d->setup & 0x60000) { p->unsupported = "face culling"; }

    left = fminf(d->viewport[0], d->viewport[1]); right = fmaxf(d->viewport[0], d->viewport[1]);
    top = fminf(d->viewport[2], d->viewport[3]); bottom = fmaxf(d->viewport[2], d->viewport[3]);
    p->clip[0] = utgard_pp_int(ceilf(left - 0.5f)); p->clip[1] = utgard_pp_int(ceilf(right - 0.5f));
    p->clip[2] = utgard_pp_int(ceilf(top - 0.5f)); p->clip[3] = utgard_pp_int(ceilf(bottom - 0.5f));
    if (d->scissor[1]) {                /* PLBU_CMD_SCISSORS, last row and column inclusive */
        int s[4] = { d->scissor[0] >> 30 | (d->scissor[1] & 0x1fff) << 2,
                     ((d->scissor[1] >> 13) & 0x7fff) + 1,
                     d->scissor[0] & 0x7fff, ((d->scissor[0] >> 15) & 0x7fff) + 1 };

        for (unsigned i = 0; i < 4; i++) {
            if (i & 1 ? s[i] < p->clip[i] : s[i] > p->clip[i]) { p->clip[i] = s[i]; }
        }
    }
    if (p->clip[0] < 0) { p->clip[0] = 0; }
    if (p->clip[1] > (int)p->width) { p->clip[1] = p->width; }
    if (p->clip[2] < p->rows[0]) { p->clip[2] = p->rows[0]; }
    if (p->clip[3] > p->rows[1]) { p->clip[3] = p->rows[1]; }
    /* A draw that misses this part's rows: the lead part alone goes on, to report on it. */
    if (!p->lead && (p->clip[0] >= p->clip[1] || p->clip[2] >= p->clip[3] ||
                     (span && (span[0] >= p->clip[3] || span[1] <= p->clip[2])))) {
        return;
    }

    /*
     * Varyings: a record per vertex, a type per vec4 slot (0 floats, 2 half
     * floats; +1 when only two components are stored). ponytail: slots are
     * laid out as Lima does it, 16 bytes a float slot and 8 a half float one;
     * the vendor compiler's packing of several short slots is unverified.
     */
    p->varyings = rsw[15] & ~0xfu;
    p->stride = (rsw[13] & 0x1f) * 8;
    for (p->nvary = 0; p->nvary < UTGARD_PP_VARYINGS; p->nvary++) {
        unsigned k = p->nvary;
        unsigned type = k < 10 ? (rsw[10] >> (k * 3)) & 7 :
                        k == 10 ? rsw[10] >> 30 | (rsw[15] & 1) << 2 : (rsw[15] >> 1) & 7;

        if (!(type & 2)) { off = (off + 15) & ~15u; }
        if (off >= p->stride) { break; }
        if (type > 3) {
            p->unsupported = "varying type";
            break;
        }
        p->vary[k].offset = off;
        p->vary[k].comps = type & 1 ? 2 : 4;
        p->vary[k].half = type & 2;
        off += type & 2 ? 8 : 16;
    }

    p->uniforms = 0;
    if (rsw[11] & ~0xfu) {              /* a pointer to the half float array */
        if (!utgard_rw(&p->m, rsw[11] & ~0xfu, raw, 4, false)) { return; }
        p->uniforms = utgard_u32(raw);
    }
    nsamplers = rsw[13] & 0x20 ? rsw[13] >> 14 : 0;
    if (nsamplers > UTGARD_PP_TEXTURES) { nsamplers = UTGARD_PP_TEXTURES; }
    memset(p->tex, 0, sizeof(p->tex));
    if (!utgard_rw(&p->m, rsw[12], raw, nsamplers * 4, false)) { return; }
    for (unsigned i = 0; i < nsamplers; i++) {
        utgard_pp_texture(p, utgard_u32(raw + i * 4), &p->tex[i]);
    }
    if (p->m.fault || !(rsw[9] & 0x1f) || !utgard_pp_shader(p, rsw[9] & ~0x1fu)) { return; }
    p->color_reg = rsw[8] >> 28;

    blend = rsw[2];
    p->func[0] = blend & 7; p->func[1] = (blend >> 3) & 7;
    p->factor[0] = (blend >> 6) & 0x1f; p->factor[1] = (blend >> 11) & 0x1f;
    p->factor[2] = (blend >> 16) & 0xf; p->factor[3] = (blend >> 20) & 0xf;
    p->mask = blend >> 28;
    p->opaque = (blend & 0x00ffffff) == 0x3b1ad2;    /* add, one, zero */
    p->constant[0] = (rsw[1] & 0xff) / 255.0f; p->constant[1] = ((rsw[0] >> 16) & 0xff) / 255.0f;
    p->constant[2] = (rsw[0] & 0xff) / 255.0f; p->constant[3] = ((rsw[1] >> 16) & 0xff) / 255.0f;
    for (unsigned i = 0; i < 4; i++) {
        if ((p->factor[i] & 7) > 4) { p->unsupported = "blend factor"; }
    }
    for (unsigned i = 0; i < 2; i++) {
        if (p->func[i] == 3 || p->func[i] > 5) { p->unsupported = "blend equation"; }
    }

    for (uint32_t t = 0; ; t++) {
        bool list = d->mode == 4 || d->mode == 15;
        uint32_t index[3] = { list ? t * 3 : d->mode == 5 ? t : 0, list ? t * 3 + 1 : t + 1,
                              list ? t * 3 + 2 : t + 2 };
        UtgardVertex v[3];
        uint32_t slot[3];

        if (index[2] >= d->count) { return; }
        if (!utgard_pp_spend(p, 64)) { return; }
        for (unsigned i = 0; i < 3; i++) {
            if (!utgard_pp_position(&p->m, d, index[i], v[i].pos, &slot[i])) { return; }
        }
        /* In another part's rows: the lead part alone still reads its varyings. */
        if (!p->lead && utgard_pp_outside(p, v, d->mode == 15)) { continue; }
        for (unsigned i = 0; i < 3; i++) {
            if (!utgard_pp_varyings(p, slot[i], &v[i])) { return; }
        }
        utgard_pp_triangle(p, v);
        if (p->m.fault || !p->budget) { return; }
        /*
         * Mode 15 is a rectangle from three corners, the fourth being
         * v0 + v2 - v1: what drivers draw to clear a frame or to load the
         * target's old content into it (Lima: lima_pack_reload_plbu_cmd).
         */
        if (d->mode == 15) {
            for (unsigned c = 0; c < 4; c++) {
                v[1].pos[c] = v[0].pos[c] + v[2].pos[c] - v[1].pos[c];
                for (unsigned k = 0; k < p->nvary; k++) {
                    v[1].vary[k][c] = v[0].vary[k][c] + v[2].vary[k][c] - v[1].vary[k][c];
                }
            }
            utgard_pp_triangle(p, v);
        }
    }
}

/* The frame a render list belongs to: the one whose polygon list blocks it calls. */
static UtgardFrame *utgard_pp_frame(UtgardExec *e, uint32_t block)
{
    UtgardFrame *best = NULL;

    for (unsigned i = 0; i < UTGARD_FRAMES; i++) {
        UtgardFrame *f = &e->frames[i];

        /* One not rendered yet first, then the latest: the second core's half of a frame. */
        if (f->valid && f->dte == e->m.dte && block >= f->block_min && block <= f->block_max &&
            (!best || (best->rendered && !f->rendered) ||
             (best->rendered == f->rendered && (int32_t)(f->stamp - best->stamp) > 0))) {
            best = f;
        }
    }
    return best;
}

/*
 * Write-back unit: struct lima_pp_wb_reg. Only 8 bit colour, in rows or in
 * 16x16 blocks. Flag 2 keeps a unit inside the frame's bounding box (frame
 * registers 10 and 11: left << 16 | right, bottom; inclusive), which is how
 * the vendor driver stops the last tiles from reaching past a target whose
 * height is not a multiple of 16.
 */
static void utgard_pp_write_back(UtgardExec *e, const uint32_t *wb, const uint32_t *regs)
{
    bool blocks = wb[4] == 2, swap = wb[6] & 4, box = wb[6] & 2;
    uint32_t left = regs[10] >> 16, right = regs[10] & 0xffff, bottom = regs[11] & 0xffff;
    uint32_t across = e->pp.width / 16;

    if (!wb[0]) { return; }
    if (wb[0] != 2 || wb[2] != 3 || wb[3] || (wb[4] != 0 && wb[4] != 2)) {
        e->unsupported = "write-back unit (type, format, layout or downsampling)";
        return;
    }
    for (uint32_t ty = 0; ty < e->pp.height / 16; ty++) {
        for (uint32_t tx = 0, end; tx < across; tx = end) {
            uint8_t *out = e->scratch;

            end = tx + 1;
            if (!utgard_pp_tile(e->pp.tiles, tx, ty)) { continue; }
            if (blocks) {
                for (unsigned i = 0; i < 256; i++) {
                    unsigned px = i & 15, py = i >> 4;
                    const uint8_t *in = e->pp.color +
                                        ((size_t)(ty * 16 + py) * e->pp.width + tx * 16 + px) * 4;
                    uint8_t *to = out + (utgard_spread[px ^ py] + utgard_spread[py] * 2) * 4;

                    /* memory order B G R A, or R G B A with the swap flag */
                    to[0] = in[swap ? 0 : 2]; to[1] = in[1]; to[2] = in[swap ? 2 : 0]; to[3] = in[3];
                }
                /* ponytail: block layout as textures have it; no captured job writes one yet */
                if (!utgard_rw(&e->m, wb[1] + (ty * wb[5] + tx) * 1024, out, 1024, true)) { return; }
                continue;
            }
            while (end < across && utgard_pp_tile(e->pp.tiles, end, ty)) { end++; }
            for (unsigned py = 0; py < 16; py++) {      /* the rows of a run of tiles, each in one piece */
                uint32_t y = ty * 16 + py, x0 = tx * 16, x1 = end * 16;
                uint8_t *in;

                if (box) {
                    if (x0 < left) { x0 = left; }
                    if (x1 > right + 1) { x1 = right + 1; }
                    if (y > bottom || x0 >= x1) { break; }
                }
                in = e->pp.color + ((size_t)y * e->pp.width + x0) * 4;
                for (uint32_t i = 0; i < (x1 - x0) * 4 && !swap; i += 4) {
                    out[i] = in[i + 2]; out[i + 1] = in[i + 1]; out[i + 2] = in[i]; out[i + 3] = in[i + 3];
                }
                if (!utgard_rw(&e->m, wb[1] + y * wb[5] * 8 + x0 * 4, swap ? in : out, (x1 - x0) * 4, true)) {
                    return;
                }
            }
        }
    }
}

/*
 * The rows each draw of the frame can touch, so that a part leaves out the
 * draws of other parts without setting them up. A draw whose vertices cannot
 * be read here counts as touching every row.
 */
static void utgard_pp_spans(UtgardExec *e, const UtgardFrame *frame)
{
    UtgardMem m = e->m;                 /* a fault here is not the job's */
    uint32_t left = UTGARD_PP_SPAN;

    for (uint32_t i = 0; i < frame->ndraws; i++) {
        const UtgardDraw *d = &frame->draws[i];
        int64_t lo = INT64_MAX, hi = INT64_MIN;
        bool known = d->count <= left;
        float pos[3][4];
        uint32_t slot;

        for (uint32_t n = 0; known && n < d->count; n++) {
            bool corner = d->mode == 15 && n % 3 == 2;      /* the fourth one: v0 + v2 - v1 */

            known = utgard_pp_position(&m, d, n, pos[n % 3], &slot);
            for (unsigned k = 0; known && k < 1u + corner; k++) {
                int64_t y = utgard_pp_snap(k ? pos[0][1] + pos[2][1] - pos[1][1] : pos[n % 3][1]);

                if (y < lo) { lo = y; }
                if (y > hi) { hi = y; }
            }
        }
        if (known) {
            left -= d->count;
            utgard_pp_rows(lo, hi, e->pp.span[i]);
        } else {
            e->pp.span[i][0] = INT_MIN; e->pp.span[i][1] = INT_MAX;
            m.fault = false;
        }
    }
}

/* One part of a job: its tiles cleared, then the frame's draws in their order. */
static void utgard_pp_part(void *arg, unsigned k)
{
    UtgardPP *p = &((UtgardExec *)arg)->pp.part[k];

    /* A frame starts from the clear colour; a driver that wants the old picture draws it. */
    for (uint32_t ty = p->rows[0] / 16; ty < (uint32_t)p->rows[1] / 16; ty++) {
        for (uint32_t tx = 0; tx < p->width / 16; tx++) {
            if (!utgard_pp_tile(p->tiles, tx, ty)) { continue; }
            for (unsigned i = 0; i < 256; i++) {
                memcpy(p->color + ((size_t)(ty * 16 + (i >> 4)) * p->width + tx * 16 + (i & 15)) * 4,
                       p->fill, 4);
            }
        }
    }
    for (uint32_t i = 0; i < p->frame->ndraws && !p->m.fault && p->budget; i++) {
        utgard_pp_draw(p, &p->frame->draws[i]);
    }
}

/*
 * `regs`: the core's frame registers (struct lima_pp_frame_reg), write-back
 * units from word 64. The picture does not depend on how many parts draw it.
 */
static void utgard_pp_job(UtgardExec *e, uint32_t dte, const uint32_t *regs)
{
    UtgardFrame *frame = NULL;
    uint32_t va = regs[0], width = 0, height = 0, named = 0, taken = 0;
    uint16_t count[256] = { 0 };        /* tiles named in each row of tiles */
    unsigned nparts = e->parallel && e->parts > 1 ? e->parts : 1;
    uint8_t raw[8];
    bool called = false, noted = false;
    size_t size;

    e->m.dte = dte;
    e->m.fault = false;
    e->unsupported = NULL;
    e->budget = UTGARD_PP_BUDGET;
    memset(e->m.tlb, 0, sizeof(e->m.tlb));
    memset(e->pp.tiles, 0, sizeof(e->pp.tiles));

    /* Render list: "tile x, y" then "call its polygon list", for each tile; then "end". */
    for (uint32_t n = 0; n < UTGARD_LIST_WORDS / 2; n++, va += 8) {
        uint32_t a, b, tx, ty;

        if (!utgard_rw(&e->m, va, raw, 8, false)) { return; }
        a = utgard_u32(raw); b = utgard_u32(raw + 4);
        if (b >> 24 == 0xbc) { break; }
        if (b >> 24 == 0xb8) {
            tx = b & 0xff; ty = (b >> 8) & 0xff;
            if (!utgard_pp_tile(e->pp.tiles, tx, ty)) { count[ty]++; named++; }
            e->pp.tiles[ty * 32 + (tx >> 3)] |= 1u << (tx & 7);
            if ((tx + 1) * 16 > width) { width = (tx + 1) * 16; }
            if ((ty + 1) * 16 > height) { height = (ty + 1) * 16; }
        } else if (b >> 24 == 0xb0 && !called) {
            called = true;
            frame = utgard_pp_frame(e, (a & ~0xe0000003u) << 3);
        }
    }
    if (!width) { return; }
    if (!frame) {
        e->unsupported = "fragment job without a recorded frame";
        return;
    }
    size = (size_t)width * height * 4;
    if (size > e->pp.color_size) {      /* at most 4096 x 4096 pixels: tile numbers have 8 bits */
        uint8_t *grown = realloc(e->pp.color, size);

        if (!grown) {
            e->unsupported = "no memory for the colour buffer";
            return;
        }
        memset(grown, 0, size);
        e->pp.color = grown;
        e->pp.color_size = size;
    }
    if (nparts > height / 16) { nparts = height / 16; }
    if (nparts > e->pp.nparts) {
        UtgardPP *grown = realloc(e->pp.part, nparts * sizeof(*grown));

        if (grown) {
            e->pp.part = grown;
            e->pp.nparts = nparts;
        } else if (e->pp.nparts) {
            nparts = e->pp.nparts;      /* fewer parts, the same picture */
        } else {
            e->unsupported = "no memory for the rasteriser";
            return;
        }
    }
    e->pp.width = width; e->pp.height = height;
    frame->rendered = true;
    frame->stamp = ++e->stamp;
    if (frame->dropped) { e->unsupported = "frame over the draw limit"; }

    if (nparts > 1) { utgard_pp_spans(e, frame); }
    /* Bands of whole rows of tiles, each with about as many named tiles as the others. */
    for (unsigned k = 0, ty = 0; k < nparts; k++) {
        UtgardPP *p = &e->pp.part[k];

        p->m = e->m;
        p->unsupported = NULL;
        memset(p->seen, 0, sizeof(p->seen));
        p->fragments = 0;
        p->budget = UTGARD_PP_BUDGET;       /* each part its own: none can outlast a job of one part */
        p->frame = frame;
        p->tiles = e->pp.tiles;
        p->width = width; p->height = height;
        p->color = e->pp.color;
        for (unsigned c = 0; c < 4; c++) { p->fill[c] = regs[6] >> (c * 8); }   /* red in the low byte */
        p->lead = !k;
        p->span = nparts > 1 ? e->pp.span : NULL;
        for (unsigned i = 0; i < UTGARD_PP_PAGES; i++) { p->cache[i].page = 0; }
        p->rows[0] = ty * 16;
        while (ty < height / 16 && (k == nparts - 1 || taken * nparts < named * (k + 1))) {
            taken += count[ty++];
        }
        p->rows[1] = ty * 16;
    }
    if (nparts > 1) {
        e->parallel(e->m.opaque, utgard_pp_part, e, nparts);
    } else {
        utgard_pp_part(e, 0);
    }
    for (unsigned k = 0; k < nparts; k++) {
        const UtgardPP *p = &e->pp.part[k];

        e->fragments += p->fragments;
        for (unsigned i = 0; i < 3; i++) { e->pp_seen[i] |= p->seen[i]; }
        if (p->budget < e->budget) { e->budget = p->budget; }
        /* The first part with something to say: the lead one knows of every draw's set-up. */
        if (p->unsupported && !noted) {
            e->unsupported = p->unsupported;
            noted = true;
        }
        if (p->m.fault && !e->m.fault) {
            e->m.fault = true;
            e->m.fault_va = p->m.fault_va;
        }
    }
    if (!e->budget && !e->unsupported) { e->unsupported = "fragment job over the work budget"; }
    for (unsigned k = 1; k <= 3 && !e->m.fault; k++) { utgard_pp_write_back(e, regs + 64 * k, regs); }
}

#endif
