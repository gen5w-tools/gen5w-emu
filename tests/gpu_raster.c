/* Synthetic public-v7 descriptors and independently checked pixel coverage. */
#if defined(__linux__) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#ifdef _WIN32
#include <windows.h>
#endif
#ifdef GEN5W_VULKAN
#define VK_NO_PROTOTYPES
#include <vulkan/vulkan.h>
#include <gmodule.h>
#endif
#include "gen5w-gpu-exec.h"
#define PA 0x1a0000000ULL
#define VA 0x100000000ULL
static uint8_t ram[0x30000];
static GPUPipeline pipeline;
#ifdef GEN5W_GPU_ACCEL
static GPUMetal *metal;
#define BENCH_PA (PA + 0x200000)
#define BENCH_SIZE (1280 * 720 * 4)
static uint8_t *bench_target;
#endif
static bool io(void *o, uint64_t pa, void *data, size_t n, bool w) {
#ifdef GEN5W_GPU_ACCEL
    if (bench_target && pa >= BENCH_PA && pa - BENCH_PA <= BENCH_SIZE &&
        n <= BENCH_SIZE - (pa - BENCH_PA)) {
        uint8_t *p = bench_target + (pa - BENCH_PA);
        if (w) { memcpy(p, data, n); } else { memcpy(data, p, n); }
        return true;
    }
#endif
    if (pa < PA || pa-PA > sizeof(ram) || n > sizeof(ram)-(pa-PA)) return false;
    if(w) memcpy(ram+(pa-PA),data,n); else memcpy(data,ram+(pa-PA),n); return true;
}
static bool check(void *o, uint64_t pa, size_t n, bool w) {
#ifdef GEN5W_GPU_ACCEL
    if (bench_target && pa >= BENCH_PA && pa - BENCH_PA <= BENCH_SIZE &&
        n <= BENCH_SIZE - (pa - BENCH_PA)) { return true; }
#endif
    return pa>=PA && pa-PA<=sizeof(ram) && n<=sizeof(ram)-(pa-PA);
}
static uint8_t *at(uint64_t va) { return ram+0x10000+va-VA; }
static void put64(uint8_t *p, uint64_t u) { gpu_put32(p,u);gpu_put32(p+4,u>>32); }
static GPUExec context(void)
{
    return (GPUExec){
        .pipeline = &pipeline, .io = io, .check = check, .tt = PA,
#ifdef GEN5W_GPU_ACCEL
        .metal = metal,
#endif
    };
}
static uint64_t regbits(unsigned r0,unsigned r1,unsigned r2,unsigned r3,unsigned ctrl,unsigned fau) {
    return fau | (uint64_t)r3<<8 | (uint64_t)r2<<14 | (uint64_t)r0<<20 |
           (uint64_t)r1<<25 | (uint64_t)ctrl<<31;
}
static void pack(uint8_t *out,uint32_t fma,uint32_t add,uint64_t regs,unsigned flow,unsigned msg,unsigned staging) {
    uint64_t h=(uint64_t)flow<<11 | (uint64_t)staging<<18 | (uint64_t)msg<<35;
    gpu_put32(out,0x48 | (add>>17) | ((regs&0xffffff)<<8));
    gpu_put32(out+4,(regs>>24)|((fma&0x1fffff)<<11));
    gpu_put32(out+8,(fma>>21)|((add&0x1ffff)<<2)|((h&0x1fff)<<19));gpu_put32(out+12,h>>13);
}
static void fixture(void) {
    gpu_pipeline_clear(&pipeline);memset(ram,0,sizeof(ram));
    put64(ram,(PA+0x1000)|3);put64(ram+0x1020,(PA+0x2000)|3);
    put64(ram+0x2000,(PA+0x3000)|3);
    for(unsigned i=0;i<32;i++)put64(ram+0x3000+i*8,(PA+0x10000+i*4096)|0x443);
    uint8_t *job=at(VA),*draw=job+128,*state=at(VA+0x1000),*blend=state+64,*fb=at(VA+0x6000);
    gpu_put32(job+16,1 | 7<<1 | 1<<16);gpu_put32(job+32,5);gpu_put32(job+36,0x28000000);
    gpu_put32(job+40,8 | 3<<16 | 6<<26);gpu_put32(job+52,5);put64(job+72,VA+0x4000);
    gpu_put32(draw,0x23);put64(draw+16,VA+0x5000);put64(draw+48,VA+0x3000);
    put64(draw+56,VA+0x1000);put64(draw+96,VA+0x3100);
    put64(state,VA+0x2000);gpu_put32(state+16,2<<8);gpu_put32(state+32,0x0700ffff);gpu_put32(state+48,0x8080);
    gpu_put32(blend,0x200);gpu_put32(blend+4,0xf0122122);gpu_put32(blend+8,0x19);gpu_put32(blend+12,237<<12);
    /* Independent constant red FP16 export. No captured firmware shader. */
    gpu_put32(at(VA+0x3000),0x00003c00);gpu_put32(at(VA+0x3004),0x3c000000);
    pack(at(VA+0x2000),0x701963,0x3d96c,regbits(0,0,0,0,13,128),3,0,0);
    pack(at(VA+0x2010),0x701963,0x3d96d,regbits(0,0,0,1,13,128),3,0,0);
    pack(at(VA+0x2020),0x701963,0xca961,regbits(3,60,0,48,13,8),0,9,0);
    gpu_put32(at(VA+0x311c),63 | 31<<16);
    gpu_put32(at(VA+0x400c),63 | 31<<16);
    const float positions[6][4]={{0,0,0,1},{64,0,0,1},{64,32,0,1},
                               {0,0,0,1},{64,32,0,1},{0,32,0,1}};
    memcpy(at(VA+0x5000),positions,sizeof(positions));
    uint8_t *frag=at(VA+0x100);
    gpu_put32(frag+16,1 | 9<<1 | 1<<16);gpu_put32(frag+36,3 | 1<<16);put64(frag+40,(VA+0x6000)|1);
    gpu_put32(fb+32,63 | 31<<16);gpu_put32(fb+40,63 | 31<<16);
    gpu_put32(fb+44,8<<9);gpu_put32(fb+48,1<<29);put64(fb+56,VA+0x4000);
    gpu_put32(fb+128,1<<26);gpu_put32(fb+132,1 | 19<<3 | 2<<8 | 0x688<<16);
    put64(fb+160,VA+0x8000);gpu_put32(fb+168,272);
    for(unsigned c=0;c<4;c++)gpu_put32(fb+176+c*4,0xff332211);
    memset(at(VA+0x8000),0xa5,0x10000);
}
static uint32_t tiler(GPUExec *e) { uint64_t h=VA;return gpu_execute(e,&h,0); }
static uint32_t fragment(GPUExec *e) { uint64_t h=VA+0x100;return gpu_execute(e,&h,0); }
static void linear_expected(unsigned x0,unsigned y0,unsigned x1,unsigned y1) {
    for(unsigned y=0;y<32;y++)for(unsigned x=0;x<68;x++) {
        uint32_t expected=x>=64?0xa5a5a5a5:x>=x0&&x<x1&&y>=y0&&y<y1?0xff0000ff:0xff332211;
        assert(gpu_u32(at(VA+0x8000)+y*272+x*4)==expected);
    }
}

static void stencil_mask_and_writeback(void)
{
    fixture();
    uint8_t *state = at(VA + 0x1000), *blend = state + 64;
    uint8_t original_blend[16];
    memcpy(original_blend, blend, sizeof(original_blend));
    memset(blend, 0, sizeof(original_blend));
    gpu_put32(blend + 8, 3); /* Blend Off. */
    gpu_put32(state + 36, 0x00010101); /* Enable stencil; write bit 0. */
    gpu_put32(state + 40, 0x02070101); /* Always, replace on depth pass. */
    gpu_put32(state + 44, 0x02070101);
    gpu_put32(at(VA + 0x311c), 31 | 31 << 16);
    GPUExec e = context();
    assert(tiler(&e) == 1);

    memcpy(blend, original_blend, sizeof(original_blend));
    gpu_put32(state + 40, 0x00020101); /* Equal on bit 0, keep on both outcomes. */
    gpu_put32(state + 44, 0x00020101);
    gpu_put32(at(VA + 0x311c), 63 | 31 << 16);
    e = context();
    assert(tiler(&e) == 1);

    uint8_t *fb = at(VA + 0x6000);
    memmove(fb + 192, fb + 128, 64);
    memset(fb + 128, 0, 64);
    gpu_put32(fb + 48, (1u << 29) | (1u << 21) | (1u << 8) | 0x80);
    gpu_put32(fb + 140, 0x00140400); /* Clean U-interleaved X24S8. */
    put64(fb + 160, VA + 0xb000);
    gpu_put32(fb + 168, 64 * 64);
    put64(at(VA + 0x128), (VA + 0x6000) | 3);
    e = context();
    assert(fragment(&e) == 1);
    linear_expected(0, 0, 32, 32);
    for (unsigned y = 0; y < 32; y++) {
        for (unsigned x = 0; x < 64; x++) {
            size_t offset = (y / 16 * 4 + x / 16) * 1024 + gpu_u_order(x, y) * 4;
            uint32_t expected = (x < 32 ? 0x81000000 : 0x80000000) | 0xa5a5a5;
            assert(gpu_u32(at(VA + 0xb000) + offset) == expected);
        }
    }
}
/* Independently assembled store shader: construct packed half colors and
 * write through a SHADDXL address. The later triangle reads these uniforms. */
static uint32_t point_tiler(GPUExec *e, uint64_t destination, bool wide) {
    uint8_t *job=at(VA+0x200),*draw=job+128,*state=at(VA+0x1200);
    memset(job,0,256);gpu_put32(job+16,1|7<<1|2<<16);
    gpu_put32(job+36,0x28000000);gpu_put32(job+40,1);
    gpu_put32(job+64,0x3f800000);put64(job+72,VA+0x4000);
    gpu_put32(draw,0x803);put64(draw+16,VA+0x5400);
    put64(draw+48,VA+0x3400);put64(draw+56,VA+0x1200);put64(draw+96,VA+0x3100);
    put64(state,VA+0x2500);gpu_put32(state+16,0x08602201);
    gpu_put32(state+32,65535);gpu_put32(state+48,3<<15|1<<7);
    const float point[4]={0.25f,0.25f,0,1};memcpy(at(VA+0x5400),point,16);
    gpu_put32(at(VA+0x3400),0x12340000);gpu_put32(at(VA+0x3404),0x56780000);
    gpu_put32(at(VA+0x3408),0xabcd3c00);gpu_put32(at(VA+0x340c),0xef013c00);
    put64(at(VA+0x3410),destination);
    pack(at(VA+0x2500),0x70f02c,0x3d964,regbits(0,0,0,0,9,128),3,0,0);
    pack(at(VA+0x2510),0x701963,0x7532c,regbits(0,0,0,1,13,129),3,0,0);
    if(wide) {
        pack(at(VA+0x2520),0x70f02c,0x3d964,regbits(0,0,0,2,9,128),3,0,0);
        pack(at(VA+0x2530),0x701963,0x7532c,regbits(0,0,0,3,13,129),3,0,0);
    }
    pack(at(VA+(wide?0x2540:0x2520)),0x70e41c,wide?0x6126b:0x62e6b,
         regbits(0,0,0,0,8,130),0,6,0);
    uint64_t head=VA+0x200;return gpu_execute(e,&head,0);
}

static void tiler_context_validation(void)
{
    const uint32_t scheduling = (1u << 16) | (1u << 12) | 1u;
    for (unsigned pattern = 0; pattern <= 4; pattern++) {
        fixture();
        gpu_put32(at(VA + 0x4008), scheduling | (pattern << 13));
        gpu_put32(at(VA + 0x403c), 1u << 16); /* Weight7 */
        gpu_put32(at(VA + 0x4080), 1);        /* State.Word0 */
        GPUExec e = context();
        assert(point_tiler(&e, VA + 0x3000, false) == 1);
        assert(tiler(&e) == 1);
        assert(fragment(&e) == 1);
        /* The point's store changes the triangle's output from red to blue. */
        assert(gpu_u32(at(VA + 0x8000)) == 0xffff0000);
    }

    const struct { unsigned offset; uint32_t bits; } invalid[] = {
        {8, 5u << 13}, {8, 6u << 13}, {8, 7u << 13}, {8, 1u << 17},
        {16, 1}, {20, 1}, {32, 1}, {60, 1}, {64, 1}, {124, 1},
    };
    for (unsigned i = 0; i < sizeof(invalid) / sizeof(invalid[0]); i++) {
        fixture();
        gpu_put32(at(VA + 0x4000 + invalid[i].offset), invalid[i].bits);
        GPUExec e = context();
        assert(point_tiler(&e, VA + 0x3000, false) == 0x40);
        assert(tiler(&e) == 0x40);
        assert(fragment(&e) == 0x40);
        assert(gpu_u64(at(VA + 0x3000)) == 0x3c00000000003c00ULL);
        for (unsigned j = 0; j < 0x10000; j++) {
            assert(at(VA + 0x8000)[j] == 0xa5);
        }
    }
}

static void texture_fixture(bool tiled, bool linear_filter) {
    fixture();
    uint8_t *draw=at(VA)+128,*state=at(VA+0x1000);
    put64(draw+32,VA+0x5800);put64(draw+40,VA+0x5900);
    put64(draw+80,VA+0x5600);put64(draw+88,VA+0x5700);
    gpu_put32(state+8,0x10001);gpu_put32(state+12,0x10000);gpu_put32(state+60,0x4202);
    /* Public VAR_TEX preload: r0=packed RG, r1=packed BA. ATEST ALWAYS,
     * followed by an opaque export, assembled independently from ISA fields. */
    pack(at(VA+0x2000),0x701963,0xc8fc1,regbits(1,60,60,60,13,5),3,13,60);
    pack(at(VA+0x2010),0x701963,0xca961,regbits(3,60,0,48,13,8),0,9,0);
    put64(at(VA+0x5600),(VA+0x5500)|1);gpu_put32(at(VA+0x5608),4);gpu_put32(at(VA+0x560c),24);
    gpu_put32(at(VA+0x5700),207u<<22);
    const uint32_t uv[6]={0,0x00003c00,0x3c003c00,0,0x3c003c00,0x3c000000};
    memcpy(at(VA+0x5500),uv,sizeof(uv));
    uint8_t *tex=at(VA+0x5800),*samp=at(VA+0x5900);
    gpu_put32(tex,0x22u|(187u<<22));gpu_put32(tex+4,1|1<<16);
    gpu_put32(tex+8,0x688|(tiled?1:2)<<12);put64(tex+16,VA+0x5a00);
    gpu_put32(samp,linear_filter?0x42899901:0x5a899901);
    put64(at(VA+0x5a00),VA+0x18000);gpu_put32(at(VA+0x5a08),tiled?1024:16);
    const uint32_t colors[4]={0xff0000ff,0xff00ff00,0xffff0000,0xffffffff};
    for(unsigned y=0;y<2;y++)for(unsigned x=0;x<2;x++) {
        unsigned off=tiled?(((x^y)&1)|((y&1)<<1))*4:y*16+x*4;
        gpu_put32(at(VA+0x18000)+off,colors[y*2+x]);
    }
}

static void two_texture_fixture(void)
{
    texture_fixture(false,false);
    gpu_put32(at(VA+0x1008),0x20002);gpu_put32(at(VA+0x100c),0x20000);
    gpu_put32(at(VA+0x103c),0x42924202);
    memcpy(at(VA+0x5820),at(VA+0x5800),32);
    memcpy(at(VA+0x5920),at(VA+0x5900),32);
    put64(at(VA+0x5830),VA+0x5a10);put64(at(VA+0x5a10),VA+0x19000);
    gpu_put32(at(VA+0x5a18),16);
    const uint32_t second_colors[4]={0xff123456,0xffabcdef,0xff112233,0xff445566};
    memcpy(at(VA+0x19000),second_colors,8);memcpy(at(VA+0x19010),second_colors+2,8);
    put64(at(VA+0x5610),(VA+0x5580)|1);gpu_put32(at(VA+0x5618),4);gpu_put32(at(VA+0x561c),24);
    gpu_put32(at(VA+0x5708),(207u<<22)|1);
    const uint32_t reversed_uv[6]={0x3c003c00,0x3c000000,0,0x3c003c00,0,0x00003c00};
    memcpy(at(VA+0x5580),reversed_uv,sizeof(reversed_uv));
    pack(at(VA+0x2010),0x701963,0xca961,regbits(3,60,0,48,13,8),0,9,4);
}

static void pre_frame_fetch(void)
{
    texture_fixture(true, true);
    uint8_t *fb = at(VA + 0x6000), *dcd = at(VA + 0xb000);
    uint8_t *state = at(VA + 0x1000), *code = at(VA + 0x2000);
    memcpy(dcd + 128, at(VA) + 128, 128);
    gpu_put32(dcd + 128, 0x803);
    put64(fb + 24, VA + 0xb000);
    gpu_put32(fb, 1 << 3);
    gpu_put32(state + 12, 0);
    gpu_put32(state + 48, 1 << 15 | 1 << 11 | 1 << 7);
    gpu_put32(state + 60, 0);
    gpu_put32(state + 76, 1 << 24 | 237 << 12);
    gpu_put32(at(VA + 0x311c), 1 | 1 << 16);
    /* Split r59 into X/Y, set the staging LOD to zero, fetch via an
     * immediate texture/sampler pair, then export the four F32 channels. */
    pack(code, 0x701963, 0x3ccc0, regbits(27, 53, 0, 4, 0, 0), 3, 0, 0);
    pack(code + 16, 0x700cd0, 0x3d964, regbits(27, 37, 0, 5, 0, 0), 3, 0, 0);
    pack(code + 32, 0x701963, 0x3d96c, regbits(0, 0, 0, 0, 13, 0), 3, 0, 0);
    pack(code + 48, 0x701963, 0xd7108, regbits(4, 5, 0, 0, 8, 128), 3, 3, 0);
    pack(code + 64, 0x701963, 0xca961, regbits(3, 60, 0, 48, 13, 8), 0, 9, 0);
    uint8_t *uniform = at(VA + 0x3000);
    uint32_t fetch = (15u << 28) | (4u << 24) | (1u << 20) |
                     (2u << 18) | (6u << 12) | (1u << 11);
    gpu_put32(uniform, fetch);
    gpu_put32(at(VA + 0x5900), 0x5a899901 & ~(1u << 27));
    uint32_t image[4] = {0};
    GPUExec e = context();
    assert(gpu_pre_frame(&e, fb, 1, (uint8_t *)image, 2, 0, 2, 0, 2, NULL));
    assert(image[0] == 0xff0000ff && image[1] == 0xff00ff00);
    assert(image[2] == 0xffff0000 && image[3] == 0xffffffff);
    gpu_put32(uniform, fetch | (1u << 15)); /* Would require offset staging. */
    memset(image, 0, sizeof(image));
    assert(!gpu_pre_frame(&e, fb, 1, (uint8_t *)image, 2, 0, 2, 0, 2, NULL));
    assert(!image[0] && !image[1] && !image[2] && !image[3]);

    /* Stock tiled rectangle reloads put the byte pitch in surface word 3. */
    gpu_put32(uniform, fetch);
    gpu_put32(at(VA + 0x5800), 0x42u | (187u << 22));
    gpu_put32(at(VA + 0x5804), 1 | 16 << 16);
    gpu_put32(at(VA + 0x581c), 1 | 16 << 16);
    gpu_put32(at(VA + 0x5a08), 1);
    gpu_put32(at(VA + 0x5a0c), 2048);
    gpu_put32(at(VA + 0x311c), 1 | 16 << 16);
    /* Rectangle sampling uses pixel coordinates, so the sampler must select
     * unnormalized addressing. Clear bit 25 while keeping the linear filter. */
    gpu_put32(at(VA + 0x5900), 0x5a899901 & ~((1u << 27) | (1u << 25)));
    gpu_put32(at(VA + 0x18800), 0xffaabbcc);
    uint32_t rectangle[34] = {0};
    assert(gpu_pre_frame(&e, fb, 1, (uint8_t *)rectangle, 2, 0, 2, 16, 17, NULL));
    assert(rectangle[32] == 0xffaabbcc && rectangle[33] == 0);
#ifdef GEN5W_GPU_ACCEL
    /* The same position-fetch program reloads an accelerated strip. */
    gpu_put32(at(VA + 0x5804), 63 | 31 << 16);
    gpu_put32(at(VA + 0x5808), 0x2688);
    gpu_put32(at(VA + 0x581c), 63 | 31 << 16);
    gpu_put32(at(VA + 0x5a08), 256);
    gpu_put32(at(VA + 0x311c), 63 | 31 << 16);
    for (unsigned i = 0; i < 2048; i++) {
        gpu_put32(at(VA + 0x18000) + i * 4, i * 0x010203u);
    }
    uint32_t reference[2048] = {0}, accelerated[2048] = {0};
    GPUExec cpu = context();
    cpu.metal = NULL;
    assert(gpu_pre_frame(&cpu, fb, 1, (uint8_t *)reference, 64, 0, 64, 0, 32, NULL));
    e = context();
    assert(gpu_pre_frame(&e, fb, 1, (uint8_t *)accelerated, 64, 0, 64, 0, 32, NULL));
    assert(e.metal_pixels == 2048 && e.shader_tuples == cpu.shader_tuples);
    assert(!memcmp(reference, accelerated, sizeof(reference)));

    /* Add a non-identity F32 operation to exercise generic position/fetch. */
    memmove(code + 80, code + 64, 16);
    pack(code + 64, 0x701963, 0x20020, regbits(0, 0, 0, 0, 13, 129), 3, 0, 0);
    gpu_put32(uniform + 8, bi_uint(0.25f));
    gpu_put32(state + 48, 2 << 15 | 1 << 11 | 1 << 7);
    cpu = context();
    cpu.metal = NULL;
    assert(gpu_pre_frame(&cpu, fb, 1, (uint8_t *)reference, 64, 0, 64, 0, 32, NULL));
    e = context();
    assert(gpu_pre_frame(&e, fb, 1, (uint8_t *)accelerated, 64, 0, 64, 0, 32, NULL));
    assert(e.metal_pixels == 2048 && e.shader_tuples == cpu.shader_tuples);
    assert(!memcmp(reference, accelerated, sizeof(reference)));
    assert(accelerated[0] == 64);
#endif
}

static void pre_frame_coverage(unsigned mode)
{
    /* Green preload is clipped to the submitted tile and its own viewport.
     * The ordinary red draw covers the left side of the preload. */
    fixture();
    uint8_t *fb_pre = at(VA + 0x6000), *dcd = at(VA + 0xb000);
    memcpy(dcd + 128, at(VA) + 128, 128);
    gpu_put32(dcd + 128, 0x803);
    put64(dcd + 128 + 48, VA + 0x3300);
    put64(dcd + 128 + 56, VA + 0x1100);
    put64(dcd + 128 + 96, VA + 0x3140);
    put64(fb_pre + 24, VA + 0xb000);
    gpu_put32(fb_pre, mode << 3);
    memcpy(at(VA + 0x1100), at(VA + 0x1000), 80);
    gpu_put32(at(VA + 0x3300), 0x3c000000);
    gpu_put32(at(VA + 0x3304), 0x3c000000);
    gpu_put32(at(VA + 0x3158), 14 | 1 << 16);
    gpu_put32(at(VA + 0x315c), 54 | 2 << 16);
    gpu_put32(at(VA + 0x311c), 19 | 31 << 16);
    gpu_put32(at(VA + 0x120), 1);
    gpu_put32(at(VA + 0x124), 3 | (1u << 31));
    put64(at(VA + 0x130), VA + 0xb100);
    gpu_put32(at(VA + 0x138), 8);
    at(VA + 0xb100)[0] = 0x3;
    GPUExec pre = context();
    assert(tiler(&pre) == 1 && fragment(&pre) == 1);
    for (unsigned y = 0; y < 32; y++) {
        for (unsigned x = 0; x < 68; x++) {
            uint32_t expected = 0xa5a5a5a5;
            if (y < 16 && x >= 16 && x < (mode == 1 ? 64 : 32)) {
                expected = x < 20 ? 0xff0000ff :
                           x <= 54 && y >= 1 && y <= 2 ? 0xff00ff00 : 0xff332211;
            }
            assert(gpu_u32(at(VA + 0x8000) + y * 272 + x * 4) == expected);
        }
    }
}

#ifdef GEN5W_GPU_ACCEL
static void fragment_half_arithmetic(void)
{
    uint8_t *code = at(VA + 0x2000), *uniform = at(VA + 0x3000);
    memmove(code + 32, code, 32);
    /* HFMA on RG with clamp [0,1], then ADD on BA. */
    pack(code, 0x400000 | 2 << 9 | 2 << 11 | 2 << 19 | 3 << 15 | 4 << 3 | 5 << 6,
         0x3d964, regbits(0, 0, 0, 0, 9, 128), 3, 0, 0);
    pack(code + 16, 0x701963, 0xa0000 | 2 << 9 | 2 << 11 | 4 << 3,
         regbits(1, 1, 0, 1, 13, 129), 3, 0, 0);
    gpu_put32(uniform, 0xbc003e00);       /* RG *= (1.5, -1) */
    gpu_put32(uniform + 4, 0x3a00b000);   /* RG += (-0.125, 0.75) */
    gpu_put32(uniform + 8, 0x30003400);   /* BA += (0.25, 0.125) */
    gpu_put32(at(VA + 0x1030), 2 << 15 | 1 << 7);
}

static unsigned compare_rgba(const uint8_t *expected, const uint8_t *actual, size_t bytes,
                              unsigned tolerance)
{
    unsigned peak = 0;
    for (size_t i = 0; i < bytes; i++) {
        unsigned delta = abs((int)expected[i] - actual[i]);
        if (peak < delta) { peak = delta; }
    }
    if (peak > tolerance) {
        fprintf(stderr, "RGBA8 maximum error %u exceeds %u\n", peak, tolerance);
        abort();
    }
    return peak;
}

static void perspective_quad(unsigned width, unsigned height)
{
    const float positions[6][4] = {
        {-0.5f, -0.25f, 0, 1}, {width, 0, 0, 0.5f}, {width, height, 0, 2},
        {-0.5f, -0.25f, 0, 1}, {width, height, 0, 2}, {0, height, 0, 1},
    };
    memcpy(at(VA + 0x5000), positions, sizeof(positions));
}

#ifdef GEN5W_GPU_METAL
static void render_coverage_contract(void)
{
    const GPUMetalRender draw = {.width = 8, .height = 8, .color = 0xff6633dd};
    const GPUMetalVertex vertices[] = {
        {-1, 1, 1, 0, 0, 0, 0}, {1, 1, 1, 0, 0, 0, 0}, {1, -1, 1, 0, 0, 0, 0},
        {-1, 1, 1, 0, 0, 0, 0}, {1, -1, 1, 0, 0, 0, 0}, {-1, -1, 1, 0, 0, 0, 0},
    };
    uint32_t spans[10] = {0, 8};
    uint32_t image[64] = {0};
    for (unsigned row = 0; row < 8; row++) { spans[row + 2] = 2 | (6 << 16); }
    /* Simulate a coverage mismatch. Discarded hardware fragments must
     * contribute zero to the count, and a failed draw must leave no pixels. */
    assert(!gpu_metal_render(metal, &draw, vertices, 6, spans, 10, NULL, 0, NULL,
                             (uint8_t *)image, 32, NULL, NULL, 64));
    for (unsigned i = 0; i < 64; i++) { assert(!image[i]); }
    assert(gpu_metal_render(metal, &draw, vertices, 6, spans, 10, NULL, 0, NULL,
                            (uint8_t *)image, 32, NULL, NULL, 32));
    for (unsigned i = 0; i < 64; i++) {
        assert(image[i] == (i % 8 >= 2 && i % 8 < 6 ? draw.color : 0));
    }
}

static bool count_lowering(const void *opaque, GPUMetalProgramCode *code)
{
    unsigned *calls = (unsigned *)opaque;
    (*calls)++;
    code->op_count = 1;
    return true;
}

static void render_cache_contract(void)
{
    unsigned calls = 0;
    uint32_t clauses = 0;
    GPUMetalProgram *first = gpu_metal_get_program(metal, &clauses, sizeof(clauses),
                                                   0x4202, 128, count_lowering, &calls);
    assert(first && calls == 1);
    assert(first == gpu_metal_get_program(metal, &clauses, sizeof(clauses),
                                         0x4202, 128, count_lowering, &calls));
    clauses++;
    assert(first != gpu_metal_get_program(metal, &clauses, sizeof(clauses),
                                         0x4202, 128, count_lowering, &calls));
    assert(calls == 2);
}
#endif

static void accelerated_composite(void)
{
    uint8_t expected[sizeof(ram)];
    for (unsigned scene = 0; scene < 17; scene++) {
        GPUExec reference = {0};
        for (unsigned accelerated = 0; accelerated < 2; accelerated++) {
            if (scene == 6) {
                fixture();
            } else if (scene == 12) {
                two_texture_fixture();
            } else {
                texture_fixture(false, scene == 3 || scene == 7 || scene == 8 || scene >= 13);
            }
            uint8_t *blend = at(VA + 0x1040);
            uint8_t *fb = at(VA + 0x6000);
            if (scene == 1 || scene == 2) {
                gpu_put32(blend + 4, 0xf0d32d32);
                gpu_put32(blend + 8, 0x1a);
                for (unsigned i = 0; i < 4; i++) {
                    gpu_put32(at(VA + 0x18000) + (i / 2) * 16 + (i % 2) * 4,
                              scene == 1 ? 0x80071142 + i : 0x1a000016);
                    gpu_put32(fb + 176 + i * 4, scene == 1 ? 0x89523410 : 0xff000036);
                }
            }
            if (scene == 4) {
                put64(fb + 56, 0); /* Clear without a tiler context. */
            } else if (scene == 6) {
                gpu_put32(at(VA + 0x3004), 0x38000000);
                gpu_put32(blend + 4, 0xf0503503);
                gpu_put32(blend + 8, 0x1a);
            }
            if (scene == 7) {
                fragment_half_arithmetic();
                gpu_put32(at(VA + 0x5900), 0x42888801); /* Bilinear repeat */
                const uint32_t uv[6] = {0xb800b800, 0xb8003e00, 0x3e003e00,
                                        0xb800b800, 0x3e003e00, 0x3e00b800};
                memcpy(at(VA + 0x5500), uv, sizeof(uv));
                gpu_put32(blend, 0x87a30300); /* Force source alpha, with a blend constant. */
                gpu_put32(blend + 4, 0xb0e39791); /* Partial write, dst alpha factor. */
                gpu_put32(blend + 8, 0x1a);
                gpu_put32(at(VA + 0x500c) + 16, bi_uint(0.25f));
            }
            if (scene == 8 || scene == 10) {
                uint8_t *code = at(VA + 0x2000);
                gpu_put32(blend + 12, 1 << 24 | 237 << 12);
                gpu_put32(at(VA + 0x103c), 0x4002);
                memmove(code + 32, code, 32);
                /* R = 1 / (uniform - R), then scale it. With nearest filtering
                 * scene 10 hits R=1 and fails after the zero-texel probe. */
                pack(code, 0x701963, 0x200a0, regbits(0, 0, 0, 0, 13, 128), 3, 0, 0);
                pack(code + 16, 0x701963, 0x66000, regbits(0, 0, 0, 0, 13, 0), 3, 0, 0);
                if (scene == 8) {
                    /* Keep the reciprocal finite throughout the bilinear image. */
                    gpu_put32(at(VA + 0x3000), bi_uint(1.25f));
                } else {
                    gpu_put32(at(VA + 0x3000), bi_uint(1.0f));
                }
                memmove(code + 48, code + 32, 32);
                pack(code + 32, (4 << 3) | (3 << 6), 0x3d964,
                     regbits(0, 0, 0, 0, 9, 129), 3, 0, 0);
                gpu_put32(at(VA + 0x3008), bi_uint(0.125f));
                gpu_put32(at(VA + 0x1030), 2 << 15 | 1 << 7);
            }
            if (scene == 9) {
                gpu_put32(at(VA + 0x5808), 0x12688); /* Unsupported mipmap layout. */
            }
            if (scene == 11) {
                /* Ordered overlap through a sparse framebuffer tile map. */
                fragment_half_arithmetic();
                gpu_put32(at(VA + 32), 8);
                gpu_put32(at(VA + 52), 8);
                gpu_put32(at(VA + 0x124), 3 | 1u << 16 | 1u << 31);
                put64(at(VA + 0x130), VA + 0xb100);
                gpu_put32(at(VA + 0x138), 8);
                at(VA + 0xb100)[0] = 1;
                memcpy(at(VA + 0x5060), at(VA + 0x5000), 48);
                memcpy(at(VA + 0x5518), at(VA + 0x5500), 12);
                gpu_put32(at(VA + 0x560c), 36);
                gpu_put32(blend + 4, 0xf0503503);
                gpu_put32(blend + 8, 0x1a);
            }
            if (scene == 13 || scene == 14) {
                perspective_quad(64, 32);
                if (scene == 13) {
                    gpu_put32(at(VA + 0x5900), 0x42888901); /* Bilinear repeat. */
                } else {
                    gpu_put32(at(VA + 0x5900), 0x40899901); /* Unnormalized clamp. */
                    const uint32_t uv[6] = {0,0x00004000,0x40004000,0,0x40004000,0x40000000};
                    memcpy(at(VA + 0x5500), uv, sizeof(uv));
                }
            }
            if (scene >= 15) {
                fragment_half_arithmetic();
                gpu_put32(blend + 4, 0xf0503503);
                gpu_put32(blend + 8, 0x1a);
                if (scene == 16) {
                    gpu_put32(at(VA + 0x3008), 0x2c003200);
                }
            }
            GPUExec e = context();
            if (scene != 4) { assert(tiler(&e) == 1); }
            if (scene == 5) {
                /* The draw is eligible, but output validation faults. */
                put64(ram + 0x3000 + 9 * 8, (PA + 0x19000) | 0x4c3);
            }
            e = context();
            if (!accelerated) { e.metal = NULL; }
            assert(fragment(&e) == (scene == 5 ? 0x43 : scene == 9 || scene == 10 ? 0x40 : 1));
            if (accelerated) {
                unsigned tolerance = scene == 1 || scene == 2 ? 1 :
                                     scene >= 15 ? 3 : scene == 3 || scene >= 13 ? 2 : 0;
                size_t target = at(VA + 0x8000) - ram;
                assert(!memcmp(ram, expected, target));
                for (unsigned row = 0; row < 32; row++) {
                    size_t off = target + row * 272;
                    compare_rgba(expected + off, ram + off, 256, tolerance);
                    assert(!memcmp(ram + off + 256, expected + off + 256, 16));
                }
                size_t end = target + 272 * 32;
                assert(!memcmp(ram + end, expected + end, sizeof(ram) - end));
#ifdef GEN5W_GPU_METAL
                if (scene <= 3 || scene == 5 || scene >= 13) {
                    assert(e.metal_render_pixels && e.metal_render_pixels == e.raster_pixels);
                }
#endif
                assert(e.fault_status == reference.fault_status && e.fault_va == reference.fault_va);
                assert(e.bytes_written == reference.bytes_written && e.raster_pixels == reference.raster_pixels);
                assert(e.shader_tuples == reference.shader_tuples);
                if (scene == 4 || scene == 9 || scene == 10) {
                    assert(e.metal_pixels == 0);
                } else {
                    if (!e.metal_pixels || e.metal_pixels != e.raster_pixels) {
                        fprintf(stderr, "scene %u accelerated %u of %u pixels\n",
                                scene, e.metal_pixels, e.raster_pixels);
                        abort();
                    }
                }
                assert(e.metal_clears == (scene == 4 ? 1 : 0));
            } else {
                memcpy(expected, ram, sizeof(ram));
                reference = e;
            }
            assert((e.fault_status != 0) == (scene == 5));
        }
    }
}

static void perspective_mesh(void)
{
    enum { CELLS = 4, VERTICES = CELLS * CELLS * 6 };
    const unsigned corners[6][2] = {{0,0}, {1,0}, {1,1}, {0,0}, {1,1}, {0,1}};
    float positions[VERTICES][4];
    uint32_t varyings[VERTICES];
    unsigned i = 0;
    for (unsigned row = 0; row < CELLS; row++) {
        for (unsigned col = 0; col < CELLS; col++) {
            for (unsigned k = 0; k < 6; k++, i++) {
                unsigned x = col + corners[k][0], y = row + corners[k][1];
                positions[i][0] = x * 320 + (x && x < CELLS ? 0.25f * y : 0);
                positions[i][1] = y * 180 + (y && y < CELLS ? 0.25f * x : 0);
                positions[i][2] = 0;
                positions[i][3] = 0.5f + 0.25f * (x + y);
                varyings[i] = bi_float_to_half(bi_uint(x * 0.375f - 0.25f)) |
                              (uint32_t)bi_float_to_half(bi_uint(y * 0.375f - 0.25f)) << 16;
            }
        }
    }
    gpu_put32(at(VA + 32), VERTICES - 1);
    gpu_put32(at(VA + 52), VERTICES - 1);
    put64(at(VA + 128 + 16), VA + 0x7000);
    memcpy(at(VA + 0x7000), positions, sizeof(positions));
    put64(at(VA + 0x5600), (VA + 0x19000) | 1);
    gpu_put32(at(VA + 0x560c), sizeof(varyings));
    memcpy(at(VA + 0x19000), varyings, sizeof(varyings));
}

static void shader_benchmark_fixture(bool perspective, int trial)
{
    texture_fixture(false, true);
    fragment_half_arithmetic();
    uint8_t *fb = at(VA + 0x6000), *blend = at(VA + 0x1040);
    uint32_t extent = 1279 | 719 << 16;
    gpu_put32(at(VA + 0x311c), extent);
    gpu_put32(at(VA + 0x400c), extent);
    gpu_put32(fb + 32, extent);
    gpu_put32(fb + 40, extent);
    gpu_put32(at(VA + 0x124), 79 | 44 << 16);
    put64(fb + 160, VA + 0x200000);
    gpu_put32(fb + 168, 1280 * 4);
    put64(ram + 0x2008, BENCH_PA | 0x441);
    put64(ram + 0x2010, (BENCH_PA + 0x200000) | 0x441);
    const float positions[6][4] = {{0,0,0,1}, {1280,0,0,1}, {1280,720,0,1},
                                   {0,0,0,1}, {1280,720,0,1}, {0,720,0,1}};
    memcpy(at(VA + 0x5000), positions, sizeof(positions));
    if (perspective) {
        perspective_mesh();
        gpu_put32(at(VA + 0x5900), 0x42888901);
    }
    gpu_put32(blend + 4, 0xf0503503);
    gpu_put32(blend + 8, 0x1a);
    /* Reuse the decoded program and host pipeline across uniform changes. */
    gpu_put32(at(VA + 0x3008), trial & 1 ? 0x30003400 : 0x2c003200);
    memset(bench_target, 0xa5, BENCH_SIZE);
}

static int compare_time(const void *a, const void *b)
{
    double left = *(const double *)a, right = *(const double *)b;
    return (left > right) - (left < right);
}

static uint64_t monotonic_ns(void)
{
#ifdef _WIN32
    LARGE_INTEGER freq, now;
    QueryPerformanceFrequency(&freq);
    QueryPerformanceCounter(&now);
    return (uint64_t)(now.QuadPart / freq.QuadPart) * 1000000000 +
           (uint64_t)(now.QuadPart % freq.QuadPart) * 1000000000 / freq.QuadPart;
#elif defined(__APPLE__)
    return clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
#else
    struct timespec now;
    assert(clock_gettime(CLOCK_MONOTONIC, &now) == 0);
    return (uint64_t)now.tv_sec * 1000000000 + now.tv_nsec;
#endif
}

static void shader_benchmark(bool perspective)
{
    enum { TRIALS = 7 };
    double times[2][TRIALS];
    unsigned peak = 0;
    const char *backend = "GPU";
#ifdef GEN5W_VULKAN
    if (perspective) { backend = "Vulkan (CPU fallback)"; }
#endif
    bench_target = malloc(BENCH_SIZE);
    uint8_t *reference = malloc(BENCH_SIZE);
    assert(bench_target && reference);
    for (int trial = -1; trial < TRIALS; trial++) {
        for (unsigned accelerated = 0; accelerated < 2; accelerated++) {
            shader_benchmark_fixture(perspective, trial);
            GPUExec e = context();
            assert(tiler(&e) == 1);
            e = context();
            if (!accelerated) { e.metal = NULL; }
            uint64_t start = monotonic_ns();
            assert(fragment(&e) == 1);
            uint64_t elapsed = monotonic_ns() - start;
            assert(e.raster_pixels == 1280 * 720);
            if (accelerated) {
#ifdef GEN5W_GPU_METAL
                assert(e.metal_pixels == e.raster_pixels);
                assert(e.metal_render_pixels == e.raster_pixels);
#else
                /* Large perspective draws deliberately fall back on Vulkan. */
                assert(e.metal_pixels == (perspective ? 0 : e.raster_pixels));
#endif
                unsigned error = compare_rgba(reference, bench_target, BENCH_SIZE, 3);
                if (peak < error) { peak = error; }
            } else {
                assert(e.metal_pixels == 0);
                memcpy(reference, bench_target, BENCH_SIZE);
            }
            if (trial >= 0) { times[accelerated][trial] = elapsed / 1e6; }
        }
    }
    for (unsigned i = 0; i < 2; i++) {
        qsort(times[i], TRIALS, sizeof(double), compare_time);
    }
    double cpu = times[0][TRIALS / 2], gpu = times[1][TRIALS / 2];
    printf("1280x720 %s, bilinear + FP16 ALU + blend, max RGBA8 error %u: "
           "CPU %.2f ms, %s %.2f ms (%.2fx), median of %u warmed fragment jobs\n",
           perspective ? "32-triangle perspective mesh" : "UI composite",
           peak, cpu, backend, gpu, cpu / gpu, TRIALS);
    free(reference);
    free(bench_target);
    bench_target = NULL;
}
#endif

#ifdef GEN5W_VULKAN
/* Distinguish an incapable host from a backend that failed to initialize. */
static bool vulkan_compute_device(PFN_vkGetInstanceProcAddr get_proc, VkInstance instance)
{
#define LOAD_VK(name) \
    PFN_##name name = (PFN_##name)get_proc(instance, #name); \
    assert(name)
    LOAD_VK(vkEnumeratePhysicalDevices);
    LOAD_VK(vkGetPhysicalDeviceProperties);
    LOAD_VK(vkGetPhysicalDeviceFeatures2);
    LOAD_VK(vkGetPhysicalDeviceQueueFamilyProperties);
#undef LOAD_VK
    uint32_t count;
    assert(vkEnumeratePhysicalDevices(instance, &count, NULL) == VK_SUCCESS);
    if (!count) { return false; }
    g_autofree VkPhysicalDevice *devices = g_new(VkPhysicalDevice, count);
    assert(vkEnumeratePhysicalDevices(instance, &count, devices) == VK_SUCCESS);
    for (uint32_t i = 0; i < count; i++) {
        VkPhysicalDeviceProperties properties;
        vkGetPhysicalDeviceProperties(devices[i], &properties);
        if (properties.apiVersion < VK_API_VERSION_1_1) { continue; }
        VkPhysicalDeviceScalarBlockLayoutFeatures scalar = {
            .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_SCALAR_BLOCK_LAYOUT_FEATURES,
        };
        VkPhysicalDeviceFeatures2 features = {
            .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_FEATURES_2, .pNext = &scalar,
        };
        vkGetPhysicalDeviceFeatures2(devices[i], &features);
        if (!scalar.scalarBlockLayout || !features.features.shaderInt64) { continue; }

        uint32_t families;
        vkGetPhysicalDeviceQueueFamilyProperties(devices[i], &families, NULL);
        g_autofree VkQueueFamilyProperties *queues = g_new(VkQueueFamilyProperties, families);
        vkGetPhysicalDeviceQueueFamilyProperties(devices[i], &families, queues);
        for (uint32_t j = 0; j < families; j++) {
            if (queues[j].queueCount && (queues[j].queueFlags & VK_QUEUE_COMPUTE_BIT)) {
                return true;
            }
        }
    }
    return false;
}

static bool vulkan_available(void)
{
#ifdef _WIN32
    const char *loader = "vulkan-1.dll";
#else
    const char *loader = "libvulkan.so.1";
#endif
    GModule *module = g_module_open(loader, G_MODULE_BIND_LOCAL);
    if (!module) { return false; }
    gpointer symbol;
    assert(g_module_symbol(module, "vkGetInstanceProcAddr", &symbol) && symbol);
    PFN_vkGetInstanceProcAddr get_proc = (PFN_vkGetInstanceProcAddr)symbol;
    PFN_vkEnumerateInstanceVersion get_version =
        (PFN_vkEnumerateInstanceVersion)get_proc(NULL, "vkEnumerateInstanceVersion");
    uint32_t version = VK_API_VERSION_1_0;
    bool available = false;
    if (get_version) { assert(get_version(&version) == VK_SUCCESS); }
    if (version >= VK_API_VERSION_1_1) {
        PFN_vkCreateInstance create = (PFN_vkCreateInstance)get_proc(NULL, "vkCreateInstance");
        assert(create);
        VkApplicationInfo app = {
            .sType = VK_STRUCTURE_TYPE_APPLICATION_INFO,
            .apiVersion = MIN(version, VK_API_VERSION_1_2),
        };
        VkInstanceCreateInfo info = {
            .sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO, .pApplicationInfo = &app,
        };
        VkInstance instance;
        VkResult result = create(&info, NULL, &instance);
        if (result != VK_ERROR_INCOMPATIBLE_DRIVER) {
            assert(result == VK_SUCCESS);
            PFN_vkDestroyInstance destroy =
                (PFN_vkDestroyInstance)get_proc(instance, "vkDestroyInstance");
            assert(destroy);
            available = vulkan_compute_device(get_proc, instance);
            destroy(instance, NULL);
        }
    }
    g_module_close(module);
    return available;
}
#endif

int main(int argc, char **argv) {
#ifdef GEN5W_GPU_ACCEL
    metal = gpu_metal_create();
#ifdef GEN5W_VULKAN
    if (!metal && !vulkan_available()) { return 77; }
#endif
    assert(metal);
    if (argc == 2 && !strcmp(argv[1], "--benchmark")) {
        shader_benchmark(false);
        shader_benchmark(true);
        gpu_metal_destroy(metal);
        return 0;
    }
#ifdef GEN5W_GPU_METAL
    render_coverage_contract();
    render_cache_contract();
#endif
    accelerated_composite();
#endif
    tiler_context_validation();
    pre_frame_fetch();
    pre_frame_coverage(1);
    pre_frame_coverage(2);
    GPUExec e;
    /* Indexed topology must produce the same pixels, with signed base vertex
     * applied before bounded vertex/varying fetches. */
    for(unsigned type=1;type<=3;type++) {
        fixture();
        gpu_put32(at(VA)+40,gpu_u32(at(VA)+40)|(type<<8));
        gpu_put32(at(VA)+44,0xffffffffu);
        put64(at(VA)+56,VA+0x7000);
        unsigned bytes=1u<<(type-1);
        const unsigned order[6]={4,5,6,1,2,3};
        for(unsigned i=0;i<6;i++)for(unsigned b=0;b<bytes;b++)
            at(VA+0x7000)[i*bytes+b]=order[i]>>(b*8);
        e=context();assert(tiler(&e)==1 && e.tiler_triangles==2);
        e=context();assert(fragment(&e)==1);
        for(unsigned y=0;y<32;y++)for(unsigned x=0;x<64;x++)
            assert(gpu_u32(at(VA+0x8000)+y*272+x*4)==0xff0000ff);
        fixture();
        gpu_put32(at(VA)+40,gpu_u32(at(VA)+40)|(type<<8));
        put64(at(VA)+56,VA+0x7000);
        at(VA+0x7000)[0]=6; /* Outside the six-vertex output buffer. */
        e=context();assert(tiler(&e)==0x40 && !gpu_pipeline_pending(&pipeline));
        gpu_put32(at(VA)+40,gpu_u32(at(VA)+40)|(1u<<19));
        e=context();assert(tiler(&e)==0x40); /* Restart is still unsupported. */
    }

    texture_fixture(false, false); e=context();
    /* Execute explicit center-varying and TEXS messages, without a preload.
     * Separate clauses make staging visibility and source routing observable. */
    pack(at(VA+0x2000),0x701963,0x50928,regbits(2,1,0,48,8,0),3,1,2);
    pack(at(VA+0x2010),0x701963,0xda008,regbits(2,3,0,48,8,0),3,3,0);
    pack(at(VA+0x2020),0x701963,0xc8fc1,regbits(1,60,60,60,13,5),3,13,60);
    pack(at(VA+0x2030),0x701963,0xca961,regbits(3,60,0,48,13,8),0,9,0);
    gpu_put32(at(VA+0x1000)+60,0);
    gpu_put32(at(VA+0x1000)+48,gpu_u32(at(VA+0x1000)+48)|(1u<<13));
    gpu_put32(at(VA+0x1000)+32,gpu_u32(at(VA+0x1000)+32)|0xc00000);
    gpu_put32(at(VA+0x1000)+8,0x80008);
    gpu_put32(at(VA+0x1000)+12,6u<<16);
    memcpy(at(VA+0x5700)+5*8,at(VA+0x5700),8);
    gpu_put32(at(VA+0x5700)+5*8,gpu_u32(at(VA+0x5700)+5*8)|(16u<<10));
    /* Nonindexed draws do not read the restart index or vertex attributes. */
    gpu_put32(at(VA)+40,gpu_u32(at(VA)+40)|(3u<<19));
    gpu_put32(at(VA)+48,65535);
    put64(at(VA)+128+64,VA+0xdead000);
    put64(at(VA)+128+72,VA+0xbeef000);
    GPUDraw explicit_draw={.textured=true};
    memcpy(explicit_draw.draw,at(VA)+128,128);
    memcpy(explicit_draw.state,at(VA+0x1000),64);
    GPUFragmentProgram explicit_program={0}; GPUTexture explicit_texture={0};
    assert(gpu_fragment_program(&e,&explicit_draw,&explicit_program));
    assert(gpu_texture_load(&e,explicit_draw.draw,&explicit_texture));
    uint32_t explicit_color,explicit_words[2];
    assert(gpu_run_fragment_inputs(&e,&explicit_program,NULL,explicit_draw.state,
        &explicit_color,explicit_words,&explicit_texture,0.75f,0.25f));
    assert(explicit_color==0xff00ff00);
    assert(explicit_program.direct_texture_export);
    GPUFragmentProgram f32_program=explicit_program;
    f32_program.export_format=1;f32_program.direct_texture_export=false;
    f32_program.clauses[1].instrs[0].add_bits=
        (f32_program.clauses[1].instrs[0].add_bits&~0xfc000u)|0x58000;
    assert(gpu_fragment_prepare(&f32_program));
    uint32_t f32_words[4];
    assert(gpu_run_fragment_inputs(&e,&f32_program,NULL,explicit_draw.state,
        &explicit_color,f32_words,&explicit_texture,0.75f,0.25f));
    assert(explicit_color==0xff00ff00 && f32_words[1]==0x3f800000 && f32_words[3]==0x3f800000);

    BITuple saved_sample=explicit_program.clauses[0].instrs[0];
    uint32_t saved_uniform=explicit_program.p.uniforms[0];
    explicit_program.p.uniforms[0]=1u<<16;
    explicit_program.clauses[0].instrs[0].add_bits=0x5092c;
    explicit_program.clauses[0].instrs[0].reg_bits=regbits(2,1,0,48,8,128);
    assert(gpu_fragment_prepare(&explicit_program));
    assert(!gpu_fragment_identity_export(&explicit_program));
    assert(!gpu_run_fragment_inputs(&e,&explicit_program,NULL,explicit_draw.state,
        &explicit_color,explicit_words,&explicit_texture,0.75f,0.25f));
    explicit_program.clauses[0].instrs[0]=saved_sample;
    explicit_program.p.uniforms[0]=saved_uniform;
    assert(gpu_fragment_prepare(&explicit_program));

    GPUFragmentProgram *identity=malloc(sizeof(*identity)); assert(identity);
    *identity=explicit_program; identity->count=6;
    identity->clauses[4]=identity->clauses[2]; identity->clauses[5]=identity->clauses[3];
    for (unsigned k=0;k<2;k++) {
        BIClause *c=&identity->clauses[2+k]; memset(c,0,sizeof(*c));
        c->count=1;c->header=3u<<11;
        c->instrs[0]=(BITuple){.fma_bits=0x6d9418,.add_bits=0x3d964,
            .reg_bits=regbits(k,k,0,k,9,0)};
    }
    assert(gpu_fragment_prepare(identity)); assert(gpu_fragment_identity_export(identity));
    for (unsigned value=0;value<256;value++) {
        uint32_t pixel=0xff000000|value|((255-value)<<8)|((value^85)<<16);
        uint32_t pixels[4]={pixel,pixel,pixel,pixel};
        GPUTexture uniform=explicit_texture;uniform.pixels=(uint8_t*)pixels;
        assert(gpu_run_fragment_inputs(&e,identity,NULL,explicit_draw.state,
            &explicit_color,explicit_words,&uniform,0.75f,0.25f));
        assert(explicit_color==pixel);
    }
    identity->clauses[2].instrs[0].fma_bits|=1u<<7;
    assert(gpu_fragment_prepare(identity)); assert(!gpu_fragment_identity_export(identity));
    free(identity);
    /* An ATEST message may precede ordinary ALU tuples in its clause. */
    explicit_program.clauses[2].count=2;
    explicit_program.clauses[2].instrs[0].reg_bits=regbits(1,60,60,60,8,5);
    explicit_program.clauses[2].instrs[1]=(BITuple){.fma_bits=0x701963,
        .add_bits=0x3d964,.reg_bits=regbits(0,0,0,0,0,0)};
    assert(gpu_fragment_prepare(&explicit_program));
    assert(gpu_run_fragment_inputs(&e,&explicit_program,NULL,explicit_draw.state,
        &explicit_color,explicit_words,&explicit_texture,0.75f,0.25f));
    assert(explicit_color==0xff00ff00);
    /* A nonfinite coordinate or unsupported texture index fails before export. */
    assert(!gpu_run_fragment_inputs(&e,&explicit_program,NULL,explicit_draw.state,
        &explicit_color,explicit_words,&explicit_texture,NAN,0.25f));
    explicit_program.clauses[1].instrs[0].add_bits |= 1u << 6;
    assert(!gpu_run_fragment_inputs(&e,&explicit_program,NULL,explicit_draw.state,
        &explicit_color,explicit_words,&explicit_texture,0.75f,0.25f));
    explicit_program.clauses[1].instrs[0].add_bits &= ~(1u << 6);
    free(explicit_texture.pixels);
    assert(tiler(&e)==1); e=context(); assert(fragment(&e)==1);
    assert(gpu_u32(at(VA+0x8000))==0xff0000ff);
    assert(gpu_u32(at(VA+0x8000)+63*4)==0xff00ff00);
    /* A shader edit after tiling cannot reinterpret another varying's data. */
    e=context(); assert(tiler(&e)==1);
    pack(at(VA+0x2000),0x701963,0x50923,regbits(0,0,0,48,8,0),3,1,2);
    e=context(); assert(fragment(&e)==0x40);



    fixture();e=context();assert(tiler(&e)==1 && e.tiler_triangles==2 && e.bytes_written==4);
    assert(gpu_pipeline_pending(&pipeline));
    for(unsigned i=0;i<0x10000;i++)assert(at(VA+0x8000)[i]==0xa5);
    /* A separate submission retains the opaque tiler intermediate. */
    e=context();assert(fragment(&e)==1 && e.raster_pixels==64*32 && e.bytes_written==64*32*4+4);
    linear_expected(0,0,64,32);assert(!gpu_pipeline_pending(&pipeline));
    stencil_mask_and_writeback();
    /* Fixed-function source-over of half-alpha red on the clear color.
     * RGB = destination + (source-destination)*source alpha; alpha likewise. */
    fixture();
    gpu_put32(at(VA+0x3004),0x38000000);
    gpu_put32(at(VA+0x1040),0xa01);
    gpu_put32(at(VA+0x1044),0xf0503503);
    gpu_put32(at(VA+0x1048),0x1a);
    e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==1);
    for(unsigned y=0;y<32;y++)for(unsigned x=0;x<64;x++)
        assert(gpu_u32(at(VA+0x8000)+y*272+x*4)==0xbf1a1188);
    /* Opaque export permits the precision-rounding flag: conversion to RGBA8
     * already performs it, for every representable output channel value. */
    uint8_t opaque_round[16]={0};
    gpu_put32(opaque_round,0xa00);gpu_put32(opaque_round+4,0xf0122122);
    gpu_put32(opaque_round+8,0x19);gpu_put32(opaque_round+12,237<<12);
    assert(gpu_blend_valid(opaque_round));
    for(unsigned c=0;c<256;c++) {
        uint32_t h=bi_float_to_half(bi_uint((float)c/255.0f));
        uint32_t words[2]={h|(h<<16),h|(h<<16)};
        assert(gpu_blend_pixel(opaque_round,words,0x12345678)==c*0x01010101u);
    }
    gpu_put32(opaque_round,0xe00);assert(!gpu_blend_valid(opaque_round)); /* sRGB */
    gpu_put32(opaque_round,0xa01);assert(!gpu_blend_valid(opaque_round)); /* dst */
    gpu_put32(opaque_round,0xa00);
    gpu_put32(opaque_round+12,(237u<<12)|(1u<<24));
    assert(gpu_blend_valid(opaque_round));
    for(unsigned c=0;c<256;c++) {
        uint32_t f=bi_uint((float)c/255.0f),words[4]={f,f,f,f};
        assert(gpu_blend_pixel(opaque_round,words,0x12345678)==c*0x01010101u);
    }
    gpu_put32(opaque_round+12,(237u<<12)|(2u<<24));
    assert(!gpu_blend_valid(opaque_round)); /* Integer exports stay unsupported. */
    /* F32 VAR_TEX preload and BLEND export use four registers, while F16
     * uses two packed words. Both produce exact nearest RGBA8 texels. */
    for(unsigned tiled=0;tiled<2;tiled++) {
        texture_fixture(tiled,false);e=context();assert(tiler(&e)==1);
        e=context();assert(fragment(&e)==1);
        uint8_t expected[32*272];memcpy(expected,at(VA+0x8000),sizeof(expected));
        texture_fixture(tiled,false);
        gpu_put32(at(VA+0x104c),(237u<<12)|(1u<<24));
        gpu_put32(at(VA+0x1000)+60,gpu_u32(at(VA+0x1000)+60)&~(1u<<9));
        e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==1);
        assert(!memcmp(expected,at(VA+0x8000),sizeof(expected)));
    }
    /* Oversized screen-covering quads remain bounded by the viewport;
     * the fixed-point edge arithmetic must not overflow at the guard band. */
    fixture();
    const float oversized[4][4]={{-1,-1,0,1},{-1,65536,0,1},
                                {65536,-1,0,1},{65536,65536,0,1}};
    memcpy(at(VA+0x5000),oversized,sizeof(oversized));
    gpu_put32(at(VA)+32,3);gpu_put32(at(VA)+52,3);
    gpu_put32(at(VA)+40,10 | (3u<<16) | (6u<<26));
    e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==1);
    linear_expected(0,0,64,32);
    fixture();gpu_put32(at(VA+0x5000),bi_uint(131072.0f));
    e=context();assert(tiler(&e)==0x40);
    /* Color masks preserve destination channels, including alpha. */
    uint8_t blend_test[16]={0};
    gpu_put32(blend_test,0xa01);gpu_put32(blend_test+4,0x10503503);
    gpu_put32(blend_test+8,0x1a);gpu_put32(blend_test+12,237<<12);
    assert(gpu_blend_valid(blend_test));
    uint32_t blend_words[2]={0x00003400,0x38000000};
    assert(gpu_blend_pixel(blend_test,blend_words,0xff332211)==0xff332228);
    gpu_put32(blend_test+4,0x10503507);assert(!gpu_blend_valid(blend_test));
    /* Real interpolated, textured shader draws, both memory layouts. */
    for(unsigned variant=0;variant<4;variant++) {
        texture_fixture(variant&1,false);
        if(variant&2) {
            gpu_put32(at(VA+0x1040),0xa01);gpu_put32(at(VA+0x1044),0xf0503503);
            gpu_put32(at(VA+0x1048),0x1a);
        }
        e=context();assert(tiler(&e)==1);
        e=context();assert(fragment(&e)==1 && e.raster_pixels==2048);
        const uint32_t colors[4]={0xff0000ff,0xff00ff00,0xffff0000,0xffffffff};
        for(unsigned y=0;y<32;y++)for(unsigned x=0;x<64;x++)
            assert(gpu_u32(at(VA+0x8000)+y*272+x*4)==colors[(y>=16)*2+(x>=32)]);
    }
    /* Two VAR_TEX messages preload r0:r1 and r4:r5, with independent UVs.
     * Export the second message so accidentally reusing the first is visible. */
    two_texture_fixture();
    const uint32_t second_colors[4]={0xff123456,0xffabcdef,0xff112233,0xff445566};
    e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==1);
    for(unsigned y=0;y<32;y++)for(unsigned x=0;x<64;x++)
        assert(gpu_u32(at(VA+0x8000)+y*272+x*4)==second_colors[(y<16)*2+(x<32)]);
    /* A scalar LD_VAR in message slot two fills r4 without sampling another
     * texture. Copy it into red while retaining blue and alpha from r1. */
    texture_fixture(false,false);
    gpu_put32(at(VA+0x100c),0x20000);
    gpu_put32(at(VA+0x103c),0x02114202);
    put64(at(VA+0x5610),(VA+0x5580)|1);
    gpu_put32(at(VA+0x5618),2);gpu_put32(at(VA+0x561c),12);
    gpu_put32(at(VA+0x5708),(199u<<22)|1);
    const uint16_t red_ramp[6]={0,0x3c00,0x3c00,0,0x3c00,0};
    memcpy(at(VA+0x5580),red_ramp,sizeof(red_ramp));
    pack(at(VA+0x2000),0x701963,0x3d968,regbits(4,60,0,0,6,0),3,0,0);
    e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==1);
    for(unsigned x=0;x<64;x++) {
        unsigned red=(unsigned)bi_round_even(
            bi_float(bi_half_to_float(bi_float_to_half(bi_uint((x+0.5f)/64))))*255);
        assert(gpu_u32(at(VA+0x8000)+x*4)==(0xff000000u|red));
    }
    for(unsigned pointer=32;pointer<=40;pointer+=8) {
        texture_fixture(false,false);put64(at(VA)+128+pointer,UINT64_MAX-31);
        e=context();GPUTexture invalid={0};
        assert(!gpu_texture_load_index(&e,at(VA)+128,1,&invalid));
        assert(e.fault_va==UINT64_MAX-31 && !invalid.pixels);
    }
    /* A8 with 000A component order retains alpha and produces zero RGB. */
    for(unsigned tiled=0;tiled<2;tiled++) {
        texture_fixture(tiled,false);
        gpu_put32(at(VA+0x5800),0x22u|(229u<<10)|(26u<<22));
        const unsigned alpha[4]={0,63,127,255};
        for(unsigned y=0;y<2;y++)for(unsigned x=0;x<2;x++)
            at(VA+0x18000)[tiled?gpu_u_order(x,y):y*16+x]=alpha[y*2+x];
        e=context();GPUTexture mask={0};assert(gpu_texture_load(&e,at(VA)+128,&mask));
        for(unsigned y=0;y<2;y++)for(unsigned x=0;x<2;x++) {
            uint32_t color;assert(gpu_texture_nearest(&mask,(x+0.5f)/2,(y+0.5f)/2,&color));
            assert(color==(uint32_t)alpha[y*2+x]<<24);
        }
        free(mask.pixels);
    }
    /* Rectangle coordinates are pixels, not normalized UVs. Compare both
     * filters against ordinary 2D sampling and check descriptor rejection. */
    for(unsigned linear=0;linear<2;linear++) {
        texture_fixture(false,linear);e=context();
        GPUTexture normalized={0},rectangle={0};
        assert(gpu_texture_load(&e,at(VA)+128,&normalized));
        gpu_put32(at(VA+0x5800),0x42u|(187u<<22));
        gpu_put32(at(VA+0x581c),gpu_u32(at(VA+0x5804)));
        gpu_put32(at(VA+0x5900),gpu_u32(at(VA+0x5900))&~((1u<<25)|(1u<<23)));
        assert(gpu_texture_load(&e,at(VA)+128,&rectangle));
        assert(rectangle.unnormalized);
        const float coords[]={-FLT_MAX,-1,0,0.25f,0.5f,0.75f,1,2,FLT_MAX};
        for(unsigned y=0;y<sizeof(coords)/sizeof(*coords);y++)
            for(unsigned x=0;x<sizeof(coords)/sizeof(*coords);x++) {
                uint32_t a[2],b[2];
                float u=coords[x],v=coords[y];
                assert(gpu_texture_sample(&normalized,u,v,a));
                assert(gpu_texture_sample(&rectangle,u>FLT_MAX/2?FLT_MAX:u<-FLT_MAX/2?-FLT_MAX:u*2,
                    v>FLT_MAX/2?FLT_MAX:v<-FLT_MAX/2?-FLT_MAX:v*2,b));
                assert(!memcmp(a,b,sizeof(a)));
            }
        free(normalized.pixels);free(rectangle.pixels);
        rectangle=(GPUTexture){0};
        gpu_put32(at(VA+0x581c),0);assert(!gpu_texture_load(&e,at(VA)+128,&rectangle));
        gpu_put32(at(VA+0x581c),gpu_u32(at(VA+0x5804)));
        gpu_put32(at(VA+0x5900),gpu_u32(at(VA+0x5900))|(1u<<25));
        assert(!gpu_texture_load(&e,at(VA)+128,&rectangle));
    }
    /* Repeat wraps each bilinear tap, including the opposite edge at u=0.
     * Negative and huge coordinates are reduced before integer conversion. */
    texture_fixture(false,false);
    gpu_put32(at(VA+0x5900),0x5a888801);
    e=context();GPUTexture repeat={0};
    assert(gpu_texture_load(&e,at(VA)+128,&repeat));
    uint32_t repeat_color,repeat_words[2];
    assert(gpu_texture_nearest(&repeat,-0.75f,1.25f,&repeat_color) && repeat_color==0xff0000ff);
    assert(gpu_texture_nearest(&repeat,-0.25f,-0.25f,&repeat_color) && repeat_color==0xffffffff);
    assert(gpu_texture_nearest(&repeat,FLT_MAX,-FLT_MAX,&repeat_color) && repeat_color==0xff0000ff);
    repeat.nearest=false;
    assert(gpu_texture_sample(&repeat,0,0,repeat_words));
    assert(gpu_export_half(repeat_words,&repeat_color) && repeat_color==0xff808080);
    free(repeat.pixels);
    gpu_put32(at(VA+0x5900),0x5a8b8801);repeat=(GPUTexture){0};
    assert(!gpu_texture_load(&e,at(VA)+128,&repeat) && !repeat.pixels);
    /* All 256 UNORM8 values survive the optimized FP16 round-trip exactly. */
    for(unsigned c=0;c<256;c++) {
        float f=c/255.0f;uint32_t words[2],color;
        uint16_t h=bi_float_to_half(bi_uint(f));words[0]=words[1]=h|(uint32_t)h<<16;
        assert(gpu_export_half(words,&color) && color==c*0x01010101u);
    }
    /* Every FP16 encoding in every lane agrees with the original F32 export,
     * including ties, subnormals, signed zero and nonfinite rejection. */
    for (unsigned h = 0; h < 65536; h++) {
        for (unsigned lane = 0; lane < 4; lane++) {
            uint32_t halves[2] = {0x3c003c00, 0x3c003c00};
            uint32_t floats[4] = {0x3f800000, 0x3f800000, 0x3f800000, 0x3f800000};
            unsigned shift = (lane & 1) * 16;
            halves[lane / 2] = (halves[lane / 2] & ~(65535u << shift)) | h << shift;
            floats[lane] = bi_half_to_float(h);
            uint32_t expected = 0x12345678, actual = expected;
            bool valid = gpu_export_color(floats, 1, &expected);
            assert(gpu_export_half(halves, &actual) == valid);
            assert(actual == expected);
            actual = 0x12345678;
            assert(gpu_export_color(halves, 0, &actual) == valid && actual == expected);
        }
    }
    /* A third NOP clause forces the generic evaluator: same colored pixels. */
    texture_fixture(false,false);
    memmove(at(VA+0x2010),at(VA+0x2000),32);
    pack(at(VA+0x2000),0x701963,0x3d964,regbits(0,0,0,0,8,0),3,0,0);
    e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==1);
    assert(gpu_u32(at(VA+0x8000))==0xff0000ff);
    assert(gpu_u32(at(VA+0x8000)+31*272+63*4)==0xffffffff);
    /* Perspective correction uses reciprocal clip W, not affine UVs. */
    texture_fixture(false,false);
    for(unsigned i=0;i<6;i++) {
        bool right=i==1 || i==2 || i==4;
        gpu_put32(at(VA+0x500c)+i*16,right?0x3e800000:0x3f800000);
    }
    e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==1);
    assert(gpu_u32(at(VA+0x8000)+8*272+48*4)==0xff0000ff);
    assert(gpu_u32(at(VA+0x8000)+8*272+56*4)==0xff00ff00);
    /* A physically aliased store is visible when the following texture is
     * snapshotted at fragment execution, rather than when its tiler runs. */
    texture_fixture(false,false);
    put64(ram+0x3000+0x19*8,(PA+0x28000)|0x443);
    e=context();assert(point_tiler(&e,VA+0x19000,false)==1);
    e=context();assert(tiler(&e)==1);
    assert(gpu_u32(at(VA+0x18000))==0xff0000ff);
    e=context();assert(fragment(&e)==1);
    assert(gpu_u32(at(VA+0x18000))==0);
    assert(gpu_u32(at(VA+0x8000))==0);
    /* BGRA channel order and forced alpha-one precede sampler swizzles. */
    texture_fixture(false,false);
    gpu_put32(at(VA+0x5800),0x22u|(187u<<22)|(20u<<10));
    e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==1);
    assert(gpu_u32(at(VA+0x8000))==0xffff0000);
    texture_fixture(false,true);e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==1);
    /* Pixel center (31.5,15.5) gives UV (31.5/64,15.5/32), bilinear
     * weights (31/64,15/32), then FP16 export and nearest-even UNORM8. */
    assert(gpu_u32(at(VA+0x8000)+15*272+31*4)==0xff787c80);
    /* Late texture RAM fault preserves every output pixel and pending stores. */
    texture_fixture(false,false);put64(at(VA+0x5a00),VA+0x20000-8);
    e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==0x42);
    assert(e.bytes_written==4 && !gpu_pipeline_pending(&pipeline));
    for(unsigned i=0;i<0x10000;i++)assert(at(VA+0x8000)[i]==0xa5);
    /* Unsupported mipmaps never complete as a successful draw. */
    texture_fixture(false,false);gpu_put32(at(VA+0x5808),0x12688);
    e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==0x40 && e.bytes_written==4);
    /* Scissor clips geometry; clear initializes uncovered samples. */
    fixture();gpu_put32(at(VA+0x3118),7 | 9<<16);gpu_put32(at(VA+0x311c),52 | 23<<16);
    e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==1);linear_expected(7,9,53,24);
    /* A triangle, its reverse winding, and the top-left shared-edge rule. */
    fixture();GPUTriangle t={.x={0,4*256,0},.y={0,0,4*256}};
    assert(gpu_sample_covered(&t,0,0));assert(!gpu_sample_covered(&t,3,3));
    unsigned samples=0;for(unsigned y=0;y<4;y++)for(unsigned x=0;x<4;x++)samples+=gpu_sample_covered(&t,x,y);
    assert(samples==6); /* diagonal samples belong to the other triangle */
    /* Tiled layout checks every texel against an independent bit expression. */
    gpu_put32(at(VA+0x6084),1 | 19<<3 | 1<<8 | 0x688<<16);gpu_put32(at(VA+0x60a8),5120);
    gpu_put32(at(VA+0x3118),8 | 4<<16);gpu_put32(at(VA+0x311c),49 | 26<<16);
    e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==1);
    for(unsigned y=0;y<32;y++)for(unsigned x=0;x<64;x++) {
        unsigned u=((y&8)<<4)|(((x^y)&8)<<3)|((y&4)<<3)|(((x^y)&4)<<2)|((y&2)<<2)|(((x^y)&2)<<1)|((y&1)<<1)|((x^y)&1);
        unsigned offset=(y/16)*5120+(x/16)*1024+u*4;
        assert(gpu_u32(at(VA+0x8000)+offset)==(x>=8&&x<=49&&y>=4&&y<=26?0xff0000ff:0xff332211));
    }
    for(unsigned y=0;y<2;y++)for(unsigned i=4096;i<5120;i++)assert(at(VA+0x8000)[y*5120+i]==0xa5);
    /* Partial edge tiles preserve allocation padding, including when CRC
     * metadata covers the rounded-up tile grid. */
    for(unsigned crc=0;crc<2;crc++) {
        fixture();uint8_t *fb=at(VA+0x6000);
        gpu_put32(fb+32,62|30<<16);gpu_put32(fb+40,62|30<<16);
        gpu_put32(at(VA+0x400c),62|30<<16);
        gpu_put32(fb+132,1 | 19<<3 | 1<<8 | 0x688<<16);
        gpu_put32(fb+168,5120);
        if(crc) {
            memmove(fb+192,fb+128,64);memset(fb+128,0,64);
            put64(fb+128,VA+0xb000);gpu_put32(fb+136,48);
            gpu_put32(fb+48,(1u<<29)|(1u<<21)|(1u<<31));
            put64(at(VA+0x128),(VA+0x6000)|3);
        }
        e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==1);
        for(unsigned y=0;y<32;y++)for(unsigned x=0;x<64;x++) {
            unsigned u=((y&8)<<4)|(((x^y)&8)<<3)|((y&4)<<3)|(((x^y)&4)<<2)|((y&2)<<2)|(((x^y)&2)<<1)|((y&1)<<1)|((x^y)&1);
            unsigned off=(y/16)*5120+(x/16)*1024+u*4;
            assert(gpu_u32(at(VA+0x8000)+off)==(x<63&&y<31?0xff0000ff:0xa5a5a5a5));
        }
        for(unsigned y=0;y<2;y++)for(unsigned i=4096;i<5120;i++)
            assert(at(VA+0x8000)[y*5120+i]==0xa5);
        if(crc)for(unsigned y=0;y<2;y++)for(unsigned x=0;x<48;x++)
            assert(at(VA+0xb000)[y*48+x]==(x<32?0:0xa5));
    }
    /* A partial right triangle leaves the clear color outside its edges. */
    fixture();gpu_put32(at(VA+32),2);gpu_put32(at(VA+52),2);
    const float right[3][4]={{0,0,0,1},{32,0,0,1},{0,32,0,1}};
    memcpy(at(VA+0x5000),right,sizeof(right));
    e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==1 && e.raster_pixels==496);
    for(unsigned y=0;y<32;y++)for(unsigned x=0;x<64;x++)
        assert(gpu_u32(at(VA+0x8000)+y*272+x*4)==(x+y<31?0xff0000ff:0xff332211));
    /* FP16 .5 rounds to the even RGBA8 value 128, preserving the FP environment. */
    fixture();gpu_put32(at(VA+0x3000),0x38003800);gpu_put32(at(VA+0x3004),0x38003800);
    assert(!fesetround(FE_DOWNWARD));e=context();assert(tiler(&e)==1 && fegetround()==FE_DOWNWARD);
    assert(!fesetround(FE_TONEAREST));e=context();assert(fragment(&e)==1);
    assert(gpu_u32(at(VA+0x8000))==0x80808080);
    /* Strip/fan assembly and reversed triangle winding cover the same quad. */
    for(unsigned mode=10;mode<=12;mode+=2) {
        fixture();gpu_put32(at(VA+32),3);gpu_put32(at(VA+40),mode);gpu_put32(at(VA+52),3);
        const float strip[4][4]={{0,0,0,1},{64,0,0,1},{0,32,0,1},{64,32,0,1}};
        const float fan[4][4]={{0,0,0,1},{64,0,0,1},{64,32,0,1},{0,32,0,1}};
        memcpy(at(VA+0x5000),mode==10?strip:fan,sizeof(strip));
        e=context();assert(tiler(&e)==1 && e.tiler_triangles==2);
        e=context();assert(fragment(&e)==1 && e.raster_pixels==2048);linear_expected(0,0,64,32);
    }
    /* Draw order is preserved across independently submitted tiler jobs. */
    fixture();e=context();assert(tiler(&e)==1);
    gpu_put32(at(VA+0x3000),0);gpu_put32(at(VA+0x3004),0x3c003c00); /* blue */
    e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==1);
    for(unsigned y=0;y<32;y++)for(unsigned x=0;x<64;x++)
        assert(gpu_u32(at(VA+0x8000)+y*272+x*4)==0xffff0000);
    /* A store point precedes a triangle in the same pass. No effects occur
     * at tiler START; fragment evaluation must see ordered physical aliases. */
    for(unsigned variant=0;variant<4;variant++) {
        fixture();
        uint64_t dest=variant==3?VA+0x7000:VA+0x3000;
        if(variant==3)put64(ram+0x3000+7*8,(PA+0x13000)|0x443);
        if(variant==1)gpu_put32(at(VA+0x3118),1); /* point scissor excludes x=0 */
        e=context();assert(point_tiler(&e,dest,false)==1);
        gpu_put32(at(VA+0x3118),0);
        assert(gpu_u32(at(VA+0x3000))==0x3c00);
        e=context();assert(tiler(&e)==1);
        if(variant==2)put64(ram+0x3000+9*8,0x10100000ULL|0x443);
        e=context();assert(fragment(&e)==(variant==2?0x43:1));
        if(variant==2) {
            assert(gpu_u32(at(VA+0x3000))==0x3c00);
            for(unsigned i=0;i<0x10000;i++)assert(at(VA+0x8000)[i]==0xa5);
        } else {
            assert(gpu_u32(at(VA+0x3000))==(variant==1?0x3c00:0));
            assert(gpu_u32(at(VA+0x3004))==(variant==1?0x3c000000:0x3c003c00));
            for(unsigned y=0;y<32;y++)for(unsigned x=0;x<64;x++)
                assert(gpu_u32(at(VA+0x8000)+y*272+x*4)==(variant==1?0xff0000ff:0xffff0000));
        }
    }
    /* Raw 128-bit stores cross noncontiguous pages. A late permission fault
     * must leave both the first output half and the framebuffer untouched. */
    for(unsigned bad=0;bad<2;bad++) {
        fixture();put64(ram+0x3000+11*8,(PA+0x2f000)|0x443|(bad?0x80:0));
        memset(ram+0x2f000,0xa5,4096);
        e=context();assert(point_tiler(&e,VA+0xaff8,true)==1);
        e=context();assert(fragment(&e)==(bad?0x43:1));
        if(bad) {
            assert(e.fault_status==0x3c8 && e.bytes_written==4);
            assert(gpu_u64(at(VA+0xaff8))==0xa5a5a5a5a5a5a5a5ULL);
            assert(gpu_u64(ram+0x2f000)==0xa5a5a5a5a5a5a5a5ULL);
            for(unsigned i=0;i<8192;i++)assert(at(VA+0x8000)[i]==0xa5);
        } else {
            assert(gpu_u64(at(VA+0xaff8))==0x3c003c0000000000ULL);
            assert(gpu_u64(ram+0x2f000)==0x3c003c0000000000ULL);
        }
    }
    /* Rendered CRCs are invalidated, never forged from the clear signature. */
    for(unsigned bad_crc=0;bad_crc<2;bad_crc++) {
        fixture();uint8_t *fb=at(VA+0x6000);
        memmove(fb+192,fb+128,64);memset(fb+128,0,64);
        put64(fb+128,VA+0xb000);gpu_put32(fb+136,48);
        gpu_put32(fb+48,(1u<<29)|(1u<<21)|(1u<<31));put64(at(VA+0x128),(VA+0x6000)|3);
        e=context();assert(tiler(&e)==1);
        if(bad_crc)put64(ram+0x3000+11*8,0x10100000ULL|0x443);
        e=context();assert(fragment(&e)==(bad_crc?0x43:1));
        if(bad_crc) {
            for(unsigned i=0;i<0x10000;i++)assert(at(VA+0x8000)[i]==0xa5);
        } else {
            linear_expected(0,0,64,32);assert(e.bytes_written==8192+64+4);
            for(unsigned y=0;y<2;y++)for(unsigned x=0;x<48;x++)
                assert(at(VA+0xb000)[y*48+x]==(x<32?0:0xa5));
        }
    }
    /* Invalid late destination mapping: no framebuffer prefix writes. */
    fixture();e=context();assert(tiler(&e)==1);put64(ram+0x3000+9*8,0x10100000ULL|0x443);
    e=context();assert(fragment(&e)==0x43 && e.bytes_written==4 && e.fault_status);
    for(unsigned i=0;i<0x10000;i++)assert(at(VA+0x8000)[i]==0xa5);
    /* Unknown opcode, texture input, nonfinite positions, a partial sample mask,
     * CRC and wrong frame identity must never claim successful rendering. */
    fixture();gpu_put32(at(VA+0x2004),0xffffffff);e=context();assert(tiler(&e)==1);e=context();assert(fragment(&e)==0x40 && !gpu_pipeline_pending(&pipeline));
    /* Unused resource pointers are not texture reads when count is zero. */
    fixture();put64(at(VA+128+32),VA+0x7000);e=context();assert(tiler(&e)==1);
    e=context();assert(fragment(&e)==1);linear_expected(0,0,64,32);
    fixture();gpu_put32(at(VA+0x1008),0x10001);e=context();assert(tiler(&e)==0x40);
    fixture();gpu_put32(at(VA+0x5000),0x7fc00000);e=context();assert(tiler(&e)==0x40);
    fixture();gpu_put32(at(VA+0x1020),0x0700fffe);e=context();
    assert(tiler(&e)==0x40 && !gpu_pipeline_pending(&pipeline));
    fixture();e=context();assert(tiler(&e)==1);put64(at(VA+0x128),(VA+0x6000)|3);
    e=context();assert(fragment(&e)==0x40 && e.bytes_written==4);
    fixture();e=context();assert(tiler(&e)==1);put64(at(VA+0x6038),VA+0x4040);
    e=context();assert(fragment(&e)==0x40 && e.bytes_written==4);gpu_pipeline_clear(&pipeline);
    /* The EV fragment pass has an inactive ZS/CRC extension and a disabled
     * color target. The triangle runs without touching the backing buffer. */
    fixture();
    uint8_t *discard_fb = at(VA + 0x6000);
    memmove(discard_fb + 192, discard_fb + 128, 64);
    memset(discard_fb + 128, 0xff, 64);
    put64(at(VA + 0x128), (VA + 0x6000) | 3);
    gpu_put32(discard_fb + 48, (1u << 21) | (1u << 16));
    gpu_put32(discard_fb + 196, gpu_u32(discard_fb + 196) & ~1u);
    gpu_put32(discard_fb + 232, 0);
    e = context(); assert(tiler(&e) == 1);
    e = context(); assert(fragment(&e) == 1 && e.bytes_written == 4);
    assert(e.raster_pixels == 64 * 32);
    for (unsigned i = 0; i < 0x10000; i++) { assert(at(VA + 0x8000)[i] == 0xa5); }
    /* Sparse output leaves unoccupied tiles intact and accepts the pitch of
     * a compact linear subrectangle at a nonzero framebuffer coordinate. */
    for (unsigned compact = 0; compact < 2; compact++) {
        fixture();
        uint8_t *fb = at(VA + 0x6000), *viewport = at(VA + 0x3100);
        unsigned stride = compact ? 64 : 272;
        gpu_put32(fb + 48, 0);
        gpu_put32(fb + 168, stride);
        gpu_put32(viewport + 24, 16 | 16 << 16);
        gpu_put32(viewport + 28, (compact ? 47 : 31) | 31 << 16);
        if (compact) {
            gpu_put32(at(VA+0x120), 1 | 1 << 16);
            gpu_put32(at(VA+0x124), 1 | 1 << 16);
        }
        e=context(); assert(tiler(&e)==1);
        e=context(); assert(fragment(&e)==1 && e.bytes_written==16*16*4+4);
        for (unsigned y = 0; y < 32; y++) {
            unsigned start = compact ? 16 : 0;
            unsigned end = compact ? 32 : 68;
            for (unsigned x = start; x < end; x++) {
                uint32_t expected = x>=16 && x<32 && y>=16 ? 0xff0000ff : 0xa5a5a5a5;
                assert(gpu_u32(at(VA+0x8000)+y*stride+x*4)==expected);
            }
        }
        if (compact) {
            gpu_put32(at(VA+0x120), 2 | 1 << 16);
            gpu_put32(at(VA+0x124), 2 | 1 << 16);
            put64(fb + 160, VA + 0xc000);
            e=context(); assert(fragment(&e)==1 && e.bytes_written==16*16*4+4);
            for (unsigned y = 0; y < 32; y++) {
                for (unsigned x = 32; x < 48; x++) {
                    assert(gpu_u32(at(VA+0xc000)+y*stride+x*4)==
                           (y>=16 ? 0xff0000ff : 0xa5a5a5a5));
                }
            }
            /* The final full pass combines the original polygon list with
             * draws appended after both subrectangle reads. */
            gpu_put32(viewport + 24, 48 | 16 << 16);
            gpu_put32(viewport + 28, 63 | 31 << 16);
            e=context(); assert(tiler(&e)==1);
            gpu_put32(at(VA+0x120), 0);
            gpu_put32(at(VA+0x124), 3 | 1 << 16);
            gpu_put32(fb + 48, 1u << 29);
            gpu_put32(fb + 168, 272);
            put64(fb + 160, VA+0x10000);
            memset(at(VA+0x10000), 0xa5, 272*32);
            e=context(); assert(fragment(&e)==1 && !gpu_pipeline_pending(&pipeline));
            for (unsigned y = 0; y < 32; y++) {
                for (unsigned x = 0; x < 64; x++) {
                    assert(gpu_u32(at(VA+0x10000)+y*272+x*4)==
                           (x>=16 && y>=16 ? 0xff0000ff : 0xff332211));
                }
            }
        }
    }
    /* A tiled single-channel FP16 sample keeps its shader precision. */
    texture_fixture(true,false);
    gpu_put32(at(VA+0x5800),0x22 | 16u<<10 | 199u<<22);
    gpu_put32(at(VA+0x5808),0x1088);
    gpu_put32(at(VA+0x5a08),512);
    gpu_put32(at(VA+0x18000),0x3c003555);
    GPUTexture half_texture={0};
    e=context();
    assert(gpu_texture_load(&e,at(VA)+128,&half_texture));
    uint32_t half_words[2];
    assert(gpu_texture_sample(&half_texture,0.25f,0.25f,half_words));
    assert(half_words[0]==0x3555 && half_words[1]==0x35550000);
    free(half_texture.pixels);
    /* A disabled-color store pass must not fetch/write its null render target. */
    fixture();gpu_put32(at(VA+0x400c),62|30<<16);
    e=context();assert(point_tiler(&e,VA+0x3000,false)==1);
    gpu_put32(at(VA+0x6030),255);gpu_put32(at(VA+0x6084),0x06880198);
    put64(at(VA+0x60a0),0);gpu_put32(at(VA+0x60a8),0);
    e=context();assert(fragment(&e)==1 && e.bytes_written==12 && e.shader_tuples==3);
    assert(gpu_u32(at(VA+0x3000))==0 && gpu_u32(at(VA+0x3004))==0x3c003c00);
    for(unsigned i=0;i<0x10000;i++)assert(at(VA+0x8000)[i]==0xa5);
    /* Enabling depth or color writes in that pass remains unsupported. */
    fixture();e=context();assert(point_tiler(&e,VA+0x3000,false)==1);
    gpu_put32(at(VA+0x6030),255|1<<18);gpu_put32(at(VA+0x6084),0x06880198);
    e=context();assert(fragment(&e)==0x40 && e.bytes_written==4);
    assert(gpu_u32(at(VA+0x3000))==0x3c00);
    /* Every bound and cleanup is independent of descriptor completion flags. */
    fixture();e=context();for(unsigned i=0;i<GPU_MAX_DRAWS;i++)assert(tiler(&e)==1);
    assert(tiler(&e)==0x40);gpu_pipeline_clear(&pipeline);assert(!gpu_pipeline_pending(&pipeline));

    /* A rejected job after a valid tiler must not retain draws on retries.
     * Keep the geometry from an earlier successful submission to this frame. */
    fixture();e=context();assert(tiler(&e)==1);
    put64(at(VA+24),VA+0x200);
    gpu_put32(at(VA+0x210),(2u<<16)|(63u<<1)|1);
    for (unsigned i=0;i<=GPU_MAX_DRAWS;i++) {
        uint64_t head=VA;
        e=context();
        assert(gpu_execute(&e,&head,0)==0x40 && head==VA+0x200);
    }
    assert(gpu_pipeline_pending(&pipeline));
    e=context();assert(fragment(&e)==1 && !gpu_pipeline_pending(&pipeline));
    linear_expected(0,0,64,32);
    puts("PASS: real triangle pixels, coverage/scissor, U-interleaving, submission lifetime, bounded rejection and physical preflight");
#ifdef GEN5W_GPU_ACCEL
    gpu_metal_destroy(metal);
#endif
    return 0;
}
