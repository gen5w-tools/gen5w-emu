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

static void test_clock_init(void)
{
    register u32 r0 __asm__("r0") = 0x82000000;
    register u32 r1 __asm__("r1") = 0x11111111;
    register u32 r2 __asm__("r2") = 0x22222222;
    register u32 r3 __asm__("r3") = 0x33333333;
    register u32 r4 __asm__("r4") = 0x44444444;
    __asm__ volatile(".arch_extension sec\n smc #0"
                     : "+r"(r0), "+r"(r1), "+r"(r2), "+r"(r3), "+r"(r4)
                     : : "r12", "lr", "memory", "cc");
    /* Captured old monitor 0.1.26: success/major, minor and patch own a0..a2. */
    CHECK(r0 == 0 && r1 == 1 && r2 == 26, 38);
    CHECK(r3 == 0x33333333 && r4 == 0x44444444, 39);
}

static void delay(void)
{
    for (volatile u32 i = 0; i < 100000; i++) {}
}
void test_secondary(u32 context) { for (;;) {} }
void test_irq(void) { finish(99); }
void test_main(void)
{
    u32 count, after;
    test_clock_init();
    CHECK(smc(0x82000004,0,0,0) == 1450000000, 1);
    CHECK(smc(0x82000009,0,0,0) == 24000000, 29);
    CHECK(smc(0x82000009,1,0,0) == 12000000, 2);
    CHECK(smc(0x82000009,2,0,0) == 12000000, 30);
    /* Enumerate every captured provider ID, including OSS unnamed slots. */
    for (u32 id = 0; id < 114; id++) {
        u32 rate = (u32)smc(0x82000009,id,0,0);
        u32 gate = (u32)smc(0x8200000c,id,0,0);
        CHECK(gate <= 1, 35);
        if (id == 3 || id == 4 || id == 7 || (id >= 20 && id <= 23) ||
            (id >= 33 && id <= 39) || id == 90 || id == 91 ||
            (id >= 101 && id <= 103) || id == 106 || id == 107 ||
            id == 5 || id == 6) {
            CHECK(rate == 0 && gate == 0, 36);
        } else {
            CHECK(rate != 0, 37);
        }
    }
    CHECK(smc(0x82000004,3,0,0) == 100000000, 22);
    CHECK(smc(0x82000004,4,0,0) == 700000000, 23);
    CHECK(smc(0x82000007,3,0,0) == 1, 24);
    CHECK(smc(0x82000007,4,0,0) == 1, 25);
    CHECK(smc(0x82000004,14,0,0) == 0, 26);
    CHECK(smc(0x82000007,16,0,0) == 1, 27);
    CHECK((u32)smc(0x82000004,16,0,0) == 3200000000U, 28);
    if (R(0xf0000010) == 1) {
        CHECK(R(0x14300080) == 0, 3);
        *(volatile unsigned char *)0x16600000 = 'C';
        finish(0);
    }
    R(0x14300080) = 1U << 24;
    count = R(0x14300094);
    delay();
    CHECK(R(0x14300094) != count, 4);
    /* TC32 consumes TCZ, not the adjacent TCX or TCT clocks. */
    /* Gate mutations preserve the last query result in the clock context. */
    CHECK((u32)smc(0x8200000b,0,0,0) == 3200000000U, 31);
    CHECK((u32)smc(0x8200000b,1,0,0) == 3200000000U, 32);
    count = R(0x14300094);
    delay();
    CHECK(R(0x14300094) != count, 33);
    CHECK((u32)smc(0x8200000a,0,0,0) == 3200000000U, 34);
    CHECK((u32)smc(0x8200000a,1,0,0) == 3200000000U, 35);
    CHECK((u32)smc(0x8200000b,2,0,0) == 3200000000U, 5);
    CHECK(smc(0x8200000c,2,0,0) == 0, 6);
    count = R(0x14300094);
    delay();
    CHECK(R(0x14300094) == count, 7);
    CHECK(smc(0x8200000a,2,0,0) == 0, 8);
    CHECK(smc(0x8200000c,2,0,0) == 1, 9);
    delay();
    CHECK(R(0x14300094) != count, 10);
    CHECK(smc(0x82000006,7,0,0) == 1, 11);
    CHECK(smc(0x82000007,7,0,0) == 0, 12);
    count = R(0x14300094);
    delay();
    CHECK(R(0x14300094) == count, 13); /* PMU/reset domain blocks child */
    CHECK(R(0x14300080) == 0 && count == 0, 21);
    CHECK(smc(0x82000005,7,0,0) == 0, 14);
    R(0x14300080) = 1U << 24;
    delay();
    CHECK(R(0x14300094) != count, 15);
    CHECK(smc(0x82000003,0,1,1200000000) == 0, 16);
    CHECK(smc(0x82000004,0,0,0) == 1200000000, 17);
    CHECK(smc(0x82000008,2,1,6000000) == 0, 18);
    CHECK(smc(0x82000009,2,0,0) == 6000000, 19);
    count = R(0x14300094);
    delay();
    after = R(0x14300094);
    CHECK(after != count, 20);
    R(0xf0000010) = 1;
    smc(0x84000009,0,0,0);
    finish(98);
}
