/* SPDX-License-Identifier: GPL-2.0-or-later */
/* GPIO/pinctrl: DT parent windows plus GPSD2 and GPMA banks, RW storage only.
 * Initial/reset zero profile is unmeasured. No IRQ outputs exist.
 * DATA reads return storage even with INPUT_BUFFER_ENABLE set; real silicon
 * would reflect external input levels. Optional C25 input overrides that bit
 * when configured as input; output mode exposes its stored DATA latch.
 * DATA_OR/BIC are independent storage,
 * not aliases. Physical post-boot captures are comparison references only. */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "hw/irq.h"
#include "hw/qdev-properties.h"
#include "migration/vmstate.h"
#include "qom/object.h"
#include "qemu/log.h"

/* Pinned pinctrl-tcc803x.c: GPIO DATA=0, OE=4, OR=8, BIC=c,
 * DRIVE=14, PULL_EN=1c, PULL_SEL=20, INPUT_EN=24, TYPE=28, SLEW=2c,
 * FUNC=30 (+4 per eight pins). Port base = gpio_base + DT child reg[0].
 * PMGPIO INPUT_EN=c, PULL_EN=10, PULL_SEL=14, DRIVE=18.
 * Offsets above are hex; all aperture words have identical storage behavior. */
#define TYPE_GEN5W_GPIO "gen5w-tcc803x-gpio"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WGPIO, GEN5W_GPIO)

struct Gen5WGPIO {
    SysBusDevice parent_obj;
    uint32_t gpc25_input; /* 0=storage only, 1=external low, 2=external high */
    bool display_strap; /* stock devboard panel straps: GPB24+GPB16 high */
    qemu_irq micom_request;
    MemoryRegion gpio_regs;
    MemoryRegion pmgpio_regs;
    MemoryRegion gpsd2_regs;
    MemoryRegion gpma_regs;
    MemoryRegion gph_regs;
    MemoryRegion gpk_regs;
    MemoryRegion uart_config_regs;
    /* OSS-derived DT/LK/PM UART mux storage; zero reset unmeasured policy. */
    uint32_t uart_config_words[4];
    MemoryRegion micom_pmu_regs;
    /* Sibling-inferred PMU word only; effect unknown. Not the external
     * Gen5W MICOM (STM SPC560B60L7); no external chip is modeled.
     * Zero reset is an unmeasured diagnostic storage policy. */
    uint32_t micom_pmu_words[1];
    uint32_t gpio_words[0x300 / 4];
    uint32_t pmgpio_words[0x100 / 4];
    /* Driver GPSD2=0x600, next bank GPH=0x640; DT <0x600 0 10>
     * gives offset/pin-base/pin-count, not a byte size. */
    uint32_t gpsd2_words[0x40 / 4];
    /* GPH=0x640, DT GPK=0x680, GPMA=0x6c0: 0x40 bank stride.
     * GPMA has 30 pins; FUNC0..3 occupy +0x30..0x3c. */
    uint32_t gpma_words[0x40 / 4];
    uint32_t gph_words[0x40 / 4];
    uint32_t gpk_words[0x40 / 4];
};

static uint64_t micom_pmu_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WGPIO *s = opaque;
    uint32_t value = s->micom_pmu_words[offset / 4];
    qemu_log_mask(LOG_UNIMP, "gen5w-micom-pmu: read addr=0x%08"
                  HWADDR_PRIx " sibling-inferred/effect-unknown value=0x%08x\n", 0x1b93615c + offset, value);
    return value;
}

static void micom_pmu_write(void *opaque, hwaddr offset, uint64_t value,
                         unsigned size)
{
    Gen5WGPIO *s = opaque;
    s->micom_pmu_words[offset / 4] = value;
    qemu_log_mask(LOG_UNIMP, "gen5w-micom-pmu: write addr=0x%08"
                  HWADDR_PRIx " sibling-inferred/effect-unknown value=0x%08x\n", 0x1b93615c + offset,
                  (uint32_t)value);
}

static bool micom_pmu_accepts(void *opaque, hwaddr offset, unsigned size,
                           bool is_write, MemTxAttrs attrs)
{
    return size == 4 && !(offset & 3);
}

static const MemoryRegionOps micom_pmu_ops = {
    .read = micom_pmu_read,
    .write = micom_pmu_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 8,
               .unaligned = false, .accepts = micom_pmu_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4,
              .unaligned = true },
};

static uint64_t uart_config_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WGPIO *s = opaque;
    uint32_t value = s->uart_config_words[offset / 4];
    qemu_log_mask(LOG_UNIMP, "gen5w-uart-config: read addr=0x%08"
                  HWADDR_PRIx " OSS-derived/storage-only value=0x%08x\n", 0x16684000 + offset, value);
    return value;
}

static void uart_config_write(void *opaque, hwaddr offset, uint64_t value,
                         unsigned size)
{
    Gen5WGPIO *s = opaque;
    s->uart_config_words[offset / 4] = value;
    qemu_log_mask(LOG_UNIMP, "gen5w-uart-config: write addr=0x%08"
                  HWADDR_PRIx " OSS-derived/storage-only value=0x%08x\n", 0x16684000 + offset,
                  (uint32_t)value);
}

static bool uart_config_accepts(void *opaque, hwaddr offset, unsigned size,
                           bool is_write, MemTxAttrs attrs)
{
    return size == 4 && !(offset & 3);
}

static const MemoryRegionOps uart_config_ops = {
    .read = uart_config_read,
    .write = uart_config_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 8,
               .unaligned = false, .accepts = uart_config_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4,
              .unaligned = true },
};

static uint64_t gpsd2_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WGPIO *s = opaque;
    uint32_t value = s->gpsd2_words[offset / 4];
    qemu_log_mask(LOG_UNIMP, "gen5w-gpsd2: read addr=0x%08"
                  HWADDR_PRIx " value=0x%08x\n", 0x14200600 + offset, value);
    return value;
}

static void gpsd2_write(void *opaque, hwaddr offset, uint64_t value,
                         unsigned size)
{
    Gen5WGPIO *s = opaque;
    s->gpsd2_words[offset / 4] = value;
    qemu_log_mask(LOG_UNIMP, "gen5w-gpsd2: write addr=0x%08"
                  HWADDR_PRIx " value=0x%08x\n", 0x14200600 + offset,
                  (uint32_t)value);
}

static bool gpsd2_accepts(void *opaque, hwaddr offset, unsigned size,
                           bool is_write, MemTxAttrs attrs)
{
    return size == 4 && !(offset & 3);
}

static const MemoryRegionOps gpsd2_ops = {
    .read = gpsd2_read,
    .write = gpsd2_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 8,
               .unaligned = false, .accepts = gpsd2_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4,
              .unaligned = true },
};

static uint64_t gpma_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WGPIO *s = opaque;
    uint32_t value = s->gpma_words[offset / 4];
    qemu_log_mask(LOG_UNIMP, "gen5w-gpma: read addr=0x%08"
                  HWADDR_PRIx " value=0x%08x\n", 0x142006c0 + offset, value);
    return value;
}

static void gpma_write(void *opaque, hwaddr offset, uint64_t value,
                         unsigned size)
{
    Gen5WGPIO *s = opaque;
    s->gpma_words[offset / 4] = value;
    qemu_log_mask(LOG_UNIMP, "gen5w-gpma: write addr=0x%08"
                  HWADDR_PRIx " value=0x%08x\n", 0x142006c0 + offset,
                  (uint32_t)value);
}

static bool gpma_accepts(void *opaque, hwaddr offset, unsigned size,
                           bool is_write, MemTxAttrs attrs)
{
    return size == 4 && !(offset & 3);
}

static const MemoryRegionOps gpma_ops = {
    .read = gpma_read,
    .write = gpma_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 8,
               .unaligned = false, .accepts = gpma_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4,
              .unaligned = true },
};

static uint64_t gph_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WGPIO *s = opaque;
    uint32_t value = s->gph_words[offset / 4];
    qemu_log_mask(LOG_UNIMP, "gen5w-gph: read addr=0x%08"
                  HWADDR_PRIx " value=0x%08x\n", 0x14200640 + offset, value);
    return value;
}

static void gph_write(void *opaque, hwaddr offset, uint64_t value,
                         unsigned size)
{
    Gen5WGPIO *s = opaque;
    s->gph_words[offset / 4] = value;
    qemu_log_mask(LOG_UNIMP, "gen5w-gph: write addr=0x%08"
                  HWADDR_PRIx " value=0x%08x\n", 0x14200640 + offset,
                  (uint32_t)value);
}

static bool gph_accepts(void *opaque, hwaddr offset, unsigned size,
                           bool is_write, MemTxAttrs attrs)
{
    return size == 4 && !(offset & 3);
}

static const MemoryRegionOps gph_ops = {
    .read = gph_read,
    .write = gph_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 8,
               .unaligned = false, .accepts = gph_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4,
              .unaligned = true },
};

static uint64_t gpk_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WGPIO *s = opaque;
    uint32_t value = s->gpk_words[offset / 4];
    qemu_log_mask(LOG_UNIMP, "gen5w-gpk: read addr=0x%08"
                  HWADDR_PRIx " value=0x%08x\n", 0x14200680 + offset, value);
    return value;
}

static void gpk_write(void *opaque, hwaddr offset, uint64_t value,
                         unsigned size)
{
    Gen5WGPIO *s = opaque;
    s->gpk_words[offset / 4] = value;
    qemu_log_mask(LOG_UNIMP, "gen5w-gpk: write addr=0x%08"
                  HWADDR_PRIx " value=0x%08x\n", 0x14200680 + offset,
                  (uint32_t)value);
}

static bool gpk_accepts(void *opaque, hwaddr offset, unsigned size,
                           bool is_write, MemTxAttrs attrs)
{
    return size == 4 && !(offset & 3);
}

static const MemoryRegionOps gpk_ops = {
    .read = gpk_read,
    .write = gpk_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 8,
               .unaligned = false, .accepts = gpk_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4,
              .unaligned = true },
};

static uint64_t gpio_read(void *opaque, hwaddr offset, unsigned size)
{
    uint32_t *words = opaque;
    return words[offset / 4];
}

static void gpio_write(void *opaque, hwaddr offset, uint64_t value,
                       unsigned size)
{
    uint32_t *words = opaque;
    words[offset / 4] = value;
}

static const MemoryRegionOps gpio_ops = {
    .read = gpio_read,
    .write = gpio_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static bool main_gpio_try_read_u32(void *opaque, hwaddr offset, uint32_t *value)
{
    Gen5WGPIO *s = opaque;
    const uint32_t pin = 1U << 25;
    *value = qatomic_read(&s->gpio_words[offset / 4]);
    if (offset == 0x80 && s->gpc25_input &&
        !(qatomic_read(&s->gpio_words[0x84 / 4]) & pin)) {
        *value = (*value & ~pin) | (s->gpc25_input == 2 ? pin : 0);
    }
    if (offset == 0x40 && s->display_strap &&
        (*value & (1u << 11)) &&
        !(qatomic_read(&s->gpio_words[0x44 / 4]) & (1u << 13))) {
        *value |= 1u << 13;
    }
    return true;
}

static uint64_t main_gpio_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WGPIO *s = opaque;
    uint32_t value;
    main_gpio_try_read_u32(s, offset, &value);
    return value;
}

static void main_gpio_write(void *opaque, hwaddr offset, uint64_t value,
                            unsigned size)
{
    Gen5WGPIO *s = opaque;
    qatomic_set(&s->gpio_words[offset / 4], value);
    if (offset == 0 || offset == 4) {
        qemu_set_irq(s->micom_request,
                     !!(qatomic_read(&s->gpio_words[0]) &
                        qatomic_read(&s->gpio_words[1]) & (1u << 22)));
    }
}

static const MemoryRegionOps main_gpio_ops = {
    .read = main_gpio_read, .write = main_gpio_write,
    .try_read_u32 = main_gpio_try_read_u32,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void gpio_reset(DeviceState *dev)
{
    Gen5WGPIO *s = GEN5W_GPIO(dev);
    /* Unmeasured emulator profile, not a silicon reset-state claim. */
    qemu_set_irq(s->micom_request, 0);
    memset(s->uart_config_words, 0, sizeof(s->uart_config_words));
    memset(s->micom_pmu_words, 0, sizeof(s->micom_pmu_words));
    memset(s->gpio_words, 0, sizeof(s->gpio_words));
    memset(s->pmgpio_words, 0, sizeof(s->pmgpio_words));
    memset(s->gpsd2_words, 0, sizeof(s->gpsd2_words));
    memset(s->gpma_words, 0, sizeof(s->gpma_words));
    memset(s->gph_words, 0, sizeof(s->gph_words));
    memset(s->gpk_words, 0, sizeof(s->gpk_words));
    if (s->display_strap) {
        /* Stock devboard panel straps ("OEM:1 MON:0",
          * "get_oemtype:1 get_montype:0"; WIDE_PE_COMMON
         * oem=GPB16/mon=GPC14 in daudio_pinctl.c, LK oem=GPB24/mon=GPB13
         * in daudio_ver.c/target init.c; post-boot gpio-main.txt GPIOB
         * has GPB16 high, gpc-input.txt GPC14 low). GPB13 initially
         * stays low so LK takes the OD SerDes branch.
         * Without GPB24 LK skips hdmi_serdes_pre_init entirely, the
         * SerDes link is never trained, and the kernel reports
         * daudio_lcd_version_serdes info NULL. */
        s->gpio_words[0x40 / 4] |= (1u << 24) | (1u << 16);
    }
}

static int gpio_post_load(void *opaque, int version_id)
{
    Gen5WGPIO *s = opaque;
    if (version_id < 2) {
        memset(s->gpsd2_words, 0, sizeof(s->gpsd2_words));
    }
    if (version_id < 3) {
        memset(s->gpma_words, 0, sizeof(s->gpma_words));
    }
    if (version_id < 4) {
        memset(s->gph_words, 0, sizeof(s->gph_words));
        memset(s->gpk_words, 0, sizeof(s->gpk_words));
    }
    if (version_id < 5) {
        memset(s->micom_pmu_words, 0, sizeof(s->micom_pmu_words));
    }
    if (version_id < 6) {
        memset(s->uart_config_words, 0, sizeof(s->uart_config_words));
    }
    return 0;
}

static const VMStateDescription gpio_vmstate = {
    .name = TYPE_GEN5W_GPIO,
    .version_id = 6,
    .minimum_version_id = 1,
    .post_load = gpio_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(gpio_words, Gen5WGPIO, 0x300 / 4),
        VMSTATE_UINT32_ARRAY(pmgpio_words, Gen5WGPIO, 0x100 / 4),
        VMSTATE_UINT32_ARRAY_V(gpsd2_words, Gen5WGPIO, 0x40 / 4, 2),
        VMSTATE_UINT32_ARRAY_V(gpma_words, Gen5WGPIO, 0x40 / 4, 3),
        VMSTATE_UINT32_ARRAY_V(gph_words, Gen5WGPIO, 0x40 / 4, 4),
        VMSTATE_UINT32_ARRAY_V(gpk_words, Gen5WGPIO, 0x40 / 4, 4),
        VMSTATE_UINT32_ARRAY_V(micom_pmu_words, Gen5WGPIO, 1, 5),
        VMSTATE_UINT32_ARRAY_V(uart_config_words, Gen5WGPIO, 4, 6),
        VMSTATE_END_OF_LIST()
    },
};

static void gpio_init(Object *obj)
{
    Gen5WGPIO *s = GEN5W_GPIO(obj);
    qdev_init_gpio_out_named(DEVICE(obj), &s->micom_request, "micom-request", 1);
    memory_region_init_io(&s->gpio_regs, obj, &main_gpio_ops, s,
                          "gen5w.gpio", 0x300);
    memory_region_init_io(&s->pmgpio_regs, obj, &gpio_ops, s->pmgpio_words,
                          "gen5w.pmgpio", 0x100);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->gpio_regs);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->pmgpio_regs);
    memory_region_init_io(&s->gpsd2_regs, obj, &gpsd2_ops, s,
                          "gen5w.gpsd2", 0x40);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->gpsd2_regs);
    memory_region_init_io(&s->gpma_regs, obj, &gpma_ops, s,
                          "gen5w.gpma", 0x40);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->gpma_regs);
    memory_region_init_io(&s->gph_regs, obj, &gph_ops, s,
                          "gen5w.gph", 0x40);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->gph_regs);
    memory_region_init_io(&s->gpk_regs, obj, &gpk_ops, s,
                          "gen5w.gpk", 0x40);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->gpk_regs);
    memory_region_init_io(&s->micom_pmu_regs, obj, &micom_pmu_ops, s,
                          "gen5w-micom-pmu", 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->micom_pmu_regs);
    memory_region_init_io(&s->uart_config_regs, obj, &uart_config_ops, s,
                          "gen5w-uart-config", 0x10);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->uart_config_regs);
}

static const Property gpio_properties[] = {
    DEFINE_PROP_UINT32("gpc25-input", Gen5WGPIO, gpc25_input, 0),
    DEFINE_PROP_BOOL("display-strap", Gen5WGPIO, display_strap, false),
};

static void gpio_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, gpio_reset);
    dc->vmsd = &gpio_vmstate;
    device_class_set_props(dc, gpio_properties);
    dc->desc = "TCC803x GPIO/pinctrl storage (unmeasured initial profile)";
}

static const TypeInfo gpio_type = {
    .name = TYPE_GEN5W_GPIO,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WGPIO),
    .instance_init = gpio_init,
    .class_init = gpio_class_init,
};

static void gpio_register(void)
{
    type_register_static(&gpio_type);
}
type_init(gpio_register)
