/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Gen5W TCC803x: diagnostic board core, not yet a stock boot platform. */
#include "qemu/osdep.h"
#include <math.h>
#include "qapi/error.h"
#include "qapi/visitor.h"
#include "migration/vmstate.h"
#include "qemu/error-report.h"
#include "qemu/units.h"
#include "hw/boards.h"
#include "hw/loader.h"
#include "hw/sysbus.h"
#include "hw/or-irq.h"
#include "hw/irq.h"
#include "hw/char/pl011.h"
#include "hw/dma/pl080.h"
#include "hw/qdev-properties.h"
#include "hw/intc/arm_gic_common.h"
#include "hw/arm/linux-boot-if.h"
#include "hw/arm/armv7m.h"
#include "hw/qdev-clock.h"
#include "hw/sd/sdhci.h"
#include "system/address-spaces.h"
#include "system/system.h"
#include "system/reset.h"
#include "system/runstate.h"
#include "system/tcg.h"
#include "system/block-backend.h"
#include "target/arm/cpu.h"
#include "target/arm/gtimer.h"
#include "target/arm/tcg/gen5w-fast-el3.h"
#include "gen5w-psci.h"
#include "gen5w-gps.h"
#include "gen5w-micom.h"
#include "gen5w-clock.h"
#include "gen5w-audio.h"
#include "gen5w-display.h"
#include "gen5w-memory-config.h"
#include "gen5w-r5-otp.h"

#define TYPE_GEN5W_MACHINE MACHINE_TYPE_NAME("gen5w-tcc803x-v1")
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WMachineState, GEN5W_MACHINE)

struct Gen5WMachineState {
    MachineState parent;
    char *r5_rom, *r5_otp, *usb_adb_chardev;
    bool r5_otp_persistent;
    uint64_t r5_boot_size;
    MemoryRegion pmu_misc_alias;
    MemoryRegion pmu_alias[3], pmu_config_regs, pmu_config_alias;
    uint32_t pmu_config;
    MemoryRegion ap_smu_regs;
    uint32_t ap_smu[0x54 / 4];
    MemoryRegion r5_sram1, r5_remap_sram[2], r5_bl1_alias, r5_sram1_alias, r5_high_vectors, r5_nor_alias, r5_nor_rom;
    MemoryRegion ap_space, ap_shared, ap_secure_space, ap_secure_shared;
    MemoryRegion ap_vectors[2], ap_secure_vectors[2];
    ARMCPU *ap_cpus[4];
    bool ap_released;
    bool fast_mode;
    bool fast_el3;
    bool secondary_pmu[3], secondary_released[3];
    uint64_t secondary_epoch[3];
    uint64_t reset_epoch;
    MemoryRegion stage_sram;
    MemoryRegion r5_space, r5_shared, r5_bootrom, r5_vectors, r5_sram;
    MemoryRegion low_ram;
    MemoryRegion high_ram;
    MemoryRegion sram, cm4_sram, cm4_space, cm4_shared, cm4_local, cm4_peripheral, cm4_micom;
    MemoryRegion cm4_system_sram;
    MemoryRegion cm4_r5_sram[2], cm4_secure;
    DeviceState *cm4_config, *cm4_micom_split;
    ARMv7MState cm4;
    Clock *cm4_clock;
    bool cm4_released;
    uint64_t cm4_epoch;
    MemoryRegion ehci_window;
    MemoryRegion ohci_window;
    MemoryRegion mux_ohci_window;
    MemoryRegion mux_ehci_window;
    MemoryRegion dwc2_window;
    unsigned diagnostic_gpc25; /* 0 = storage only, 1 = external low, 2 = high */
    bool display_strap; /* stock devboard panel straps + SerDes answers */
    char *audio_path, *audio_audiodev, *microphone_audiodev;
    uint32_t audio_rate, audio_inputs;
    bool rear_camera, rear_camera_set;
    char *rear_camera_image, *rear_camera_device;
    uint32_t board_adc[4];
    bool diagnostic_psci;
    bool diagnostic_micom;
    bool gps_enabled;
    double gps_latitude, gps_longitude, gps_altitude, gps_speed, gps_course;
    bool lk_boot;
    DeviceState *ap_gic, *secure_info;
    DeviceState *micom, *gps, *r5_timer, *r5_watchdog, *ap_timer;
    bool oss_secure_clock;
    bool pause_tzc_violation;
};

/* ARM CPU objects are not reset automatically by qdev system reset. */
static void reset_cpu(void *opaque)
{
    cpu_reset(CPU(opaque));
}

typedef struct CM4ResetWork {
    Gen5WMachineState *machine;
    uint64_t epoch;
    bool release;
} CM4ResetWork;
static void cm4_reset_work(CPUState *cs, run_on_cpu_data data)
{
    g_autofree CM4ResetWork *work = data.host_ptr;
    Gen5WMachineState *s = work->machine;
    if (work->epoch != s->cm4_epoch) { return; }
    cpu_reset(cs);
    ARM_CPU(cs)->power_state = work->release ? PSCI_ON : PSCI_OFF;
    cs->halted = !work->release;
}
static void cm4_set_reset(void *opaque, int line, int level)
{
    Gen5WMachineState *s = opaque;
    if (!s->cm4.cpu) { return; }
    bool release = !level;
    if (release == s->cm4_released) { return; }
    s->cm4_released = release;
    s->cm4_epoch++;
    CM4ResetWork *work = g_new0(CM4ResetWork, 1);
    work->machine = s;
    work->epoch = s->cm4_epoch;
    work->release = release;
    async_run_on_cpu(CPU(s->cm4.cpu), cm4_reset_work, RUN_ON_CPU_HOST_PTR(work));
}
static void gen5w_cm4_init(Gen5WMachineState *s, DeviceState *ap_gic)
{
    Object *obj = OBJECT(s);
    memory_region_init(&s->cm4_space, obj, "gen5w.cm4-view", UINT64_C(1) << 32);
    memory_region_init_alias(&s->cm4_shared, obj, "gen5w.cm4-shared-dram", get_system_memory(), 0x20000000, 0xa0000000ULL);
    memory_region_add_subregion_overlap(&s->cm4_space, 0x20000000, &s->cm4_shared, -1);
    const hwaddr shared_sram[] = { 0xc0000000, 0xc1000000 };
    for (unsigned i = 0; i < 2; i++) {
        memory_region_init_alias(&s->cm4_r5_sram[i], obj, "gen5w.cm4-r5-sram", get_system_memory(), shared_sram[i], i ? 0x10000 : 0x80000);
        memory_region_add_subregion(&s->cm4_space, shared_sram[i], &s->cm4_r5_sram[i]);
    }
    memory_region_init_alias(&s->cm4_local, obj, "gen5w.cm4-local", &s->cm4_sram, 0, 0x20000);
    memory_region_add_subregion(&s->cm4_space, 0, &s->cm4_local);
    memory_region_init_alias(&s->cm4_peripheral, obj, "gen5w.cm4-peripherals", get_system_memory(), 0x10000000, 0x10000000);
    memory_region_add_subregion(&s->cm4_space, 0x70000000, &s->cm4_peripheral);
    /* Stock CM4 mailbox initialization uses dba40000 for the same terminal
     * exposed at 1ba40000 in the AP/R5 view. */
    memory_region_init_alias(&s->cm4_micom, obj, "gen5w.cm4-micom", get_system_memory(), 0x10000000, 0x10000000);
    memory_region_add_subregion(&s->cm4_space, 0xd0000000, &s->cm4_micom);
    memory_region_init_alias(&s->cm4_secure, obj, "gen5w.cm4-secure-config", get_system_memory(), 0xe8300000, 0x100000);
    memory_region_add_subregion(&s->cm4_space, 0xe8300000, &s->cm4_secure);
    memory_region_init_alias(&s->cm4_system_sram, obj, "gen5w.cm4-system-sram", get_system_memory(), 0xf0000000, 0x40000);
    memory_region_add_subregion(&s->cm4_space, 0xf0000000, &s->cm4_system_sram);
    object_initialize_child(obj, "cm4", &s->cm4, TYPE_ARMV7M);
    qdev_prop_set_string(DEVICE(&s->cm4), "cpu-type", ARM_CPU_TYPE_NAME("cortex-m4"));
    qdev_prop_set_uint32(DEVICE(&s->cm4), "num-irq", 128);
    qdev_prop_set_bit(DEVICE(&s->cm4), "start-powered-off", true);
    object_property_set_link(OBJECT(&s->cm4), "memory", OBJECT(&s->cm4_space), &error_fatal);
    s->cm4_clock = clock_new(obj, "cm4-clock");
    clock_set_hz(s->cm4_clock, 200000000); /* Explicit virtual clock profile. */
    qdev_connect_clock_in(DEVICE(&s->cm4), "cpuclk", s->cm4_clock);
    sysbus_realize(SYS_BUS_DEVICE(&s->cm4), &error_fatal);
    qemu_irq reset = qemu_allocate_irq(cm4_set_reset, s, 0);
    qdev_connect_gpio_out_named(s->cm4_config, "cm4-reset", 0, reset);
    qdev_connect_gpio_out(s->cm4_micom_split, 2, qdev_get_gpio_in(DEVICE(&s->cm4), 119 - 16));
    /* CM4 firmware uses the same TRNG register protocol in its local subsystem. */
    sysbus_create_simple("gen5w-trng", 0x19384100, NULL);
    DeviceState *aes = sysbus_create_simple("gen5w-cm4-aes", 0x19390000, qdev_get_gpio_in(DEVICE(&s->cm4), 26 - 16));
    sysbus_mmio_map(SYS_BUS_DEVICE(aes), 1, 0x19377000);
    const unsigned rx_irqs[] = { 19, 16, 45, 46 };
    for (unsigned pair = 0; pair < 4; pair++) {
        DeviceState *mailbox = qdev_new("gen5w-mailbox-pair");
        sysbus_realize_and_unref(SYS_BUS_DEVICE(mailbox), &error_fatal);
        sysbus_mmio_map(SYS_BUS_DEVICE(mailbox), 0, 0x19000000 + pair * 0x20000);
        sysbus_mmio_map(SYS_BUS_DEVICE(mailbox), 1, 0x19010000 + pair * 0x20000);
        sysbus_connect_irq(SYS_BUS_DEVICE(mailbox), 2, qdev_get_gpio_in(DEVICE(&s->cm4), rx_irqs[pair] - 16));
        if (pair == 0) {
            /* Stock mbox@19000000 receives early-camera replies on SPI 42. */
            sysbus_connect_irq(SYS_BUS_DEVICE(mailbox), 0,
                               qdev_get_gpio_in(ap_gic, 42));
        }
    }
}

static char *get_r5_rom(Object *obj, Error **errp)
{
    return g_strdup(GEN5W_MACHINE(obj)->r5_rom);
}
static void set_r5_rom(Object *obj, const char *value, Error **errp)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);
    g_free(s->r5_rom);
    s->r5_rom = g_strdup(value);
}

static char *get_r5_otp(Object *obj, Error **errp)
{
    return g_strdup(GEN5W_MACHINE(obj)->r5_otp);
}
static void set_r5_otp(Object *obj, const char *value, Error **errp)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);
    g_free(s->r5_otp);
    s->r5_otp = g_strdup(value);
}
static bool get_r5_otp_persistent(Object *obj, Error **errp)
{
    return GEN5W_MACHINE(obj)->r5_otp_persistent;
}
static void set_r5_otp_persistent(Object *obj, bool value, Error **errp)
{
    GEN5W_MACHINE(obj)->r5_otp_persistent = value;
}

/* PMU_CONFIG is shared across AP/MICOM paths; only R5 remapping is modeled.
 * Access filtering and AP remapping await the corresponding ROM/reset path.
 */
static void r5_remap(Gen5WMachineState *s)
{
    unsigned mode = (s->pmu_config >> 21) & 7;
    unsigned ap_mode = (s->pmu_config >> 27) & 7;
    memory_region_transaction_begin();
    memory_region_set_enabled(&s->r5_vectors, mode == 0);
    memory_region_set_enabled(&s->r5_remap_sram[0], mode == 1);
    memory_region_set_enabled(&s->r5_remap_sram[1], mode == 2);
    memory_region_set_enabled(&s->ap_vectors[0], ap_mode == 1);
    memory_region_set_enabled(&s->ap_vectors[1], ap_mode == 2);
    memory_region_set_enabled(&s->ap_secure_vectors[0], ap_mode == 1);
    memory_region_set_enabled(&s->ap_secure_vectors[1], ap_mode == 2);
    memory_region_transaction_commit();
}
static int r5_board_post_load(void *opaque, int version_id)
{
    Gen5WMachineState *s = opaque;

    /* A snapshot load resets the machine before restoring the CPU state.
     * Discard any reset work queued for the state that was just replaced. */
    s->reset_epoch++;
    s->cm4_epoch++;
    for (unsigned i = 0; i < ARRAY_SIZE(s->secondary_epoch); i++) {
        s->secondary_epoch[i]++;
    }
    r5_remap(s);
    return 0;
}

static const VMStateDescription r5_board_vmstate = {
    .name = "gen5w-r5-board",
    .version_id = 1,
    .minimum_version_id = 1,
    .post_load = r5_board_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32(pmu_config, Gen5WMachineState),
        VMSTATE_UINT32_ARRAY(ap_smu, Gen5WMachineState, 0x54 / 4),
        VMSTATE_BOOL(ap_released, Gen5WMachineState),
        VMSTATE_BOOL_ARRAY(secondary_pmu, Gen5WMachineState, 3),
        VMSTATE_BOOL_ARRAY(secondary_released, Gen5WMachineState, 3),
        VMSTATE_BOOL(cm4_released, Gen5WMachineState),
        VMSTATE_END_OF_LIST()
    },
};

static uint64_t pmu_config_read(void *opaque, hwaddr off, unsigned size)
{
    return ((Gen5WMachineState *)opaque)->pmu_config;
}
static void pmu_config_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    Gen5WMachineState *s = opaque;
    s->pmu_config = (value & ~0x3fu) | 5; /* BM is a reset-latched input. */
    r5_remap(s);
}
static const MemoryRegionOps pmu_config_ops = {
    .read = pmu_config_read, .write = pmu_config_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static void r5_board_reset(void *opaque)
{
    Gen5WMachineState *s = opaque;
    s->reset_epoch++;
    s->ap_released = false;
    for (unsigned i = 0; i < 3; i++) {
        s->secondary_pmu[i] = true;
        s->secondary_released[i] = false;
        s->secondary_epoch[i]++;
    }
    memset(s->ap_smu, 0, sizeof(s->ap_smu));
    s->ap_smu[0] = 0xffffffff;
    s->ap_smu[1] = 0xfff1ffff;
    s->ap_smu[0x10 / 4] = 0xb000;
    s->ap_smu[0x14 / 4] = 0x30004;
    s->ap_smu[0x3c / 4] = 0x17300000;
    s->ap_smu[0x40 / 4] = 0x1f0001;
    s->ap_smu[0x50 / 4] = 0x28;
    /* Primary core's board reset strap starts in A32 for the early loader. */
    s->pmu_config = 5; /* Captured BM[3:0]: eMMC; other fields reset. */
    r5_remap(s);
}

typedef struct APResetWork {
    Gen5WMachineState *machine;
    uint64_t epoch;
} APResetWork;

static void ap_reset_start(Gen5WMachineState *s, CPUState *cs, unsigned core)
{
    ARMCPU *cpu = ARM_CPU(cs);
    bool a64 = s->ap_smu[0x18 / 4] & (1U << (24 + core));
    uint64_t vector = ((uint64_t)s->ap_smu[0x1c / 4 + core * 2] << 32) | s->ap_smu[0x20 / 4 + core * 2];
    object_property_set_int(OBJECT(cpu), "rvbar", a64 ? vector : 0, &error_abort);
    cpu_reset(cs);
    if (a64) {
        cpu->power_state = PSCI_ON;
        cs->halted = false;
        return;
    }
    /* The unchanged guest trampoline and embedded early loader are AArch32.
     * Retain AArch64 capability for the later monitor, rather than using a
     * 32-bit-only CPU model. This is a hardware reset strap, not a payload patch.
     */
    cpu->env.aarch64 = false;
    cpu->env.cp15.scr_el3 &= ~SCR_RW;
    cpu->env.cp15.hcr_el2 &= ~HCR_RW;
    cpsr_write(&cpu->env, ARM_CPU_MODE_SVC | CPSR_A | CPSR_I | CPSR_F,
               UINT32_MAX, CPSRWriteRaw);
    cpu_set_pc(cs, 0);
    arm_rebuild_hflags(&cpu->env);
    cpu->power_state = PSCI_ON;
    cs->halted = false;
}
static void ap_start_work(CPUState *cs, run_on_cpu_data data)
{
    g_autofree APResetWork *work = data.host_ptr;
    Gen5WMachineState *s = work->machine;
    if (work->epoch != s->reset_epoch || !s->ap_released) {
        return;
    }
    ap_reset_start(s, cs, 0);
}

static void ap_stop_work(CPUState *cs, run_on_cpu_data data)
{
    g_autofree APResetWork *work = data.host_ptr;
    Gen5WMachineState *s = work->machine;
    if (work->epoch != s->reset_epoch || s->ap_released) {
        return;
    }
    cpu_reset(cs);
    ARM_CPU(cs)->power_state = PSCI_OFF;
    cs->halted = true;
}
static void ap_release_irq(void *opaque, int irq, int level)
{
    Gen5WMachineState *s = opaque;
    if (!level) {
        bool was_released = s->ap_released;
        s->ap_released = false;
        s->reset_epoch++;
        if (was_released) {
            APResetWork *work = g_new0(APResetWork, 1);
            work->machine = s;
            work->epoch = s->reset_epoch;
            async_run_on_cpu(CPU(s->ap_cpus[0]), ap_stop_work, RUN_ON_CPU_HOST_PTR(work));
        }
        return;
    }
    if (s->ap_released) {
        return;
    }
    s->ap_released = true;
    APResetWork *work = g_new0(APResetWork, 1);
    work->machine = s;
    work->epoch = s->reset_epoch;
    async_run_on_cpu(CPU(s->ap_cpus[0]), ap_start_work, RUN_ON_CPU_HOST_PTR(work));
}

/* Both PMU and cluster SMU resets gate each secondary core. Separate epochs
 * cancel stale releases without cancelling work for an unrelated core. */
typedef struct SecondaryResetWork {
    Gen5WMachineState *machine;
    uint64_t epoch;
    unsigned core;
} SecondaryResetWork;
static void secondary_reset_work(CPUState *cs, run_on_cpu_data data)
{
    g_autofree SecondaryResetWork *work = data.host_ptr;
    Gen5WMachineState *s = work->machine;
    unsigned i = work->core - 1;
    if (s->secondary_epoch[i] != work->epoch) { return; }
    if (s->secondary_released[i]) {
        ap_reset_start(s, cs, work->core);
    } else {
        cpu_reset(cs);
        ARM_CPU(cs)->power_state = PSCI_OFF;
        cs->halted = true;
    }
}
static void secondary_update(Gen5WMachineState *s, unsigned core)
{
    unsigned i = core - 1;
    uint32_t mask = (1U << (12 + core)) | (1U << (16 + core));
    bool release = s->secondary_pmu[i] && (s->ap_smu[1] & mask) == mask;
    if (!s->ap_cpus[core] || s->secondary_released[i] == release) { return; }
    s->secondary_released[i] = release;
    SecondaryResetWork *work = g_new0(SecondaryResetWork, 1);
    work->machine = s;
    work->core = core;
    work->epoch = ++s->secondary_epoch[i];
    async_run_on_cpu(CPU(s->ap_cpus[core]), secondary_reset_work,
                     RUN_ON_CPU_HOST_PTR(work));
}
static void secondary_pmu_irq(void *opaque, int irq, int level)
{
    Gen5WMachineState *s = opaque;
    s->secondary_pmu[irq] = level;
    secondary_update(s, irq + 1);
}

/* Primary cluster SMU, sibling Part10 table5.1; stock803x uses the same
 * AA64nAA32 and RVBAR layout. Reset edges schedule native CPU reset work. */
static uint64_t ap_smu_read(void *opaque, hwaddr off, unsigned size)
{
    Gen5WMachineState *s = opaque;
    if (off == 0x40) {
        uint32_t status = s->ap_smu[off / 4] & 1;
        unsigned wfi = 0;
        for (unsigned i = 0; i < 4; i++) {
            ARMCPU *cpu = s->ap_cpus[i];
            bool wfe = cpu && qatomic_read(&cpu->gen5w_wfe);
            bool asleep = !cpu || cpu->power_state == PSCI_OFF || (CPU(cpu)->halted && !wfe);
            if (asleep) { wfi |= 1U << i; }
            if (wfe) { status |= 1U << (12 + i); }
        }
        return status | (wfi << 16) | (wfi == 15 ? 1U << 20 : 0);
    }
    return s->ap_smu[off / 4];
}
static void ap_smu_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    Gen5WMachineState *s = opaque;
    uint32_t old = s->ap_smu[off / 4];
    s->ap_smu[off / 4] = value;
    if (off == 4) {
        for (unsigned core = 1; core < 4; core++) { secondary_update(s, core); }
    }
    if (off == 4 && ((old ^ value) & 0x11000)) {
        ap_release_irq(s, 0, (value & 0x11000) == 0x11000);
    }
}
static const MemoryRegionOps ap_smu_ops = {
    .read = ap_smu_read, .write = ap_smu_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

/* R5 has a local reset view. Do not alias its vectors over application RAM.
 * SRAM extent and permanent ROM alias use the sibling TCC805x map provisionally;
 * the supplied TCC803x ROM independently establishes the c003xxxx SRAM use.
 */
static void gen5w_r5_init(Gen5WMachineState *s)
{
    Object *cpu = object_new(ARM_CPU_TYPE_NAME("cortex-r5f"));
    ARM_CPU(cpu)->gen5w_r5_poll_timer = true;
    ARM_CPU(cpu)->gen5w_r5_fast_poll = s->fast_mode;
    memory_region_init(&s->r5_space, OBJECT(s), "gen5w.r5-space", UINT64_MAX);
    memory_region_init_alias(&s->r5_shared, OBJECT(s), "gen5w.r5-shared",
                             get_system_memory(), 0, UINT64_MAX);
    memory_region_add_subregion(&s->r5_space, 0, &s->r5_shared);
    memory_region_init_ram(&s->r5_sram, NULL, "gen5w.r5-sram",
                           512 * KiB, &error_fatal);
    memory_region_add_subregion(get_system_memory(), 0xc0000000,
                                &s->r5_sram);
    /* TCC805x Part 11 table 3.2: fixed R5 L2 aliases, independently confirmed
     * by the TCC803x ROM loading c0000200 and BL1 branching to 06000240.
     */
    memory_region_init_alias(&s->r5_bl1_alias, OBJECT(s), "gen5w.r5-bl1-alias",
                             &s->r5_sram, 0, 512 * KiB);
    memory_region_add_subregion_overlap(&s->r5_space, 0x06000000,
                                        &s->r5_bl1_alias, 1);
    memory_region_init_rom(&s->r5_bootrom, NULL, "gen5w.r5-rom",
                           128 * KiB, &error_fatal);
    if (get_image_size(s->r5_rom) != 128 * KiB ||
        load_image_size(s->r5_rom, memory_region_get_ram_ptr(&s->r5_bootrom),
                        128 * KiB) != 128 * KiB) {
        error_report("r5-rom must be a readable 128 KiB image");
        exit(1);
    }
    memory_region_add_subregion(get_system_memory(), 0xc4000000,
                                &s->r5_bootrom);
    memory_region_init_alias(&s->r5_vectors, OBJECT(s), "gen5w.r5-vectors",
                             &s->r5_bootrom, 0, 128 * KiB);
    memory_region_add_subregion_overlap(&s->r5_space, 0, &s->r5_vectors, 1);
    memory_region_init_ram(&s->stage_sram, NULL, "gen5w.sram3", 256 * KiB,
                           &error_fatal);
    memory_region_add_subregion(get_system_memory(), 0xf1000000, &s->stage_sram);
    memory_region_init_alias(&s->ap_vectors[0], OBJECT(s), "gen5w.ap-sram2-vectors",
                             &s->sram, 0, 256 * KiB);
    memory_region_init_alias(&s->ap_vectors[1], OBJECT(s), "gen5w.ap-sram3-vectors",
                             &s->stage_sram, 0, 256 * KiB);
    for (unsigned j = 0; j < 2; j++) {
        MemoryRegion *target = j ? &s->stage_sram : &s->sram;
        memory_region_init_alias(&s->ap_secure_vectors[j], OBJECT(s),
                                 "gen5w.ap-secure-vectors", target, 0, 256 * KiB);
        memory_region_set_enabled(&s->ap_vectors[j], false);
        memory_region_set_enabled(&s->ap_secure_vectors[j], false);
        memory_region_add_subregion_overlap(&s->ap_space, 0, &s->ap_vectors[j], 1);
        memory_region_add_subregion_overlap(&s->ap_secure_space, 0,
                                            &s->ap_secure_vectors[j], 1);
    }

    memory_region_init_ram(&s->r5_sram1, NULL, "gen5w.r5-sram1", 64 * KiB,
                           &error_fatal);
    memory_region_add_subregion(get_system_memory(), 0xc1000000, &s->r5_sram1);
    memory_region_init_alias(&s->r5_sram1_alias, OBJECT(s), "gen5w.r5-sram1-alias",
                             &s->r5_sram1, 0, 64 * KiB);
    memory_region_add_subregion_overlap(&s->r5_space, 0x07000000,
                                        &s->r5_sram1_alias, 1);
    memory_region_init_alias(&s->r5_high_vectors, OBJECT(s), "gen5w.r5-high-vectors",
                             &s->r5_sram, 0, 64 * KiB);
    memory_region_add_subregion_overlap(&s->r5_space, 0xffff0000,
                                        &s->r5_high_vectors, 1);
    /* Fresh virtual board has erased board-configuration NOR. BL1 reads its
     * pin-selection byte through the fixed R5 NOR alias and handles 0xff.
     * Program/erase and a physical-board NOR identity are not modeled.
     */
    memory_region_init_rom(&s->r5_nor_rom, NULL, "gen5w.blank-board-nor", 64 * KiB,
                           &error_fatal);
    memset(memory_region_get_ram_ptr(&s->r5_nor_rom), 0xff, 64 * KiB);
    memory_region_add_subregion(get_system_memory(), 0xd0000000, &s->r5_nor_rom);
    memory_region_init_alias(&s->r5_nor_alias, OBJECT(s), "gen5w.r5-nor-alias",
                             get_system_memory(), 0xd0000000, 0x07ff0000);
    memory_region_add_subregion_overlap(&s->r5_space, 0x08000000,
                                        &s->r5_nor_alias, 1);

    MemoryRegion *targets[] = { &s->r5_sram, &s->r5_sram1 };
    const char *names[] = { "gen5w.r5-remap-sram0", "gen5w.r5-remap-sram1" };
    for (unsigned j = 0; j < 2; j++) {
        memory_region_init_alias(&s->r5_remap_sram[j], OBJECT(s), names[j],
                                 targets[j], 0, memory_region_size(targets[j]));
        memory_region_set_enabled(&s->r5_remap_sram[j], false);
        memory_region_add_subregion_overlap(&s->r5_space, 0,
                                            &s->r5_remap_sram[j], 2);
    }
    memory_region_init_io(&s->pmu_config_regs, OBJECT(s), &pmu_config_ops, s,
                          "gen5w.pmu-config", 4);
    memory_region_add_subregion(get_system_memory(), 0x14400014, &s->pmu_config_regs);
    memory_region_init_alias(&s->pmu_config_alias, OBJECT(s), "gen5w.micom-pmu-config",
                             &s->pmu_config_regs, 0, 4);
    memory_region_add_subregion(get_system_memory(), 0x1b936014, &s->pmu_config_alias);
    memory_region_init_io(&s->ap_smu_regs, OBJECT(s), &ap_smu_ops, s,
                          "gen5w.ap-smu", 0x54);
    memory_region_add_subregion(get_system_memory(), 0x17100000, &s->ap_smu_regs);
    r5_board_reset(s);
    qemu_register_reset(r5_board_reset, s);
    object_property_set_link(cpu, "memory", OBJECT(&s->r5_space), &error_abort);
    qdev_realize(DEVICE(cpu), NULL, &error_fatal);
    gen5w_timer_set_poll_cpu(s->r5_timer, ARM_CPU(cpu));
    qemu_register_reset(reset_cpu, cpu);
    /* Separate MICOM GIC-400, Part 11 ch5: 480 external interrupt inputs.
     * Security attribution/filtering of MICOM masters remains unmodeled.
     */
    DeviceState *gic = qdev_new("arm_gic");
    qdev_prop_set_uint32(gic, "revision", 2);
    qdev_prop_set_uint32(gic, "num-cpu", 1);
    qdev_prop_set_uint32(gic, "num-irq", 512);
    qdev_prop_set_bit(gic, "has-security-extensions", false);
    qdev_prop_set_bit(gic, "has-virtualization-extensions", true);
    SysBusDevice *gicbus = SYS_BUS_DEVICE(gic);
    sysbus_realize_and_unref(gicbus, &error_fatal);
    sysbus_mmio_map(gicbus, 0, 0x1b901000);
    sysbus_mmio_map(gicbus, 1, 0x1b902000);
    sysbus_mmio_map(gicbus, 2, 0x1b904000);
    sysbus_mmio_map(gicbus, 3, 0x1b906000);
    sysbus_connect_irq(gicbus, 0, qdev_get_gpio_in(DEVICE(cpu), ARM_CPU_IRQ));
    sysbus_connect_irq(gicbus, 1, qdev_get_gpio_in(DEVICE(cpu), ARM_CPU_FIQ));
    for (unsigned pair = 0; pair < 5; pair++) {
        DeviceState *mailbox = sysbus_create_simple("gen5w-mailbox-pair",
                                                   0x1b800000 + pair * 0x10000, NULL);
        SysBusDevice *mboxbus = SYS_BUS_DEVICE(mailbox);
        sysbus_mmio_map(mboxbus, 1, 0x1ba00000 + pair * 0x10000);
        /* MICOM GIC INTIDs 63–67 are the five mailbox slave RX lines.
         * QEMU's external GPIO inputs are numbered from INTID 32. */
        const int r5_irqs[] = {63 + pair - 32, 52 + pair * 2,
                               63 + pair * 2, 62 + pair * 2};
        for (unsigned i = 0; i < 4; i++) {
            DeviceState *split = qdev_new("split-irq");
            bool cm4_endpoint = pair == 4 && i == 2;
            qdev_prop_set_uint16(split, "num-lines", cm4_endpoint ? 3 : 2);
            if (cm4_endpoint) { s->cm4_micom_split = split; }
            qdev_realize_and_unref(split, NULL, &error_fatal);
            qdev_connect_gpio_out(split, 0, qdev_get_gpio_in(gic, r5_irqs[i]));
            if (pair == 1 && i == 2) {
                /* The stock DT routes RX at 0x1ba10000 (CA53 NS) to SPI 158. */
                qdev_connect_gpio_out(split, 1, qdev_get_gpio_in(s->ap_gic, 158));
            }
            sysbus_connect_irq(mboxbus, i, qdev_get_gpio_in(split, 0));
        }
    }
    for (unsigned i = 0; i < 4; i++) {
        pl011_create(0x1b200000 + i * 0x10000, qdev_get_gpio_in(gic, 18 + i),
                     i == 0 ? serial_hd(5) : NULL);
    }
    /* Stock803x BL1 registers its WDT handler at GIC INTID61
     * (06002f38), differing from the sibling MICOM source table. */
    if (s->r5_watchdog) {
        sysbus_connect_irq(SYS_BUS_DEVICE(s->r5_watchdog), 0, qdev_get_gpio_in(gic, 61 - 32));
    }
    if (s->r5_timer) {
        sysbus_connect_irq(SYS_BUS_DEVICE(s->r5_timer), 0, qdev_get_gpio_in(gic, 44));
    }
}

static bool get_lk_boot(Object *obj, Error **errp) { return GEN5W_MACHINE(obj)->lk_boot; }
static void set_lk_boot(Object *obj, bool value, Error **errp) { GEN5W_MACHINE(obj)->lk_boot = value; }

static char *get_usb_adb_chardev(Object *obj, Error **errp)
{
    return g_strdup(GEN5W_MACHINE(obj)->usb_adb_chardev);
}

static void set_usb_adb_chardev(Object *obj, const char *value, Error **errp)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);

    g_free(s->usb_adb_chardev);
    s->usb_adb_chardev = g_strdup(value);
}

static void get_a32_handoff(Object *obj, Visitor *v, const char *name,
                            void *opaque, Error **errp)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);
    int64_t first = 0;
    for (unsigned i = 0; i < ARRAY_SIZE(s->ap_cpus); i++) {
        ARMCPU *cpu = s->ap_cpus[i];
        int64_t ns = cpu ? qatomic_read(&cpu->gen5w_ns_mmu_ns) : 0;
        if (ns > 0 && (!first || ns < first)) {
            first = ns;
        }
    }
    visit_type_int64(v, name, &first, errp);
}

static void get_a32_hvf_slices(Object *obj, Visitor *v, const char *name,
                               void *opaque, Error **errp)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);
    uint64_t slices = 0;
    for (unsigned i = 0; i < ARRAY_SIZE(s->ap_cpus); i++) {
        ARMCPU *cpu = s->ap_cpus[i];
        if (cpu) {
            slices += qatomic_read(&cpu->gen5w_hvf_slices);
        }
    }
    visit_type_uint64(v, name, &slices, errp);
}

static bool get_fast_mode(Object *obj, Error **errp)
{
    return GEN5W_MACHINE(obj)->fast_mode;
}

static void set_fast_mode(Object *obj, bool value, Error **errp)
{
    GEN5W_MACHINE(obj)->fast_mode = value;
}

static bool get_display_strap(Object *obj, Error **errp) { return GEN5W_MACHINE(obj)->display_strap; }
static void set_display_strap(Object *obj, bool value, Error **errp) { GEN5W_MACHINE(obj)->display_strap = value; }

static const char *const board_adc_names[] = {
    "board-adc-main", "board-adc-hw", "board-adc-lcd", "board-adc-bt",
};

static char *get_audio_path(Object *obj, Error **errp)
{
    return g_strdup(GEN5W_MACHINE(obj)->audio_path);
}

static void set_audio_path(Object *obj, const char *value, Error **errp)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);

    if (strcmp(value, "off") && strcmp(value, "internal") &&
        strcmp(value, "external")) {
        error_setg(errp, "audio-path must be off, internal or external");
        return;
    }
    g_free(s->audio_path);
    s->audio_path = g_strdup(value);
}

static char *get_audio_audiodev(Object *obj, Error **errp)
{
    return g_strdup(GEN5W_MACHINE(obj)->audio_audiodev);
}

static void set_audio_audiodev(Object *obj, const char *value, Error **errp)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);

    g_free(s->audio_audiodev);
    s->audio_audiodev = g_strdup(value);
}

static char *get_microphone_audiodev(Object *obj, Error **errp)
{
    return g_strdup(GEN5W_MACHINE(obj)->microphone_audiodev);
}

static void set_microphone_audiodev(Object *obj, const char *value,
                                    Error **errp)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);

    g_free(s->microphone_audiodev);
    s->microphone_audiodev = g_strdup(value);
}

static bool get_rear_camera(Object *obj, Error **errp)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);
    if (s->rear_camera_set) {
        return s->rear_camera;
    }
    return s->r5_rom || s->rear_camera_image || s->rear_camera_device;
}

static void set_rear_camera(Object *obj, bool value, Error **errp)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);
    s->rear_camera = value;
    s->rear_camera_set = true;
}

static char *get_rear_camera_image(Object *obj, Error **errp)
{
    return g_strdup(GEN5W_MACHINE(obj)->rear_camera_image);
}

static void set_rear_camera_image(Object *obj, const char *value, Error **errp)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);
    g_free(s->rear_camera_image);
    s->rear_camera_image = g_strdup(value);
}

static char *get_rear_camera_device(Object *obj, Error **errp)
{
    return g_strdup(GEN5W_MACHINE(obj)->rear_camera_device);
}

static void set_rear_camera_device(Object *obj, const char *value, Error **errp)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);
    g_free(s->rear_camera_device);
    s->rear_camera_device = g_strdup(value);
}

static bool get_diagnostic_micom(Object *obj, Error **errp)
{
    return GEN5W_MACHINE(obj)->diagnostic_micom;
}
static void set_diagnostic_micom(Object *obj, bool value, Error **errp)
{
    GEN5W_MACHINE(obj)->diagnostic_micom = value;
}

static bool get_gps_enabled(Object *obj, Error **errp)
{
    return GEN5W_MACHINE(obj)->gps_enabled;
}
static void set_gps_enabled(Object *obj, bool value, Error **errp)
{
    GEN5W_MACHINE(obj)->gps_enabled = value;
}

static void get_gps_number(Object *obj, Visitor *v, const char *name,
                           void *opaque, Error **errp)
{
    double value = *(double *)opaque;

    visit_type_number(v, name, &value, errp);
}
static void set_gps_number(Object *obj, Visitor *v, const char *name,
                           void *opaque, Error **errp)
{
    double value;

    visit_type_number(v, name, &value, errp);
    if (*errp) {
        return;
    }
    if (!isfinite(value)) {
        error_setg(errp, "%s must be finite", name);
        return;
    }
    *(double *)opaque = value;
}

static bool get_diagnostic_psci(Object *obj, Error **errp)
{
    return GEN5W_MACHINE(obj)->diagnostic_psci;
}
static void set_diagnostic_psci(Object *obj, bool value, Error **errp)
{
    GEN5W_MACHINE(obj)->diagnostic_psci = value;
}

static bool get_oss_clock(Object *obj, Error **errp)
{
    return GEN5W_MACHINE(obj)->oss_secure_clock;
}
static void set_oss_clock(Object *obj, bool value, Error **errp)
{
    GEN5W_MACHINE(obj)->oss_secure_clock = value;
}
static bool get_pause_tzc_violation(Object *obj, Error **errp)
{
    return GEN5W_MACHINE(obj)->pause_tzc_violation;
}
static void set_pause_tzc_violation(Object *obj, bool value, Error **errp)
{
    GEN5W_MACHINE(obj)->pause_tzc_violation = value;
}

static char *get_diagnostic_gpc25(Object *obj, Error **errp)
{
    unsigned mode = GEN5W_MACHINE(obj)->diagnostic_gpc25;
    return g_strdup(mode == 2 ? "high" : mode == 1 ? "low" : "unmodeled");
}

static void set_diagnostic_gpc25(Object *obj, const char *value, Error **errp)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);
    if (!strcmp(value, "unmodeled")) {
        s->diagnostic_gpc25 = 0;
    } else if (!strcmp(value, "low")) {
        s->diagnostic_gpc25 = 1;
    } else if (!strcmp(value, "high")) {
        s->diagnostic_gpc25 = 2;
    } else {
        error_setg(errp, "diagnostic-gpc25 must be unmodeled, low or high");
    }
}

static void gen5w_start_welcome(Object *obj, bool start, Error **errp)
{
    if (start) {
        gen5w_micom_start_welcome(GEN5W_MACHINE(obj)->micom, errp);
    }
}

static void gen5w_tap_nav(Object *obj, bool tap, Error **errp)
{
    if (!tap) {
        error_setg(errp, "tap-nav requires true for one NAV press and release");
        return;
    }
    if (!runstate_is_running()) {
        error_setg(errp, "tap-nav requires a running VM");
        return;
    }
    gen5w_micom_tap_nav(GEN5W_MACHINE(obj)->micom, errp);
}

static DeviceState *gen5w_vehicle_micom(Object *obj, Error **errp)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);

    if (!s->micom) {
        error_setg(errp, "vehicle controls require diagnostic-micom=on");
        return NULL;
    }
    return s->micom;
}

static void gen5w_set_battery_soc(Object *obj, Visitor *v, const char *name,
                                  void *opaque, Error **errp)
{
    DeviceState *micom = gen5w_vehicle_micom(obj, errp);
    uint8_t value;

    if (!micom || !visit_type_uint8(v, name, &value, errp)) {
        return;
    }
    gen5w_micom_set_battery_soc(micom, value, errp);
}

static void gen5w_get_battery_soc(Object *obj, Visitor *v, const char *name,
                                  void *opaque, Error **errp)
{
    DeviceState *micom = gen5w_vehicle_micom(obj, errp);
    uint8_t value;

    if (!micom) {
        return;
    }
    value = gen5w_micom_battery_soc(micom);
    visit_type_uint8(v, name, &value, errp);
}

static void gen5w_set_range_km(Object *obj, Visitor *v, const char *name,
                               void *opaque, Error **errp)
{
    DeviceState *micom = gen5w_vehicle_micom(obj, errp);
    uint16_t value;

    if (!micom || !visit_type_uint16(v, name, &value, errp)) {
        return;
    }
    gen5w_micom_set_range_km(micom, value, errp);
}

static void gen5w_get_range_km(Object *obj, Visitor *v, const char *name,
                               void *opaque, Error **errp)
{
    DeviceState *micom = gen5w_vehicle_micom(obj, errp);
    uint16_t value;

    if (!micom) {
        return;
    }
    value = gen5w_micom_range_km(micom);
    visit_type_uint16(v, name, &value, errp);
}

static void gen5w_set_ambient_c(Object *obj, Visitor *v, const char *name,
                                void *opaque, Error **errp)
{
    DeviceState *micom = gen5w_vehicle_micom(obj, errp);
    int8_t value;

    if (!micom || !visit_type_int8(v, name, &value, errp)) {
        return;
    }
    gen5w_micom_set_ambient_c(micom, value, errp);
}

static void gen5w_get_ambient_c(Object *obj, Visitor *v, const char *name,
                                void *opaque, Error **errp)
{
    DeviceState *micom = gen5w_vehicle_micom(obj, errp);
    int8_t value;

    if (!micom) {
        return;
    }
    value = gen5w_micom_ambient_c(micom);
    visit_type_int8(v, name, &value, errp);
}

static void gen5w_set_driver_temp_c(Object *obj, Visitor *v, const char *name,
                                    void *opaque, Error **errp)
{
    DeviceState *micom = gen5w_vehicle_micom(obj, errp);
    int8_t value;

    if (!micom || !visit_type_int8(v, name, &value, errp)) {
        return;
    }
    gen5w_micom_set_driver_temp_c(micom, value, errp);
}

static void gen5w_get_driver_temp_c(Object *obj, Visitor *v, const char *name,
                                    void *opaque, Error **errp)
{
    DeviceState *micom = gen5w_vehicle_micom(obj, errp);
    int8_t value;

    if (!micom) {
        return;
    }
    value = gen5w_micom_driver_temp_c(micom);
    visit_type_int8(v, name, &value, errp);
}

static void gen5w_set_passenger_temp_c(Object *obj, Visitor *v, const char *name,
                                       void *opaque, Error **errp)
{
    DeviceState *micom = gen5w_vehicle_micom(obj, errp);
    int8_t value;

    if (!micom || !visit_type_int8(v, name, &value, errp)) {
        return;
    }
    gen5w_micom_set_passenger_temp_c(micom, value, errp);
}

static void gen5w_get_passenger_temp_c(Object *obj, Visitor *v, const char *name,
                                       void *opaque, Error **errp)
{
    DeviceState *micom = gen5w_vehicle_micom(obj, errp);
    int8_t value;

    if (!micom) {
        return;
    }
    value = gen5w_micom_passenger_temp_c(micom);
    visit_type_int8(v, name, &value, errp);
}

static void gen5w_init(MachineState *machine)
{
    Gen5WMachineState *s = GEN5W_MACHINE(machine);
    DeviceState *gic;
    DeviceState *i2c;
    DeviceState *gpsb;
    DeviceState *secure = NULL;
    bool rear_camera = get_rear_camera(OBJECT(s), NULL);
    if (s->rear_camera_image && s->rear_camera_device) {
        error_report("Choose one rear camera source: rear-camera-image or "
                     "rear-camera-device");
        exit(1);
    }
    if (s->r5_rom && (s->diagnostic_psci || s->lk_boot)) {
        error_report("r5-rom owns reset/stage execution; diagnostic-psci and lk-boot are separate entry modes");
        exit(1);
    }
    if (s->oss_secure_clock && !s->diagnostic_psci) {
        error_report("oss-secure-clock requires diagnostic-psci=on");
        exit(1);
    }
    if (s->pause_tzc_violation && !s->r5_rom) {
        error_report("pause-tzc-violation requires the full r5-rom boot path");
        exit(1);
    }
    SysBusDevice *gicbus;
    ARMCPU *cpus[4];
    int n = machine->smp.cpus - (s->r5_rom ? 2 : 0);
    int i;
    /* Use the AP interrupt range supported by the stock legacy IRQ domain.
     * The separate MICOM GIC retains its own capacity. */
    const int num_irq = 256;
    const int timer_ppi[] = { 30, 27, 26, 29 };

    if (n < 1 || n > 4) {
        error_report("Gen5W requires 1..4 A53 cores; r5-rom adds R5 and CM4 CPUs to -smp (3..6 total)");
        exit(1);
    }
    if (s->fast_mode) {
#ifdef GEN5W_FAST_EL3
        if (!tcg_enabled() ||
            strcmp(machine->cpu_type, ARM_CPU_TYPE_NAME("cortex-a53"))) {
            error_setg(&error_fatal, "Fast Mode requires TCG and Cortex-A53");
        }
        Error *err = NULL;
        s->fast_el3 = gen5w_fast_el3_init(&err);
        if (err) {
            warn_report_err(err);
        }
#else
        error_setg(&error_fatal, "Fast Mode requires an Apple Silicon macOS runtime");
#endif
    }
    bool playback_enabled = strcmp(s->audio_path, "off") != 0;

    if (s->audio_inputs < 1 || s->audio_inputs > 3) {
        error_setg(&error_fatal, "audio-inputs must be 1 (I2S), 2 (SPDIF) or 3 (both)");
    }
    if (s->audio_rate < 8000 || s->audio_rate > 192000) {
        error_setg(&error_fatal, "audio-rate must be between 8000 and 192000");
    }
    if (!playback_enabled && s->audio_audiodev) {
        error_setg(&error_fatal, "audio-audiodev requires an enabled audio-path");
    }
    if (s->gps_latitude < -90.0 || s->gps_latitude > 90.0) {
        error_setg(&error_fatal, "gps-latitude must be between -90 and 90 degrees");
    }
    if (s->gps_longitude < -180.0 || s->gps_longitude > 180.0) {
        error_setg(&error_fatal, "gps-longitude must be between -180 and 180 degrees");
    }
    if (s->gps_altitude < -1000.0 || s->gps_altitude > 100000.0) {
        error_setg(&error_fatal, "gps-altitude must be between -1000 and 100000 metres");
    }
    if (s->gps_speed < 0.0 || s->gps_speed > 1000.0) {
        error_setg(&error_fatal, "gps-speed-kmh must be between 0 and 1000");
    }
    if (s->gps_course < 0.0 || s->gps_course >= 360.0) {
        error_setg(&error_fatal, "gps-course must be in [0, 360) degrees");
    }
    if (s->gps_enabled) {
        s->gps = gen5w_gps_create(s->gps_latitude, s->gps_longitude,
                                  s->gps_altitude, s->gps_speed, s->gps_course);
    }
    for (i = 0; i < ARRAY_SIZE(board_adc_names); i++) {
        if (s->board_adc[i] > 4095) {
            error_setg(&error_fatal, "%s must be between 0 and 4095",
                       board_adc_names[i]);
        }
    }
    if (!tcg_enabled()) {
        error_report("Gen5W requires TCG for stock AArch32 execution");
        exit(1);
    }
    if (machine->ram_size != 4 * GiB) {
        error_report("Gen5W diagnostic profile requires -m 4G");
        exit(1);
    }
    memory_region_init_alias(&s->low_ram, OBJECT(machine), "gen5w.ram.low",
                             machine->ram, 0, 0xa0000000ULL);
    memory_region_add_subregion(get_system_memory(), 0x20000000, &s->low_ram);
    memory_region_init_alias(&s->high_ram, OBJECT(machine), "gen5w.ram.high",
                             machine->ram, 0xa0000000ULL, 0x60000000);
    memory_region_add_subregion(get_system_memory(), 0x1a0000000ULL,
                                &s->high_ram);
    /* Supplied DT /sram-memory reg; LK sram_map.h uses this for warm boot.
     * QEMU system_reset retains RAM; a fresh process starts zero-filled.
     * This is an explicit diagnostic retention policy, not power-domain proof. */
#ifdef GEN5W_FAST_EL3
    if (s->fast_el3) {
        gen5w_fast_set_ram(memory_region_get_ram_ptr(machine->ram), machine->ram_size);
    }
#endif
    memory_region_init_ram(&s->sram, NULL, "gen5w.sram", 0x40000,
                           &error_fatal);
    memory_region_add_subregion(get_system_memory(), 0xf0000000, &s->sram);
    /* Vendor reg_physical.h: 64 KiB CM4 code and 64 KiB data SRAM.
     * Storage is shared with the application CPU; no CM4 execution yet. */
    memory_region_init_ram(&s->cm4_sram, NULL, "gen5w.cm4-sram", 0x20000, &error_fatal);
    memory_region_add_subregion(get_system_memory(), 0x19080000, &s->cm4_sram);
    {
        DeviceState *mbus = qdev_new("gen5w-tcc803x-mbus-config");
        SysBusDevice *bus = SYS_BUS_DEVICE(mbus);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, 0x13500034);
        sysbus_mmio_map(bus, 1, 0x140000b4);
    }
    if (s->diagnostic_micom) {
        s->micom = qdev_new("gen5w-tcc803x-micom-bsp-test");
        sysbus_realize_and_unref(SYS_BUS_DEVICE(s->micom), &error_fatal);
        object_property_add_bool(OBJECT(s), "start-virtual-welcome",
                                 NULL, gen5w_start_welcome);
        object_property_add_bool(OBJECT(s), "tap-nav", NULL, gen5w_tap_nav);
        object_property_add(OBJECT(s), "battery-soc", "uint8",
                            gen5w_get_battery_soc, gen5w_set_battery_soc, NULL, NULL);
        object_property_add(OBJECT(s), "ev-range-km", "uint16",
                            gen5w_get_range_km, gen5w_set_range_km, NULL, NULL);
        object_property_add(OBJECT(s), "ambient-c", "int8",
                            gen5w_get_ambient_c, gen5w_set_ambient_c, NULL, NULL);
        object_property_add(OBJECT(s), "driver-temp-c", "int8",
                            gen5w_get_driver_temp_c, gen5w_set_driver_temp_c, NULL, NULL);
        object_property_add(OBJECT(s), "passenger-temp-c", "int8",
                            gen5w_get_passenger_temp_c, gen5w_set_passenger_temp_c,
                            NULL, NULL);
    }
    {
        DeviceState *gpio = qdev_new("gen5w-tcc803x-gpio");
        qdev_prop_set_uint32(gpio, "gpc25-input", s->diagnostic_gpc25);
        qdev_prop_set_bit(gpio, "display-strap", s->display_strap);
        SysBusDevice *bus = SYS_BUS_DEVICE(gpio);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, 0x14200000);
        sysbus_mmio_map(bus, 1, 0x14800800);
        sysbus_mmio_map(bus, 2, 0x14200600);
        sysbus_mmio_map(bus, 3, 0x142006c0);
        sysbus_mmio_map(bus, 4, 0x14200640);
        sysbus_mmio_map(bus, 5, 0x14200680);
        /* Sibling-inferred PMU +0x15c only; effect unknown, RW storage. */
        if (!s->r5_rom) {
            sysbus_mmio_map(bus, 6, 0x1b93615c);
        }
        /* OSS-derived DT 16-byte UART config; LK/PM mux words +0/+4. */
        sysbus_mmio_map(bus, 7, 0x16684000);
        if (s->micom) {
            qdev_connect_gpio_out_named(gpio, "micom-request", 0,
                                       qdev_get_gpio_in(s->micom, 0));
        }
        /* DT SPIs 0..14 (INTIDs 32..46) stay silent: no IRQ outputs. */
    }
    {
        /* OSS tcc803x.dtsi:1381, main PWM resource only (0x90 bytes). */
        DeviceState *pwm = qdev_new("gen5w-tcc803x-pwm");
        SysBusDevice *bus = SYS_BUS_DEVICE(pwm);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, 0x16030000);
    }
    {
        DeviceState *adc = qdev_new("gen5w-tcc803x-adc");
        for (i = 0; i < ARRAY_SIZE(board_adc_names); i++) {
            qdev_prop_set_uint32(adc, board_adc_names[i], s->board_adc[i]);
        }
        SysBusDevice *bus = SYS_BUS_DEVICE(adc);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, 0x1b700000);
        sysbus_mmio_map(bus, 1, 0x1b931074);
        /* The ADC DT node has no interrupts; storage has no IRQ outputs. */
    }
    {
        i2c = qdev_new("gen5w-tcc803x-i2c");
        qdev_prop_set_bit(i2c, "empty-bus", s->lk_boot || s->r5_rom != NULL);
        qdev_prop_set_bit(i2c, "serdes-strap", s->display_strap);
        qdev_prop_set_bit(i2c, "rear-camera", rear_camera);
        SysBusDevice *bus = SYS_BUS_DEVICE(i2c);
        sysbus_realize_and_unref(bus, &error_fatal);
        /* Eight DT master nodes (0..3 enabled, 4..7 disabled). */
        for (i = 0; i < 8; i++) {
            sysbus_mmio_map(bus, i * 2, 0x16300000 + i * 0x10000);
            sysbus_mmio_map(bus, i * 2 + 1, 0x16300024 + i * 0x10000);
        }
        sysbus_mmio_map(bus, 16, 0x163c0000);
    }
    {
        gpsb = qdev_new("gen5w-tcc803x-gpsb");
        SysBusDevice *bus = SYS_BUS_DEVICE(gpsb);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, 0x16910000);
        sysbus_mmio_map(bus, 1, 0x16920000);
        sysbus_mmio_map(bus, 2, 0x16960000);
        sysbus_mmio_map(bus, 3, 0x16970000);
        /* GPSB0 is the TSIF opened by hscand. Only master loopback PIO
         * level IRQs are sourced; no TSIF packet engine is modeled. */
        sysbus_mmio_map(bus, 4, 0x16900000);
    }
    if (s->r5_rom) {
        memory_region_init(&s->ap_space, OBJECT(s), "gen5w.ap-view", UINT64_MAX);
        memory_region_init_alias(&s->ap_shared, OBJECT(s), "gen5w.ap-shared",
                                 get_system_memory(), 0, UINT64_MAX);
        memory_region_add_subregion(&s->ap_space, 0, &s->ap_shared);
        /* A53 EL3/S-EL1 and NS accesses have distinct physical views. The
         * secure view shares all ordinary devices, while the main TZC-400
         * filter below evaluates the transaction's actual security attribute. */
        memory_region_init(&s->ap_secure_space, OBJECT(s),
                           "gen5w.ap-secure-view", UINT64_MAX);
        memory_region_init_alias(&s->ap_secure_shared, OBJECT(s),
                                 "gen5w.ap-secure-shared", get_system_memory(),
                                 0, UINT64_MAX);
        memory_region_add_subregion_overlap(&s->ap_secure_space, 0,
                                            &s->ap_secure_shared, -1);
    }
    for (i = 0; i < n; i++) {
        Object *cpu = object_new(machine->cpu_type);
        cpus[i] = ARM_CPU(cpu);
        s->ap_cpus[i] = cpus[i];
        cpus[i]->gen5w_ap_cpu = true;
#ifdef GEN5W_FAST_EL3
        if (s->fast_mode) {
            cpus[i]->gen5w_android_fast = true;
        }
        if (s->fast_el3) {
            CPU(cpu)->tcg_exec_fast_slice = gen5w_fast_el3_exec;
        }
#endif
        if (s->r5_rom) {
            object_property_set_link(cpu, "memory", OBJECT(&s->ap_space), &error_abort);
            object_property_set_link(cpu, "secure-memory",
                                     OBJECT(&s->ap_secure_space), &error_abort);
            cpus[i]->board_psci_is_call = gen5w_poweroff_is_call;
        }
        object_property_set_int(cpu, "mp-affinity", i, &error_abort);
        object_property_set_int(cpu, "reset-cbar", 0x17300000, &error_abort);
        if (s->oss_secure_clock || s->r5_rom) {
            /* OSS-based assumption; XIN and physical dmesg both say 24 MHz. */
            object_property_set_int(cpu, "cntfrq", 24000000, &error_abort);
        }
        /* Diagnostic entry only. ROM entry state/address remain unresolved. */
        object_property_set_bool(cpu, "gen5w-wfe-events", s->r5_rom != NULL, &error_abort);
        object_property_set_int(cpu, "rvbar", s->r5_rom ? 0 : 0x20000000, &error_abort);
        if (s->r5_rom || (s->diagnostic_psci && i > 0)) {
            object_property_set_bool(cpu, "start-powered-off", true, &error_abort);
        }
        qdev_realize(DEVICE(cpu), NULL, &error_fatal);
        qemu_register_reset(reset_cpu, cpu);
    }
    if (s->diagnostic_psci) {
        secure = gen5w_psci_install(cpus, n, s->oss_secure_clock);
    }
    gic = qdev_new("arm_gic");
    s->ap_gic = gic;
    qdev_prop_set_uint32(gic, "revision", 2);
    qdev_prop_set_uint32(gic, "num-cpu", n);
    qdev_prop_set_uint32(gic, "num-irq", num_irq);
    qdev_prop_set_bit(gic, "has-security-extensions", true);
    qdev_prop_set_bit(gic, "has-virtualization-extensions", true);
    gicbus = SYS_BUS_DEVICE(gic);
    sysbus_realize_and_unref(gicbus, &error_fatal);
    /* DT level-high SPIs 55..57 (INTIDs 87..89), one per GPSB0..2. */
    for (i = 0; i < 3; i++) {
        sysbus_connect_irq(SYS_BUS_DEVICE(gpsb), i, qdev_get_gpio_in(gic, 55 + i));
    }
    if (s->display_strap) {
        /* GPSD1_9 is routed through stock external interrupt 3. */
        sysbus_connect_irq(SYS_BUS_DEVICE(i2c), 0, qdev_get_gpio_in(gic, 3));
    }
    /* DT shared level-high SPIs 61..64: buses 0/4, 1/5, 2/6, 3/7. */
    for (i = 0; i < 4; i++) {
        sysbus_connect_irq(SYS_BUS_DEVICE(i2c), i + 1,
                           qdev_get_gpio_in(gic, 61 + i));
    }
    if (s->diagnostic_psci) {
        /* Explicit diagnostic firmware handoff: all CPUs' banked SGI/PPI
         * groups and PMRs must permit NS Linux, not only CPU0's entry stub.
         * Use QEMU's existing direct-Linux reset policy; not a silicon reset
         * or a claim about the supplied secure monitor. */
        ARMLinuxBootIf *boot = ARM_LINUX_BOOT_IF(gic);
        ARM_LINUX_BOOT_IF_GET_CLASS(boot)->arm_linux_init(boot, false);
    }
    sysbus_mmio_map(gicbus, 0, 0x17301000);
    sysbus_mmio_map(gicbus, 1, 0x17302000);
    sysbus_mmio_map(gicbus, 2, 0x17304000);
    sysbus_mmio_map(gicbus, 3, 0x17306000);
    for (i = 0; i < n; i++) {
        DeviceState *cpu = DEVICE(cpus[i]);
        int j;
        sysbus_connect_irq(gicbus, i, qdev_get_gpio_in(cpu, ARM_CPU_IRQ));
        sysbus_connect_irq(gicbus, i + n, qdev_get_gpio_in(cpu, ARM_CPU_FIQ));
        sysbus_connect_irq(gicbus, i + 2 * n, qdev_get_gpio_in(cpu, ARM_CPU_VIRQ));
        sysbus_connect_irq(gicbus, i + 3 * n, qdev_get_gpio_in(cpu, ARM_CPU_VFIQ));
        for (j = 0; j < ARRAY_SIZE(timer_ppi); j++) {
            qdev_connect_gpio_out(cpu, j, qdev_get_gpio_in(gic,
                num_irq - 32 + i * 32 + timer_ppi[j]));
        }
        sysbus_connect_irq(gicbus, i + 4 * n,
            qdev_get_gpio_in(gic, num_irq - 32 + i * 32 + 25));
    }
    /* Supplied AMBA DT: serial@16600000..16640000, 0x1000 each,
     * level-high SPIs 0x58/59/5a/5b/45 (INTIDs 120/121/122/123/101).
     * Clocks: PERI <0x05 0x3a/3b/3c/3d/48>, IOBUS <0x08 0x40..44>.
     * Built-in PL011 supplies FIFO/IRQ/chardev behavior. Its fixed ARM
     * revision 1 differs from physical rev3. Telechips pinmux is unmodeled. */
    DeviceState *micom_uart = NULL;
    DeviceState *gps_uart = NULL;
    {
        const int uart_spi[] = { 88, 89, 90, 91, 69 };
        for (i = 0; i < ARRAY_SIZE(uart_spi); i++) {
            Chardev *backend = serial_hd(i);

            if (i == 2 && s->micom) {
                backend = gen5w_micom_uart(s->micom, backend);
            } else if (i == 3 && s->gps) {
                backend = gen5w_gps_uart(s->gps, backend);
            }
            DeviceState *uart = pl011_create(0x16600000 + i * 0x10000,
                                            qdev_get_gpio_in(gic, uart_spi[i]),
                                            backend);
            if (i == 2) {
                micom_uart = uart;
                pl011_enable_rx_burst(uart);
                pl011_enable_tx_fifo(uart);
                if (s->micom) {
                    gen5w_micom_watch_uart(s->micom, uart);
                }
            } else if (i == 3) {
                gps_uart = uart;
                if (s->gps) {
                    gen5w_gps_watch_uart(s->gps, uart);
                }
            }
        }
    }
    /* Supplied AMBA DT: udma@16680000/16681000/16682000/16683000,
     * 0x1000 each, level-high SPI0x54..0x57 (GIC INTID116..119),
     * clocks=<0x08 0x50/51/52/53> (IOBUS80..83, existing secure gate family).
     * Built-in PL081 has two channels and fixed rev0 identity; physical
     * dmesg reports rev1. UART2 uses requests 4/5 on controller 2 and UART3
     * uses requests 6/7 on controller 3 (Linux dma7chan6/dma7chan7). */
    for (i = 0; i < 4; i++) {
        DeviceState *dma = qdev_new(TYPE_PL081);
        SysBusDevice *bus = SYS_BUS_DEVICE(dma);
        object_property_set_link(OBJECT(dma), "downstream",
                                 OBJECT(get_system_memory()), &error_fatal);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, 0x16680000 + i * 0x1000);
        sysbus_connect_irq(bus, 0, qdev_get_gpio_in(gic, 84 + i));
        if (i == 2) {
            qdev_connect_gpio_out_named(micom_uart, "dma-tx", 0,
                                        qdev_get_gpio_in_named(dma, "request", 4));
            qdev_connect_gpio_out_named(micom_uart, "dma-rx", 0,
                                        qdev_get_gpio_in_named(dma, "request", 5));
        } else if (i == 3) {
            qdev_connect_gpio_out_named(gps_uart, "dma-tx", 0,
                                        qdev_get_gpio_in_named(dma, "request", 6));
            qdev_connect_gpio_out_named(gps_uart, "dma-rx", 0,
                                        qdev_get_gpio_in_named(dma, "request", 7));
        }
    }
    DeviceState *chmux = qdev_new("gen5w-tcc803x-audio-chmux-storage");
    sysbus_realize_and_unref(SYS_BUS_DEVICE(chmux), &error_fatal);
    sysbus_mmio_map(SYS_BUS_DEVICE(chmux), 0, 0x16051000);
    DeviceState *audio = (playback_enabled || s->microphone_audiodev) ?
        gen5w_audio_create(gic, chmux, s->audio_path, s->audio_audiodev,
                           s->microphone_audiodev, s->audio_rate,
                           s->audio_inputs) : NULL;

    /* The stock DT enables I2S0 and I2S3. Their GINT windows live inside
     * their ADMA resources. Keep the existing GINT owner at higher priority. */
    for (i = 0; i < 2; i++) {
        static const hwaddr bases[] = { 0x16100000, 0x16200000 };
        DeviceState *i2s = qdev_new("gen5w-tcc803x-i2s0-storage");
        SysBusDevice *bus = SYS_BUS_DEVICE(i2s);

        qdev_prop_set_uint64(i2s, "base", bases[i]);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, bases[i] + 0x1000);
        sysbus_mmio_map_overlap(bus, 1, bases[i] + 0x80, 1);
        sysbus_mmio_map(bus, 2, bases[i] + 0x1054);
        if (audio) {
            gen5w_audio_bind_i2s(audio, i == 0 ? 0 : 3, i2s);
        }
    }
    {
        DeviceState *channels = qdev_new("gen5w-tcc803x-timer-channels");
        SysBusDevice *bus = SYS_BUS_DEVICE(channels);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, 0x14300000);
        sysbus_mmio_map(bus, 1, 0x14300060);
        sysbus_mmio_map(bus, 2, 0x14300070);
        /* Ordinary timer channels use SPI33 through SPI38. The AP watchdog
         * is channel 6 and the stock DT routes it to SPI39 (INTID 71).
         * Only TWDCFG/TWDCLR/TWDCNT are added; PMU windows stay unmapped. */
        for (unsigned channel = 0; channel < 6; channel++) {
            sysbus_connect_irq(bus, channel, qdev_get_gpio_in(gic, 33 + channel));
        }
        sysbus_connect_irq(bus, 6, qdev_get_gpio_in(gic, 39));
    }
    {
        DeviceState *timer = qdev_new("gen5w-tcc803x-timer32");
        SysBusDevice *bus = SYS_BUS_DEVICE(timer);
        qdev_prop_set_bit(timer, "full-clock", s->r5_rom != NULL);
        s->ap_timer = timer;
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, 0x14300080);
        sysbus_mmio_map(bus, 1, 0x140000d8);
        sysbus_mmio_map(bus, 2, 0x140000b0);
        sysbus_connect_irq(bus, 0, qdev_get_gpio_in(gic, 32));
        if (secure) {
            gen5w_psci_bind_timer(secure, timer);
        }
    }
    {
        /* Controller-only slice: no SD card substituted for soldered eMMC.
         * Empty bus gives real command timeouts. Shared capability controls
         * are modeled; tuning, card/backend, boot areas and RPMB are not. */
        DeviceState *host = qdev_new(TYPE_SYSBUS_SDHCI);
        DeviceState *control;
        SysBusDevice *bus = SYS_BUS_DEVICE(host);
        /* Generic diagnostic SDHCI v3, not a measured Telechips version. */
        qdev_prop_set_uint8(host, "sd-spec-version", 3);
        qdev_prop_set_bit(host, "gen5w-async-dma", s->r5_rom != NULL);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, 0x16440000);
        sysbus_connect_irq(bus, 0, qdev_get_gpio_in(gic, 74));
        /* Explicit read-only enumeration fixture. Default bus stays empty.
         * Card profile is diagnostic policy, not captured eMMC identity. */
        BlockBackend *enumeration = blk_by_name("gen5w-enumeration");
        if (enumeration) {
            DeviceState *card = qdev_new("emmc");
            qdev_prop_set_drive_err(card, "drive", enumeration,
                                    &error_fatal);
            qdev_prop_set_bit(card, "gen5w-enumeration", true);
            if (s->r5_rom && s->r5_boot_size) {
                if (s->r5_boot_size % (128 * KiB) || s->r5_boot_size > 255 * 128 * KiB ||
                    blk_getlength(enumeration) <= 2 * s->r5_boot_size) {
                    error_report("invalid R5 eMMC boot geometry or undersized backend");
                    exit(1);
                }
                BlockBackend *boot0 = blk_by_name("gen5w-boot0");
                BlockBackend *boot1 = blk_by_name("gen5w-boot1");
                if (boot0 || boot1) {
                    if (!boot0 || !boot1) {
                        error_report("both eMMC boot backends are required");
                        exit(1);
                    }
                    qdev_prop_set_drive_err(card, "gen5w-boot0", boot0, &error_fatal);
                    qdev_prop_set_drive_err(card, "gen5w-boot1", boot1, &error_fatal);
                }
                qdev_prop_set_uint64(card, "boot-partition-size", s->r5_boot_size);
                qdev_prop_set_uint8(card, "boot-config", 0x48);
            }
            qdev_prop_set_bit(card, "gen5w-partition-reads", s->lk_boot || s->r5_rom);
            qdev_realize_and_unref(card, qdev_get_child_bus(host, "sd-bus"),
                                   &error_fatal);
        }
        control = qdev_new("gen5w-tcc803x-sdhci-control");
        qdev_prop_set_bit(control, "vendor-capabilities", s->r5_rom != NULL);
        object_property_set_link(OBJECT(control), "host", OBJECT(host),
                                 &error_fatal);
        sysbus_realize_and_unref(SYS_BUS_DEVICE(control), &error_fatal);
        sysbus_mmio_map(SYS_BUS_DEVICE(control), 0, 0x16470000);
    }
    {
        /* Measured empty SDHC2 slot: supplied DT no-mmc and physical dmesg
         * has no card detection before EHCI. Generic diagnostic v3 model,
         * matching SDHC0; no backend or Telechips version claim.
         * DT SPI 0x4c = GIC input 76 = architectural INTID 108 (+32).
         * SDHC1 stays a hole: supplied DT status = "disable".
         * Channel control remains owned once at 0x16470000, linked to ch0. */
        DeviceState *host = qdev_new(TYPE_SYSBUS_SDHCI);
        SysBusDevice *bus = SYS_BUS_DEVICE(host);
        qdev_prop_set_uint8(host, "sd-spec-version", 3);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, 0x16460000);
        sysbus_connect_irq(bus, 0, qdev_get_gpio_in(gic, 76));
    }
    {
        /* Both measured DT SPIs are 0x8e (INTID174). A stateful OR keeps
         * either source asserted when the other clears; split is fan-out. */
        DeviceState *usb_irq = qdev_new(TYPE_OR_IRQ);
        qdev_prop_set_uint16(usb_irq, "num-lines", 2);
        qdev_realize_and_unref(usb_irq, NULL, &error_fatal);
        qdev_connect_gpio_out(usb_irq, 0, qdev_get_gpio_in(gic, 0x8e));

        /* QEMU 10.1.0 platform-ehci-usb defaults: EHCI 1.00, six empty ports,
         * no companions. Diagnostic profile, not Telechips capabilities.
         * Clip the upstream 4 KiB container to the measured DT aperture.
         * DT SPI 0x8e -> GIC input 142 -> architectural INTID 174. */
        DeviceState *host = qdev_new("platform-ehci-usb");
        SysBusDevice *bus = SYS_BUS_DEVICE(host);
        sysbus_realize_and_unref(bus, &error_fatal);
        memory_region_init_alias(&s->ehci_window, OBJECT(machine),
                                 "gen5w.ehci-window",
                                 sysbus_mmio_get_region(bus, 0), 0, 0x108);
        memory_region_add_subregion(get_system_memory(), 0x11a00000,
                                    &s->ehci_window);
        sysbus_connect_irq(bus, 0, qdev_get_gpio_in(usb_irq, 0));

        /* QEMU 10.1.0 TYPE_SYSBUS_OHCI = sysbus-ohci; num-ports defaults
         * to three. Retain generic reset/capabilities, not physical topology.
         * Independent empty USB bus, no masterbus/port handoff configured. */
        host = qdev_new("sysbus-ohci");
        bus = SYS_BUS_DEVICE(host);
        sysbus_realize_and_unref(bus, &error_fatal);
        memory_region_init_alias(&s->ohci_window, OBJECT(machine),
                                 "gen5w.ohci-window",
                                 sysbus_mmio_get_region(bus, 0), 0, 0x60);
        memory_region_add_subregion(get_system_memory(), 0x11a80000,
                                    &s->ohci_window);
        sysbus_connect_irq(bus, 0, qdev_get_gpio_in(usb_irq, 1));
    }
    {
        /* Keep the upstream DWC2 host bus. The optional ADB chardev
         * connects the virtual USB host to the buffer-DMA peripheral model.
         * Clip the 0x11000 region to the DT length 0xcfff.
         * SPI 0x91 -> external GIC input 145 -> INTID177; mux SPI0x93
         * is served separately below. */
        DeviceState *core = qdev_new("dwc2-usb");
        /* Required by upstream realize, even with no transfers. */
        object_property_add_const_link(OBJECT(core), "dma-mr",
                                       OBJECT(get_system_memory()));
        if (s->usb_adb_chardev) {
            object_property_set_str(OBJECT(core), "adb-chardev",
                                    s->usb_adb_chardev, &error_fatal);
        }
        SysBusDevice *bus = SYS_BUS_DEVICE(core);
        sysbus_realize_and_unref(bus, &error_fatal);
        memory_region_init_alias(&s->dwc2_window, OBJECT(machine),
                                 "gen5w.dwc2-window",
                                 sysbus_mmio_get_region(bus, 0), 0, 0xcfff);
        memory_region_add_subregion(get_system_memory(), 0x11980000,
                                    &s->dwc2_window);
        sysbus_connect_irq(bus, 0, qdev_get_gpio_in(gic, 0x91));
    }
    {
        /* Measured DWC child tuples share SPI0x93 (INTID179), independently
         * printed for ohci-mux.0 and ehci-mux.0 in physical dmesg.
         * Diagnostic policy: input0 OHCI, input1 EHCI mux. Stateful OR, never a fan-out irq_split. */
        DeviceState *mux_irq = qdev_new(TYPE_OR_IRQ);
        qdev_prop_set_uint16(mux_irq, "num-lines", 2);
        qdev_realize_and_unref(mux_irq, NULL, &error_fatal);
        qdev_connect_gpio_out(mux_irq, 0, qdev_get_gpio_in(gic, 0x93));

        /* Same unchanged generic three-port profile as main OHCI. Empty
         * independent bus; clip exactly to the measured 0x60 child window.
         * No port-count matching, masterbus, endpoints or USB peripherals. */
        DeviceState *host = qdev_new("sysbus-ohci");
        SysBusDevice *bus = SYS_BUS_DEVICE(host);
        sysbus_realize_and_unref(bus, &error_fatal);
        memory_region_init_alias(&s->mux_ohci_window, OBJECT(machine),
                                 "gen5w.mux-ohci-window",
                                 sysbus_mmio_get_region(bus, 0), 0, 0x60);
        memory_region_add_subregion(get_system_memory(), 0x11940000,
                                    &s->mux_ohci_window);
        sysbus_connect_irq(bus, 0, qdev_get_gpio_in(mux_irq, 0));

        /* Same unchanged default profile as main EHCI: six empty ports,
         * no companions or peripherals. Clip to the measured child tuple. */
        host = qdev_new("platform-ehci-usb");
        bus = SYS_BUS_DEVICE(host);
        sysbus_realize_and_unref(bus, &error_fatal);
        memory_region_init_alias(&s->mux_ehci_window, OBJECT(machine),
                                 "gen5w.mux-ehci-window",
                                 sysbus_mmio_get_region(bus, 0), 0, 0x108);
        memory_region_add_subregion(get_system_memory(), 0x11900000,
                                    &s->mux_ehci_window);
        sysbus_connect_irq(bus, 0, qdev_get_gpio_in(mux_irq, 1));
    }
    /* Host DT tuple #2 overlaps this PHY's owned 0x30 aperture. Keep one
     * owner: no host alias and no invented registers in the remaining 0x24.
     * No HSIOBUS/ISOTOP gate is added. */
    /* Probe-only RTC storage; DT SPI0x49 stays silent, no IRQ output. */
    sysbus_create_simple("gen5w-tcc803x-rtc", 0x16480000, NULL);
    sysbus_create_simple("gen5w-tcc803x-mux-host-phy", 0x11da00dc, NULL);
    sysbus_create_simple("gen5w-tcc803x-ehci-phy", 0x11da0010, NULL);
    sysbus_create_simple("gen5w-tcc803x-dwc-otg-phy", 0x11da0100, NULL);
    /* Supplied Mali DT: JOB/MMU/GPU SPIs 0x80/0x81/0x82. */
    {
        DeviceState *gpu = qdev_new("gen5w-tcc803x-gpu-identity-status-storage");
        SysBusDevice *bus = SYS_BUS_DEVICE(gpu);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, 0x10100000);
        sysbus_connect_irq(bus, 0, qdev_get_gpio_in(gic, 130));
        sysbus_connect_irq(bus, 1, qdev_get_gpio_in(gic, 128));
        sysbus_connect_irq(bus, 2, qdev_get_gpio_in(gic, 129));
        /* Supplied DT vioc_intr routes: level-high SPI 0x77..0x7a (GIC INTID
         * 151..154). The panel drives masked display events. */
        DeviceState *vioc = qdev_new("gen5w-tcc803x-vioc-intr");
        gen5w_vioc_set_fast_writes(vioc, s->fast_mode);
        gen5w_vioc_set_framebuffer_lock(vioc, gen5w_gpu_framebuffer_lock(gpu));
        if (rear_camera) {
            gen5w_vioc_set_camera(vioc, s->rear_camera_image,
                                   s->rear_camera_device, &error_fatal);
        }
        bus = SYS_BUS_DEVICE(vioc);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, 0x12000000);
        sysbus_mmio_map(bus, 1, 0x1210020c);
        for (unsigned i = 0; i < 4; i++) {
            sysbus_connect_irq(bus, i, qdev_get_gpio_in(gic, 119 + i));
        }
    }
    /* Explicit sparse owner over the existing VIOC aperture; holes reject. */
    {
        DeviceState *arbiter = qdev_new("gen5w-tcc803x-rdma-arbiter");
        SysBusDevice *bus = SYS_BUS_DEVICE(arbiter);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map_overlap(bus, 0, 0x12003f00, 1);
    }
    {
        s->secure_info = qdev_new("gen5w-tcc803x-secure-info");
    }
    {
        DeviceState *polarity = qdev_new("gen5w-tcc803x-polarity");
        SysBusDevice *bus = SYS_BUS_DEVICE(polarity);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, 0x141000e0);
        sysbus_mmio_map(bus, 1, 0x1460005c);
    }
    {
        DeviceState *hdmi = qdev_new("gen5w-tcc803x-hdmi");
        SysBusDevice *bus = SYS_BUS_DEVICE(hdmi);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, 0x12380000);
        sysbus_mmio_map(bus, 1, 0x12400000);
        sysbus_mmio_map(bus, 2, 0x12480000);
    }
    {
        /* MIPI CSI-2 receiver (guest virt 0xF33C0000). */
        DeviceState *csi = qdev_new("gen5w-tcc803x-csi");
        SysBusDevice *bus = SYS_BUS_DEVICE(csi);
        sysbus_realize_and_unref(bus, &error_fatal);
        sysbus_mmio_map(bus, 0, 0x123c0000);
    }
    {
        DeviceState *cm4 = qdev_new("gen5w-tcc803x-cm4-config");
        s->cm4_config = cm4;
        qdev_prop_set_bit(cm4, "boot-chain", s->r5_rom != NULL);
        SysBusDevice *bus = SYS_BUS_DEVICE(cm4);
        sysbus_realize_and_unref(bus, &error_fatal);
        if (!s->r5_rom) { sysbus_mmio_map(bus, 0, 0x19000040); }
        sysbus_mmio_map(bus, 1, 0x19100010);
        sysbus_mmio_map(bus, 2, 0x19100018);
        if (s->r5_rom) {
            sysbus_mmio_map(bus, 3, 0x19100014);
            sysbus_mmio_map(bus, 4, 0x19ff0000);
        }
    }
    {
        /* Stock DT vpu_dev_mgr: reg 0x15000000+0x4000, SPI 134 (INTID166).
         * Synchronous H.264 completion raises the documented IRQ. */
        DeviceState *vpu = qdev_new("gen5w-tcc803x-vpu-registers");
        SysBusDevice *vpubus = SYS_BUS_DEVICE(vpu);
        sysbus_realize_and_unref(vpubus, &error_fatal);
        sysbus_mmio_map(vpubus, 0, 0x15000000);
        sysbus_connect_irq(vpubus, 0, qdev_get_gpio_in(gic, 134));
    }
    /* Stock DT: JPU completion/error is level-high SPI 135 (INTID 167). */
    sysbus_create_simple("gen5w-tcc803x-jpu", 0x15180000, qdev_get_gpio_in(gic, 135));
    if (s->r5_rom) {
        DeviceState *memory = qdev_new("gen5w-memory-config");
        qdev_prop_set_uint8(memory, "dram-mr8", s->r5_rom ? 0x18 : 0);
        qdev_prop_set_bit(memory, "pause-violation", s->pause_tzc_violation);
        sysbus_realize_and_unref(SYS_BUS_DEVICE(memory), &error_fatal);
        gen5w_memory_config_filter_dram(memory, &s->ap_space, &s->low_ram,
                                        0x20000000, 0);
        gen5w_memory_config_filter_dram(memory, &s->ap_secure_space, &s->low_ram,
                                        0x20000000, 1);
        sysbus_mmio_map_overlap(SYS_BUS_DEVICE(memory), 0, 0x13500000, -1);
        sysbus_mmio_map_overlap(SYS_BUS_DEVICE(memory), 1, 0x13300020, 1);
        sysbus_mmio_map_overlap(SYS_BUS_DEVICE(memory), 2, 0x16051018, 1);
        sysbus_mmio_map_overlap(SYS_BUS_DEVICE(memory), 3, 0x16051000, 1);
        sysbus_mmio_map(SYS_BUS_DEVICE(memory), 4, 0x16494000);
        sysbus_mmio_map_overlap(SYS_BUS_DEVICE(memory), 5, 0x16051050, 1);
        sysbus_mmio_map_overlap(SYS_BUS_DEVICE(memory), 6, 0x16051088, 1);
        sysbus_mmio_map(SYS_BUS_DEVICE(memory), 29, 0x15100000);
        sysbus_mmio_map(SYS_BUS_DEVICE(memory), 7, 0x13310000);
        sysbus_mmio_map(SYS_BUS_DEVICE(memory), 8, 0x13320000);
        sysbus_mmio_map_overlap(SYS_BUS_DEVICE(memory), 9, 0x13300000, -1);
        sysbus_mmio_map(SYS_BUS_DEVICE(memory), 10, 0xe8300000);
        static const hwaddr wrappers[] = { 0x10ff0000, 0x11ff0000, 0x12ff0000, 0x1aff0000, 0x13ff0000, 0x15ff0000, 0x16ff0000, 0x17ff0000, 0x19ff0000, 0x1bff0000 };
        for (unsigned i = 0; i < ARRAY_SIZE(wrappers); i++) {
            sysbus_mmio_map_overlap(SYS_BUS_DEVICE(memory), 11 + i, wrappers[i], -1);
        }
        sysbus_mmio_map(SYS_BUS_DEVICE(memory), 21, 0xe8340000);
        sysbus_mmio_map(SYS_BUS_DEVICE(memory), 22, 0xe8330000);
        sysbus_mmio_map(SYS_BUS_DEVICE(memory), 23, 0xe8350000);
        sysbus_mmio_map(SYS_BUS_DEVICE(memory), 24, 0xe8300200);
        static const hwaddr maintenance[] = { 0x1314210c, 0x13142114, 0x1351000c, 0x1351001c };
        for (unsigned i = 0; i < ARRAY_SIZE(maintenance); i++) {
            sysbus_mmio_map(SYS_BUS_DEVICE(memory), 25 + i, maintenance[i]);
        }
        /* MICOM and AP have separate GPIO control banks driving shared pads.
         * Use a distinct instance, not aliases of AP GPIO latch storage.
         */
        sysbus_create_simple("gen5w-nic400-fn-mod", 0x1bb43108, NULL);
        sysbus_create_simple("gen5w-io-protect", 0x16052000, NULL);
        DeviceState *rng = sysbus_create_simple("gen5w-trng", 0x11db0100, NULL);
        sysbus_mmio_map(SYS_BUS_DEVICE(rng), 1, 0x11da0000);
        DeviceState *cbc = qdev_new("gen5w-cbc-mac");
        DeviceState *mcgpio = qdev_new("gen5w-tcc803x-gpio");
        SysBusDevice *mcgpio_bus = SYS_BUS_DEVICE(mcgpio);
        sysbus_realize_and_unref(mcgpio_bus, &error_fatal);
        sysbus_mmio_map(mcgpio_bus, 0, 0x1b935000);
        sysbus_mmio_map(mcgpio_bus, 2, 0x1b935600);
        sysbus_mmio_map(mcgpio_bus, 3, 0x1b9356c0);
        sysbus_mmio_map(mcgpio_bus, 4, 0x1b935640);
        sysbus_mmio_map(mcgpio_bus, 5, 0x1b935680);
        sysbus_mmio_map(mcgpio_bus, 7, 0x1b240010);
        DeviceState *otp = qdev_new("gen5w-r5-otp");
        if (s->r5_otp) {
            qdev_prop_set_string(otp, "image", s->r5_otp);
        }
        qdev_prop_set_bit(otp, "persistent", s->r5_otp_persistent);
        sysbus_realize_and_unref(SYS_BUS_DEVICE(otp), &error_fatal);
        sysbus_mmio_map(SYS_BUS_DEVICE(otp), 0, 0xe0004000);
        sysbus_mmio_map(SYS_BUS_DEVICE(otp), 1, 0x19101000);
        sysbus_mmio_map(SYS_BUS_DEVICE(otp), 2, 0x1910108c);
        sysbus_mmio_map(SYS_BUS_DEVICE(otp), 3, 0x1910109c);
        object_property_set_link(OBJECT(s->secure_info), "otp", OBJECT(otp), &error_fatal);
        qdev_prop_set_bit(s->secure_info, "reset-status-w1c", s->r5_rom != NULL);
        SysBusDevice *secure_info_bus = SYS_BUS_DEVICE(s->secure_info);
        sysbus_realize_and_unref(secure_info_bus, &error_fatal);
        sysbus_mmio_map(secure_info_bus, 0, 0x144001c0);
        sysbus_mmio_map(secure_info_bus, 1, 0x14400164);
        sysbus_mmio_map(secure_info_bus, 2, 0x14400174);
        if (s->r5_rom) {
            const hwaddr bases[] = {0x1b9361c0, 0x1b936164, 0x1b936174};
            const char *names[] = {"gen5w.micom-secure-info", "gen5w.micom-reset-status",
                                   "gen5w.micom-user"};
            for (unsigned j = 0; j < 3; j++) {
                MemoryRegion *target = sysbus_mmio_get_region(secure_info_bus, j);
                memory_region_init_alias(&s->pmu_alias[j], OBJECT(s), names[j],
                                         target, 0, memory_region_size(target));
                memory_region_add_subregion(get_system_memory(), bases[j],
                                             &s->pmu_alias[j]);
            }
        }
        object_property_set_link(OBJECT(cbc), "otp", OBJECT(otp), &error_fatal);
        sysbus_realize_and_unref(SYS_BUS_DEVICE(cbc), &error_fatal);
        sysbus_mmio_map(SYS_BUS_DEVICE(cbc), 0, 0x13530000);
        DeviceState *cipher = qdev_new("gen5w-cipher");
        object_property_set_link(OBJECT(cipher), "otp", OBJECT(otp), &error_fatal);
        sysbus_realize_and_unref(SYS_BUS_DEVICE(cipher), &error_fatal);
        sysbus_mmio_map(SYS_BUS_DEVICE(cipher), 0, 0x11dc0000);
        sysbus_create_simple("gen5w-tcc803x-ddi-config", 0x12380000, NULL);
        DeviceState *pmu = qdev_new("gen5w-r5-pmu");
        SysBusDevice *pmu_bus = SYS_BUS_DEVICE(pmu);
        sysbus_realize_and_unref(pmu_bus, &error_fatal);
        qdev_connect_gpio_out_named(pmu, "ap-release", 0,
                                   qemu_allocate_irq(ap_release_irq, s, 0));
        qdev_connect_gpio_out_named(pmu, "cold-reset", 0,
                                   qdev_get_gpio_in_named(s->secure_info, "cold-reset", 0));
        for (unsigned i = 0; i < 3; i++) {
            qdev_connect_gpio_out_named(pmu, "secondary-release", i,
                                       qemu_allocate_irq(secondary_pmu_irq, s, i));
        }
        sysbus_mmio_map_overlap(pmu_bus, 0, 0x14400000, -1);
        sysbus_mmio_map(pmu_bus, 1, 0x14600054);
        sysbus_mmio_map(pmu_bus, 2, 0x17000004);
        MemoryRegion *pmu_regs = sysbus_mmio_get_region(pmu_bus, 0);
        memory_region_init_alias(&s->pmu_misc_alias, OBJECT(s), "gen5w.micom-pmu",
                                 pmu_regs, 0, memory_region_size(pmu_regs));
        memory_region_add_subregion_overlap(get_system_memory(), 0x1b936000,
                                            &s->pmu_misc_alias, -1);
        DeviceState *ccu = sysbus_create_simple("gen5w-r5-ccu", 0x1b931000, NULL);
        sysbus_mmio_map_overlap(SYS_BUS_DEVICE(ccu), 1, 0x14000000, -1);
        sysbus_mmio_map(SYS_BUS_DEVICE(ccu), 2, 0x17110000);
        sysbus_mmio_map(SYS_BUS_DEVICE(ccu), 3, 0x17210000);
        sysbus_mmio_map(SYS_BUS_DEVICE(ccu), 4, 0x13540000);
        sysbus_mmio_map(SYS_BUS_DEVICE(ccu), 5, 0x13550000);
        sysbus_mmio_map(SYS_BUS_DEVICE(ccu), 6, 0x10000000);
        sysbus_mmio_map(SYS_BUS_DEVICE(ccu), 7, 0x1a000000);
        sysbus_mmio_map(SYS_BUS_DEVICE(ccu), 8, 0x15280000);
        gen5w_r5_ccu_bind_timer(ccu, s->ap_timer);
        DeviceState *timer = qdev_new("gen5w-tcc803x-timer32");
        s->r5_watchdog = sysbus_create_simple("gen5w-r5-watchdog", 0x1b934000, NULL);
        qdev_connect_gpio_out_named(s->r5_watchdog, "cold-reset", 0,
                                   qdev_get_gpio_in_named(s->secure_info, "cold-reset", 1));
        s->r5_timer = timer;
        qdev_prop_set_bit(timer, "micom", true);
        sysbus_realize_and_unref(SYS_BUS_DEVICE(timer), &error_fatal);
        sysbus_mmio_map(SYS_BUS_DEVICE(timer), 0, 0x1b933000);
        /* TCC803x ROM uses +0x78 for timer0 PCLK; TCC805x lists +0x8c.
         * Follow executed same-SoC code, not the sibling offset.
         */
        sysbus_mmio_map_overlap(SYS_BUS_DEVICE(timer), 1, 0x1b931078, 1);
        gen5w_r5_init(s);
        gen5w_cm4_init(s, gic);
        vmstate_register(NULL, 0, &r5_board_vmstate, s);
    }
    /* No catch-all MMIO region: unsupported hardware stays unmapped. */
}

static void gen5w_class_init(ObjectClass *oc, const void *data)
{
    MachineClass *mc = MACHINE_CLASS(oc);
    mc->desc = "Gen5W TCC803x diagnostic core";
    mc->init = gen5w_init;
    object_class_property_add_str(oc, "r5-otp", get_r5_otp, set_r5_otp);
    object_class_property_add_str(oc, "usb-adb-chardev", get_usb_adb_chardev,
                                  set_usb_adb_chardev);
    object_class_property_set_description(oc, "usb-adb-chardev",
        "Character device connecting a host ADB client to the virtual USB port");
    object_class_property_add_bool(oc, "r5-otp-persistent",
                                   get_r5_otp_persistent, set_r5_otp_persistent);
    object_class_property_set_description(oc, "r5-otp-persistent",
        "Atomically save guest programming to an app-owned OTP image and after snapshot restore");
    object_class_property_add_str(oc, "r5-rom", get_r5_rom, set_r5_rom);
    object_class_property_set_description(oc, "r5-rom",
        "Experimental R5 reset ROM; hold application cores powered off");
    mc->default_cpu_type = ARM_CPU_TYPE_NAME("cortex-a53");
    mc->default_cpus = 1;
    mc->max_cpus = 6;
    mc->default_ram_size = 4 * GiB;
    mc->default_ram_id = "gen5w.ram";
    object_class_property_add_bool(oc, "fast-mode", get_fast_mode, set_fast_mode);
    object_class_property_add(oc, "x-a32-handoff-ns", "int", get_a32_handoff,
                              NULL, NULL, NULL);
    object_class_property_add(oc, "x-a32-hvf-slices", "uint64", get_a32_hvf_slices,
                              NULL, NULL, NULL);
    object_class_property_set_description(oc, "fast-mode",
        "Accelerate the Cortex-A53 monitor and nonsecure AArch32 Android execution");
    object_class_property_add_bool(oc, "oss-secure-clock", get_oss_clock, set_oss_clock);
    object_class_property_set_description(oc, "oss-secure-clock",
        "OSS-based assumptions: behavioral A53 secure clock tree, not firmware monitor");
    object_class_property_add_bool(oc, "lk-boot", get_lk_boot, set_lk_boot);
    object_class_property_set_description(oc, "lk-boot",
        "Enable card partition reads and complete I2C transfers with no attached slaves (NACK)");
    object_class_property_add_str(oc, "audio-path", get_audio_path, set_audio_path);
    object_class_property_set_description(oc, "audio-path",
        "Off-board amp variant: off (default), internal or external");
    object_class_property_add_str(oc, "audio-audiodev", get_audio_audiodev,
                                  set_audio_audiodev);
    object_class_property_set_description(oc, "audio-audiodev",
        "QEMU audiodev ID for PCM output; omit for silent audio DMA");
    object_class_property_add_str(oc, "microphone-audiodev",
                                  get_microphone_audiodev,
                                  set_microphone_audiodev);
    object_class_property_set_description(oc, "microphone-audiodev",
        "QEMU audiodev ID for the stock I2S3 microphone input");
    object_class_property_add_bool(oc, "rear-camera", get_rear_camera,
                                   set_rear_camera);
    object_class_property_set_description(oc, "rear-camera",
        "TW9990 rear camera and VIOC capture (default on for stock r5-rom boot)");
    object_class_property_add_str(oc, "rear-camera-image",
                                  get_rear_camera_image, set_rear_camera_image);
    object_class_property_set_description(oc, "rear-camera-image",
        "Local PNG or JPEG for rear camera capture");
    object_class_property_add_str(oc, "rear-camera-device",
                                  get_rear_camera_device, set_rear_camera_device);
    object_class_property_set_description(oc, "rear-camera-device",
        "Rear camera: AVFoundation unique ID on macOS, /dev/videoN on Linux, empty for default");
    object_class_property_add_bool(oc, "display-strap", get_display_strap,
                                   set_display_strap);
    object_class_property_set_description(oc, "display-strap",
        "Stock devboard panel straps (GPB24+GPB16) and SerDes link answers; default off");
    object_class_property_add_bool(oc, "diagnostic-micom", get_diagnostic_micom,
                                   set_diagnostic_micom);
    object_class_property_set_description(oc, "diagnostic-micom",
        "Opt-in GPA22/UART2 vendor BSP test-vector peripheral; not actual MICOM firmware");
    object_class_property_add_bool(oc, "gps", get_gps_enabled, set_gps_enabled);
    object_class_property_set_description(oc, "gps",
        "NMEA receiver on UART3, moving at the configured speed and course");
    object_class_property_add_bool(oc, "diagnostic-psci", get_diagnostic_psci,
                                   set_diagnostic_psci);
    object_class_property_set_description(oc, "diagnostic-psci",
        "Opt-in behavioral PSCI 0.2 NS EL1 boundary; NOT authentic monitor execution");
    object_class_property_add_bool(oc, "pause-tzc-violation",
                                   get_pause_tzc_violation, set_pause_tzc_violation);
    object_class_property_set_description(oc, "pause-tzc-violation",
        "Stop after a denied DRAM access asserts TZCINT, before secure firmware handles it");
    object_class_property_add_str(oc, "diagnostic-gpc25", get_diagnostic_gpc25,
                                  set_diagnostic_gpc25);
    object_class_property_set_description(oc, "diagnostic-gpc25",
        "Explicit decompressor debug input fixture: unmodeled (default), low, high; not a GPIO controller");
}

static void gen5w_instance_init(Object *obj)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);
    static const uint32_t captured_adc[] = { 0xba9, 0xba7, 0xb05, 0x176 };

    s->audio_path = g_strdup("off");
    s->audio_rate = 44100;
    s->audio_inputs = 3;
    s->gps_latitude = 37.5665;
    s->gps_longitude = 126.9780;
    s->gps_altitude = 38.0;
    static const struct {
        const char *name;
        size_t offset;
        const char *description;
    } gps_numbers[] = {
        { "gps-latitude", offsetof(Gen5WMachineState, gps_latitude),
          "Initial GPS latitude in decimal degrees (-90..90)" },
        { "gps-longitude", offsetof(Gen5WMachineState, gps_longitude),
          "Initial GPS longitude in decimal degrees (-180..180)" },
        { "gps-altitude", offsetof(Gen5WMachineState, gps_altitude),
          "GPS altitude above mean sea level in metres" },
        { "gps-speed-kmh", offsetof(Gen5WMachineState, gps_speed),
          "GPS ground speed in kilometres per hour (0..1000)" },
        { "gps-course", offsetof(Gen5WMachineState, gps_course),
          "GPS course clockwise from true north in degrees [0..360)" },
    };
    for (unsigned i = 0; i < ARRAY_SIZE(gps_numbers); i++) {
        object_property_add(obj, gps_numbers[i].name, "number",
                            get_gps_number, set_gps_number, NULL,
                            (char *)s + gps_numbers[i].offset);
        object_property_set_description(obj, gps_numbers[i].name,
                                        gps_numbers[i].description);
    }
    object_property_add_uint32_ptr(obj, "audio-inputs", &s->audio_inputs,
                                   OBJ_PROP_FLAG_READWRITE);
    object_property_add_uint32_ptr(obj, "audio-rate", &s->audio_rate,
                                   OBJ_PROP_FLAG_READWRITE);
    for (unsigned i = 0; i < ARRAY_SIZE(board_adc_names); i++) {
        s->board_adc[i] = captured_adc[i];
        object_property_add_uint32_ptr(obj, board_adc_names[i], &s->board_adc[i],
                                       OBJ_PROP_FLAG_READWRITE);
    }
    object_property_add_uint64_ptr(obj, "r5-boot-size", &s->r5_boot_size,
                                  OBJ_PROP_FLAG_READWRITE);
}

static void gen5w_instance_finalize(Object *obj)
{
    Gen5WMachineState *s = GEN5W_MACHINE(obj);

    g_free(s->audio_path);
    g_free(s->audio_audiodev);
    g_free(s->microphone_audiodev);
    g_free(s->rear_camera_image);
    g_free(s->rear_camera_device);
}

static const TypeInfo gen5w_type = {
    .name = TYPE_GEN5W_MACHINE,
    .parent = TYPE_MACHINE,
    .instance_size = sizeof(Gen5WMachineState),
    .class_init = gen5w_class_init,
    .instance_init = gen5w_instance_init,
    .instance_finalize = gen5w_instance_finalize,
};

static void gen5w_register_types(void)
{
    type_register_static(&gen5w_type);
}
type_init(gen5w_register_types)
