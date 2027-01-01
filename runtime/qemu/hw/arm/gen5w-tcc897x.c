/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * Partial Telechips TCC897x (TCC8971, 2x Cortex-A7) D-Audio board.
 * Boots a stock kernel directly (-kernel/-dtb/-initrd); the stock boot ROM,
 * LK and secure world are not modelled. Addresses come from the stock
 * device tree ("telechips,tcc8971-lcn").
 */
#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/units.h"
#include "hw/boards.h"
#include "hw/loader.h"
#include "hw/sysbus.h"
#include "hw/arm/boot.h"
#include "hw/char/serial-mm.h"
#include "hw/misc/unimp.h"
#include "hw/irq.h"
#include "ui/console.h"
#include "chardev/char.h"
#include "chardev/char-fe.h"
#include "exec/cpu-common.h"
#include "qemu/bitops.h"
#include "hw/sd/sdhci.h"
#include "system/block-backend.h"
#include "hw/qdev-properties.h"
#include "system/address-spaces.h"
#include "system/system.h"
#include "system/reset.h"
#include "system/runstate.h"
#include "target/arm/cpu.h"
#include "target/arm/gtimer.h"
#include "target/arm/internals.h"
#include "hw/intc/arm_gic_common.h"
#include "block/thread-pool.h"
#include "qemu/main-loop.h"
#include "qemu/thread.h"
#include "gen5w-utgard.h"

#define TCC897X_RAM_BASE   0x80000000u
#define TCC897X_IO_BASE    0x70000000u
#define TCC897X_IO_SIZE    0x0b000000u /* graphic bus .. Cortex-M4 bus */
#define TCC897X_SRAM_BASE  0x10000000u
#define TCC897X_SRAM_SIZE  0x00010000u
#define TCC897X_GIC_DIST   0x77101000u
#define TCC897X_GIC_CPU    0x77102000u
#define TCC897X_UART0      0x76370000u
#define TCC897X_UART0_SPI  47
#define TCC897X_NUM_IRQ    288 /* 256 SPIs + 32 */

#define TCC897X_CKC_BASE   0x74000000u
#define TCC897X_CKC_REGS   256
#define TCC897X_ADC_BASE   0x76064000u
#define TCC897X_PMU_BASE   0x74400000u
#define TCC897X_ROM_BASE   0x30000000u
#define TCC897X_GPIO_BASE  0x74200000u

static struct arm_boot_info tcc897x_binfo;

/*
 * Clock controller: a register file. Values the stock LK leaves behind are
 * preloaded so the kernel computes real rates; busy bits always read idle
 * and an enabled PLL always reads locked.
 */
static uint32_t tcc897x_ckc[TCC897X_CKC_REGS];

#define CKC_PLL(p, m, s)   (0x80000000u | ((s) << 16) | ((m) << 6) | (p))
#define CKC_BUS(sel, div)  (0x00200000u | (((div) - 1) << 4) | (sel))

static void tcc897x_ckc_reset(void *opaque)
{
    /* Rates match /sys/kernel/debug/clk/clk_summary on a TM23 unit. */
    static const uint32_t pll[] = {
        CKC_PLL(3, 250, 1), /* PLL0 1000 MHz: io, hsio, smu, cm buses */
        CKC_PLL(3, 192, 1), /* PLL1  768 MHz: cpu1, ddi */
        CKC_PLL(2, 180, 1), /* PLL2 1080 MHz: vpu, g2d */
        CKC_PLL(3, 250, 1), /* PLL3 1000 MHz: cpu0 */
        CKC_PLL(2, 150, 1), /* PLL4  900 MHz: mem */
    };
    static const uint32_t bus[] = {
        CKC_BUS(1, 1), 0x00200001u | (0xffffu << 4), CKC_BUS(1, 1),
        CKC_BUS(1, 2), CKC_BUS(1, 2), CKC_BUS(0, 4), CKC_BUS(2, 3),
        CKC_BUS(2, 3), CKC_BUS(0, 3), CKC_BUS(0, 5), CKC_BUS(2, 2),
        CKC_BUS(0, 10), CKC_BUS(2, 3), CKC_BUS(2, 3), CKC_BUS(2, 3),
    };

    memset(tcc897x_ckc, 0, sizeof(tcc897x_ckc));
    memcpy(&tcc897x_ckc[0x00 / 4], bus, sizeof(bus));
    memcpy(&tcc897x_ckc[0x40 / 4], pll, sizeof(pll));
    for (unsigned i = 0x80 / 4; i < TCC897X_CKC_REGS; i++) {
        tcc897x_ckc[i] = 0xa4000000u; /* peripheral clock: XIN / 1, enabled */
    }
}

static uint64_t tcc897x_ckc_read(void *opaque, hwaddr addr, unsigned size)
{
    uint32_t v = tcc897x_ckc[addr / 4];

    if (addr < 0x40) {
        v &= ~0xe0000000u;          /* CHGRQ/SYNRQ/CFGRQ: never busy */
    } else if (addr < 0x54 && (v & 0x80000000u)) {
        v |= 1u << 23;              /* LOCKST */
    }
    return v;
}

static void tcc897x_ckc_write(void *opaque, hwaddr addr, uint64_t v,
                              unsigned size)
{
    tcc897x_ckc[addr / 4] = v;
}

/*
 * ADC: conversions finish at once. Channel values are the board-revision
 * and antenna voltages a TM23 unit prints at boot, in millivolts.
 */
static uint32_t tcc897x_adccon;

static uint64_t tcc897x_adc_read(void *opaque, hwaddr addr, unsigned size)
{
    static const uint16_t mv[16] = {
        [2] = 418, [3] = 1276 /* LCD */, [6] = 900 /* main */,
        [7] = 506 /* BT */, [8] = 57, [9] = 150 /* HW */,
    };

    switch (addr) {
    case 0x00: /* ADCCON: start bit clear, end-of-conversion set */
        return (tcc897x_adccon & ~1u) | (1u << 16);
    case 0x0c: /* ADCDAT0, 12-bit, 1.8 V full scale */
        return mv[(tcc897x_adccon >> 3) & 0xf] * 4095u / 1800u;
    default:
        return 0;
    }
}

static void tcc897x_adc_write(void *opaque, hwaddr addr, uint64_t v,
                              unsigned size)
{
    if (addr == 0) {
        tcc897x_adccon = v;
    }
}

static const MemoryRegionOps tcc897x_adc_ops = {
    .read = tcc897x_adc_read,
    .write = tcc897x_adc_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

/*
 * PMU: a register file, except the two power-status words.
 * shortcut: every power domain reads both "up done" and "down done" with the
 * sequencer idle (bits 30:25 clear), upgrade when a driver needs real state.
 */
static uint32_t tcc897x_pmu[0x200 / 4];

static uint64_t tcc897x_pmu_read(void *opaque, hwaddr addr, unsigned size)
{
    return addr == 0 ? 0x01ffffffu : addr == 4 ? 0xffffffffu
                                               : tcc897x_pmu[addr / 4];
}

#define PMU_WDTCTRL 0x08

/* tcc897x_restart() forces a watchdog reset with a tight `writel(0, WDTCTRL)`
 * loop. The only other WDTCTRL writer (pm.c) writes a nonzero enable value, and
 * SEC_VALID/READY live at 0x130+, so a run of zero-writes here means reboot.
 * shortcut: run-length heuristic, not a real watchdog timer; raise the
 * threshold if some boot path ever writes 0 to WDTCTRL in a loop. */
static unsigned tcc897x_pmu_wdt_zeros;

static void tcc897x_pmu_reset(void *opaque)
{
    tcc897x_pmu_wdt_zeros = 0;
}

static void tcc897x_pmu_write(void *opaque, hwaddr addr, uint64_t v,
                              unsigned size)
{
    /* Turn the restart loop into a machine reset so an in-guest reboot works
     * instead of hanging (same QEMU, so a snapshot=off disk persists). */
    if (addr == PMU_WDTCTRL && v == 0) {
        if (++tcc897x_pmu_wdt_zeros >= 8) {
            tcc897x_pmu_wdt_zeros = 0;
            qemu_system_reset_request(SHUTDOWN_CAUSE_GUEST_RESET);
        }
    } else {
        tcc897x_pmu_wdt_zeros = 0;
    }
    tcc897x_pmu[addr / 4] = v;
}

static const MemoryRegionOps tcc897x_pmu_ops = {
    .read = tcc897x_pmu_read,
    .write = tcc897x_pmu_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

/*
 * GPIO/pinctrl: a register file; each port's data register is at +0x00.
 * Driven inputs, levels as a TM23 unit prints them: GPC22 ("debug-gpio",
 * keeps the console at full log level), GPB24 (LCD OEM strap; low selects no
 * panel, so no framebuffer), GPB8/13/16 and GPC14 (display link straps).
 * All other inputs read low.
 */
static uint32_t tcc897x_gpio[0x300 / 4];

static uint64_t tcc897x_gpio_read(void *opaque, hwaddr addr, unsigned size)
{
    static const uint32_t high[] = {
        [0x40 / 0x40] = 1u << 24 | 1u << 16 | 1u << 13 | 1u << 8,
        [0x80 / 0x40] = 1u << 22 | 1u << 14,
    };

    return tcc897x_gpio[addr / 4] |
           (addr <= 0x80 && !(addr & 0x3f) ? high[addr / 0x40] : 0);
}

static void tcc897x_gpio_write(void *opaque, hwaddr addr, uint64_t v,
                               unsigned size)
{
    tcc897x_gpio[addr / 4] = v;
}

static const MemoryRegionOps tcc897x_gpio_ops = {
    .read = tcc897x_gpio_read,
    .write = tcc897x_gpio_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

/*
 * UART2 (MICOM link) receive DMA: GDMA controller 1, channel 0. The kernel
 * never takes receive interrupts on this port; a timer compares the channel's
 * current destination address (0x1c) with its start (0x10) and reads the
 * bytes between them from a 32 KiB ring. Bytes come from the chardev with
 * id "micom-rx"; transmit stays on the port's 16550.
 */
#define TCC897X_MICOM_DMA   0x76030100u
#define TCC897X_DMA_RING    0x8000u
static uint32_t tcc897x_dma[0x94 / 4];
static CharBackend tcc897x_micom_rx;

static uint64_t tcc897x_dma_read(void *opaque, hwaddr addr, unsigned size)
{
    return tcc897x_dma[addr / 4];
}

static void tcc897x_dma_write(void *opaque, hwaddr addr, uint64_t v,
                              unsigned size)
{
    tcc897x_dma[addr / 4] = v;
    if (addr == 0x10) {
        tcc897x_dma[0x1c / 4] = v; /* current restarts at the new start */
    }
}

static const MemoryRegionOps tcc897x_dma_ops = {
    .read = tcc897x_dma_read,
    .write = tcc897x_dma_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

static int tcc897x_micom_can_rx(void *opaque)
{
    return (tcc897x_dma[0x24 / 4] & 1) ? 256 : 0; /* channel enabled */
}

static void tcc897x_micom_rx_bytes(void *opaque, const uint8_t *buf, int len)
{
    uint32_t start = tcc897x_dma[0x10 / 4];
    uint32_t *cur = &tcc897x_dma[0x1c / 4];

    for (int i = 0; i < len; i++) {
        cpu_physical_memory_write(*cur, &buf[i], 1);
        if (++*cur >= start + TCC897X_DMA_RING) {
            *cur = start;
        }
    }
}

static void tcc897x_dma_reset(void *opaque)
{
    memset(tcc897x_dma, 0, sizeof(tcc897x_dma));
    tcc897x_dma[0x1c / 4] = 0x20000000; /* the driver's "never ran" marker */
}

/* UART port-config block: mux words at 0x0/0x4, pending-port mask at 0xc. */
static qemu_irq tcc897x_uart_spi;
static uint32_t tcc897x_uart_pending;
static uint32_t tcc897x_uart_mux[2];

static void tcc897x_uart_irq(void *opaque, int n, int level)
{
    tcc897x_uart_pending = deposit32(tcc897x_uart_pending, n, 1, !!level);
    qemu_set_irq(tcc897x_uart_spi, tcc897x_uart_pending != 0);
}

static uint64_t tcc897x_uartcfg_read(void *opaque, hwaddr addr, unsigned size)
{
    return addr == 0xc ? tcc897x_uart_pending
                       : addr < 8 ? tcc897x_uart_mux[addr / 4] : 0;
}

static void tcc897x_uartcfg_write(void *opaque, hwaddr addr, uint64_t v,
                                  unsigned size)
{
    if (addr < 8) {
        tcc897x_uart_mux[addr / 4] = v;
    }
}

static const MemoryRegionOps tcc897x_uartcfg_ops = {
    .read = tcc897x_uartcfg_read,
    .write = tcc897x_uartcfg_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

/*
 * VIOC display block: a register file plus a scanout of display 0.
 * shortcut: shows only the first enabled RDMA layer (0-3) and assumes 32-bit
 * BGRX; no mixer, scaler, vsync interrupt or second display. Upgrade when
 * video/overlay layers or vsync-driven code matter.
 */
#define TCC897X_VIOC 0x72000000
#define VIOC_RDMA(n, reg) ((0x400 + (n) * 0x100 + (reg)) / 4)

static uint32_t tcc897x_vioc[0x10000 / 4];
static QemuConsole *tcc897x_console;

static uint64_t tcc897x_vioc_read(void *opaque, hwaddr addr, unsigned size)
{
    return tcc897x_vioc[addr / 4];
}

static void tcc897x_vioc_write(void *opaque, hwaddr addr, uint64_t v,
                               unsigned size)
{
    /* RDMA control: "update" (bit 16) latches at once and reads back clear */
    if (addr >= 0x400 && addr < 0x1400 && !(addr & 0xff)) {
        v &= ~(1u << 16);
    }
    tcc897x_vioc[addr / 4] = v;
}

static const MemoryRegionOps tcc897x_vioc_ops = {
    .read = tcc897x_vioc_read,
    .write = tcc897x_vioc_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

static void tcc897x_vioc_update(void *opaque)
{
    for (unsigned n = 0; n < 4; n++) {
        uint32_t size = tcc897x_vioc[VIOC_RDMA(n, 0x08)];
        uint32_t base = tcc897x_vioc[VIOC_RDMA(n, 0x0c)];
        uint32_t stride = tcc897x_vioc[VIOC_RDMA(n, 0x1c)] & 0xffff;
        unsigned w = size & 0x1fff, h = size >> 16 & 0x1fff;
        DisplaySurface *surface;

        if (!(tcc897x_vioc[VIOC_RDMA(n, 0)] & 1u << 28) || !base) {
            continue;
        }
        if (!w || !h) {
            /*
             * The kernel only pans; the stock bootloader programs the size.
             * Seeding the size register instead stops the kernel enabling
             * the layer, so the panel size is assumed here.
             */
            w = 1920;
            h = 720;
        }
        surface = qemu_console_surface(tcc897x_console);
        if (surface_width(surface) != w || surface_height(surface) != h) {
            qemu_console_resize(tcc897x_console, w, h);
            surface = qemu_console_surface(tcc897x_console);
        }
        for (unsigned y = 0; y < h; y++) {
            cpu_physical_memory_read(base + (hwaddr)y * MAX(stride, w * 4),
                                     (uint8_t *)surface_data(surface) +
                                     y * surface_stride(surface), w * 4);
        }
        dpy_gfx_update(tcc897x_console, 0, 0, w, h);
        return;
    }
}

static const GraphicHwOps tcc897x_vioc_gfx_ops = {
    .gfx_update = tcc897x_vioc_update,
};

/* EHCI PHY config block: a register file; "PHY valid" (bit 21) always set. */
static uint32_t tcc897x_ehci_phy[0x30 / 4];

static uint64_t tcc897x_ehci_phy_read(void *opaque, hwaddr addr, unsigned size)
{
    return tcc897x_ehci_phy[addr / 4] | (addr == 4 ? 1u << 21 : 0);
}

static void tcc897x_ehci_phy_write(void *opaque, hwaddr addr, uint64_t v,
                                   unsigned size)
{
    tcc897x_ehci_phy[addr / 4] = v;
}

static const MemoryRegionOps tcc897x_ehci_phy_ops = {
    .read = tcc897x_ehci_phy_read,
    .write = tcc897x_ehci_phy_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

static const MemoryRegionOps tcc897x_ckc_ops = {
    .read = tcc897x_ckc_read,
    .write = tcc897x_ckc_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};
static uint32_t tcc897x_smp_cores;
/* Boot ROM ID words at 0x14 (chip) and 0x1c (revision); the USB OTG driver
 * reads them. Values are assumed, not read from a unit: any revision at or
 * above 0x15101903 selects the driver's current-silicon path. */
static const uint32_t tcc897x_rom_id[] = { 0x8971, 0, 0x15101903 };

/*
 * Mali-400 MP2 "Utgard" GPU.
 *
 * The stock kernel's mali-utgard driver expects a GPU at 0x70000000 laid out
 * as MALI_GPU_RESOURCES_MALI400_MP2 (kernel mali_utgard.h): a GP at +0x0000,
 * L2 at +0x1000, PMU at +0x2000, the GP/PP0/PP1 MMUs at +0x3000/+0x4000/
 * +0x5000, and PP0/PP1 at +0x8000/+0xa000. With no model the catch-all IO
 * region reads 0, the driver's product-id probe finds no Mali, and probe
 * fails with -14.
 *
 * State of the model: the identity, reset and power handshakes the driver
 * polls at probe, and job hand-off. Jobs execute on the host CPU
 * (gen5w-utgard.h): GP jobs shade the vertices and record the frame's draws,
 * PP jobs rasterise them and write the tiles back. A job runs on a host
 * thread while the guest goes on, and its interrupt follows when it is done.
 * What the executor does not model (depth and stencil tests among others) is
 * reported once per kind.
 *
 * Revision r1p1 is assumed, not read from a unit.
 */
#define MALI_GP_PRODUCT   0x0b070101u  /* (MALI400_GP_PRODUCT_ID<<16) | r1p1 */
#define MALI_PP_PRODUCT   0xcd070101u  /* (MALI400_PP_PRODUCT_ID<<16) | r1p1 */
#define MALI_GP_RESET_DONE (1u << 19)  /* MALI400GP_REG_VAL_IRQ_RESET_COMPLETED */
#define MALI_PP_RESET_DONE (1u << 12)  /* MALI400PP_REG_VAL_IRQ_RESET_COMPLETED */
#define MALI_PP_END_OF_FRAME 1u        /* MALI200_REG_VAL_IRQ_END_OF_FRAME */

static struct {
    uint32_t gp_rawstat, gp_mask;
    uint32_t pp_rawstat[2], pp_mask[2];
    uint32_t pmu_rawstat;
    uint32_t stopped;         /* bit per core (as below): bus stopped until a reset */
    uint32_t mmu_dte[3];      /* 0 = GP, 1 = PP0, 2 = PP1 */
    uint32_t mmu_status[3];
    /* Registers with no behaviour of their own read back what was written
     * (the driver's hard reset tests that on a performance counter limit). */
    uint32_t gp_reg[0x40];    /* 0x00: VSCL s/e, PLBUCL s/e, PLBU_ALLOC s/e */
    uint32_t pp_reg[2][0x100]; /* frame at 0x000, write-back units at 0x100.. */
    uint32_t pp_mgmt[2][0x40]; /* 0x1000.. */
} tcc897x_mali;
static qemu_irq tcc897x_mali_gp_irq, tcc897x_mali_pp_irq[2];
static UtgardExec tcc897x_utgard;
static const uint8_t *tcc897x_ram;      /* guest RAM in host memory */
static uint64_t tcc897x_ram_size;

/*
 * Jobs read and write guest RAM only, never device registers. The parts of a
 * fragment job read from several threads at once, so reads come straight from
 * host memory. Writes come from the one thread that runs the job and go
 * through the memory API, which marks the pages dirty. That thread is not a
 * CPU's and does not hold the big lock: RAM needs neither.
 */
static bool mali_ram_io(void *opaque, uint64_t pa, void *data, size_t size,
                        bool write)
{
    if (pa < TCC897X_RAM_BASE || pa - TCC897X_RAM_BASE > tcc897x_ram_size ||
        size > tcc897x_ram_size - (pa - TCC897X_RAM_BASE)) {
        return false;
    }
    if (write) {
        cpu_physical_memory_write(pa, data, size);
    } else {
        memcpy(data, tcc897x_ram + (pa - TCC897X_RAM_BASE), size);
    }
    return true;
}

/*
 * The parts of a fragment job, drawn on MALI_THREADS threads (default: half
 * the host's processors, or all but six of them if that is more, 12 at most;
 * 1 draws on the calling thread alone as one part). The calling thread and
 * the pool's each take the next part until none is left. One job runs at a
 * time (mali_jobs below).
 */
static ThreadPool *tcc897x_mali_pool;
static unsigned tcc897x_mali_threads;
static struct {
    void (*fn)(void *arg, unsigned i);
    void *arg;
    unsigned n, next;
} mali_work;

static int mali_pull(void *opaque)
{
    for (;;) {
        unsigned i = qatomic_fetch_inc(&mali_work.next);

        if (i >= mali_work.n) {
            return 0;
        }
        mali_work.fn(mali_work.arg, i);
    }
}

static void mali_parallel(void *opaque, void (*fn)(void *arg, unsigned i),
                          void *arg, unsigned n)
{
    mali_work.fn = fn;
    mali_work.arg = arg;
    mali_work.n = n;
    mali_work.next = 0;
    for (unsigned t = 1; t < tcc897x_mali_threads && t < n; t++) {
        thread_pool_submit(tcc897x_mali_pool, mali_pull, NULL, NULL);
    }
    mali_pull(NULL);
    thread_pool_wait(tcc897x_mali_pool);
}

static void mali_parallel_init(void)
{
    const char *s = getenv("MALI_THREADS");
    /* Not g_get_num_processors(): on Apple silicon it counts one kind of core only. */
    int cpus = sysconf(_SC_NPROCESSORS_ONLN);
    /*
     * Measured on 18 processors with jobs finishing on their own thread: a
     * drag gives 23 screen updates a second on 8 threads and 30 on 12. Six
     * are left for the guest's two processors and the rest of QEMU.
     */
    int threads = s ? atoi(s) : MIN(12, MAX(cpus / 2, cpus - 6));

    if (threads < 2) {
        return;
    }
    tcc897x_mali_threads = MIN(threads, 64);
    tcc897x_mali_pool = thread_pool_new();
    thread_pool_set_max_threads(tcc897x_mali_pool, tcc897x_mali_threads - 1);
    tcc897x_utgard.parallel = mali_parallel;
    /*
     * Two parts a thread: a thread whose part had little to draw takes another.
     * Measured on captured frames: more parts help a frame whose rows differ
     * in work and cost an even one a few percent.
     */
    tcc897x_utgard.parts = tcc897x_mali_threads * 2;
}

/* Host diagnosis: what the executor could not do, each message once. */
static void mali_report(void)
{
    static const char *last;
    static unsigned faults;
    static uint64_t seen;
    static uint32_t pp_seen[3];

    if (tcc897x_utgard.gp_seen != seen) {
        seen = tcc897x_utgard.gp_seen;
        fprintf(stderr, "[MALI] vertex shader operations seen: %016" PRIx64 "\n",
                seen);
    }
    if (memcmp(pp_seen, tcc897x_utgard.pp_seen, sizeof(pp_seen))) {
        memcpy(pp_seen, tcc897x_utgard.pp_seen, sizeof(pp_seen));
        fprintf(stderr, "[MALI] fragment shader operations seen: %08x %08x %08x\n",
                pp_seen[0], pp_seen[1], pp_seen[2]);
    }
    if (tcc897x_utgard.unsupported && tcc897x_utgard.unsupported != last) {
        last = tcc897x_utgard.unsupported;
        fprintf(stderr, "[MALI] unsupported: %s\n", last);
    }
    if (tcc897x_utgard.m.fault && faults < 8) {
        faults++;
        fprintf(stderr, "[MALI] job stopped, no mapping at %08x\n",
                tcc897x_utgard.m.fault_va);
    }
}

static void mali_irq_update(void)
{
    qemu_set_irq(tcc897x_mali_gp_irq,
                 (tcc897x_mali.gp_rawstat & tcc897x_mali.gp_mask) != 0);
    for (unsigned i = 0; i < 2; i++) {
        qemu_set_irq(tcc897x_mali_pp_irq[i],
                     (tcc897x_mali.pp_rawstat[i] & tcc897x_mali.pp_mask[i]) != 0);
    }
}

/* The driver only writes PP frame registers that differ from these reset
 * values (mali_frame_registers_reset_values in the kernel's mali_pp.c). */
static void mali_pp_reset(unsigned pp)
{
    memset(tcc897x_mali.pp_reg[pp], 0, sizeof(tcc897x_mali.pp_reg[pp]));
    tcc897x_mali.pp_reg[pp][0x0c / 4] = 0x2;
    tcc897x_mali.pp_reg[pp][0x48 / 4] = 0x75;
}

/*
 * Job capture for offline replay. With MALI_CAPTURE=<prefix> each GP and PP
 * job start writes <prefix>-NNNN-{gp,pp0,pp1}.bin: four header words (magic,
 * core, page directory address, register count), the job's registers, then
 * every page the core's MMU maps as (va, 4096 bytes). The job executors are
 * developed against these files without booting Android.
 * MALI_CAPTURE_ARM=<file> waits until that file exists; MALI_CAPTURE_SKIP=<n>
 * then skips n jobs; MALI_CAPTURE_MAX=<n> stops after n files (default 24).
 * MALI_CAPTURE_NEW=1 keeps only GP jobs whose vertex shader used an operation
 * no earlier job had; those are written after the job ran, so the outputs are
 * already in them.
 * ponytail: throwaway instrumentation that dumps the whole address space per
 * job (tens of MiB); narrow it to the pages a job reads if that gets too big.
 */
static void mali_capture(unsigned core, uint32_t dte_pa, const uint32_t *regs,
                         uint32_t nregs)
{
    static const char *const names[] = { "gp", "pp0", "pp1" };
    static int skip = -1, left;
    static int seq;
    const char *prefix = getenv("MALI_CAPTURE"), *arm = getenv("MALI_CAPTURE_ARM");
    uint32_t hdr[4] = { 0x31424a4d /* "MJB1" */, core, dte_pa, nregs };
    uint32_t dir[1024], tab[1024];
    uint8_t page[0x1000];
    char p[600];
    FILE *f;

    if (!prefix || (arm && access(arm, F_OK) != 0)) {
        return;
    }
    if (skip < 0) {
        const char *s = getenv("MALI_CAPTURE_SKIP");
        const char *m = getenv("MALI_CAPTURE_MAX");

        skip = s ? atoi(s) : 0;
        left = m ? atoi(m) : 24;
    }
    if (seq++ < skip || left <= 0) {
        return;
    }
    left--;
    snprintf(p, sizeof(p), "%s-%04d-%s.bin", prefix, seq - 1, names[core]);
    f = fopen(p, "wb");
    if (!f) {
        return;
    }
    fwrite(hdr, 4, 4, f);
    fwrite(regs, 4, nregs, f);
    cpu_physical_memory_read(dte_pa, dir, sizeof(dir));
    for (unsigned d = 0; d < 1024; d++) {
        if (!(dir[d] & 1)) {                /* MALI_MMU_FLAGS_PRESENT */
            continue;
        }
        cpu_physical_memory_read(dir[d] & 0xfffff000u, tab, sizeof(tab));
        for (unsigned t = 0; t < 1024; t++) {
            uint32_t va = d << 22 | t << 12;

            if (!(tab[t] & 1)) {
                continue;
            }
            cpu_physical_memory_read(tab[t] & 0xfffff000u, page, sizeof(page));
            fwrite(&va, 4, 1, f);
            fwrite(page, 1, sizeof(page), f);
        }
    }
    fclose(f);
}

/*
 * Jobs run on a thread of their own, one at a time and in the order the
 * guest started them, so the guest runs on while a job draws. The executor
 * then reads and writes guest RAM beside the guest, as the GPU does: the
 * driver leaves a job's memory alone until the job's interrupt.
 *
 * What would disturb a running job on the GPU (a reset or a bus stop of its
 * core, a stall or a new page directory on its MMU) waits here until the job
 * is done, so the job looks as if it had finished just before. The driver
 * stalls an MMU whenever a process frees GPU memory while one of its jobs
 * runs; MALI_STATS=1 counts these waits.
 * ponytail: such a wait lasts the whole job, where the GPU stalls within a
 * few bus cycles; give the executor a point to stop at if the waits get long.
 *
 * MALI_ASYNC=0 runs every job inside the register write that starts it, with
 * its interrupt at once. All of this state is under the big lock; a job
 * itself runs without it.
 */
typedef struct MaliJob {
    uint32_t dte;               /* page directory when the job started */
    uint32_t start;             /* GP: the START_VS and START_PLBU bits */
    uint32_t regs[0x100];       /* GP: six frame registers, then start; PP: all */
    int64_t ns;                 /* PP: time in the executor */
} MaliJob;
static struct {
    MaliJob job[3];             /* 0 = GP, 1 = PP0, 2 = PP1 */
    uint8_t queue[3];           /* cores with a job to run, oldest first */
    unsigned queued;
    uint32_t busy;              /* bit per core: started, interrupt not raised yet */
    QemuCond work, done;
    bool sync;
    uint32_t waits;             /* host diagnosis */
    int64_t wait_ns;
} mali_jobs;

/* Returns when none of these cores has a job. Lets go of the big lock while
 * it waits, so other register accesses can come in between. */
static void mali_job_wait(uint32_t cores)
{
    int64_t t;

    if (!(mali_jobs.busy & cores)) {
        return;
    }
    t = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    do {
        qemu_cond_wait_bql(&mali_jobs.done);
    } while (mali_jobs.busy & cores);
    mali_jobs.waits++;
    mali_jobs.wait_ns += qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - t;
}

/* Host diagnosis: each kind of fragment job (size, write-back units), once. */
static void mali_pp_describe(const uint32_t *r)
{
    static uint32_t seen[64][26];
    static unsigned nseen;
    uint32_t kind[26] = { tcc897x_utgard.pp.width, tcc897x_utgard.pp.height,
                          r[0x0c / 4], r[0x28 / 4], r[0x2c / 4], r[0x44 / 4] };

    for (unsigned k = 0; k < 3; k++) {      /* all of a unit but its address */
        const uint32_t *wb = r + 0x100 / 4 * (k + 1);

        kind[6 + k * 6] = wb[0];
        memcpy(&kind[7 + k * 6], &wb[2], 5 * 4);
    }
    for (unsigned i = 0; i < nseen; i++) {
        if (!memcmp(seen[i], kind, sizeof(kind))) {
            return;
        }
    }
    if (nseen == ARRAY_SIZE(seen)) {
        return;
    }
    memcpy(seen[nseen++], kind, sizeof(kind));
    fprintf(stderr, "[MALI] fragment job: tiles %ux%u pixels, flags %x, box %08x %08x, "
            "origin offset y %u", kind[0], kind[1], kind[2], kind[3], kind[4], kind[5]);
    for (unsigned k = 0; k < 3; k++) {
        const uint32_t *w = &kind[6 + k * 6];

        if (w[0]) {
            fprintf(stderr, "; write-back %u type %u format %u downsample %u "
                    "layout %u pitch %u flags %x", k, w[0], w[1], w[2], w[3], w[4], w[5]);
        }
    }
    fprintf(stderr, "\n");
}

/* Host diagnosis, with MALI_STATS=1: the fragment executor's load, every
 * five seconds in which it ran. Under the big lock, on the thread that ran
 * the job. */
static void mali_pp_stats(int64_t ns)
{
    static int64_t since, spent, waited;
    static uint32_t jobs, fragments, waits;
    static int on = -1;
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);

    if (on < 0) {
        on = getenv("MALI_STATS") != NULL;
        since = now;
        fragments = tcc897x_utgard.fragments;
    }
    jobs++;
    spent += ns;
    if (on && now - since >= 5 * NANOSECONDS_PER_SECOND) {
        fprintf(stderr, "[MALI] %.1f s: %u fragment jobs, %u fragments, %.0f ms "
                "in the executor on %u threads, %u waits for a job (%.0f ms)\n",
                (now - since) / 1e9, jobs,
                tcc897x_utgard.fragments - fragments, spent / 1e6,
                MAX(tcc897x_mali_threads, 1), mali_jobs.waits - waits,
                (mali_jobs.wait_ns - waited) / 1e6);
        since = now;
        spent = 0;
        jobs = 0;
        fragments = tcc897x_utgard.fragments;
        waits = mali_jobs.waits;
        waited = mali_jobs.wait_ns;
    }
}

/* One job, from its copy of the registers. Not under the big lock unless
 * MALI_ASYNC=0. */
static void mali_job_run(unsigned core)
{
    MaliJob *j = &mali_jobs.job[core];
    bool only_new = getenv("MALI_CAPTURE_NEW");

    if (core == 0) {
        uint64_t seen = tcc897x_utgard.gp_seen;

        if (!only_new) {
            mali_capture(0, j->dte, j->regs, 7);
        }
        utgard_gp_job(&tcc897x_utgard, j->dte, j->regs, j->start);
        if (only_new && tcc897x_utgard.gp_seen != seen) {
            mali_capture(0, j->dte, j->regs, 7);
        }
    } else {
        int64_t t;

        if (!only_new) {
            mali_capture(core, j->dte, j->regs, ARRAY_SIZE(j->regs));
        }
        t = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
        utgard_pp_job(&tcc897x_utgard, j->dte, j->regs);
        j->ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - t;
        mali_pp_describe(j->regs);
    }
    mali_report();
}

/* The VS and PLBU end-of-list interrupt bits sit at the START_VS and
 * START_PLBU command bit positions. */
static void mali_job_done(unsigned core)
{
    if (core == 0) {
        tcc897x_mali.gp_rawstat |= mali_jobs.job[0].start;
    } else {
        tcc897x_mali.pp_rawstat[core - 1] |= MALI_PP_END_OF_FRAME;
        mali_pp_stats(mali_jobs.job[core].ns);
    }
    mali_jobs.busy &= ~(1u << core);
    mali_irq_update();
    qemu_cond_broadcast(&mali_jobs.done);
}

static void *mali_job_thread(void *opaque)
{
    bql_lock();
    for (;;) {
        unsigned core;

        while (!mali_jobs.queued) {
            qemu_cond_wait_bql(&mali_jobs.work);
        }
        core = mali_jobs.queue[0];
        memmove(mali_jobs.queue, mali_jobs.queue + 1, --mali_jobs.queued);
        bql_unlock();
        mali_job_run(core);
        bql_lock();
        mali_job_done(core);
    }
    return NULL;
}

/* The core has no job: every write that starts one waits for that first. */
static void mali_job_start(unsigned core, uint32_t start)
{
    MaliJob *j = &mali_jobs.job[core];

    j->dte = tcc897x_mali.mmu_dte[core] & 0xfffff000u;
    j->start = start;
    if (core == 0) {
        memcpy(j->regs, tcc897x_mali.gp_reg, 6 * 4);
        j->regs[6] = start;
    } else {
        memcpy(j->regs, tcc897x_mali.pp_reg[core - 1], sizeof(j->regs));
    }
    mali_jobs.busy |= 1u << core;
    if (mali_jobs.sync) {
        mali_job_run(core);
        mali_job_done(core);
        return;
    }
    mali_jobs.queue[mali_jobs.queued++] = core;
    qemu_cond_signal(&mali_jobs.work);
}

/* A stopped machine has no job in flight: nothing writes guest RAM behind a
 * paused guest, and no job outlives the CPUs at exit. */
static void mali_vm_state(void *opaque, bool running, RunState state)
{
    if (!running) {
        mali_job_wait(7);
    }
}

static void mali_jobs_init(void)
{
    const char *s = getenv("MALI_ASYNC");
    QemuThread thread;

    qemu_cond_init(&mali_jobs.work);
    qemu_cond_init(&mali_jobs.done);
    qemu_add_vm_change_state_handler(mali_vm_state, NULL);
    mali_jobs.sync = s && !atoi(s);
    if (!mali_jobs.sync) {
        qemu_thread_create(&thread, "mali-jobs", mali_job_thread, NULL,
                           QEMU_THREAD_DETACHED);
    }
}

static void tcc897x_mali_reset(void *opaque)
{
    mali_job_wait(7);
    memset(&tcc897x_mali, 0, sizeof(tcc897x_mali));
    memset(tcc897x_utgard.frames, 0, sizeof(tcc897x_utgard.frames));
    mali_pp_reset(0);
    mali_pp_reset(1);
    mali_irq_update();
}

/*
 * Debug aids, off unless their environment variable is set.
 * ponytail: stderr diagnostics, delete once the GPU model no longer needs them.
 *   MALI_TRACE=1  log every Mali register access (repeats folded).
 *   TCC_WATCH=1   every 2 s log each core's halt/timer/GIC state, to see why
 *                 a core stops taking interrupts.
 */
static void mali_trace(char rw, hwaddr a, uint32_t v)
{
    static int on = -1;
    static hwaddr la;
    static uint32_t lv;
    static char lrw;
    static unsigned rep;

    if (on < 0) {
        on = getenv("MALI_TRACE") != NULL;
    }
    if (!on) {
        return;
    }
    if (rw == lrw && a == la && v == lv) {
        rep++;
        return;
    }
    if (rep) {
        fprintf(stderr, "[MALI] ... x%u\n", rep + 1);
    }
    rep = 0;
    lrw = rw;
    la = a;
    lv = v;
    fprintf(stderr, "[MALI] %c %05x %08x t=%.3f\n", rw, (unsigned)a, v,
            qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) / 1e9);
}

static GICState *tcc897x_gic;
static QEMUTimer *tcc897x_watch_timer;

static void tcc897x_watch(void *opaque)
{
    GICState *s = tcc897x_gic;
    CPUState *cs;

    CPU_FOREACH(cs) {
        CPUARMState *env = &ARM_CPU(cs)->env;
        ARMGenericTimer *vt = &env->cp15.c14_timer[GTIMER_VIRT];
        int c = cs->cpu_index, m = 1 << c;
        unsigned sgi = 0;

        for (int i = 0; i < GIC_NR_SGIS; i++) {
            sgi |= (s->sgi_pending[i][c] != 0) << i;
        }
        /* late: seconds since the virtual timer came due (negative = not yet) */
        fprintf(stderr, "[WATCH] t=%.1f cpu%d halt=%d ireq=%x pc=%08x cpsr=%08x "
                "vt ctl=%x late=%.3f | gic d=%x c=%x pmr=%x run=%x apr=%x "
                "pend=%d ppi27 en%d pe%d ac%d lv%d sgi=%04x\n",
                qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) / 1e9, c, cs->halted,
                cs->interrupt_request, env->regs[15], cpsr_read(env),
                (unsigned)vt->ctl,
                (int64_t)(gt_get_countervalue(env) - vt->cval) / 62.5e6,
                s->ctlr, s->cpu_ctlr[c], s->priority_mask[c],
                s->running_priority[c], s->apr[0][c], s->current_pending[c],
                !!(s->irq_state[27].enabled & m), !!(s->irq_state[27].pending & m),
                !!(s->irq_state[27].active & m), !!(s->irq_state[27].level & m),
                sgi);
    }
    timer_mod(tcc897x_watch_timer,
              qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 2000);
}

static uint64_t mali_reg_read(hwaddr a)
{
    if (a < 0x1000) {                       /* GP mgmt */
        switch (a) {
        case 0x6c: return MALI_GP_PRODUCT;  /* VERSION */
        case 0x20: return 0;                /* CMD */
        case 0x24: return tcc897x_mali.gp_rawstat; /* INT_RAWSTAT */
        case 0x2c: return tcc897x_mali.gp_mask;    /* INT_MASK */
        case 0x30: return tcc897x_mali.gp_rawstat & tcc897x_mali.gp_mask; /* INT_STAT */
        case 0x68: return tcc897x_mali.stopped & 1 ? 4 : 0; /* STATUS: BUS_STOPPED */
        }
        return a < 0x100 ? tcc897x_mali.gp_reg[a >> 2] : 0;
    }
    if (a >= 0x2000 && a < 0x3000) {        /* PMU */
        switch (a - 0x2000) {
        case 0x08: return 0;                /* STATUS: all cores powered */
        case 0x10: return tcc897x_mali.pmu_rawstat; /* INT_RAWSTAT */
        }
        return 0;
    }
    if (a >= 0x3000 && a < 0x6000) {        /* GP/PP0/PP1 MMU */
        unsigned i = (a - 0x3000) >> 12;
        switch (a & 0xfff) {
        case 0x00: return tcc897x_mali.mmu_dte[i] & 0xfffff000u; /* DTE_ADDR */
        case 0x04: return tcc897x_mali.mmu_status[i];           /* STATUS */
        }
        return 0;
    }
    if (a >= 0x8000 && a < 0xc000) {        /* PP0/PP1, mgmt regs at +0x1000 */
        unsigned pp = (a - 0x8000) >> 13;
        hwaddr sub = (a - 0x8000) & 0x1fff;

        if (sub < 0x400) {
            return tcc897x_mali.pp_reg[pp][sub >> 2];
        }
        switch (sub) {
        case 0x1000: return MALI_PP_PRODUCT;            /* VERSION */
        case 0x1004: return tcc897x_mali.pp_reg[pp][0]; /* CURRENT_REND_LIST_ADDR */
        case 0x1008:                                    /* STATUS: BUS_STOPPED */
            return tcc897x_mali.stopped & (2u << pp) ? 1u << 4 : 0;
        case 0x100c: return 0;                          /* CTRL_MGMT */
        case 0x1020: return tcc897x_mali.pp_rawstat[pp]; /* INT_RAWSTAT */
        case 0x1028: return tcc897x_mali.pp_mask[pp];   /* INT_MASK */
        case 0x102c: return tcc897x_mali.pp_rawstat[pp] & tcc897x_mali.pp_mask[pp];
        }
        return sub >= 0x1000 && sub < 0x1100 ?
               tcc897x_mali.pp_mgmt[pp][(sub - 0x1000) >> 2] : 0;
    }
    return 0;
}

static uint64_t tcc897x_mali_read(void *opaque, hwaddr a, unsigned size)
{
    uint64_t v = mali_reg_read(a);

    mali_trace('R', a, v);
    return v;
}

static void tcc897x_mali_write(void *opaque, hwaddr a, uint64_t v, unsigned size)
{
    mali_trace('W', a, v);
    if (a < 0x1000) {                       /* GP mgmt */
        if (a < 0x100) {
            tcc897x_mali.gp_reg[a >> 2] = v;
        }
        if (a == 0x20) {                    /* CMD */
            mali_job_wait(1);
            /* A reset leaves RESET_COMPLETED as the only raw interrupt bit;
             * the driver sets every bit first and then tests for exactly it. */
            if (v & ((1u << 5) | (1u << 10))) {     /* RESET / SOFT_RESET */
                tcc897x_mali.gp_rawstat = MALI_GP_RESET_DONE;
                tcc897x_mali.stopped &= ~1u;
            } else if (v & (1u << 9)) {     /* STOP_BUS */
                tcc897x_mali.stopped |= 1;
            } else if (v & 3) {             /* START_VS / START_PLBU */
                mali_job_start(0, v & 3);
            }
        } else if (a == 0x24) {             /* INT_RAWSTAT: a write sets bits */
            tcc897x_mali.gp_rawstat |= v;
        } else if (a == 0x28) {             /* INT_CLEAR */
            tcc897x_mali.gp_rawstat &= ~(uint32_t)v;
        } else if (a == 0x2c) {             /* INT_MASK */
            tcc897x_mali.gp_mask = v;
        }
        mali_irq_update();
        return;
    }
    if (a >= 0x2000 && a < 0x3000) {        /* PMU */
        unsigned r = a - 0x2000;
        if (r == 0x00 || r == 0x04)         /* POWER_UP / POWER_DOWN: command done */
            tcc897x_mali.pmu_rawstat |= 1u;
        else if (r == 0x18)                 /* INT_CLEAR */
            tcc897x_mali.pmu_rawstat &= ~(uint32_t)v;
        return;
    }
    if (a >= 0x3000 && a < 0x6000) {        /* GP/PP0/PP1 MMU */
        unsigned i = (a - 0x3000) >> 12;

        mali_job_wait(1u << i);
        switch (a & 0xfff) {
        case 0x00: tcc897x_mali.mmu_dte[i] = v; break;      /* DTE_ADDR */
        case 0x08:                                          /* COMMAND */
            switch (v) {
            case 6: tcc897x_mali.mmu_dte[i] = 0;            /* HARD_RESET */
                    tcc897x_mali.mmu_status[i] = 0; break;
            case 0: tcc897x_mali.mmu_status[i] |= 1u << 0; break; /* ENABLE_PAGING */
            case 1: tcc897x_mali.mmu_status[i] &= ~(1u << 0); break; /* DISABLE_PAGING */
            case 2: tcc897x_mali.mmu_status[i] |= 1u << 2; break; /* ENABLE_STALL */
            case 3: tcc897x_mali.mmu_status[i] &= ~(1u << 2); break; /* DISABLE_STALL */
            }
            break;
        }
        return;
    }
    if (a >= 0x8000 && a < 0xc000) {        /* PP0/PP1 */
        unsigned pp = (a - 0x8000) >> 13;
        hwaddr sub = (a - 0x8000) & 0x1fff;
        if (sub < 0x400) {                  /* frame and write-back registers */
            tcc897x_mali.pp_reg[pp][sub >> 2] = v;
        } else if (sub >= 0x1000 && sub < 0x1100) {
            tcc897x_mali.pp_mgmt[pp][(sub - 0x1000) >> 2] = v;
        }
        if (sub == 0x100c) {                /* CTRL_MGMT */
            mali_job_wait(2u << pp);
            if (v & ((1u << 5) | (1u << 7))) {   /* FORCE_RESET / SOFT_RESET */
                mali_pp_reset(pp);
                tcc897x_mali.pp_rawstat[pp] = MALI_PP_RESET_DONE;
                tcc897x_mali.stopped &= ~(2u << pp);
            } else if (v & 1) {                  /* STOP_BUS */
                tcc897x_mali.stopped |= 2u << pp;
            } else if (v & (1u << 6)) {          /* START_RENDERING */
                mali_job_start(1 + pp, 0);
            }
        } else if (sub == 0x1020) {         /* INT_RAWSTAT: a write sets bits */
            tcc897x_mali.pp_rawstat[pp] |= v;
        } else if (sub == 0x1024) {         /* INT_CLEAR */
            tcc897x_mali.pp_rawstat[pp] &= ~(uint32_t)v;
        } else if (sub == 0x1028) {         /* INT_MASK */
            tcc897x_mali.pp_mask[pp] = v;
        }
        mali_irq_update();
        return;
    }
}

static const MemoryRegionOps tcc897x_mali_ops = {
    .read = tcc897x_mali_read,
    .write = tcc897x_mali_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

static void tcc897x_init(MachineState *machine)
{
    unsigned n = machine->smp.cpus;
    MemoryRegion *sysmem = get_system_memory();
    DeviceState *gic = qdev_new("arm_gic");
    SysBusDevice *gicbus = SYS_BUS_DEVICE(gic);
    MemoryRegion *sram = g_new(MemoryRegion, 1);
    MemoryRegion *ckc = g_new(MemoryRegion, 1);
    MemoryRegion *adc = g_new(MemoryRegion, 1);
    MemoryRegion *pmu = g_new(MemoryRegion, 1);
    MemoryRegion *rom = g_new(MemoryRegion, 1);
    MemoryRegion *gpio = g_new(MemoryRegion, 1);
    MemoryRegion *mali = g_new(MemoryRegion, 1);

    memory_region_add_subregion(sysmem, TCC897X_RAM_BASE, machine->ram);
    memory_region_init_ram(sram, NULL, "tcc897x.sram", TCC897X_SRAM_SIZE,
                           &error_fatal);
    memory_region_add_subregion(sysmem, TCC897X_SRAM_BASE, sram);
    memory_region_init_io(ckc, NULL, &tcc897x_ckc_ops, NULL, "tcc897x.ckc",
                          TCC897X_CKC_REGS * 4);
    memory_region_add_subregion(sysmem, TCC897X_CKC_BASE, ckc);
    qemu_register_reset(tcc897x_ckc_reset, NULL);
    memory_region_init_io(pmu, NULL, &tcc897x_pmu_ops, NULL, "tcc897x.pmu",
                          sizeof(tcc897x_pmu));
    memory_region_add_subregion(sysmem, TCC897X_PMU_BASE, pmu);
    qemu_register_reset(tcc897x_pmu_reset, NULL);
    memory_region_init_io(gpio, NULL, &tcc897x_gpio_ops, NULL, "tcc897x.gpio",
                          sizeof(tcc897x_gpio));
    memory_region_add_subregion(sysmem, TCC897X_GPIO_BASE, gpio);
    memory_region_init_io(adc, NULL, &tcc897x_adc_ops, NULL, "tcc897x.adc",
                          0x24);
    memory_region_add_subregion(sysmem, TCC897X_ADC_BASE, adc);
    memory_region_init_rom(rom, NULL, "tcc897x.bootrom", 0x10000, &error_fatal);
    memory_region_add_subregion(sysmem, TCC897X_ROM_BASE, rom);
    rom_add_blob_fixed("tcc897x.rom-id", tcc897x_rom_id,
                       sizeof(tcc897x_rom_id), TCC897X_ROM_BASE + 0x14);
    /* Stock LK leaves the core count here; the kernel's smp_init_cpus reads it. */
    tcc897x_smp_cores = cpu_to_le32(n);
    rom_add_blob_fixed("tcc897x.smp-cores", &tcc897x_smp_cores, 4,
                       TCC897X_SRAM_BASE + 0x60);
    /* Mali-400 MP2 GPU at the bottom of the IO window; overlays the catch-all
     * below. */
    memory_region_init_io(mali, NULL, &tcc897x_mali_ops, NULL, "tcc897x.mali",
                          0x30000);
    memory_region_add_subregion(sysmem, TCC897X_IO_BASE, mali);
    /* Every unmodelled register reads 0; run with -d unimp to list them. */
    create_unimplemented_device("tcc897x-io", TCC897X_IO_BASE, TCC897X_IO_SIZE);

    qdev_prop_set_uint32(gic, "revision", 2);
    qdev_prop_set_uint32(gic, "num-cpu", n);
    qdev_prop_set_uint32(gic, "num-irq", TCC897X_NUM_IRQ);
    sysbus_realize_and_unref(gicbus, &error_fatal);
    sysbus_mmio_map(gicbus, 0, TCC897X_GIC_DIST);
    sysbus_mmio_map(gicbus, 1, TCC897X_GIC_CPU);
    /* SPIs from the stock tree's gpu@70000000 node (IRQGP, IRQPP0, IRQPP1). */
    tcc897x_mali_gp_irq = qdev_get_gpio_in(gic, 25);
    tcc897x_mali_pp_irq[0] = qdev_get_gpio_in(gic, 24);
    tcc897x_mali_pp_irq[1] = qdev_get_gpio_in(gic, 35);
    tcc897x_utgard.m.io = mali_ram_io;
    tcc897x_ram = memory_region_get_ram_ptr(machine->ram);
    tcc897x_ram_size = machine->ram_size;
    mali_parallel_init();
    mali_jobs_init();
    qemu_register_reset(tcc897x_mali_reset, NULL);
    if (getenv("TCC_WATCH")) {
        tcc897x_gic = ARM_GIC_COMMON(gic);
        tcc897x_watch_timer = timer_new_ms(QEMU_CLOCK_REALTIME, tcc897x_watch,
                                           NULL);
        timer_mod(tcc897x_watch_timer,
                  qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 2000);
    }

    for (unsigned i = 0; i < n; i++) {
        /* PPI numbers from the stock tree's "arm,armv7-timer" node. */
        static const int timer_ppi[] = {
            [GTIMER_PHYS] = 14, [GTIMER_VIRT] = 11,
            [GTIMER_HYP] = 10, [GTIMER_SEC] = 13,
        };
        Object *cpuobj = object_new(machine->cpu_type);
        DeviceState *cpu = DEVICE(cpuobj);
        int ppi_base = TCC897X_NUM_IRQ - 32 + i * 32 + 16;

        /* No monitor or hypervisor is modelled: enter the kernel in SVC. */
        object_property_set_bool(cpuobj, "has_el3", false, &error_fatal);
        object_property_set_bool(cpuobj, "has_el2", false, &error_fatal);
        qdev_realize_and_unref(cpu, NULL, &error_fatal);

        for (unsigned t = 0; t < ARRAY_SIZE(timer_ppi); t++) {
            qdev_connect_gpio_out(cpu, t,
                                  qdev_get_gpio_in(gic, ppi_base + timer_ppi[t]));
        }
        sysbus_connect_irq(gicbus, i, qdev_get_gpio_in(cpu, ARM_CPU_IRQ));
        sysbus_connect_irq(gicbus, i + n, qdev_get_gpio_in(cpu, ARM_CPU_FIQ));
    }

    /*
     * SD hosts use the standard SDHCI register layout. Host 2 (0x400, SPI 33)
     * carries the eMMC; host 0 (SPI 44) is left empty. The channel-control
     * block at 0x76020800 is not modelled.
     * eMMC backend: -drive if=none,id=tcc897x-emmc,format=raw,file=...
     */
    for (unsigned i = 0; i < 2; i++) {
        DeviceState *host = qdev_new(TYPE_SYSBUS_SDHCI);
        BlockBackend *blk = i ? NULL : blk_by_name("tcc897x-emmc");

        qdev_prop_set_uint8(host, "sd-spec-version", 3);
        sysbus_realize_and_unref(SYS_BUS_DEVICE(host), &error_fatal);
        sysbus_mmio_map(SYS_BUS_DEVICE(host), 0, i ? 0x76020000 : 0x76020400);
        sysbus_connect_irq(SYS_BUS_DEVICE(host), 0,
                           qdev_get_gpio_in(gic, i ? 44 : 33));
        if (blk) {
            DeviceState *card = qdev_new("emmc");

            qdev_prop_set_drive_err(card, "drive", blk, &error_fatal);
            /* Full writable eMMC profile; also lifts the power-of-2 size rule
             * (the stock card is 118.6 GiB). */
            qdev_prop_set_bit(card, "gen5w-enumeration", true);
            qdev_prop_set_bit(card, "gen5w-partition-reads", true);
            qdev_prop_set_bit(card, "gen5w-partition-writes", true);
            qdev_realize_and_unref(card, qdev_get_child_bus(host, "sd-bus"),
                                   &error_fatal);
        }
    }

    /* USB OTG is a Synopsys DWC2 core (stock tree: dwc_otg@71B00000, SPI 48). */
    {
        DeviceState *otg = qdev_new("dwc2-usb");

        object_property_add_const_link(OBJECT(otg), "dma-mr", OBJECT(sysmem));
        sysbus_realize_and_unref(SYS_BUS_DEVICE(otg), &error_fatal);
        sysbus_mmio_map(SYS_BUS_DEVICE(otg), 0, 0x71b00000);
        sysbus_connect_irq(SYS_BUS_DEVICE(otg), 0, qdev_get_gpio_in(gic, 48));
    }

    {
        MemoryRegion *vioc = g_new(MemoryRegion, 1);

        memory_region_init_io(vioc, NULL, &tcc897x_vioc_ops, NULL,
                              "tcc897x.vioc", sizeof(tcc897x_vioc));
        memory_region_add_subregion(sysmem, TCC897X_VIOC, vioc);
        tcc897x_console = graphic_console_init(NULL, 0, &tcc897x_vioc_gfx_ops,
                                               NULL);
    }

    /*
     * I2C: same Telechips core and same bus 1 peripherals as the TCC803x
     * units (display serializer link, SiW SW17700 touch at 0x28 with its
     * interrupt on SPI 3), so that device model is used as is. Buses 0, 2
     * and 3 are empty and NACK. The kernel polls, so no controller IRQ.
     */
    {
        SysBusDevice *i2c = SYS_BUS_DEVICE(qdev_new("gen5w-tcc803x-i2c"));

        qdev_prop_set_bit(DEVICE(i2c), "serdes-strap", true);
        qdev_prop_set_bit(DEVICE(i2c), "sr-if-on-complete", true);
        sysbus_realize_and_unref(i2c, &error_fatal);
        for (unsigned i = 0; i < 4; i++) {
            sysbus_mmio_map(i2c, i * 2, 0x76300000 + i * 0x10000);
        }
        sysbus_mmio_map(i2c, 16, 0x76360000);
        sysbus_connect_irq(i2c, 0, qdev_get_gpio_in(gic, 3));
    }

    /*
     * USB 2.0 host port: standard EHCI at 0x71200000 (SPI 49) plus its PHY
     * block. The OHCI companion (0x71300000) is not modelled, so only
     * high-speed devices attach (QEMU's usb-storage, usb-tablet, usb-kbd).
     */
    {
        MemoryRegion *phy = g_new(MemoryRegion, 1);

        memory_region_init_io(phy, NULL, &tcc897x_ehci_phy_ops, NULL,
                              "tcc897x.ehci-phy", sizeof(tcc897x_ehci_phy));
        memory_region_add_subregion(sysmem, 0x71ea0010, phy);
        sysbus_create_simple("platform-ehci-usb", 0x71200000,
                             qdev_get_gpio_in(gic, 49));
    }

    {
        MemoryRegion *dma = g_new(MemoryRegion, 1);
        Chardev *chr = qemu_chr_find("micom-rx");

        memory_region_init_io(dma, NULL, &tcc897x_dma_ops, NULL,
                              "tcc897x.micom-rx-dma", sizeof(tcc897x_dma));
        memory_region_add_subregion(sysmem, TCC897X_MICOM_DMA, dma);
        qemu_register_reset(tcc897x_dma_reset, NULL);
        if (chr) {
            qemu_chr_fe_init(&tcc897x_micom_rx, chr, &error_fatal);
            qemu_chr_fe_set_handlers(&tcc897x_micom_rx, tcc897x_micom_can_rx,
                                     tcc897x_micom_rx_bytes, NULL, NULL, NULL,
                                     NULL, true);
        }
    }

    /*
     * Eight Telechips UARTs: 16550s with 4-byte register spacing that share
     * SPI 47; the port-config block's status word says which one is pending.
     * UART0 is the console, UART2 the MICOM link (receive side: DMA above).
     */
    {
        MemoryRegion *cfg = g_new(MemoryRegion, 1);
        qemu_irq *lines;

        tcc897x_uart_spi = qdev_get_gpio_in(gic, TCC897X_UART0_SPI);
        lines = qemu_allocate_irqs(tcc897x_uart_irq, NULL, 8);
        for (unsigned i = 0; i < 8; i++) {
            serial_mm_init(sysmem, TCC897X_UART0 + i * 0x10000, 2, lines[i],
                           115200, serial_hd(i), DEVICE_LITTLE_ENDIAN);
        }
        memory_region_init_io(cfg, NULL, &tcc897x_uartcfg_ops, NULL,
                              "tcc897x.uart-portcfg", 0x10);
        memory_region_add_subregion(sysmem, TCC897X_UART0 + 8 * 0x10000, cfg);
    }

    tcc897x_binfo.ram_size = machine->ram_size;
    tcc897x_binfo.loader_start = TCC897X_RAM_BASE;
    tcc897x_binfo.board_id = -1;
    tcc897x_binfo.psci_conduit = QEMU_PSCI_CONDUIT_DISABLED;
    /* Second core: QEMU's stock holding-pen stub stands in for the boot ROM.
     * The kernel writes its entry point to SRAM SEC_START + 4 * cpu (0x44 for
     * cpu 1) and sends a wake-up IPI. The stub lives in the boot ROM region,
     * which the kernel never clears. */
    tcc897x_binfo.smp_loader_start = TCC897X_ROM_BASE + 0x100;
    tcc897x_binfo.smp_bootreg_addr = TCC897X_SRAM_BASE + 0x44;
    tcc897x_binfo.gic_cpu_if_addr = TCC897X_GIC_CPU;
    arm_load_kernel(ARM_CPU(first_cpu), machine, &tcc897x_binfo);
}

static void tcc897x_machine_init(MachineClass *mc)
{
    mc->desc = "Telechips TCC897x D-Audio (partial, direct kernel boot)";
    mc->init = tcc897x_init;
    mc->max_cpus = 2;
    mc->default_cpu_type = ARM_CPU_TYPE_NAME("cortex-a7");
    mc->default_ram_size = 2 * GiB;
    mc->default_ram_id = "tcc897x.ram";
}

DEFINE_MACHINE("gen5w-tcc897x-v1", tcc897x_machine_init)
