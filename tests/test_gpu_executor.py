"""Compile and execute the production GPU interpreter against checked sparse RAM."""
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class GPUExecutorTests(unittest.TestCase):
    def test_real_executor_pixels_translation_faults_and_chains(self):
        source = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include "gen5w-gpu-exec.h"
#define PA 0x1a0000000ULL
#define VA 0x100000000ULL
static uint8_t ram[0x810000];
static unsigned reads, writes;
static bool io(void *opaque, uint64_t pa, void *data, size_t size, bool write) {
    if (pa < PA || pa - PA > sizeof(ram) || size > sizeof(ram) - (pa - PA)) return false;
    if (write) { memcpy(ram + pa - PA, data, size); writes++; }
    else { memcpy(data, ram + pa - PA, size); reads++; }
    return true;
}
static void put64(uint8_t *p, uint64_t value) {
    gpu_put32(p, value); gpu_put32(p + 4, value >> 32);
}
static bool check(void *opaque, uint64_t pa, size_t size, bool write) {
    return pa >= PA && pa - PA <= sizeof(ram) && size <= sizeof(ram) - (pa - PA);
}
static GPUExec context(void) {
    GPUExec e = {0}; e.io = io; e.check = check; e.tt = PA; return e;
}
static uint8_t *at(uint64_t va) { return ram + 0x10000 + va - VA; }
static void fixture(void) {
    memset(ram, 0, sizeof(ram)); reads = writes = 0;
    put64(ram, (PA + 0x1000) | 3);
    put64(ram + 0x1000 + 4 * 8, (PA + 0x2000) | 3);
    for (unsigned i = 0; i < 4; i++) {
        put64(ram + 0x2000 + i * 8, (PA + 0x3000 + i * 0x1000) | 3);
        for (unsigned j = 0; j < 512; j++)
            put64(ram + 0x3000 + i * 0x1000 + j * 8,
                  (PA + 0x10000 + (i * 512 + j) * 4096) | 0x443);
    }
}
static void header(uint64_t va, unsigned type, unsigned index, uint64_t next) {
    memset(at(va), 0, 64);
    gpu_put32(at(va) + 16, 1 | type << 1 | index << 16);
    put64(at(va) + 24, next);
}
static void fragment(unsigned width, unsigned height, bool crc) {
    uint8_t *job = at(VA + 0x1000), *fb = at(VA + 0x2000), *rt;
    header(VA + 0x1000, 9, 1, 0);
    gpu_put32(job + 36, ((width - 1) / 16) | ((height - 1) / 16) << 16);
    put64(job + 40, (VA + 0x2000) | 1 | (crc ? 2 : 0));
    memset(fb, 0, 256);
    gpu_put32(fb + 32, (width - 1) | (height - 1) << 16);
    gpu_put32(fb + 40, (width - 1) | (height - 1) << 16);
    gpu_put32(fb + 44, 8 << 9);
    gpu_put32(fb + 48, (1u << 29) | (crc ? (1u << 31) | (1u << 21) : 0));
    if (crc) {
        put64(fb + 128, VA + 0x700000);
        gpu_put32(fb + 136, ((width + 15) / 16) * 8);
        put64(fb + 176, 0xc0123456789abcdeULL);
    }
    rt = fb + 128 + (crc ? 64 : 0);
    gpu_put32(rt, 1u << 26);
    gpu_put32(rt + 4, 1 | 19 << 3 | 2 << 8 | 0x688 << 16);
    put64(rt + 32, VA + 0x10000);
    gpu_put32(rt + 40, width * 4 + 16);
    for (unsigned i = 0; i < 4; i++) gpu_put32(rt + 48 + i * 4, 0x44332211);
}
static void linear_attribute_divisor_test(void) {
    fixture();
    GPUExec e = context();
    BIProgram p = {0};
    gpu_put32(p.state + 12, 1 | (1u << 16));
    put64(p.draw + 64, VA + 0x1000);
    put64(p.draw + 72, VA + 0x2000);
    put64(p.draw + 80, VA + 0x1000);
    put64(p.draw + 88, VA + 0x2000);
    gpu_put32(at(VA + 0x2000), (167u << 12) << 10);
    gpu_put32(at(VA + 0x1000) + 8, 4);
    gpu_put32(at(VA + 0x1000) + 12, 16);
    for (unsigned divisor = 0; divisor < 256; divisor++) {
        put64(at(VA + 0x1000), (VA + 0x4000) | 1 | (uint64_t)divisor << 56);
        for (unsigned output = 0; output < 2; output++) {
            uint64_t address; uint32_t format; unsigned extent;
            for (unsigned vertex = 0; vertex < 4; vertex++) {
                assert(bi_attribute(&e, &p, 0, vertex, 0, output,
                                    &address, &format, &extent));
                assert(address == VA + 0x4000 + vertex * 4 && extent == 4);
            }
            assert(!bi_attribute(&e, &p, 0, 4, 0, output, &address, &format, &extent));
            assert(!bi_attribute(&e, &p, 0, 0, 1, output, &address, &format, &extent));
        }
    }
    uint64_t address; uint32_t format; unsigned extent;
    for (unsigned type = 2; type < 64; type++) {
        put64(at(VA + 0x1000), (VA + 0x4000) | type);
        assert(!bi_attribute(&e, &p, 0, 0, 0, false, &address, &format, &extent));
    }
    assert(!writes);
}
static void media_vertex_instructions_test(void) {
    fixture();
    GPUExec e = context();
    uint8_t *shader = at(VA + 0x1000);
    /* Five-tuple clause with formats 0, 2, 5 and 6 and one split constant. */
    shader[0] = 0x29;
    shader[16] = 0x23;
    shader[32] = 0x8b;
    shader[48] = 0x56;
    gpu_put32(shader + 44, (0x1234u << 17) | 0x14);
    gpu_put32(shader + 56, 1u << 19);
    BIClause clause;
    assert(bi_decode_clause(&e, VA + 0x1000, &clause));
    assert(clause.count == 5 && clause.size == 64 && clause.constant_mask == 1);
    assert(clause.instrs[2].add_bits == 0x60014 && clause.instrs[4].add_bits == 0xc0000);
    assert(clause.constants[0] == 0x92340);
    shader[16] = 0x29;
    assert(!bi_decode_clause(&e, VA + 0x1000, &clause));

    BIValue sources[4] = {bi_value(bi_uint(1.5f)), bi_value((uint32_t)-2)};
    BIValue result;
    assert(bi_opcode(0x74c20, false) == BI_LDEXP);
    assert(bi_opcode(0x74c60, false) == BI_UNSUPPORTED);
    assert(bi_alu(BI_LDEXP, 0x74c20, false, sources, 0, &result));
    assert(result.valid && bi_float(result.u) == 0.375f);

    BIStore store;
    BIProgram program = {.stores = &store};
    assert(bi_store_converted(&program, VA, (1u << 24) | (199u << 12), &result, 1));
    assert(program.store_count == 1 && store.size == 2);
    assert(store.data[0] == 0 && store.data[1] == 0x36);
}
int main(void) {
    linear_attribute_divisor_test();
    media_vertex_instructions_test();
    /* Exhaust every finite binary16 encoding, including signed zero and
     * subnormals, before using these conversions for packed shader lanes. */
    for (unsigned h = 0; h < 65536; h++) {
        uint32_t f = bi_half_to_float(h);
        if ((h & 0x7c00) != 0x7c00 || !(h & 0x3ff)) {
            assert(bi_float_to_half(f) == h);
        } else {
            unsigned n = bi_float_to_half(f);
            assert((n & 0x7c00) == 0x7c00 && (n & 0x3ff));
            assert((n & 0x8000) == (h & 0x8000));
        }
    }
    /* Ties round to the even mantissa in both signs, with exponent carry. */
    assert(bi_float_to_half(bi_uint(1.00048828125f)) == 0x3c00);
    assert(bi_float_to_half(bi_uint(1.00146484375f)) == 0x3c02);
    assert(bi_float_to_half(bi_uint(-1.00048828125f)) == 0xbc00);
    assert(bi_float_to_half(bi_uint(65520.0f)) == 0x7c00);
    BIValue hs[4] = {bi_value(0x40003c00), bi_value(0x44004200),
                     bi_value(0x3c003c00), {0}}, ho;
    uint32_t hadd = 0xa0000 | (2u << 9) | (2u << 11);
    assert(bi_opcode(hadd, false) == BI_HADD);
    assert(bi_alu(BI_HADD, hadd, false, hs, 0, &ho));
    assert(ho.u == 0x46004400); /* (1,2) + (3,4) = (4,6) */
    uint32_t hfma = 0x400000 | (2u << 9) | (2u << 11) | (2u << 19);
    assert(bi_opcode(hfma, true) == BI_HFMA);
    assert(bi_alu(BI_HFMA, hfma, true, hs, 0, &ho));
    assert(ho.u == 0x48804400); /* (1,2) * (3,4) + (1,1) = (4,9) */
    assert(bi_opcode(hadd | (1u << 13), false) == BI_UNSUPPORTED);
    uint32_t h_fma_add = 0x6c0000 | (2u << 9) | (2u << 11) | (3u << 3);
    assert(bi_opcode(h_fma_add, true) == BI_HADD);
    assert(bi_alu(BI_HADD, h_fma_add, true, hs, 0, &ho));
    assert(ho.u == 0x46004400);
    assert(bi_alu(BI_HADD, h_fma_add | (3u << 15), true, hs, 0, &ho));
    assert(ho.u == 0x3c003c00);
    hs[0] = bi_value(0x7bff7bff); hs[1] = bi_value(0x7bff7bff);
    assert(bi_alu(BI_HADD, hadd, false, hs, 1u << 7, &ho));
    assert(ho.u == 0x7bff7bff); /* suppress overflow at half precision */
    uint32_t random = 0x12345678;
    for (unsigned iteration = 0; iteration < 10000; iteration++) {
        for (unsigned k = 0; k < 3; k++) {
            random = random * 1664525u + 1013904223u;
            uint16_t half = random;
            if ((half & 0x7c00) == 0x7c00) { half ^= 0x0400; }
            hs[k] = bi_value(half | (uint32_t)half << 16);
        }
        double x = bi_float(bi_half_to_float(hs[0].u));
        double y = bi_float(bi_half_to_float(hs[1].u));
        double z = bi_float(bi_half_to_float(hs[2].u));
        _Float16 expected = (_Float16)(x * y + z);
        uint16_t expected_bits; memcpy(&expected_bits, &expected, 2);
        assert(bi_alu(BI_HFMA, hfma, true, hs, 0, &ho));
        assert((ho.u & 65535) == expected_bits);
        assert((ho.u >> 16) == expected_bits);
    }

    GPUExec e;
    uint64_t head, pa;
    fixture();
    /* High physical tables and >4GiB GPU VAs, page-crossing data. */
    e = context();
    assert(gpu_translate(&e, VA + 0x1234, false, &pa) && pa == PA + 0x11234);
    unsigned before = reads;
    assert(gpu_translate(&e, VA + 0x1238, false, &pa) && reads == before);
    assert(!gpu_translate(&e, 1ULL << 33, false, &pa) && e.fault_status == 0x2e0 &&
           e.fault_type == GPU_FAULT_PAGE && !e.fault_extra);
    e = context();
    ram[0x3000 + 8] &= ~0x40; /* no read permission */
    assert(!gpu_translate(&e, VA + 0x1000, false, &pa) && e.fault_status == 0x2c8 &&
           e.fault_type == GPU_FAULT_PAGE && e.fault_va == VA + 0x1000 && !e.fault_extra);
    fixture();
    e = context(); ram[0x3000 + 8 + 1] &= ~4; /* missing access flag */
    assert(!gpu_translate(&e, VA + 0x1000, false, &pa) && e.fault_status == 0x2db &&
           e.fault_type == GPU_FAULT_PAGE && !e.fault_extra);
    fixture();
    /* A failed level-one table read is a bus error and retains both the GPU VA
     * and the exact physical transaction address, including its PTE offset. */
    e = context(); put64(ram, (PA + sizeof(ram)) | 3);
    assert(!gpu_translate(&e, VA + 0x1000, false, &pa) && e.fault_status == 0x2d1 &&
           e.fault_type == GPU_FAULT_BUS && e.fault_va == VA + 0x1000 &&
           e.fault_extra == PA + sizeof(ram) + 4 * 8);
    fixture();
    /* A mapped data page without physical backing is also a bus error, not a
     * translation fault; the secondary address is the translated data PA. */
    e = context(); put64(ram + 0x3000 + 8, (PA + sizeof(ram)) | 0x443);
    uint8_t data;
    assert(!gpu_memory(&e, VA + 0x1000, &data, 1, false) && e.fault_status == 0x2d0 &&
           e.fault_type == GPU_FAULT_BUS && e.fault_va == VA + 0x1000 &&
           e.fault_extra == PA + sizeof(ram));
    fixture();
    /* L2 block mapping and rejection of misaligned block addresses. */
    put64(ram + 0x2000, PA | 0x441);
    e = context(); assert(gpu_translate(&e, VA + 0x1234, false, &pa) && pa == PA + 0x1234);
    put64(ram + 0x2000, (PA + 4096) | 0x441);
    e = context(); assert(!gpu_translate(&e, VA, false, &pa));
    fixture();
    header(VA + 0x1ff0, 1, 1, VA + 0x3000); /* header crosses a page */
    header(VA + 0x3000, 1, 2, 0);
    gpu_put32(at(VA + 0x3000) + 20, 1);
    head = VA + 0x1ff0; e = context();
    assert(gpu_execute(&e, &head, 0) == 1 && !head);
    assert(gpu_u32(at(VA + 0x1ff0)) == 1 && gpu_u32(at(VA + 0x3000)) == 1);
    /* NULL must not fetch an absent payload on the following page. */
    header(VA + 0x4fe0, 1, 1, 0);
    put64(ram + 0x3000 + 5 * 8, 0);
    head = VA + 0x4fe0; e = context();
    assert(gpu_execute(&e, &head, 0) == 1 && !e.fault_status);
    header(VA + 0x1000, 1, 1, VA + 0x1000);
    head = VA + 0x1000; e = context(); assert(gpu_execute(&e, &head, 0) == 0x40);
    header(VA + 0x1000, 4, 1, 0);
    head = VA + 0x1000; e = context(); assert(gpu_execute(&e, &head, 0) == 0x40);
    assert(gpu_u32(at(head)) == 0x40); /* never forge compute success */
    header(VA + 0x1000, 1, 1, 0);
    head = VA + 0x1000; e = context(); assert(gpu_execute(&e, &head, 1u << 15) == 1);
    assert(!gpu_u32(at(VA + 0x1000))); /* DISABLE_DESCRIPTOR_WR_BK */
    fixture();
    for (unsigned type = 4; type <= 7; type++) {
        header(VA + 0x1000, 2, 1, 0);
        put64(at(VA + 0x1000) + 32, VA + 0x9000);
        gpu_put32(at(VA + 0x1000) + 40, type);
        put64(at(VA + 0x1000) + 48, 0x8877665544332211ULL);
        memset(at(VA + 0x9000), 0xaa, 16);
        head = VA + 0x1000; e = context();
        assert(gpu_execute(&e, &head, 0) == 1);
        unsigned n = 1u << (type - 4);
        for (unsigned i = 0; i < 16; i++)
            assert(at(VA + 0x9000)[i] == (i < n ? (uint8_t)(0x8877665544332211ULL >> (i * 8)) : 0xaa));
    }
    header(VA + 0x1000, 3, 1, 0);
    gpu_put32(at(VA + 0x1000) + 32, 0x03030007);
    gpu_put32(at(VA + 0x1000) + 36, 3);
    head = VA + 0x1000; e = context(); assert(gpu_execute(&e, &head, 0) == 1);
    fixture(); fragment(64, 32, true);
    memset(at(VA + 0x10000), 0xaa, 32 * 272);
    head = VA + 0x1000; e = context();
    assert(gpu_execute(&e, &head, 0) == 1 && !head && !e.fault_status);
    for (unsigned y = 0; y < 32; y++) {
        for (unsigned x = 0; x < 64; x++)
            assert(gpu_u32(at(VA + 0x10000) + y * 272 + x * 4) == 0x44332211);
        for (unsigned x = 256; x < 272; x++) assert(at(VA + 0x10000)[y * 272 + x] == 0xaa);
    }
    for (unsigned i = 0; i < 8; i++)
        assert(gpu_u64(at(VA + 0x700000) + i * 8) == 0xc0123456789abcdeULL);
    assert(e.bytes_written == 64 * 32 * 4 + 8 * 8 + 4);
    /* Linear panel clears can end within a tile on both axes. The edge
     * signatures must be invalidated without touching either row's padding. */
    fixture(); fragment(66, 33, true);
    gpu_put32(at(VA + 0x2000) + 136, 48);
    memset(at(VA + 0x10000), 0xaa, 33 * 280);
    memset(at(VA + 0x700000), 0xaa, 3 * 48);
    head = VA + 0x1000; e = context();
    assert(gpu_execute(&e, &head, 0) == 1 && !head && !e.fault_status);
    for (unsigned y = 0; y < 33; y++) {
        for (unsigned x = 0; x < 70; x++)
            assert(gpu_u32(at(VA + 0x10000) + y * 280 + x * 4) ==
                   (x < 66 ? 0x44332211 : 0xaaaaaaaa));
    }
    for (unsigned y = 0; y < 3; y++) {
        for (unsigned x = 0; x < 6; x++) {
            uint64_t expected = x == 5 ? 0xaaaaaaaaaaaaaaaaULL :
                                y < 2 && x < 4 ? 0xc0123456789abcdeULL : 0;
            assert(gpu_u64(at(VA + 0x700000) + y * 48 + x * 8) == expected);
        }
    }
    assert(e.bytes_written == 66 * 33 * 4 + 5 * 3 * 8 + 4);
    /* Each bit enables four 16x16 raster tiles. Disabled 32x32 blocks
     * retain both their pixels and their per-raster-tile CRCs. */
    fixture(); fragment(64, 64, true);
    gpu_put32(at(VA + 0x1000) + 36, gpu_u32(at(VA + 0x1000) + 36) | 0x80000000u);
    put64(at(VA + 0x1000) + 48, VA + 0x4000);
    gpu_put32(at(VA + 0x1000) + 56, 8);
    at(VA + 0x4000)[0] = 0x1;
    at(VA + 0x4000)[8] = 0x2;
    memset(at(VA + 0x10000), 0xaa, 64 * 272);
    memset(at(VA + 0x700000), 0xaa, 16 * 8);
    head = VA + 0x1000; e = context();
    assert(gpu_execute(&e, &head, 0) == 1 && !head && !e.fault_status);
    for (unsigned y = 0; y < 64; y++) {
        for (unsigned x = 0; x < 68; x++) {
            uint32_t expected = x / 32 == y / 32 ? 0x44332211 : 0xaaaaaaaa;
            assert(gpu_u32(at(VA + 0x10000) + y * 272 + x * 4) == expected);
        }
    }
    for (unsigned i = 0; i < 16; i++) {
        uint64_t expected = (0xcc33u >> i) & 1 ? 0xc0123456789abcdeULL : 0xaaaaaaaaaaaaaaaaULL;
        assert(gpu_u64(at(VA + 0x700000) + i * 8) == expected);
    }
    assert(e.bytes_written == 8 * (16 * 16 * 4 + 8) + 4);
    /* Framebuffer control bit 28 rides along on UI strips whose targets
     * match known-good renders; the same clear must succeed with it set. */
    fixture(); fragment(64, 32, true);
    gpu_put32(at(VA + 0x2000) + 48, gpu_u32(at(VA + 0x2000) + 48) | (1u << 28));
    memset(at(VA + 0x10000), 0xaa, 32 * 272);
    head = VA + 0x1000; e = context();
    assert(gpu_execute(&e, &head, 0) == 1 && !head && !e.fault_status);
    for (unsigned y = 0; y < 32; y++) {
        for (unsigned x = 0; x < 64; x++)
            assert(gpu_u32(at(VA + 0x10000) + y * 272 + x * 4) == 0x44332211);
        for (unsigned x = 256; x < 272; x++) assert(at(VA + 0x10000)[y * 272 + x] == 0xaa);
    }
    for (unsigned i = 0; i < 8; i++)
        assert(gpu_u64(at(VA + 0x700000) + i * 8) == 0xc0123456789abcdeULL);
    assert(e.bytes_written == 64 * 32 * 4 + 8 * 8 + 4);
    /* Reject a late read-only destination before any pixel output. */
    fixture(); fragment(64, 32, false);
    ram[0x3000 + 0x11 * 8] |= 0x80;
    head = VA + 0x1000; e = context();
    assert(gpu_execute(&e, &head, 0) == 0x43 && e.fault_status == 0x3c8);
    assert(e.bytes_written == 4 && !gpu_u32(at(VA + 0x10000)));
    /* A tiler pointer requires geometry execution; never clear over it. */
    fixture(); fragment(64, 32, false); put64(at(VA + 0x2000) + 56, VA + 0x4000);
    head = VA + 0x1000; e = context();
    assert(gpu_execute(&e, &head, 0) == 0x40 && e.bytes_written == 4);
    /* Unsupported frame operations cannot report success or touch output. */
    for (unsigned mode = 0; mode < 5; mode++) {
        fixture(); fragment(64, 32, true);
        uint8_t *fb = at(VA + 0x2000);
        if (mode == 0) gpu_put32(fb + 48, gpu_u32(fb + 48) | (1u << 27));
        if (mode == 1) put64(fb + 128, 0);
        if (mode == 2) gpu_put32(fb + 48, gpu_u32(fb + 48) | (1u << 18));
        if (mode == 3) gpu_put32(fb + 196, gpu_u32(fb + 196) | (1u << 12));
        if (mode == 4) gpu_put32(fb + 252, 0x12345678);
        head = VA + 0x1000; e = context();
        assert(gpu_execute(&e, &head, 0) == 0x40 && e.bytes_written == 4);
    }
    /* A valid writable PTE into absent physical RAM must fail preflight,
     * preserving even earlier framebuffer pages and transaction metadata. */
    fixture(); fragment(64, 32, true);
    put64(ram + 0x3000 + 0x11 * 8, (PA + sizeof(ram)) | 0x443);
    head = VA + 0x1000; e = context();
    assert(gpu_execute(&e, &head, 0) == 0x43 && e.fault_status == 0x3d0);
    assert(e.fault_type == GPU_FAULT_BUS && e.fault_va == VA + 0x11000 &&
           e.fault_extra == PA + sizeof(ram) && e.bytes_written == 4);
    assert(!gpu_u32(at(VA + 0x10000)) && !gpu_u64(at(VA + 0x700000)));
    /* Intersect tile coverage with inclusive framebuffer scissor bounds. */
    fixture(); fragment(64, 32, false);
    gpu_put32(at(VA + 0x2000) + 36, 7 | 3 << 16);
    gpu_put32(at(VA + 0x2000) + 40, 50 | 28 << 16);
    memset(at(VA + 0x10000), 0xaa, 32 * 272);
    head = VA + 0x1000; e = context();
    assert(gpu_execute(&e, &head, 0) == 1 && e.bytes_written == 44 * 26 * 4 + 4);
    for (unsigned y = 0; y < 32; y++)
        for (unsigned x = 0; x < 68; x++)
            assert(gpu_u32(at(VA + 0x10000) + y * 272 + x * 4) ==
                   ((x >= 7 && x <= 50 && y >= 3 && y <= 28) ? 0x44332211 : 0xaaaaaaaa));
    /* U-interleaved storage: complete constant tiles occupy 1024 bytes each.
     * Check tile-row padding and unrelated tiles, rather than interpreting
     * tiled memory as linear. */
    fixture(); fragment(64, 32, false);
    uint8_t *rt = at(VA + 0x2000) + 128;
    gpu_put32(rt + 4, 1 | 19 << 3 | 1 << 8 | 0x688 << 16);
    gpu_put32(rt + 40, 5120);
    gpu_put32(at(VA + 0x2000) + 36, 16 | 16 << 16);
    gpu_put32(at(VA + 0x2000) + 40, 47 | 31 << 16);
    memset(at(VA + 0x10000), 0xaa, 10240);
    head = VA + 0x1000; e = context();
    assert(gpu_execute(&e, &head, 0) == 1 && e.bytes_written == 2048 + 4);
    for (unsigned i = 0; i < 10240; i += 4)
        assert(gpu_u32(at(VA + 0x10000) + i) ==
               ((i >= 6144 && i < 8192) ? 0x44332211 : 0xaaaaaaaa));
    /* Unaligned tiled scissors and insufficient tile-row stride stay faults. */
    gpu_put32(at(VA + 0x2000) + 36, 17 | 16 << 16);
    head = VA + 0x1000; e = context();
    assert(gpu_execute(&e, &head, 0) == 0x40 && e.bytes_written == 4);
    gpu_put32(at(VA + 0x2000) + 36, 16 | 16 << 16);
    gpu_put32(rt + 40, 256);
    head = VA + 0x1000; e = context();
    assert(gpu_execute(&e, &head, 0) == 0x40 && e.bytes_written == 4);
    /* Partial clears cannot overwrite a whole-tile CRC clear signature. */
    fixture(); fragment(64, 32, true);
    gpu_put32(at(VA + 0x2000) + 36, 1);
    head = VA + 0x1000; e = context();
    assert(gpu_execute(&e, &head, 0) == 0x40 && e.bytes_written == 4);
    fixture(); fragment(1920, 720, true);
    clock_t start = clock();
    for (unsigned i = 0; i < 50; i++) {
        head = VA + 0x1000; e = context();
        assert(gpu_execute(&e, &head, 0) == 1);
    }
    printf("1920x720 RGBA8+CRC: %.3f ms/frame (reference C backend)\n",
           (double)(clock() - start) / CLOCKS_PER_SEC * 1000 / 50);
    return 0;
}
'''
        with tempfile.TemporaryDirectory(prefix='gen5w-gpu-exec-') as tmp:
            path = Path(tmp) / 'test.c'
            path.write_text(source)
            executable = Path(tmp) / 'test'
            subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra',
                            '-Wno-unused-parameter', '-Werror',
                            '-fsanitize=address,undefined', '-I',
                            str(ROOT / 'runtime/qemu/hw/arm'), str(path), '-o', str(executable), '-lm'],
                           check=True, capture_output=True)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            print(result.stdout.strip())

    def test_single_row_zero_stride_texture(self):
        source = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>
#include "gen5w-gpu-exec.h"
#define PA 0x1a0000000ULL
#define VA 0x100000000ULL
static uint8_t ram[0x810000];
static bool io(void *opaque, uint64_t pa, void *data, size_t size, bool write) {
    if (pa < PA || pa - PA > sizeof(ram) || size > sizeof(ram) - (pa - PA)) return false;
    if (write) memcpy(ram + pa - PA, data, size);
    else memcpy(data, ram + pa - PA, size);
    return true;
}
static bool check(void *opaque, uint64_t pa, size_t size, bool write) {
    return pa >= PA && pa - PA <= sizeof(ram) && size <= sizeof(ram) - (pa - PA);
}
static GPUExec context(void) {
    GPUExec e = {0}; e.io = io; e.check = check; e.tt = PA; return e;
}
static uint8_t *at(uint64_t va) { return ram + 0x10000 + va - VA; }
static void put64(uint8_t *p, uint64_t value) {
    gpu_put32(p, value); gpu_put32(p + 4, value >> 32);
}
static void fixture(void) {
    memset(ram, 0, sizeof(ram));
    put64(ram, (PA + 0x1000) | 3);
    put64(ram + 0x1000 + 4 * 8, (PA + 0x2000) | 3);
    for (unsigned i = 0; i < 4; i++) {
        put64(ram + 0x2000 + i * 8, (PA + 0x3000 + i * 0x1000) | 3);
        for (unsigned j = 0; j < 512; j++)
            put64(ram + 0x3000 + i * 0x1000 + j * 8,
                  (PA + 0x10000 + (i * 512 + j) * 4096) | 0x443);
    }
    /* Draw with one ordinary 2D RGBA8 texture/sampler pair. */
    uint8_t *draw = at(VA + 0x5000);
    memset(draw, 0, 128);
    put64(draw + 32, VA + 0x5100);
    put64(draw + 40, VA + 0x5200);
    uint8_t *tex = at(VA + 0x5100);
    gpu_put32(tex, 0x2ec00022);
    gpu_put32(tex + 4, 38 | 8 << 16); /* 39x9: a single 16-row tile band */
    gpu_put32(tex + 8, 0x1688);
    put64(tex + 16, VA + 0x5300);
    uint8_t *samp = at(VA + 0x5200);
    gpu_put32(samp, 0x5a899901);
    gpu_put32(samp + 4, 0x1fffc000);
    uint8_t *surface = at(VA + 0x5300);
    put64(surface, VA + 0x6000);
    gpu_put32(surface + 8, 0); /* stock driver leaves single-row stride zero */
    memset(at(VA + 0x6000), 0x7e, 3072);
}
int main(void) {
    fixture();
    GPUExec e = context();
    GPUTexture t = {0};
    /* Single tile row: stride is don't-care and the row is readable. */
    assert(gpu_texture_load_index(&e, at(VA + 0x5000), 0, &t));
    assert(t.width == 39 && t.height == 9 && !e.fault_status);
    assert(gpu_u32(t.pixels) == 0x7e7e7e7e);
    free(t.pixels);
    /* Two tile rows with zero stride still alias and must fault. */
    memset(&t, 0, sizeof(t));
    e = context();
    gpu_put32(at(VA + 0x5100) + 4, 38 | 24 << 16); /* 39x25: two tile bands */
    assert(!gpu_texture_load_index(&e, at(VA + 0x5000), 0, &t));
    assert(!e.fault_status && e.unsupported_stage &&
           !strcmp(e.unsupported_stage, "fragment-texture-bounds"));
    /* Tight stride remains accepted for multiple rows. */
    memset(&t, 0, sizeof(t));
    e = context();
    gpu_put32(at(VA + 0x5300) + 8, 3072);
    memset(at(VA + 0x6000) + 3072, 0x11, 3072);
    assert(gpu_texture_load_index(&e, at(VA + 0x5000), 0, &t));
    assert(t.width == 39 && t.height == 25);
    assert(gpu_u32(t.pixels + 3072) == 0x11111111);
    free(t.pixels);
    printf("single-row zero-stride texture accepted; multi-row zero stride rejected\n");
    return 0;
}
'''
        with tempfile.TemporaryDirectory(prefix='gen5w-gpu-stride-') as tmp:
            path = Path(tmp) / 'test.c'
            path.write_text(source)
            executable = Path(tmp) / 'test'
            subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra',
                            '-Wno-unused-parameter', '-Wno-unused-function', '-Werror',
                            '-fsanitize=address,undefined', '-I',
                            str(ROOT / 'runtime/qemu/hw/arm'), str(path), '-o', str(executable), '-lm'],
                           check=True, capture_output=True)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            print(result.stdout.strip())


if __name__ == '__main__':
    unittest.main()
