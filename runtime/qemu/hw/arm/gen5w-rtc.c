/* SPDX-License-Identifier: GPL-2.0-or-later */
/* TCC803x RTC, following the supplied tca_rtc.c BCD and halt sequencing.
 * Geometry: supplied DT, 0x16480000/0x50. QEMU's configured RTC base supplies
 * UTC by default. A guest-set time becomes an offset from that host clock.
 * The offset and control/alarm registers survive warm reset and migration,
 * matching the battery-backed RTC; the host clock continues while paused.
 * Alarm IRQ/protection behavior remains unimplemented diagnostic storage.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"
#include "qemu/log.h"
#include "qemu/module.h"
#include "system/rtc.h"

#define TYPE_GEN5W_RTC "gen5w-tcc803x-rtc"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WRTC, GEN5W_RTC)

/* Offsets pinned from the supplied tcc_rtc.c/tca_rtc.h register definitions. */
enum {
    RTC_WORDS = 20,
    RTCCON = 0x00,
    INTCON = 0x04,
    RTCALM = 0x08,
    ALMSEC = 0x0c,
    ALMMIN = 0x10,
    ALMHOUR = 0x14,
    ALMDATE = 0x18,
    ALMDAY = 0x1c,
    ALMMON = 0x20,
    ALMYEAR = 0x24,
    BCDSEC = 0x28,
    BCDMIN = 0x2c,
    BCDHOUR = 0x30,
    BCDDATE = 0x34,
    BCDDAY = 0x38,
    BCDMON = 0x3c,
    BCDYEAR = 0x40,
    RTCIM = 0x44,
    RTCPEND = 0x48,
    RTCSTR = 0x4c,
};

struct Gen5WRTC {
    SysBusDevice parent_obj;
    MemoryRegion regs;
    uint32_t words[RTC_WORDS];
    int64_t offset;
};

static bool rtc_is_time_register(hwaddr offset)
{
    return offset >= BCDSEC && offset <= BCDYEAR;
}

static uint32_t rtc_to_bcd(unsigned value)
{
    return ((value / 10) << 4) | value % 10;
}

static bool rtc_from_bcd(uint32_t value, unsigned *result)
{
    if ((value & ~0xffu) || (value & 0xf) > 9 || ((value >> 4) & 0xf) > 9) {
        return false;
    }
    *result = (value & 0xf) + 10 * ((value >> 4) & 0xf);
    return true;
}

static void rtc_update_time(Gen5WRTC *s)
{
    struct tm tm;
    unsigned year;

    qemu_get_timedate(&tm, s->offset);
    year = tm.tm_year + 1900;
    s->words[BCDSEC / 4] = rtc_to_bcd(tm.tm_sec);
    s->words[BCDMIN / 4] = rtc_to_bcd(tm.tm_min);
    s->words[BCDHOUR / 4] = rtc_to_bcd(tm.tm_hour);
    s->words[BCDDATE / 4] = rtc_to_bcd(tm.tm_mday);
    s->words[BCDDAY / 4] = rtc_to_bcd(tm.tm_wday);
    s->words[BCDMON / 4] = rtc_to_bcd(tm.tm_mon + 1);
    s->words[BCDYEAR / 4] = (rtc_to_bcd(year / 100) << 8) |
                            rtc_to_bcd(year % 100);
}

static bool rtc_decode_time(Gen5WRTC *s, struct tm *tm)
{
    unsigned second, minute, hour, date, day, month, year_high, year_low;

    if (!rtc_from_bcd(s->words[BCDSEC / 4] & 0x7f, &second) || second > 59 ||
        !rtc_from_bcd(s->words[BCDMIN / 4] & 0x7f, &minute) || minute > 59 ||
        !rtc_from_bcd(s->words[BCDHOUR / 4] & 0x3f, &hour) || hour > 23 ||
        !rtc_from_bcd(s->words[BCDDATE / 4] & 0x3f, &date) || date < 1 || date > 31 ||
        !rtc_from_bcd(s->words[BCDDAY / 4] & 7, &day) || day > 6 ||
        !rtc_from_bcd(s->words[BCDMON / 4] & 0x1f, &month) || month < 1 || month > 12 ||
        !rtc_from_bcd((s->words[BCDYEAR / 4] >> 8) & 0xff, &year_high) ||
        !rtc_from_bcd(s->words[BCDYEAR / 4] & 0xff, &year_low)) {
        return false;
    }
    *tm = (struct tm) {
        .tm_sec = second, .tm_min = minute, .tm_hour = hour,
        .tm_mday = date, .tm_wday = day, .tm_mon = month - 1,
        .tm_year = year_high * 100 + year_low - 1900,
        .tm_isdst = -1,
    };
    return true;
}

static void rtc_commit_time(Gen5WRTC *s)
{
    struct tm tm;

    if (rtc_decode_time(s, &tm)) {
        s->offset = qemu_timedate_diff(&tm);
    }
}

static bool rtc_accepts(void *opaque, hwaddr offset, unsigned size,
                        bool is_write, MemTxAttrs attrs)
{
    return size == 4 && offset % 4 == 0 && offset < RTC_WORDS * 4;
}

static uint64_t rtc_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WRTC *s = opaque;
    uint32_t value;

    if (rtc_is_time_register(offset) && !(s->words[RTCCON / 4] & 1)) {
        rtc_update_time(s);
    }
    value = s->words[offset / 4];
    qemu_log_mask(LOG_UNIMP, "gen5w-rtc: read offset=0x%02"
                  HWADDR_PRIx " value=0x%08x\n", offset, value);
    return value;
}

static void rtc_write(void *opaque, hwaddr offset, uint64_t value,
                      unsigned size)
{
    Gen5WRTC *s = opaque;
    uint32_t old = s->words[offset / 4];

    s->words[offset / 4] = value;
    /* tca_rtc_settime() writes BCDYEAR last. Commit there and when the guest
     * releases RTCCON.Halt, so partially written dates never become the base. */
    if (offset == BCDYEAR || (offset == RTCCON && (old & 1) && !(value & 1))) {
        rtc_commit_time(s);
    }
    qemu_log_mask(LOG_UNIMP, "gen5w-rtc: write offset=0x%02"
                  HWADDR_PRIx " value=0x%08" PRIx64 " stored=0x%08x\n",
                  offset, value, s->words[offset / 4]);
}

static const MemoryRegionOps rtc_ops = {
    .read = rtc_read,
    .write = rtc_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false, .accepts = rtc_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

/* No legacy reset handler: the RTC is battery-backed, so system_reset must
 * preserve its offset and registers. Fresh object state selects host time. */

static const VMStateDescription rtc_vmstate = {
    .name = TYPE_GEN5W_RTC,
    .version_id = 2,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(words, Gen5WRTC, RTC_WORDS),
        VMSTATE_INT64_V(offset, Gen5WRTC, 2),
        VMSTATE_END_OF_LIST()
    },
};

static void rtc_init(Object *obj)
{
    Gen5WRTC *s = GEN5W_RTC(obj);
    memory_region_init_io(&s->regs, obj, &rtc_ops, s,
                          "gen5w.rtc", 0x50);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
}

static void rtc_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    dc->vmsd = &rtc_vmstate;
    dc->desc = "TCC803x BCD RTC (host UTC with guest-set offset; battery-backed)";
}

static const TypeInfo rtc_type = {
    .name = TYPE_GEN5W_RTC, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WRTC), .instance_init = rtc_init,
    .class_init = rtc_class_init,
};

static void rtc_register(void)
{
    type_register_static(&rtc_type);
}
type_init(rtc_register)
