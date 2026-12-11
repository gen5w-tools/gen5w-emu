/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Simulated Trimble/u-blox HIPPO receiver on Android's GPS UART (UART3).
 * Framing and payloads follow the Lassen DR+GPS HIPPO manual used by the
 * supplied gps.tcc803x.so HAL. The HAL converts these reports to Android
 * location, NMEA and time-policy callbacks; raw NMEA input is not sufficient.
 */
#include "qemu/osdep.h"
#include <math.h>
#include "chardev/char-fe.h"
#include "hw/char/pl011.h"
#include "hw/qdev-properties.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"
#include "qapi/error.h"
#include "qemu/log.h"
#include "qemu/timer.h"
#include "gen5w-gps.h"

#define TYPE_GEN5W_GPS "gen5w-tcc803x-gps"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WGPS, GEN5W_GPS)

#define GPS_REPORT_INTERVAL_NS INT64_C(1000000000)
#define GPS_BYTE_INTERVAL_NS (INT64_C(10000000000) / 115200)
#define GPS_TX_CAPACITY 4096
#define HIPPO_RX_CAPACITY 134
#define EARTH_RADIUS_M 6371000.0
#define GPS_UTC_OFFSET 18
#define GPS_EPOCH_UNIX INT64_C(315964800)

struct Gen5WGPS {
    SysBusDevice parent_obj;
    char *uart_id;
    QEMUTimer *timer;
    uint8_t tx[GPS_TX_CAPACITY];
    uint32_t tx_size;
    uint32_t tx_position;
    uint8_t rx[HIPPO_RX_CAPACITY];
    uint32_t rx_size;
    bool rx_unstuff;
    int32_t latitude_e6;
    int32_t longitude_e6;
    int32_t initial_latitude_e6;
    int32_t initial_longitude_e6;
    int32_t altitude_cm;
    uint32_t speed_mm_s;
    uint32_t course_e3;
};

static void gps_put16(uint8_t *data, unsigned offset, uint16_t value)
{
    data[offset] = value;
    data[offset + 1] = value >> 8;
}

static void gps_put32(uint8_t *data, unsigned offset, uint32_t value)
{
    gps_put16(data, offset, value);
    gps_put16(data, offset + 2, value >> 16);
}

static void gps_queue_byte(Gen5WGPS *s, uint8_t value, bool stuff)
{
    if (stuff && value >= 0x80 && value <= 0x87) {
        g_assert(s->tx_size + 2 <= sizeof(s->tx));
        s->tx[s->tx_size++] = 0x80;
        s->tx[s->tx_size++] = value & 0x7f;
    } else {
        g_assert(s->tx_size < sizeof(s->tx));
        s->tx[s->tx_size++] = value;
    }
}

static void gps_queue_message(Gen5WGPS *s, uint8_t code, uint8_t subcode,
                              const uint8_t *data, size_t size)
{
    unsigned checksum = 0x81 + code + subcode + 0x82;

    /* Every payload/checksum byte can require stuffing. The HAL retries
     * unanswered queries, so apply backpressure rather than growing without
     * bound when it produces commands faster than the UART drains them. */
    if (s->tx_size + size * 2 + 5 > sizeof(s->tx)) {
        return;
    }
    gps_queue_byte(s, 0x81, false);
    gps_queue_byte(s, code, false);
    gps_queue_byte(s, subcode, false);
    for (size_t i = 0; i < size; i++) {
        checksum += data[i];
        gps_queue_byte(s, data[i], true);
    }
    gps_queue_byte(s, -checksum & 0xff, true);
    gps_queue_byte(s, 0x82, false);
}

static void gps_advance(Gen5WGPS *s)
{
    double latitude = s->latitude_e6 / 1000000.0;
    double longitude = s->longitude_e6 / 1000000.0;
    double course = s->course_e3 * G_PI / 180000.0;
    double angular_distance = s->speed_mm_s / 1000.0 / EARTH_RADIUS_M;

    latitude += angular_distance * cos(course) * 180.0 / G_PI;
    if (latitude > 90.0) {
        latitude = 180.0 - latitude;
    } else if (latitude < -90.0) {
        latitude = -180.0 - latitude;
    }
    double cosine = cos(latitude * G_PI / 180.0);
    if (fabs(cosine) > 0.000001) {
        longitude += angular_distance * sin(course) * 180.0 /
                     (G_PI * cosine);
    }
    longitude = fmod(longitude + 540.0, 360.0) - 180.0;
    s->latitude_e6 = llround(latitude * 1000000.0);
    s->longitude_e6 = llround(longitude * 1000000.0);
}

static void gps_time(uint32_t *tow_ms, uint16_t *week, struct tm *utc)
{
    time_t now = time(NULL);
    int64_t gps_seconds = (int64_t)now - GPS_EPOCH_UNIX + GPS_UTC_OFFSET;

    gmtime_r(&now, utc);
    *week = gps_seconds / 604800;
    *tow_ms = (gps_seconds % 604800) * 1000;
}

static void gps_queue_fix(Gen5WGPS *s)
{
    uint8_t data[44] = { 0 };
    uint32_t tow;
    uint16_t week;
    struct tm utc;
    double latitude = s->latitude_e6 / 1000000.0;
    double longitude = s->longitude_e6 / 1000000.0;

    gps_time(&tow, &week, &utc);
    gps_put32(data, 0, tow);
    data[4] = 17; /* Position Valid, full 3-D fix. */
    gps_put32(data, 6, llround(latitude * 2147483648.0 / 180.0));
    gps_put32(data, 10, llround(longitude * 2147483648.0 / 180.0));
    gps_put16(data, 14, s->altitude_cm / 100);
    gps_put16(data, 16, (s->course_e3 * 32768 / 180000) & 0xffff);
    gps_put16(data, 18, (s->speed_mm_s + 5) / 10); /* cm/s. */
    gps_put16(data, 20, 5);
    gps_put16(data, 22, 5);
    gps_put16(data, 24, 655); /* About 0.02 semicircles = 3.6 degrees. */
    gps_put16(data, 26, 10);
    gps_queue_message(s, 0x31, 0x02, data, sizeof(data));
}

static void gps_queue_fast_fix(Gen5WGPS *s)
{
    uint8_t data[46] = { 0 };
    uint32_t tow;
    uint16_t week;
    struct tm utc;
    double latitude = s->latitude_e6 / 1000000.0;
    double longitude = s->longitude_e6 / 1000000.0;

    data[0] = 0x0f; /* Position, altitude, heading and speed valid. */
    data[1] = 0; /* Fresh fix. */
    gps_time(&tow, &week, &utc);
    gps_put32(data, 2, tow);
    gps_put32(data, 7, llround(latitude * 2147483648.0 / 180.0));
    gps_put32(data, 11, llround(longitude * 2147483648.0 / 180.0));
    gps_put16(data, 15, s->altitude_cm / 100);
    gps_put16(data, 17, (s->course_e3 * 32768 / 180000) & 0xffff);
    gps_put16(data, 19, (s->speed_mm_s + 5) / 10);
    gps_queue_message(s, 0x30, 0x02, data, sizeof(data));
}

static void gps_queue_utc_summary(Gen5WGPS *s)
{
    uint8_t data[18] = { 0 };
    uint32_t tow;
    uint16_t week;
    struct tm utc;

    gps_time(&tow, &week, &utc);
    gps_put16(data, 0, utc.tm_year + 1900);
    data[2] = utc.tm_mon + 1;
    data[3] = utc.tm_mday;
    data[4] = utc.tm_hour;
    data[5] = utc.tm_min;
    data[6] = utc.tm_sec;
    data[7] = GPS_UTC_OFFSET;
    gps_put16(data, 8, 461); /* PDOP 1.8. */
    gps_put16(data, 10, 230); /* HDOP 0.9. */
    gps_put16(data, 12, 384); /* VDOP 1.5. */
    data[14] = 255;
    data[15] = 0x30; /* Fixing, GPS time < 1 ms. */
    data[16] = 0x82; /* Almanac complete, anywhere search. */
    data[17] = 8;
    gps_queue_message(s, 0x32, 0x01, data, sizeof(data));
}

static void gps_queue_utc(Gen5WGPS *s)
{
    uint8_t data[15] = { 0 };
    uint32_t tow;
    uint16_t week;
    struct tm utc;

    gps_time(&tow, &week, &utc);
    data[0] = 0x30; /* GPS time < 1 ms. */
    gps_put32(data, 1, tow);
    gps_put16(data, 5, week);
    data[7] = GPS_UTC_OFFSET;
    gps_put16(data, 8, utc.tm_year + 1900);
    data[10] = utc.tm_mon + 1;
    data[11] = utc.tm_mday;
    data[12] = utc.tm_hour;
    data[13] = utc.tm_min;
    data[14] = utc.tm_sec;
    gps_queue_message(s, 0x32, 0x03, data, sizeof(data));
}

static void gps_queue_channel(Gen5WGPS *s, unsigned channel)
{
    static const uint8_t prns[] = { 4, 5, 9, 12, 24, 25, 29, 31 };
    uint8_t data[7] = { 0 };

    if (channel >= ARRAY_SIZE(prns)) {
        return;
    }
    data[0] = channel;
    data[1] = prns[channel];
    data[2] = 0x35; /* Visible, tracked/tracking, meets SNR mask. */
    data[3] = 200 + channel * 4; /* 40-42.8 dB-Hz. */
    data[4] = (channel * 45) & 0xff; /* Azimuth in 2-degree units. */
    data[5] = 35 + channel * 3;
    data[6] = 0x0f; /* Current almanac and verified ephemeris. */
    gps_queue_message(s, 0x33, 0x01, data, sizeof(data));
}

static void gps_queue_version(Gen5WGPS *s)
{
    uint8_t data[7] = { 5, 17, 0, 1, 1, 0, 0 };

    gps_put16(data, 5, 2020);
    gps_queue_message(s, 0x11, 0x01, data, sizeof(data));
}

static void gps_queue_protocol(Gen5WGPS *s)
{
    uint8_t data[5] = { 0 };

    data[0] = 0; /* Automatic rate. */
    gps_put32(data, 1, 0x11d); /* GGA, VTG, GSV, GSA and RMC. */
    gps_queue_message(s, 0x22, 0x02, data, sizeof(data));
}

static void gps_queue_ack(Gen5WGPS *s, uint8_t subcode, uint8_t code,
                          uint8_t report_subcode, uint8_t status)
{
    uint8_t data[] = { code, report_subcode, status };

    gps_queue_message(s, 0x10, subcode, data, sizeof(data));
}

static void gps_queue_constellation(Gen5WGPS *s)
{
    uint8_t data[96] = { 0 };

    data[12] = 1; /* Configuration version length. */
    gps_put32(data, 20, 1);
    gps_put32(data, 57, 1); /* GPS tracking, usage and configuration masks. */
    gps_put32(data, 61, 1);
    gps_put32(data, 65, 1);
    gps_queue_message(s, 0x70, 0x50, data, sizeof(data));
}

static void gps_queue_output_control(Gen5WGPS *s)
{
    uint8_t data[128] = { 0 };

    gps_put32(data, 20, 0x11d);
    gps_queue_message(s, 0x70, 0x51, data, sizeof(data));
}

static void gps_queue_dr_rate(Gen5WGPS *s)
{
    uint8_t data[4] = { 0 };

    gps_queue_message(s, 0x21, 0x01, data, sizeof(data));
}

static void gps_handle_command(Gen5WGPS *s)
{
    uint8_t command = s->rx[1];
    uint8_t code = s->rx[2];
    uint8_t subcode = s->rx[3];

    qemu_log_mask(LOG_GUEST_ERROR,
                  "gen5w-gps: host packet command=0x%02x code=0x%02x subcode=0x%02x length=%u\n",
                  command, code, subcode, s->rx_size);
    if (command == 0x01) {
        gps_queue_ack(s, 0x01, code, subcode, 0);
        return;
    }
    if (command != 0x02) {
        return;
    }
    if (code == 0x11 && subcode == 0x01) {
        gps_queue_version(s);
    } else if (code == 0x22 && subcode == 0x02) {
        gps_queue_protocol(s);
    } else if (code == 0x30 && subcode == 0x02) {
        gps_queue_fast_fix(s);
    } else if (code == 0x31 && (subcode == 0x01 || subcode == 0x02)) {
        gps_queue_fix(s);
    } else if (code == 0x32 && subcode == 0x01) {
        gps_queue_utc_summary(s);
    } else if (code == 0x32 && subcode == 0x03) {
        gps_queue_utc(s);
    } else if (code == 0x33 && subcode == 0x01) {
        if (s->rx_size > 4 && s->rx[4] != 0xff) {
            gps_queue_channel(s, s->rx[4]);
        } else {
            for (unsigned i = 0; i < 8; i++) {
                gps_queue_channel(s, i);
            }
        }
    } else if (code == 0x70 && subcode == 0x50) {
        gps_queue_constellation(s);
    } else if (code == 0x70 && subcode == 0x51) {
        gps_queue_output_control(s);
    } else if (code == 0x21 && subcode == 0x01) {
        gps_queue_dr_rate(s);
    } else {
        gps_queue_ack(s, 0x02, code, subcode, 3);
    }
}

static void gps_uart_tx(void *opaque, uint8_t byte)
{
    Gen5WGPS *s = opaque;

    if (byte == 0x81) {
        s->rx[0] = byte;
        s->rx_size = 1;
        s->rx_unstuff = false;
        return;
    }
    if (!s->rx_size) {
        return;
    }
    if (byte == 0x80) {
        s->rx_unstuff = true;
        return;
    }
    bool unstuffed = s->rx_unstuff;
    if (unstuffed) {
        byte |= 0x80;
        s->rx_unstuff = false;
    }
    if (s->rx_size >= sizeof(s->rx)) {
        s->rx_size = 0;
        return;
    }
    s->rx[s->rx_size++] = byte;
    if (unstuffed || byte != 0x82) {
        return;
    }
    unsigned checksum = 0;
    for (unsigned i = 0; i < s->rx_size; i++) {
        checksum += s->rx[i];
    }
    if (!(checksum & 0xff) && s->rx_size >= 6) {
        gps_handle_command(s);
        timer_mod(s->timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                  GPS_BYTE_INTERVAL_NS);
    }
    s->rx_size = 0;
}

static void gps_report(Gen5WGPS *s)
{
    s->tx_size = 0;
    s->tx_position = 0;
    gps_queue_fast_fix(s);
    gps_queue_fix(s);
    gps_queue_utc_summary(s);
    gps_queue_utc(s);
    for (unsigned i = 0; i < 8; i++) {
        gps_queue_channel(s, i);
    }
    gps_advance(s);
}

static void gps_tick(void *opaque)
{
    Gen5WGPS *s = opaque;
    Chardev *chr = qemu_chr_find(s->uart_id);

    if (!chr) {
        return;
    }
    if (!s->tx_size) {
        gps_report(s);
    }
    if (s->tx_position < s->tx_size && qemu_chr_be_can_write(chr)) {
        qemu_chr_be_write(chr, s->tx + s->tx_position, 1);
        s->tx_position++;
    }
    if (s->tx_position == s->tx_size) {
        s->tx_size = 0;
        s->tx_position = 0;
        timer_mod(s->timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                  GPS_REPORT_INTERVAL_NS);
    } else {
        timer_mod(s->timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                  GPS_BYTE_INTERVAL_NS);
    }
}

static void gps_reset(DeviceState *dev)
{
    Gen5WGPS *s = GEN5W_GPS(dev);

    s->latitude_e6 = s->initial_latitude_e6;
    s->longitude_e6 = s->initial_longitude_e6;
    s->tx_size = 0;
    s->tx_position = 0;
    s->rx_size = 0;
    s->rx_unstuff = false;
    timer_del(s->timer);
    if (s->uart_id) {
        timer_mod(s->timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                  GPS_REPORT_INTERVAL_NS);
    }
}

static int gps_post_load(void *opaque, int version_id)
{
    Gen5WGPS *s = opaque;

    if (!s->uart_id || s->tx_size > sizeof(s->tx) ||
        s->tx_position > s->tx_size || s->rx_size > sizeof(s->rx)) {
        return -1;
    }
    return 0;
}

static const VMStateDescription gps_vmstate = {
    .name = TYPE_GEN5W_GPS,
    .version_id = 2,
    .minimum_version_id = 2,
    .post_load = gps_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_TIMER_PTR(timer, Gen5WGPS),
        VMSTATE_UINT8_ARRAY(tx, Gen5WGPS, GPS_TX_CAPACITY),
        VMSTATE_UINT32(tx_size, Gen5WGPS),
        VMSTATE_UINT32(tx_position, Gen5WGPS),
        VMSTATE_UINT8_ARRAY(rx, Gen5WGPS, HIPPO_RX_CAPACITY),
        VMSTATE_UINT32(rx_size, Gen5WGPS),
        VMSTATE_BOOL(rx_unstuff, Gen5WGPS),
        VMSTATE_INT32(latitude_e6, Gen5WGPS),
        VMSTATE_INT32(longitude_e6, Gen5WGPS),
        VMSTATE_INT32(altitude_cm, Gen5WGPS),
        VMSTATE_UINT32(speed_mm_s, Gen5WGPS),
        VMSTATE_UINT32(course_e3, Gen5WGPS),
        VMSTATE_END_OF_LIST()
    },
};

DeviceState *gen5w_gps_create(double latitude, double longitude,
                              double altitude, double speed_kmh,
                              double course)
{
    DeviceState *dev = qdev_new(TYPE_GEN5W_GPS);
    Gen5WGPS *s = GEN5W_GPS(dev);

    s->latitude_e6 = llround(latitude * 1000000.0);
    s->longitude_e6 = llround(longitude * 1000000.0);
    s->initial_latitude_e6 = s->latitude_e6;
    s->initial_longitude_e6 = s->longitude_e6;
    s->altitude_cm = llround(altitude * 100.0);
    s->speed_mm_s = llround(speed_kmh * 1000000.0 / 3600.0);
    s->course_e3 = llround(course * 1000.0);
    sysbus_realize_and_unref(SYS_BUS_DEVICE(dev), &error_fatal);
    return dev;
}

Chardev *gen5w_gps_uart(DeviceState *dev, Chardev *backend)
{
    Gen5WGPS *s = GEN5W_GPS(dev);

    if (!backend) {
        backend = qemu_chr_new("gen5w-gps", "null", NULL);
    }
    s->uart_id = g_strdup(backend->label);
    timer_mod(s->timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
              GPS_REPORT_INTERVAL_NS);
    return backend;
}

void gen5w_gps_watch_uart(DeviceState *dev, DeviceState *uart)
{
    pl011_set_tx_handler(uart, gps_uart_tx, GEN5W_GPS(dev));
}

static void gps_init(Object *obj)
{
    Gen5WGPS *s = GEN5W_GPS(obj);

    s->timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, gps_tick, s);
}

static void gps_finalize(Object *obj)
{
    Gen5WGPS *s = GEN5W_GPS(obj);

    g_free(s->uart_id);
    timer_free(s->timer);
}

static void gps_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);

    device_class_set_legacy_reset(dc, gps_reset);
    dc->vmsd = &gps_vmstate;
}

static const TypeInfo gps_type = {
    .name = TYPE_GEN5W_GPS,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WGPS),
    .instance_init = gps_init,
    .instance_finalize = gps_finalize,
    .class_init = gps_class_init,
};

static void gps_register(void)
{
    type_register_static(&gps_type);
}
type_init(gps_register)
