typedef unsigned u32;
#define R(a) (*(volatile u32 *)(a))
static __attribute__((always_inline)) inline int smc(u32 f, u32 a, u32 b, u32 c)
{
    register u32 r0 __asm__("r0")=f, r1 __asm__("r1")=a;
    register u32 r2 __asm__("r2")=b, r3 __asm__("r3")=c;
    __asm__ volatile(".arch_extension sec\n smc #0" : "+r"(r0), "+r"(r1), "+r"(r2), "+r"(r3) : : "r12", "lr", "cc", "memory");
    return r0;
}
static __attribute__((always_inline)) inline void fail(u32 code)
{
    u32 args[2]={0x20026,code};
    register u32 r0 __asm__("r0")=0x20;
    register u32 *r1 __asm__("r1")=args;
    __asm__ volatile("svc #0x123456" : : "r"(r0),"r"(r1) : "memory");
    for (;;) {}
}
void test_irq(void) { fail(90); }
void test_secondary(u32 context)
{
    R(0x21000010)=context;
    for (;;) __asm__ volatile("wfi");
}
void test_main(void)
{
    u32 stage=R(0xf0000000);
    if (smc(0x84000004,1,0,0)!=1) fail(1); /* secondary must reset OFF */
    if (stage) {
        if (R(0x140000d8) || R(0x14300080) || R(0x16600024)) fail(2);
    }
    if (stage<2) {
        R(0xf0000000)=stage+1;
        R(0x140000d8)=0x65000001;
        R(0x14300080)=1<<24;
        R(0x16600024)=0xa5; /* PL011 integer baud divisor, reset zero */
        R(0x21000010)=0;
        if (smc(0x84000003,1,0x20201000,0xabc)!=0) fail(3);
        if (!stage) while (R(0x21000010)!=0xabc) {} /* live CPU reset */
        /* Second pass also exercises reset immediately after CPU_ON. */
        smc(0x84000009,0,0,0);
        fail(4);
    }
    *(volatile unsigned char *)0x16600000='R';
    smc(0x84000008,0,0,0);
    fail(5);
}
