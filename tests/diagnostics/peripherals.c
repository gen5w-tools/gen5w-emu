/* Owned device contracts; no vendor code, files, host filesystem or network. */
typedef unsigned u32;
typedef unsigned char u8;
#define REG(a) (*(volatile u32 *)(a))
#define BYTE(a) (*(volatile u8 *)(a))
#define TC 0x14300080U
#define CK 0x140000d8U
#define RS 0x140000b0U
#define GD 0x17301000U
#define GC 0x17302000U
#define SD 0x16440000U
#define SC 0x16470000U
#define timer_irqs REG(0x21000000U)
#define mmc_irqs REG(0x21000004U)

static __attribute__((always_inline)) inline void exit_test(u32 result)
{
    if (result) {
        u32 values[4] = {result, REG(TC + 24), REG(TC + 20), REG(TC + 8)};
        for (u32 i = 0; i < 4; i++) {
            for (u32 n = 0; n < 8; n++) {
                u32 digit = (values[i] >> (28 - n * 4)) & 15;
                BYTE(0x16600000U) = digit < 10 ? '0' + digit : 'a' + digit - 10;
            }
            BYTE(0x16600000U) = ' ';
        }
    }
    u32 args[2] = {0x20026, result};
    register u32 r0 __asm__("r0") = 0x20;
    register u32 *r1 __asm__("r1") = args;
    __asm__ volatile("svc #0x123456" : : "r"(r0), "r"(r1) : "memory");
    for (;;) {}
}
#define CHECK(x, n) do { if (!(x)) exit_test(n); } while (0)
static u32 ticks(void)
{
    u32 lo, hi;
    __asm__ volatile("mrrc p15, 0, %0, %1, c14" : "=r"(lo), "=r"(hi));
    return lo;
}
static void delay(void)
{
    u32 start = ticks();
    while ((u32)(ticks() - start) < 62500) {} /* 1 ms at diagnostic CNTFRQ */
}
void test_irq(void)
{
    u32 irq = REG(GC + 12);
    if (irq == 64) {
        timer_irqs++;
        if (REG(TC + 24) & (1U << 31)) {
            REG(TC + 24) = 1U << 31; /* LK periodic acknowledgment */
        } else {
            REG(TC + 24) = 0x301; /* mask and W1C both compare channels */
        }
    } else if (irq == 106) {
        mmc_irqs++;
        REG(SD + 0x30) = 0x00018000; /* W1C timeout + normal error summary */
    } else {
        exit_test(99);
    }
    REG(GC + 16) = irq;
    __asm__ volatile("dsb sy" ::: "memory");
}
void test_main(void)
{
    timer_irqs = mmc_irqs = REG(0x21000008U) = 0;
    REG(0xf0000000U) = 0x12345678;
    REG(0xf003fffcU) = 0x87654321;
    CHECK(REG(0xf0000000U) == 0x12345678 && REG(0xf003fffcU) == 0x87654321, 1);
    REG(GD) = 1;
    REG(GC + 4) = 255;
    REG(GC) = 1;
    BYTE(GD + 0x840) = 1; /* target SPI32 / INTID64 to CPU0 */
    BYTE(GD + 0x86a) = 1; /* SPI74 / INTID106 */
    REG(GD + 0x108) = 1;
    REG(GD + 0x10c) = 1 << 10;
    __asm__ volatile("cpsie i");
    REG(CK) = 0x65000001; /* XIN 24 MHz / 2, clock + output enable */
    REG(TC) = 1U << 25; /* reserved control bit must abort and leave EN unchanged */
    CHECK(REG(0x21000008U) == 1 && REG(TC) == 0, 17);
    BYTE(TC) = 1; /* unsupported access width must also abort */
    CHECK(REG(0x21000008U) == 2 && REG(TC) == 0, 18);
    REG(CK) = 0x60000000; /* unsupported PLL source must not fabricate a clock */
    CHECK(REG(0x21000008U) == 3 && REG(CK) == 0x65000001, 19);
    REG(TC) = 1 << 24;
    REG(TC + 24) = 0x80001f1f;
    u32 before = REG(TC + 20);
    delay();
    CHECK((u32)(REG(TC + 20) - before) > 6000, 2);
    REG(TC + 8) = REG(TC + 20) + 1200;
    delay();
    CHECK((REG(TC + 24) & 0x100) && timer_irqs == 0, 3); /* raw match while masked */
    REG(TC + 24) = 1 << 16; /* unmask already-pending IRQ */
    delay();
    CHECK(timer_irqs == 1 && !(REG(TC + 24) & 0x100), 4);
    REG(TC + 8) = REG(TC + 20) + 1200;
    REG(TC + 24) = 1 << 16;
    /* Let the scheduled device event wake WFI, without polling its registers. */
    for (;;) {
        __asm__ volatile("cpsid i");
        if (timer_irqs >= 2) break;
        __asm__ volatile("wfi\n cpsie i");
    }
    __asm__ volatile("cpsie i");
    CHECK(timer_irqs == 2, 5);
    REG(TC + 12) = REG(TC + 20) + 1200;
    REG(TC + 24) = 1 << 17;
    for (;;) {
        __asm__ volatile("cpsid i");
        if (timer_irqs >= 3) break;
        __asm__ volatile("wfi\n cpsie i");
    }
    __asm__ volatile("cpsie i");
    CHECK(timer_irqs == 3 && !(REG(TC + 24) & 0x300), 20);
    /* Clock gating freezes the counter and a scheduled compare. */
    REG(CK) = 0x05000001;
    before = REG(TC + 20);
    delay();
    CHECK(REG(TC + 20) == before, 6);
    REG(CK) = 0x65000003; /* divider 4 */
    before = REG(TC + 20);
    delay();
    u32 delta = REG(TC + 20) - before;
    CHECK(delta > 3000 && delta < 10000, 7);
    /* Active-low SMU-domain reset clears timer/IRQ, retains CKC/SRAM. */
    REG(RS) = 0;
    CHECK(REG(TC) == 0 && REG(TC + 20) == 0 && REG(TC + 24) == 0, 8);
    CHECK(REG(CK) == 0x65000003 && REG(0xf0000000U) == 0x12345678, 9);
    REG(RS) = 0x80;
    /* LK's load/divider mode delivers repeated IRQs. A bit31-only W1C
     * must preserve bit19 enable, or the second interrupt never arrives. */
    REG(TC + 4) = 0;
    REG(TC + 24) = 1 << 19;
    REG(TC) = (1 << 24) | 6000; /* 1 ms at the current 6 MHz input */
    u32 irq_before = timer_irqs;
    u32 start = ticks();
    while (timer_irqs - irq_before < 2 && (u32)(ticks() - start) < 625000) {}
    CHECK(timer_irqs - irq_before >= 2, 40);
    CHECK(REG(TC + 20) >= 2 && REG(TC + 16) < 6000, 41);
    REG(TC) = 0;
    REG(TC + 24) = 0;
    before = timer_irqs;
    delay();
    CHECK(timer_irqs == before, 42);
    REG(RS) = 0;
    CHECK(REG(TC + 4) == 0 && REG(TC + 24) == 0, 43);
    REG(RS) = 0x80;
    REG(TC) = 1 << 24;
    delay();
    CHECK(REG(TC + 20) > 3000, 10);
    /* Shared Telechips capability controls must drive real host behavior. */
    u32 cold_caps = REG(SD + 0x40);
    CHECK(REG(SC + 4) == cold_caps && REG(SC + 8) == REG(SD + 0x44), 21);
    REG(SC + 4) = 0xedfe9970; /* supplied driver's CAPREG0 initialization */
    REG(SC + 8) = 7;
    CHECK(REG(SD + 0x40) == 0xedfe9970 && REG(SD + 0x44) == 7, 22);
    REG(SD + 4) = 0xfff; /* advertised max-block encoding 2 -> 2048-byte FIFO */
    CHECK((REG(SD + 4) & 0xfff) == 2048, 23);
    REG(SC + 4) = 0xedfc9970; /* reject shrinking below programmed block */
    CHECK(REG(0x21000008U) == 4 && REG(SC + 4) == 0xedfe9970, 24);
    REG(SD + 4) = 0;
    REG(SC + 4) = 0xedfc9970; /* encoding 0 -> 512-byte FIFO */
    REG(SD + 4) = 1024;
    CHECK((REG(SD + 4) & 0xfff) == 512, 25);
    REG(SC + 4) = 0xedff9970; /* reserved maximum block length */
    REG(SC + 8) = 8;          /* unsupported upper capability field */
    BYTE(SC + 4) = 0;        /* reject subword access without side effects */
    REG(SC + 0x0c) = 0;      /* uncovered hole still faults */
    CHECK(REG(0x21000008U) == 8 && REG(SC + 4) == 0xedfc9970 &&
          REG(SC + 8) == 7, 26);
    u32 unsupported = REG(SC + 0x124);
    (void)unsupported;
    CHECK(REG(0x21000008U) == 9, 27);
    /* Host software reset retains vendor overrides; whole reset is tested
     * separately over QMP. No eMMC/card or successful tuning is simulated. */
    BYTE(SD + 0x2f) = 1;
    CHECK(REG(SD + 0x40) == 0xedfc9970 && REG(SD + 0x44) == 7, 28);
    REG(SC + 4) = 0xedfe9970;
    REG(SD + 4) = 0xfff;
    CHECK((REG(SD + 4) & 0xfff) == 2048, 29);
    REG(SD + 4) = 0;
    REG(SC + 4) = 0xedbe9970; /* SDMA capability off */
    BYTE(SD + 0x0c) = 1;
    CHECK(!(BYTE(SD + 0x0c) & 1), 30);
    REG(SC + 4) = 0xedfe9970; /* SDMA capability on */
    BYTE(SD + 0x0c) = 1;
    CHECK(BYTE(SD + 0x0c) & 1, 31);
    REG(SD + 0x40) = 0; /* standard capability view remains read-only */
    CHECK(REG(SC + 4) == 0xedfe9970, 32);
    REG(SC + 4) = cold_caps;
    REG(SC + 8) = 0;
    /* Standard SDHCI empty-bus error behavior, not an emulated eMMC card. */
    BYTE(SD + 0x2f) = 1; /* reset all */
    CHECK(BYTE(SD + 0x2f) == 0, 11);
    REG(SD + 0x2c) = 5; /* internal and card clock; upstream stable handshake */
    CHECK((REG(SD + 0x2c) & 7) == 7, 16);
    REG(SD + 0x34) = 0x00018000; /* latch command timeout / summary */
    REG(SD + 0x38) = 0;          /* mask output */
    REG(SD + 8) = 0x40ff8000;
    REG(SD + 0x0c) = 0x01020000; /* CMD1, short response */
    CHECK(REG(SD + 0x30) & 0x00010000, 12);
    CHECK(mmc_irqs == 0, 13);
    REG(SD + 0x38) = 0x00018000;
    delay();
    CHECK(mmc_irqs == 1 && !(REG(SD + 0x30) & 0x00010000), 14);
    BYTE(SD + 0x2f) = 1;
    CHECK(REG(SD + 0x34) == 0 && REG(SD + 0x38) == 0, 15);
    BYTE(0x16600000U) = 'P';
    exit_test(0);
}
