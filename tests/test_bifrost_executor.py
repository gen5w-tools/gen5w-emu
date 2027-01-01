"""Execute synthetic Bifrost programs through the production GPU job backend.

No firmware or captured shader binaries are test fixtures. The small programs
are packed from the public Mesa ISA and compute an independently checked affine
vertex transform, then store RGBA32F, half varyings and snapped positions.
"""
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class BifrostExecutorTests(unittest.TestCase):
    def test_vertex_programs_formats_bounds_and_failures(self):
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
static uint8_t ram[0x20000];
static bool io(void *opaque, uint64_t pa, void *data, size_t n, bool write) {
    if (pa < PA || pa - PA > sizeof(ram) || n > sizeof(ram) - (pa - PA)) return false;
    if (write) memcpy(ram + (pa - PA), data, n);
    else memcpy(data, ram + (pa - PA), n);
    return true;
}
static bool check(void *opaque, uint64_t pa, size_t n, bool write) {
    return pa >= PA && pa - PA <= sizeof(ram) && n <= sizeof(ram) - (pa - PA);
}
static uint8_t *at(uint64_t va) { return ram + 0x10000 + va - VA; }
static void put64(uint8_t *p, uint64_t u) { gpu_put32(p,u); gpu_put32(p+4,u>>32); }
static GPUExec context(void) { return (GPUExec){.io=io,.check=check,.tt=PA}; }
static uint64_t regbits(unsigned r0, unsigned r1, unsigned r2, unsigned r3,
                        unsigned ctrl, unsigned fau) {
    assert(r0 < 32 && r1 < 64 && r2 < 64 && r3 < 64 && ctrl < 16 && fau < 256);
    return fau | (uint64_t)r3<<8 | (uint64_t)r2<<14 | (uint64_t)r0<<20 |
           (uint64_t)r1<<25 | (uint64_t)ctrl<<31;
}
/* A one-tuple format-0 clause, with explicit EOS flow rather than padding. */
static void pack(uint8_t *out, uint32_t fma, uint32_t add, uint64_t regs,
                 unsigned flow, unsigned message, unsigned staging) {
    uint64_t h = (uint64_t)flow<<11 | (uint64_t)staging<<18 | (uint64_t)message<<35;
    gpu_put32(out, 0x48 | (add>>17) | ((regs & 0xffffff)<<8));
    gpu_put32(out+4, (regs>>24) | ((fma & 0x1fffff)<<11));
    gpu_put32(out+8, (fma>>21) | ((add & 0x1ffff)<<2) | ((h & 0x1fff)<<19));
    gpu_put32(out+12, h>>13);
}
static void pack2(uint8_t *out, uint32_t f0, uint32_t a0, uint64_t r0,
                  uint32_t f1, uint32_t a1, uint64_t r1, unsigned flow) {
    pack(out,f0,a0,r0,flow,0,0);out[0] = 0x28 | (a0>>17);
    gpu_put32(out+16,0x43 | ((r1 & 0xffffff)<<8));
    gpu_put32(out+20,(r1>>24) | ((f1 & 0x1fffff)<<11));
    gpu_put32(out+24,(f1>>21) | ((a1 & 0x1ffff)<<2));
    gpu_put32(out+28,(a1>>17)<<29);
}
static void fixture(void) {
    memset(ram,0,sizeof(ram));
    put64(ram,(PA+0x1000)|3);put64(ram+0x1020,(PA+0x2000)|3);
    put64(ram+0x2000,(PA+0x3000)|3);
    for(unsigned i=0;i<16;i++) put64(ram+0x3000+i*8,(PA+0x10000+i*4096)|0x443);
    uint8_t *job=at(VA),*draw=job+64,*state=at(VA+0x1000);
    gpu_put32(job+16,1 | 5<<1 | 1<<16);
    gpu_put32(job+32,3);gpu_put32(job+36,0x28000000);
    gpu_put32(draw,2);
    put64(draw+48,VA+0x1100);put64(draw+56,VA+0x1000);
    put64(draw+64,VA+0x2000);put64(draw+72,VA+0x2100);
    put64(draw+80,VA+0x2200);put64(draw+88,VA+0x2300);
    put64(state,VA+0x3000);gpu_put32(state+12,1 | 1<<16);
    gpu_put32(state+48,1<<15 | 1<<13 | 1<<14);
    gpu_put32(at(VA+0x1100),bi_uint(2));gpu_put32(at(VA+0x1104),bi_uint(1));
    put64(at(VA+0x2000),(VA+0x4000)|1);gpu_put32(at(VA+0x2008),16);
    gpu_put32(at(VA+0x200c),64);gpu_put32(at(VA+0x2100),191u<<22);
    put64(at(VA+0x2200),(VA+0x5000)|1);gpu_put32(at(VA+0x2208),16);
    gpu_put32(at(VA+0x220c),64);gpu_put32(at(VA+0x2300),191u<<22);
    for(unsigned v=0;v<4;v++) {
        float input[4]={-1.25f+v,2.5f-v,0.25f,1};
        memcpy(at(VA+0x4000+v*16),input,16);
    }
    memset(at(VA+0x5000),0xa5,128);
    /* Fetch, x := fma(x, 2, 1), compute output address, store all components. */
    pack(at(VA+0x3000),0x701963,0x43808,regbits(2,1,0,0,8,0),3,2,0);
    pack(at(VA+0x3010),0x160,0x3d964,regbits(0,0,0,0,9,128),3,0,0);
    pack(at(VA+0x3020),0x701963,0xc0808,regbits(2,1,0,0,8,0),3,2,58);
    pack(at(VA+0x3030),0x701963,0xc9e88,regbits(5,4,60,0,12,0),0,6,0);
}
static uint32_t run(GPUExec *e) {
    uint64_t head=VA;return gpu_execute(e,&head,0);
}
int main(void) {
    GPUExec e;BIProgram p={0};BIClause clause;
    fixture();e=context();
    assert(bi_decode_clause(&e,VA+0x3000,&clause));
    assert(clause.count==1 && clause.size==16 && clause.instrs[0].add_bits==0x43808);
    e=context();assert(run(&e)==1 && e.vertex_invocations==4 && e.shader_tuples==16);
    for(unsigned v=0;v<4;v++) {
        float expected[4]={(-1.25f+v)*2+1,2.5f-v,0.25f,1};
        assert(!memcmp(at(VA+0x5000+v*16),expected,16));
    }
    for(unsigned i=64;i<128;i++)assert(at(VA+0x5000)[i]==0xa5);
    assert(e.bytes_written==68 && gpu_u32(at(VA))==1);
    /* The secondary shader narrows two f32 attributes in the FMA slot.
     * The two half midpoints round in opposite directions; ST_CVT expands
     * the packed result to RG32F so both lanes are visible in guest memory. */
    for(unsigned variant=0;variant<4;variant++) {
        fixture();
        gpu_put32(at(VA+0x2300),175u<<22);
        gpu_put32(at(VA+0x2208),8);
        pack(at(VA+0x3030),0x701963,0xc9a88,regbits(5,4,60,0,12,0),0,6,0);
        gpu_put32(at(VA+0x1034),1<<15 | 1<<13 | 1<<14);
        put64(at(VA+0x1038),VA+0x3100);
        memcpy(at(VA+0x3100),at(VA+0x3000),64);
        /* Mesa ISA.xml: FMA exact 0x6e8000, src0 at bit 0, src1 at bit 3. */
        unsigned src0=variant==1?2:variant==3?6:0;
        uint32_t narrow=0x6e8000 | 1u<<3 | src0;
        if(variant==2)narrow|=7u<<10; /* reserved rounding */
        pack(at(VA+0x3110),narrow,0x3d964,regbits(0,1,0,0,3,0),3,0,0);
        pack(at(VA+0x3120),0x701963,0xc0008,regbits(2,1,0,0,8,0),3,2,58);
        for(unsigned v=0;v<4;v++) {
            gpu_put32(at(VA+0x4000+v*16),0x3f801000);
            gpu_put32(at(VA+0x4004+v*16),0xc0003000);
        }
        e=context();
        if(variant==0) {
            assert(run(&e)==1 && e.shader_tuples==32);
            for(unsigned v=0;v<4;v++) {
                assert(gpu_u32(at(VA+0x5000+v*8))==0x3f800000);
                assert(gpu_u32(at(VA+0x5004+v*8))==0xc0004000);
            }
        } else {
            /* Reject a prohibited source, reserved rounding or undefined t0
             * without committing the primary shader's already queued writes. */
            assert(run(&e)==0x40 && e.bytes_written==4);
            assert(e.unsupported_detail &&
                   !strcmp(e.unsupported_detail,variant==3?"vertex-fma-alu":"program-fma-opcode"));
        }
        for(unsigned i=variant==0?32:0;i<128;i++)assert(at(VA+0x5000)[i]==0xa5);
    }
    /* A single compute invocation writes real data through the same journal.
     * No vertex attributes, ID preloads, TLS or shared memory are admitted. */
    fixture();
    gpu_put32(at(VA)+16,1 | 4<<1 | 1<<16);
    gpu_put32(at(VA)+32,0);gpu_put32(at(VA)+36,1u<<22);
    gpu_put32(at(VA+0x100c),0);gpu_put32(at(VA+0x1030),2u<<15);
    put64(at(VA)+64+112,VA+0x6000);gpu_put32(at(VA+0x6004),31);
    gpu_put32(at(VA+0x1100),0x12345678);gpu_put32(at(VA+0x1104),0xabcdef01);
    put64(at(VA+0x1108),VA+0x5000);
    pack(at(VA+0x3000),0x70196c,0x3d964,regbits(0,0,0,0,9,128),3,0,0);
    pack(at(VA+0x3010),0x70196d,0x3d964,regbits(0,0,0,1,9,128),3,0,0);
    pack(at(VA+0x3020),0x701963,0x62e6c,regbits(0,0,0,0,8,129),0,6,0);
    e=context();unsigned compute_result=run(&e);assert(compute_result==1 && !e.vertex_invocations && e.shader_tuples==3);
    assert(gpu_u64(at(VA+0x5000))==0xabcdef0112345678ULL);
    assert(e.bytes_written==12);
    for(unsigned bad=0;bad<3;bad++) {
        memset(at(VA+0x5000),0xa5,16);
        if(bad==0)gpu_put32(at(VA)+32,1);
        if(bad==1){gpu_put32(at(VA)+32,0);gpu_put32(at(VA+0x1030),(2u<<15)|(1u<<13));}
        if(bad==2){gpu_put32(at(VA+0x1030),2u<<15);gpu_put32(at(VA+0x6004),0);}
        e=context();assert(run(&e)==0x40 && e.bytes_written==4);
        for(unsigned i=0;i<16;i++)assert(at(VA+0x5000)[i]==0xa5);
    }
    /* A two-tuple clause forwards FMA through t0 and wraps final writeback
     * to the first register block. The middle value has no register write. */
    fixture();
    pack2(at(VA+0x3010),0x160,0x3d964,regbits(0,0,0,0,9,128),
          0x166,0x3d964,regbits(0,0,0,0,11,128),3);
    pack(at(VA+0x3030),0x701963,0xc0808,regbits(2,1,0,0,8,0),3,2,58);
    pack(at(VA+0x3040),0x701963,0xc9e88,regbits(5,4,60,0,12,0),0,6,0);
    e=context();assert(run(&e)==1 && e.shader_tuples==20);
    for(unsigned v=0;v<4;v++)
        assert(gpu_u32(at(VA+0x5000+v*16))==bi_uint(((-1.25f+v)*2+1)*2+1));
    /* All non-PC constant modes include M=0. Other modes remain rejected. */
    assert(bi_constant_mod(0,0) && bi_constant_mod(8,0));
    for(unsigned m=1;m<8;m++)assert(!bi_constant_mod(m,0));
    BIValue integer[4]={bi_value(0x12345678),bi_value(0xabcdef01),{0},{0}},iv;
    assert(bi_alu(BI_MKVEC,0x70f0c0,true,integer,0,&iv) && iv.u==0xabcd1234);
    assert(bi_alu(BI_SHADDXL,0x70e480,true,integer,0,&iv) && iv.u==0x12345678u+(0xabcdef01u<<2));
    assert(!bi_alu(BI_STORE,0x62e40,false,integer,0,&iv));
    /* Literal FAU constants: format-12, low nibble from the FAU index. */
    fixture();
    pack(at(VA+0x3000),0x701963,0x3d964,regbits(0,0,0,0,8,0x43),0,0,0);
    at(VA+0x3000)[0]=8 | (0x3d964>>17);
    uint64_t literal=0x800000003f800000ULL;
    gpu_put32(at(VA+0x3010),0x70 | ((literal>>4)&0xffffff)<<8);
    gpu_put32(at(VA+0x3014),literal>>28);
    gpu_put32(at(VA+0x3018),literal>>60);gpu_put32(at(VA+0x301c),0);
    e=context();assert(bi_decode_clause(&e,VA+0x3000,&clause));
    assert(clause.constant_mask==3 && clause.size==32);
    BIRegs cr;assert(bi_regs(clause.instrs[0].reg_bits,true,&cr));
    BIValue dummy[64]={0};
    assert(bi_source(4,&cr,dummy,(BIValue){0},(BIValue){0},(BIValue){0},&clause,&p,true).u==0x3f800003);
    /* RG32F RGB1 defaults z=0,w=1; RG16F output uses nearest-even packing. */
    fixture();gpu_put32(at(VA+0x2100),(175u<<22)|(16u<<10));
    gpu_put32(at(VA+0x2300),207u<<22);gpu_put32(at(VA+0x2208),4);
    pack(at(VA+0x3030),0x701963,0xc9a88,regbits(5,4,60,0,12,0),0,6,0);
    e=context();assert(run(&e)==1 && e.bytes_written==20);
    for(unsigned v=0;v<4;v++) {
        uint16_t expected[2]={bi_float_to_half(bi_uint((-1.25f+v)*2+1)),
                              bi_float_to_half(bi_uint(2.5f-v))};
        assert(!memcmp(at(VA+0x5000+v*4),expected,4));
    }
    /* Half conversion exact edge and tie cases, with independent constants. */
    assert(bi_float_to_half(0x3f800000)==0x3c00);
    assert(bi_float_to_half(0x3f801000)==0x3c00); /* midpoint, even down */
    assert(bi_float_to_half(0x3f803000)==0x3c02); /* midpoint, even up */
    assert(bi_float_to_half(0x33800000)==1);
    assert(bi_float_to_half(0x33000000)==0);
    assert(bi_float_to_half(0xb3800000)==0x8001);
    assert(bi_float_to_half(0x477ff000)==0x7c00);
    for(unsigned h=0;h<65536;h++) {
        if((h&0x7c00)!=0x7c00 || !(h&1023))
            assert(bi_float_to_half(bi_half_to_float(h))==h);
    }
    /* snap4 only rounds x/y, ties to even, preserving depth and reciprocal w. */
    fixture();gpu_put32(at(VA+0x2300),94u<<22);
    float xy[4]={1.0f/1024,-1.0f/512,0.1234567f,1};
    memcpy(at(VA+0x4000),xy,16);
    e=context();assert(run(&e)==1);
    assert(gpu_u32(at(VA+0x5000))==bi_uint(1));
    assert(bi_float(at(VA+0x5000)[4] | (uint32_t)at(VA+0x5000)[5]<<8 |
           (uint32_t)at(VA+0x5000)[6]<<16 | (uint32_t)at(VA+0x5000)[7]<<24)==0);
    assert(gpu_u32(at(VA+0x5008))==bi_uint(xy[2]));
    /* Unsupported shader after a valid store cannot commit an output prefix. */
    fixture();pack(at(VA+0x3030),0x701963,0xc9e88,regbits(5,4,60,0,12,0),3,6,0);
    pack(at(VA+0x3040),0x7fffff,0x3d964,regbits(0,0,0,0,8,0),0,0,0);
    e=context();assert(run(&e)==0x40 && e.bytes_written==4);
    for(unsigned i=0;i<128;i++)assert(at(VA+0x5000)[i]==0xa5);
    /* Output aliases later inputs. Journal evaluation must use all original
     * attributes before committing any varying write. */
    fixture();put64(at(VA+0x2200),(VA+0x4000)|1);
    gpu_put32(at(VA+0x2304),16);gpu_put32(at(VA+0x220c),80);
    e=context();assert(run(&e)==1);
    for(unsigned v=0;v<4;v++) {
        float expected[4]={(-1.25f+v)*2+1,2.5f-v,0.25f,1};
        assert(!memcmp(at(VA+0x4010+v*16),expected,16));
    }
    /* Cross-page stores must use both preflighted physical mappings. */
    fixture();put64(at(VA+0x2200),(VA+0x5fc0)|1);
    gpu_put32(at(VA+0x2304),56);gpu_put32(at(VA+0x220c),128);
    put64(ram+0x3000+6*8,(PA+0x18000)|0x443);
    e=context();assert(run(&e)==1);
    for(unsigned v=0;v<4;v++) {
        float expected[4]={(-1.25f+v)*2+1,2.5f-v,0.25f,1};
        uint8_t actual[16];GPUExec reader=context();
        assert(gpu_memory(&reader,VA+0x5ff8+v*16,actual,16,false));
        assert(!memcmp(actual,expected,16));
    }
    /* Host rounding/exception flags survive successful and rejected jobs. */
    fixture();fesetround(FE_DOWNWARD);feraiseexcept(FE_INVALID);
    e=context();assert(run(&e)==1 && fegetround()==FE_DOWNWARD && fetestexcept(FE_INVALID));
    at(VA+0x3000)[0]=0; e=context();assert(run(&e)==0x40 && fegetround()==FE_DOWNWARD);
    fesetround(FE_TONEAREST);feclearexcept(FE_ALL_EXCEPT);
    /* Bad last vertex extent, missing uniforms, invalid message/register modes. */
    for(unsigned fault=0;fault<6;fault++) {
        fixture();
        if(fault==0)gpu_put32(at(VA+0x220c),48);
        if(fault==1)gpu_put32(at(VA+0x1000)+48,1<<13|1<<14);
        if(fault==2)gpu_put32(at(VA+0x1000)+48,1<<15|1<<13); /* instance ID undefined */
        if(fault==3)at(VA+0x3000)[0]=0x40; /* malformed first quad */
        if(fault==4)gpu_put32(at(VA)+36,0); /* unsupported invocation dimensions */
        if(fault==5)at(VA+0x2000)[0]=2; /* divisor buffers unsupported */
        e=context();assert(run(&e)==0x40 && e.bytes_written==4);
        for(unsigned i=0;i<128;i++)assert(at(VA+0x5000)[i]==0xa5);
    }
    /* A read-only last output page faults before *any* varying output. */
    fixture();put64(at(VA+0x2200),(VA+0x5fc0)|1);
    gpu_put32(at(VA+0x2304),32);gpu_put32(at(VA+0x220c),128);
    ram[0x3000+6*8]|=128;
    e=context();assert(run(&e)==0x43 && e.fault_status==0x3c8 && e.bytes_written==4);
    /* MMIO backing is likewise rejected by physical preflight. */
    fixture();put64(ram+0x3000+5*8,0x10100443);
    e=context();assert(run(&e)==0x43 && e.fault_status==0x3d0 && e.bytes_written==4);
    /* Correct source timing: ADD's stage input sees this tuple's FMA result. */
    BIValue s[4]={bi_value(bi_uint(2)),bi_value(bi_uint(3)),bi_value(bi_uint(4)),{0}},out;
    assert(bi_alu(BI_FMA,0,true,s,0,&out)&&out.u==bi_uint(10));
    /* All eight legal f32 operand-widening combinations, independently
     * decoded from the ISA table; modifiers apply after half conversion. */
    const unsigned w0[8]={0,0,0,1,1,2,1,2},w1[8]={0,1,2,1,2,2,0,0};
    for(unsigned mode=0;mode<8;mode++) {
        BIValue inputs[4]={bi_value(0x40003c00),bi_value(0x44004200),bi_value(bi_uint(5)),{0}};
        float x=w0[mode]?(w0[mode]==1?1:2):bi_float(inputs[0].u);
        float y=w1[mode]?(w1[mode]==1?3:4):bi_float(inputs[1].u);
        uint32_t bits=(mode<<9)|(1u<<17);
        assert(bi_opcode(bits,true)==BI_FMA);
        assert(bi_alu(BI_FMA,bits,true,inputs,0,&out));
        assert(out.u==bi_uint(fmaf(x,-y,5)));
        bits=0x2c0000|(mode<<9)|(1u<<8);
        assert(bi_opcode(bits,true)==BI_FADD);
        assert(bi_alu(BI_FADD,bits,true,inputs,0,&out));
        assert(out.u==bi_uint(x-y));
    }
    /* Navi loads RG16I positions with LD_ATTR_IMM.f32 and .f16. */
    assert(bi_opcode(0x43808,false)==BI_LD_ATTR);
    assert(bi_opcode(0x40808,false)==BI_LD_ATTR);
    assert(bi_opcode(0xc0808,false)==BI_LEA_ATTR);
    assert(bi_opcode(0xc0011,false)==BI_LEA_ATTR);
    assert(bi_opcode(0x76011,false)==BI_V2F32_TO_V2F16);
    assert(bi_opcode(0x81423,false)==BI_HFMAX);
    {
        BIValue conv[4]={bi_value(bi_uint(1.0f)),bi_value(bi_uint(-2.0f)),{0},{0}};
        BIValue packed={0};
        assert(bi_alu(BI_V2F32_TO_V2F16,0x76011,false,conv,0,&packed));
        assert(packed.u==0xc0003c00u);
    }
    fixture();
    gpu_put32(at(VA+0x2100),(204u<<22)|(16u<<10));
    gpu_put32(at(VA+0x2008),4);gpu_put32(at(VA+0x200c),16);
    for(unsigned v=0;v<4;v++) {
        int16_t xy[2]={(int16_t)(-2+v),(int16_t)(3-v)};
        memcpy(at(VA+0x4000+v*4),xy,4);
    }
    e=context();assert(run(&e)==1 && e.vertex_invocations==4);
    for(unsigned v=0;v<4;v++) {
        float expected[4]={(-2.0f+v)*2+1,3.0f-v,0,1};
        assert(!memcmp(at(VA+0x5000+v*16),expected,16));
    }
    assert(!bi_opcode(1u<<13,true)); /* Directed rounding remains unsupported. */
    assert(bi_alu(BI_FMA,0,true,s,0,&out));
    BIRegs r={0};BIValue regs[64]={0};
    BIValue current=bi_source(3,&r,regs,(BIValue){0},(BIValue){0},out,&clause,&p,false);
    assert(current.valid&&current.u==bi_uint(10));
    assert(bi_source(3,&r,regs,out,out,out,&clause,&p,true).u==0);
    /* Native decoder fuzzing: all malformed programs remain bounded and checked. */
    uint32_t seed=0x12345678;
    for(unsigned n=0;n<2000;n++) {
        fixture();
        for(unsigned i=0;i<256;i+=4) {
            seed^=seed<<13;seed^=seed>>17;seed^=seed<<5;
            gpu_put32(at(VA+0x3000)+i,seed);
        }
        e=context();(void)gpu_vertex(&e,VA);
    }
    fixture();
    clock_t start=clock();
    for(unsigned n=0;n<1000;n++) {e=context();assert(run(&e)==1);}
    printf("4-vertex synthetic Bifrost affine program: %.3f ms/submission (native C; excludes Android/scanout)\n",
           (double)(clock()-start)*1000/CLOCKS_PER_SEC/1000);
    puts("PASS: real vertex memory effects, conversion, bounded decoding and failure atomicity");
    return 0;
}
'''
        windows = sys.platform == 'win32'
        sanitizers = () if windows else ('-fsanitize=address,undefined', '-fno-omit-frame-pointer')
        private = ROOT / '.build/msys64/clang64/bin/clang.exe'
        default_cc = (str(private) if private.is_file() else 'clang') if windows else 'cc'
        cc = os.environ.get('CC') or default_cc
        compiler = [cc] if Path(cc).is_file() else shlex.split(cc)
        env = os.environ.copy()
        if windows and private.parent.is_dir():
            env['PATH'] = str(private.parent) + os.pathsep + env.get('PATH', os.defpath)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'test.c'
            binary = Path(tmp) / ('test.exe' if windows else 'test')
            path.write_text(source)
            subprocess.run([*compiler, '-std=c11', '-O1', '-g', '-UNDEBUG', *sanitizers,
                            '-I', str(ROOT / 'runtime/qemu/hw/arm'), str(path),
                            '-o', str(binary), '-lm'], env=env, check=True)
            subprocess.run([str(binary)], env=env, check=True)


if __name__ == '__main__':
    unittest.main()
