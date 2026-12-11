/* Owned PSCI 0.2 lifecycle tests. Markers are volatile diagnostic RAM. */
typedef unsigned u32;
#define R(a) (*(volatile u32 *)(a))
#define SHARED 0x21000000U
static __attribute__((always_inline)) inline int smc(u32 fn, u32 a, u32 b, u32 c)
{
    register u32 r0 __asm__("r0") = fn;
    register u32 r1 __asm__("r1") = a;
    register u32 r2 __asm__("r2") = b;
    register u32 r3 __asm__("r3") = c;
    __asm__ volatile(".arch_extension sec\n smc #0" : "+r"(r0), "+r"(r1), "+r"(r2), "+r"(r3) : : "r12", "lr", "memory", "cc");
    return (int)r0;
}
static __attribute__((always_inline)) inline void finish(u32 code)
{
    R(SHARED + 0x80) = code;
    u32 args[2] = {0x20026, code};
    register u32 r0 __asm__("r0") = 0x20;
    register u32 *r1 __asm__("r1") = args;
    __asm__ volatile("svc #0x123456" : : "r"(r0), "r"(r1) : "memory");
    for (;;) {}
}
#define CHECK(x,n) do { if (!(x)) finish(n); } while (0)
/* Four-register SMC replies; chip REV only owns a0, preserving other args. */
static void test_chip_info(void)
{
    register u32 r0 __asm__("r0") = 0x82007000;
    register u32 r1 __asm__("r1") = 0x12345678;
    register u32 r2 __asm__("r2") = 0xabcdef01;
    register u32 r3 __asm__("r3") = 0x87654321;
    __asm__ volatile(".arch_extension sec\n smc #0" : "+r"(r0), "+r"(r1), "+r"(r2), "+r"(r3) : : "r12", "lr", "memory", "cc");
    CHECK(r0 == 1 && r1 == 0x12345678 && r2 == 0xabcdef01 && r3 == 0x87654321, 50);
    // Every unclaimed call owns only a0, including the OP-TEE revision/UID.
    for (u32 which = 0; which < 9; which++) {
        r0 = which == 0 ? 0xb2000001 : which == 1 ? 0xbf00ff01 :
             which == 2 ? 0x82007001 : which == 3 ? 0x12345678 :
             0x82002000 + (which - 4); /* all five watchdog FIDs */
        r1 = 0x12345678; r2 = 0xabcdef01; r3 = 0x87654321;
        __asm__ volatile(".arch_extension sec\n smc #0" : "+r"(r0), "+r"(r1), "+r"(r2), "+r"(r3) : : "r12", "lr", "memory", "cc");
        CHECK(r0 == 0xffffffff && r1 == 0x12345678 &&
              r2 == 0xabcdef01 && r3 == 0x87654321, 54);
    }
    for (u32 selector = 0; selector <= 2; selector++) {
        r0 = 0x8200ff03; r1 = selector; r2 = r3 = 0xffffffff;
        __asm__ volatile(".arch_extension sec\n smc #0" : "+r"(r0), "+r"(r1), "+r"(r2), "+r"(r3) : : "r12", "lr", "memory", "cc");
        CHECK(r0 == 0, 51);
        if (selector == 0) {
            CHECK(r1 == 1 && r2 == 26 && r3 == 0x091a5a33, 52);
        } else {
            CHECK(r1 == 0 && r2 == 0 && r3 == 0, 53);
        }
    }
}
void test_secondary(u32 context)
{
    u32 cpsr, mpidr, sctlr;
    __asm__ volatile("mrs %0,cpsr" : "=r"(cpsr));
    __asm__ volatile("mrc p15,0,%0,c0,c0,5" : "=r"(mpidr));
    __asm__ volatile("mrc p15,0,%0,c1,c0,0" : "=r"(sctlr));
    R(SHARED + 0x10) = context;
    R(SHARED + 0x14) = cpsr;
    R(SHARED + 0x18) = mpidr;
    R(SHARED + 0x1c) = sctlr;
    /* CPU_ON must prepare this bank for NS SGIs, as CPU0's entry does. */
    R(0x17302004) = 255;
    CHECK(R(0x17302004) >= 254, 33);
    R(0x17302000) = 1;
    R(0x17301100) = 1U << 2;
    __asm__ volatile("cpsie i");
    __asm__ volatile("dmb sy" ::: "memory");
    R(SHARED + 0xc) = 1;
    while (R(SHARED + 0x20) == 0) {}
    smc(0x84000002,0,0,0);
    R(SHARED + 0x24) = 0xbad; /* must never execute after successful CPU_OFF */
    for (;;) {}
}
void test_irq(void)
{
    u32 irq = R(0x1730200c);
    if (irq == 2) {
        R(SHARED + 0x34)++;
        R(0x17302010) = irq;
        __asm__ volatile("dsb sy" ::: "memory");
        return;
    }
    CHECK(irq == 30, 90);
    u32 zero = 0;
    __asm__ volatile("mcr p15,0,%0,c14,c2,1" : : "r"(zero));
    R(SHARED + 0x30)++;
    R(0x17302010) = irq;
    __asm__ volatile("dsb sy" ::: "memory");
}
void test_main(void)
{
    test_chip_info();
    CHECK(smc(0xb2000001, 0x1234, 0x5678, 0x9abc) == -1, 40);
    CHECK(smc(0xb2000003, 0, 0, 0) == -1, 41);
    CHECK(smc(0x82007001, 1, 2, 3) == -1, 42);
    CHECK(smc(0x12345678, 1, 2, 3) == -1, 43);
    CHECK(smc(0x84000000,0,0,0) == 2, 1);
    CHECK(smc(0x8400000a,0x84000003,0,0) == -1, 2); /* FEATURES is not PSCI 0.2 */
    CHECK(smc(0x8400ffff,0,0,0) == -1, 3);
    CHECK(smc(0xc4000003,1,0x20201000,0) == -1, 4); /* SMC64 from A32 */
    CHECK(smc(0x84000004,0,0,0) == 0, 5);
    CHECK(smc(0x84000004,1,0,0) == 1, 6);
    CHECK(smc(0x84000004,0,4,0) == -2, 7);
    CHECK(smc(0x84000004,0x100,1,0) == -2, 8);
    CHECK(smc(0x84000004,0,1,0) == 0, 9);
    CHECK(smc(0x84000003,7,0x20201000,0) == -2, 10);
    CHECK(smc(0x84000003,1,0x20201002,0) == -2, 11);
    CHECK(smc(0x84000003,1,0x16600000,0) == -2, 12);
    CHECK(smc(0x84000003,0,0x20201000,0) == -4, 13);
    CHECK(smc(0x84000001,0x10000,0x20201000,0) == -2, 14);
    CHECK(smc(0x84000006,0,0,0) == 2, 15);
    CHECK(smc(0x84000005,0,0,0) == -1, 16);
    CHECK(smc(0x84000003,1,0x20201000,0x12345678) == 0, 17);
    int duplicate = smc(0x84000003,1,0x20201000,0xbad);
    CHECK(duplicate == -4 || duplicate == -5, 18);
    while (R(SHARED + 0xc) == 0) {}
    CHECK(R(SHARED + 0x10) == 0x12345678, 19);
    CHECK((R(SHARED + 0x14) & 0x1ff) == 0x1d3, 20);
    CHECK((R(SHARED + 0x18) & 0xff) == 1, 21);
    CHECK((R(SHARED + 0x1c) & 0x1005) == 0, 22); /* MMU/I/D caches off */
    CHECK(smc(0x84000004,1,0,0) == 0, 23);
    R(0x17301000) = 1;
    R(0x17301f00) = (1U << 17) | 2; /* actual SGI to CPU1 */
    while (R(SHARED + 0x34) != 1) {}
    R(SHARED + 0x20) = 1;
    while (smc(0x84000004,1,0,0) != 1) {}
    CHECK(R(SHARED + 0x24) == 0, 24);
    R(SHARED + 0x20) = R(SHARED + 0xc) = 0;
    CHECK(smc(0x84000003,1,0x20201000,0xaabbccdd) == 0, 25);
    while (R(SHARED + 0xc) == 0) {}
    CHECK(R(SHARED + 0x10) == 0xaabbccdd, 26);
    R(SHARED + 0x20) = 1;
    while (smc(0x84000004,1,0,0) != 1) {}
    CHECK(smc(0x84000003,1,0x20201801,0x76543210) == 0, 28);
    while (smc(0x84000004,1,0,0) != 1) {}
    CHECK(R(SHARED + 0x40) == 0x76543210, 29);
    CHECK((R(SHARED + 0x44) & 0x1ff) == 0x1d3, 30); /* MRS masks execution-state T/IT bits; Thumb code ran. */
    CHECK(R(SHARED + 0x48) == 0, 31);
    /* Standby must actually wait for a timer IRQ, then resume its caller. */
    R(0x17301000) = 1;
    R(0x17301100) = 1U << 30;
    R(0x17302004) = 255;
    R(0x17302000) = 1;
    u32 ticks = 62500, enable = 1;
    __asm__ volatile("mcr p15,0,%0,c14,c2,0" : : "r"(ticks));
    __asm__ volatile("mcr p15,0,%0,c14,c2,1" : : "r"(enable));
    __asm__ volatile("cpsie i");
    CHECK(smc(0x84000001,0,0,0) == 0, 27);
    while (R(SHARED + 0x30) == 0) {}
    __asm__ volatile("cpsid i");
    *(volatile unsigned char *)0x16600000 = 'P';
    finish(0);
}
