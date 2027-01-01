/* SPDX-License-Identifier: GPL-2.0-or-later */
/* GPA22 cable to the external MICOM, with a standalone BSP test mode. */
#include "qemu/osdep.h"
#include "chardev/char-fe.h"
#include "hw/sysbus.h"
#include "hw/qdev-properties.h"
#include "hw/qdev-properties-system.h"
#include "qapi/error.h"
#include "qemu/error-report.h"
#include "qemu/timer.h"
#include "migration/vmstate.h"
#include "hw/char/pl011.h"
#include "gen5w-micom.h"
#include "gen5w-micom-protocol.h"
#include "gen5w-micom-replies.h"

#define TYPE_GEN5W_MICOM "gen5w-tcc803x-micom-bsp-test"
#define GEN5W_MICOM_TX_MAX 512
#define GEN5W_MICOM_VEHICLE_PERIOD_NS 1000000000LL
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WMicom, GEN5W_MICOM)
struct Gen5WMicom {
    SysBusDevice parent_obj;
    char *uart_id;
    CharBackend request_chr;
    QEMUTimer *timer;
    QEMUTimer *uart_timer;
    QEMUTimer *vehicle_timer;
    uint8_t uart_tx[GEN5W_MICOM_TX_MAX];
    uint32_t uart_tx_size;
    uint32_t uart_tx_position;
    bool uart_tx_startup;
    uint32_t position;
    uint8_t vehicle_code;
    uint8_t country_code;
    uint8_t engine_type;
    bool request;
    bool vehicle_peer;
    bool vehicle_awake;
    bool vehicle_pending;
    bool pending_nav;
    bool pending_welcome;
    uint8_t battery_soc;
    uint16_t range_km;
    int8_t ambient_c;
    int8_t driver_temp_c;
    int8_t passenger_temp_c;
    Gen5WMicomWelcomeParser welcome_parser;
    Gen5WMicomFrameParser frame_parser;
    uint8_t startup_position;
};
/* Identity: BSP test vehicle 0x80, CAN, modem present, EV (observed 0xbd/0xe8 values).
 * Country/modem/fuel bytes follow vendor mobis_getdata_micom.c LOCAL_TEST
 * layout (buff[4]=country index, buff[5]=oem/modem/engine bits); last byte
 * is the NMEA XOR checksum over the first seven. */
static const uint8_t reply[] = { 'b', 's', 'p', 0x80, 0x06, 0x48, 0x80, 0x2F };
static void micom_tick(void *opaque)
{
    Gen5WMicom *s = opaque;
    if (!s->request || s->position >= sizeof(reply)) { return; }
    Chardev *chr = qemu_chr_find(s->uart_id);
    if (chr && qemu_chr_be_can_write(chr)) {
        uint8_t byte = reply[s->position];
        uint8_t engine_bits = (s->engine_type & 7) << 3;

        if (s->position == 3) { byte = s->vehicle_code; }
        if (s->position == 4) { byte = s->country_code; }
        if (s->position == 5) { byte = (byte & ~0x38) | engine_bits; }
        if (s->position == 7) {
            byte ^= reply[3] ^ s->vehicle_code ^ reply[4] ^ s->country_code ^
                    0x08 ^ engine_bits;
        }
        qemu_chr_be_write(chr, &byte, 1);
        s->position++;
    }
    if (s->position < sizeof(reply)) {
        timer_mod(s->timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 87000);
    }
}
static void micom_send_level(Gen5WMicom *s, bool level)
{
    const uint8_t wire = level;

    if (qemu_chr_fe_write_all(&s->request_chr, &wire, 1) != 1) {
        error_report("MICOM: could not forward GPA22 level %d", level);
    }
}

static void micom_request(void *opaque, int line, int level)
{
    Gen5WMicom *s = opaque;
    if (qemu_chr_fe_get_driver(&s->request_chr)) {
        if (s->request != !!level) {
            micom_send_level(s, level);
        }
        s->request = !!level;
        return;
    }

    if (level && !s->request) {
        s->position = 0;
        timer_mod(s->timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 87000);
    } else if (!level) {
        timer_del(s->timer);
    }
    s->request = !!level;
}

static uint8_t micom_datc_celsius_raw(int8_t temp_c)
{
    int raw = ((int)temp_c - 14) * 2;

    if (raw < 0) {
        raw = 0;
    }
    if (raw > 0xfd) {
        raw = 0xfd;
    }
    return (uint8_t)raw;
}

static bool micom_vehicle_enabled(Gen5WMicom *s)
{
    return s->vehicle_peer && !qemu_chr_fe_get_driver(&s->request_chr);
}

static bool micom_uart_idle(Gen5WMicom *s)
{
    return !timer_pending(s->timer) && !s->uart_tx_size;
}

static size_t micom_append_frame_to(uint8_t *out, size_t used, size_t out_size,
                                   uint8_t snd, uint8_t rcv,
                                   uint8_t func_h, uint8_t func_l,
                                   const uint8_t *payload, size_t payload_size)
{
    size_t wrote = gen5w_micom_build_frame(out + used, out_size - used, snd, rcv,
                                           0x01, func_h, func_l, payload,
                                           payload_size);

    return wrote ? used + wrote : 0;
}

/* micomd injects keys for rcv 0x84; SYS/DATC listeners are 0x8A/0xC2. */
static size_t micom_append_frame(uint8_t *out, size_t used, size_t out_size,
                                 uint8_t func_h, uint8_t func_l,
                                 const uint8_t *payload, size_t payload_size)
{
    return micom_append_frame_to(out, used, out_size, 0x40, 0x8a,
                                 func_h, func_l, payload, payload_size);
}

static size_t micom_append_datc_frame(uint8_t *out, size_t used, size_t out_size,
                                     uint8_t func_h, uint8_t func_l,
                                     const uint8_t *payload, size_t payload_size)
{
    return micom_append_frame_to(out, used, out_size, 0x40, 0xc2,
                                 func_h, func_l, payload, payload_size);
}

static size_t micom_append_hev_frame(uint8_t *out, size_t used, size_t out_size,
                                    uint8_t func_h, uint8_t func_l,
                                    const uint8_t *payload, size_t payload_size)
{
    size_t wrote = gen5w_micom_build_hev_frame(out + used, out_size - used,
                                              func_h, func_l, payload,
                                              payload_size);

    return wrote ? used + wrote : 0;
}

static size_t micom_build_vehicle_snapshot(Gen5WMicom *s, uint8_t *out, size_t out_size)
{
    uint8_t payload[8];
    size_t used = 0;
    size_t home_range_size;

    used = micom_append_frame(out, used, out_size, 0x81, 0x0f, NULL, 0);
    payload[0] = 1;
    used = used ? micom_append_frame(out, used, out_size, 0x81, 0x0a, payload, 1) : 0;
    used = used ? micom_append_frame(out, used, out_size, 0x81, 0x36, payload, 1) : 0;
    used = used ? micom_append_frame(out, used, out_size, 0x81, 0x35, payload, 1) : 0;
    /* HEVService also consumes IGN1/IGN3, and only from receiver 0x88. */
    used = used ? micom_append_hev_frame(out, used, out_size, 0x81, 0x36, payload, 1) : 0;
    used = used ? micom_append_hev_frame(out, used, out_size, 0x81, 0x35, payload, 1) : 0;
    payload[0] = 1;
    payload[1] = 1;
    used = used ? micom_append_frame(out, used, out_size, 0x81, 0x08, payload, 2) : 0;
    payload[0] = 0;
    used = used ? micom_append_frame(out, used, out_size, 0x81, 0x26, payload, 1) : 0;
    payload[0] = 0;
    payload[1] = 0;
    used = used ? micom_append_frame(out, used, out_size, 0x81, 0x31, payload, 2) : 0;
    payload[0] = 1;
    used = used ? micom_append_frame(out, used, out_size, 0x81, 0x29, payload, 1) : 0;
    payload[0] = 0;
    used = used ? micom_append_frame(out, used, out_size, 0x81, 0x03, payload, 1) : 0;
    used = used ? micom_append_frame(out, used, out_size, 0x81, 0x2f, payload, 1) : 0;
    used = used ? micom_append_frame(out, used, out_size, 0x81, 0x0d, payload, 1) : 0;
    memset(payload, 0, sizeof(payload));
    payload[0] = 1;
    payload[1] = s->battery_soc;
    used = used ? micom_append_frame(out, used, out_size, 0x81, 0x9b, payload, 8) : 0;
    payload[0] = s->battery_soc;
    used = used ? micom_append_frame(out, used, out_size, 0xc4, 0x14, payload, 1) : 0;
    used = used ? micom_append_frame(out, used, out_size, 0xc4, 0x3a, payload, 1) : 0;
    payload[0] = 0x18;
    payload[1] = 0;
    payload[2] = s->battery_soc;
    used = used ? micom_append_hev_frame(out, used, out_size, 0x8c, 0x02, payload, 3) : 0;
    /* CLU_EVDTEDISP / CR_CLU_TOTALDTEDISP: bytesToInt(data, 1, 2) -> ELECTRIC_DTE / TOTAL_DTE. */
    payload[0] = 0x00;
    payload[1] = (uint8_t)(s->range_km >> 8);
    payload[2] = (uint8_t)s->range_km;
    used = used ? micom_append_hev_frame(out, used, out_size, 0x8c, 0x02, payload, 3) : 0;
    payload[0] = 0x02;
    used = used ? micom_append_hev_frame(out, used, out_size, 0x8c, 0x02, payload, 3) : 0;
    if (!used) {
        return 0;
    }
    home_range_size = gen5w_micom_build_ev_home_range_frame(out + used,
                                                           out_size - used,
                                                           s->range_km);
    if (!home_range_size) {
        return 0;
    }
    used += home_range_size;
    payload[0] = 0x2b;
    payload[1] = 0;
    payload[2] = 1;
    used = used ? micom_append_hev_frame(out, used, out_size, 0x8c, 0x02, payload, 3) : 0;
    payload[0] = 0x2c;
    used = used ? micom_append_hev_frame(out, used, out_size, 0x8c, 0x02, payload, 3) : 0;
    payload[0] = 0x3a;
    payload[2] = 1;
    used = used ? micom_append_hev_frame(out, used, out_size, 0x8c, 0x02, payload, 3) : 0;
    payload[0] = (uint8_t)s->ambient_c;
    used = used ? micom_append_frame(out, used, out_size, 0x81, 0x2b, payload, 1) : 0;
    payload[0] = 2;
    used = used ? micom_append_frame(out, used, out_size, 0x81, 0x3a, payload, 1) : 0;
    payload[0] = micom_datc_celsius_raw(s->ambient_c);
    used = used ? micom_append_datc_frame(out, used, out_size, 0xc3, 0x03, payload, 1) : 0;
    payload[0] = micom_datc_celsius_raw(s->driver_temp_c);
    used = used ? micom_append_datc_frame(out, used, out_size, 0xc3, 0x05, payload, 1) : 0;
    payload[0] = micom_datc_celsius_raw(s->passenger_temp_c);
    used = used ? micom_append_datc_frame(out, used, out_size, 0xc3, 0x09, payload, 1) : 0;
    payload[0] = 1;
    used = used ? micom_append_datc_frame(out, used, out_size, 0xc3, 0x0e, payload, 1) : 0;
    return used;
}

static void micom_reset(DeviceState *dev)
{
    Gen5WMicom *s = GEN5W_MICOM(dev);
    timer_del(s->timer);
    timer_del(s->uart_timer);
    timer_del(s->vehicle_timer);
    s->uart_tx_size = 0;
    s->uart_tx_position = 0;
    s->uart_tx_startup = false;
    s->position = 0;
    s->startup_position = 0;
    s->vehicle_awake = false;
    s->vehicle_pending = false;
    s->pending_nav = false;
    s->pending_welcome = false;
    gen5w_micom_welcome_parser_reset(&s->welcome_parser);
    gen5w_micom_frame_parser_reset(&s->frame_parser);
    micom_request(s, 0, 0);
}
static int micom_post_load(void *opaque, int version_id)
{
    Gen5WMicom *s = opaque;

    if (qemu_chr_fe_get_driver(&s->request_chr)) {
        timer_del(s->timer);
        micom_send_level(s, s->request);
    }
    return 0;
}
static const VMStateDescription micom_vmstate = {
    .name = TYPE_GEN5W_MICOM, .version_id = 4, .minimum_version_id = 4,
    .post_load = micom_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32(position, Gen5WMicom), VMSTATE_BOOL(request, Gen5WMicom),
        VMSTATE_TIMER_PTR(timer, Gen5WMicom),
        VMSTATE_UINT8_ARRAY_V(welcome_parser.data, Gen5WMicom,
                              GEN5W_MICOM_WELCOME_REQUEST_SIZE, 2),
        VMSTATE_UINT32_V(welcome_parser.position, Gen5WMicom, 2),
        VMSTATE_UINT8_V(startup_position, Gen5WMicom, 3),
        VMSTATE_TIMER_PTR_V(uart_timer, Gen5WMicom, 3),
        VMSTATE_UINT32_V(uart_tx_size, Gen5WMicom, 3),
        VMSTATE_UINT32_V(uart_tx_position, Gen5WMicom, 3),
        VMSTATE_BOOL_V(uart_tx_startup, Gen5WMicom, 3),
        VMSTATE_UINT8_ARRAY(uart_tx, Gen5WMicom, GEN5W_MICOM_TX_MAX),
        VMSTATE_TIMER_PTR_V(vehicle_timer, Gen5WMicom, 4),
        VMSTATE_BOOL_V(vehicle_awake, Gen5WMicom, 4),
        VMSTATE_BOOL_V(vehicle_pending, Gen5WMicom, 4),
        VMSTATE_BOOL_V(pending_nav, Gen5WMicom, 4),
        VMSTATE_BOOL_V(pending_welcome, Gen5WMicom, 4),
        VMSTATE_UINT8_V(battery_soc, Gen5WMicom, 4),
        VMSTATE_UINT16_V(range_km, Gen5WMicom, 4),
        VMSTATE_INT8_V(ambient_c, Gen5WMicom, 4),
        VMSTATE_INT8_V(driver_temp_c, Gen5WMicom, 4),
        VMSTATE_INT8_V(passenger_temp_c, Gen5WMicom, 4),
        VMSTATE_UINT8_ARRAY_V(frame_parser.data, Gen5WMicom,
                              GEN5W_MICOM_FRAME_MAX, 4),
        VMSTATE_UINT32_V(frame_parser.position, Gen5WMicom, 4),
        VMSTATE_UINT32_V(frame_parser.expected, Gen5WMicom, 4),
        VMSTATE_END_OF_LIST()
    },
};
Chardev *gen5w_micom_uart(DeviceState *dev, Chardev *backend)
{
    Gen5WMicom *s = GEN5W_MICOM(dev);

    if (!backend) {
        backend = qemu_chr_new("gen5w-micom-bsp-test", "null", NULL);
    }
    /* Use the same backend for the BSP reply and runtime UART traffic. */
    s->uart_id = g_strdup(backend->label);
    return backend;
}

static void micom_uart_tick(void *opaque);
static void micom_start_welcome(Gen5WMicom *s, Error **errp);

static void micom_queue_vehicle(Gen5WMicom *s)
{
    uint8_t snapshot[GEN5W_MICOM_TX_MAX];
    size_t size;

    if (!s->vehicle_awake || !micom_vehicle_enabled(s)) {
        return;
    }
    if (!micom_uart_idle(s)) {
        s->vehicle_pending = true;
        return;
    }
    size = micom_build_vehicle_snapshot(s, snapshot, sizeof(snapshot));
    if (!size) {
        error_report("MICOM: vehicle snapshot exceeded the UART queue");
        return;
    }
    memcpy(s->uart_tx, snapshot, size);
    s->uart_tx_size = size;
    s->uart_tx_position = 0;
    s->uart_tx_startup = false;
    s->vehicle_pending = false;
    timer_mod(s->uart_timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 87000);
}

static void micom_vehicle_tick(void *opaque)
{
    Gen5WMicom *s = opaque;

    micom_queue_vehicle(s);
    if (s->vehicle_awake && micom_vehicle_enabled(s)) {
        timer_mod(s->vehicle_timer,
                  qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                  GEN5W_MICOM_VEHICLE_PERIOD_NS);
    }
}

static void micom_start_vehicle(Gen5WMicom *s)
{
    if (!micom_vehicle_enabled(s)) {
        return;
    }
    s->vehicle_awake = true;
    micom_queue_vehicle(s);
    timer_mod(s->vehicle_timer,
              qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
              GEN5W_MICOM_VEHICLE_PERIOD_NS);
}

static void micom_uart_tick(void *opaque)
{
    Gen5WMicom *s = opaque;
    Chardev *chr = qemu_chr_find(s->uart_id);

    if (chr && qemu_chr_be_can_write(chr) &&
        s->uart_tx_position < s->uart_tx_size) {
        qemu_chr_be_write(chr, s->uart_tx + s->uart_tx_position, 1);
        s->uart_tx_position++;
    }
    if (s->uart_tx_position < s->uart_tx_size) {
        timer_mod(s->uart_timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 87000);
    } else {
        bool startup = s->uart_tx_startup;

        s->uart_tx_size = 0;
        s->uart_tx_position = 0;
        if (startup) {
            info_report("MICOM: lightweight peer answered Android 0x0101");
            micom_start_vehicle(s);
        }
        s->uart_tx_startup = false;
        if (s->pending_nav) {
            Error *err = NULL;

            s->pending_nav = false;
            gen5w_micom_tap_nav(DEVICE(s), &err);
            if (err) {
                error_reportf_err(err, "MICOM: deferred NAV tap failed: ");
            }
        } else if (s->pending_welcome) {
            Error *err = NULL;

            s->pending_welcome = false;
            micom_start_welcome(s, &err);
            if (err) {
                error_reportf_err(err, "MICOM: deferred Welcome start failed: ");
            }
        } else if (s->vehicle_pending) {
            micom_queue_vehicle(s);
        }
    }
}

static void micom_send(Gen5WMicom *s, const uint8_t *data, size_t size,
                       bool startup, Error **errp)
{
    Chardev *chr = qemu_chr_find(s->uart_id);

    if (!chr || timer_pending(s->timer) || s->uart_tx_size ||
        size > sizeof(s->uart_tx)) {
        error_setg(errp, "UART2 is not ready for the virtual MICOM reply");
        return;
    }
    if (qemu_chr_be_can_write(chr) >= size) {
        qemu_chr_be_write(chr, data, size);
        if (startup) {
            info_report("MICOM: lightweight peer answered Android 0x0101");
            micom_start_vehicle(s);
        }
        return;
    }
    memcpy(s->uart_tx, data, size);
    s->uart_tx_size = size;
    s->uart_tx_position = 0;
    s->uart_tx_startup = startup;
    timer_mod(s->uart_timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 87000);
}

static void micom_start_welcome(Gen5WMicom *s, Error **errp)
{
    /* Virtual cluster start request, addressed to the HU's Welcome service. */
    static const uint8_t request[] = {
        0xff, 0x4d, 0xc3, 0x00, 0xcd, 0x01, 0x00, 0x02, 0x01, 0xbe,
    };

    if (s->vehicle_awake && s->uart_tx_size) {
        s->pending_welcome = true;
        return;
    }
    micom_send(s, request, sizeof(request), false, errp);
}

void gen5w_micom_start_welcome(DeviceState *dev, Error **errp)
{
    micom_start_welcome(GEN5W_MICOM(dev), errp);
}

void gen5w_micom_tap_nav(DeviceState *dev, Error **errp)
{
    Gen5WMicom *s = GEN5W_MICOM(dev);
    /* One queue entry keeps a busy UART from accepting down without up. */
    static const uint8_t tap[] = {
        0xff, 0x40, 0x84, 0x01, 0x87, 0x01, 0x00, 0x03, 0x00, 0x15, 0xaa,
        0xff, 0x40, 0x84, 0x01, 0x87, 0x01, 0x00, 0x03, 0x00, 0x05, 0xba,
    };

    if (qemu_chr_fe_get_driver(&s->request_chr)) {
        error_setg(errp, "tap-nav is unavailable with an external MICOM companion");
        return;
    }
    if (s->vehicle_awake && (s->uart_tx_size || s->pending_nav)) {
        s->pending_nav = true;
        return;
    }
    micom_send(s, tap, sizeof(tap), false, errp);
}

static void micom_reply_battery(Gen5WMicom *s)
{
    uint8_t frame[17];
    uint8_t payload[8] = { 1, s->battery_soc, 0, 0, 0, 0, 0, 0 };
    size_t size = gen5w_micom_build_frame(frame, sizeof(frame), 0x40, 0x8a, 0x01,
                                          0x81, 0x9b, payload, sizeof(payload));
    Error *err = NULL;

    if (!size) {
        return;
    }
    micom_send(s, frame, size, false, &err);
    if (err) {
        s->vehicle_pending = true;
        error_free(err);
    }
}

static void micom_handle_frame(Gen5WMicom *s, const uint8_t *frame)
{
    if (frame[4] == 0x01 && frame[5] == 0x9b) {
        micom_reply_battery(s);
    }
}

static void micom_uart_tx(void *opaque, uint8_t byte)
{
    Gen5WMicom *s = opaque;

    if (!qemu_chr_fe_get_driver(&s->request_chr) &&
        gen5w_micom_startup_parser_push(&s->startup_position, byte)) {
        Error *err = NULL;

        micom_send(s, gen5w_micom_android_startup_reply,
                   sizeof(gen5w_micom_android_startup_reply), true, &err);
        if (err) {
            error_reportf_err(err, "MICOM: Android startup reply failed: ");
        }
    }
    if (gen5w_micom_welcome_parser_push(&s->welcome_parser, byte)) {
        Error *err = NULL;

        micom_start_welcome(s, &err);
        if (err) {
            error_reportf_err(err, "MICOM: automatic Welcome start failed: ");
        } else {
            info_report("MICOM: Android 0x01fb triggered virtual cluster Welcome start");
        }
    }
    if (micom_vehicle_enabled(s) &&
        gen5w_micom_frame_parser_push(&s->frame_parser, byte)) {
        micom_handle_frame(s, s->frame_parser.data);
    }
}

void gen5w_micom_watch_uart(DeviceState *dev, DeviceState *uart)
{
    pl011_set_tx_handler(uart, micom_uart_tx, GEN5W_MICOM(dev));
}

static bool micom_require_vehicle_peer(Gen5WMicom *s, Error **errp)
{
    if (qemu_chr_fe_get_driver(&s->request_chr)) {
        error_setg(errp, "vehicle controls are unavailable with an external MICOM companion");
        return false;
    }
    if (!s->vehicle_peer) {
        error_setg(errp, "vehicle controls require -global " TYPE_GEN5W_MICOM
                   ".vehicle-peer=on");
        return false;
    }
    return true;
}

static void micom_refresh_vehicle(Gen5WMicom *s)
{
    if (s->vehicle_awake) {
        micom_queue_vehicle(s);
    }
}

void gen5w_micom_set_battery_soc(DeviceState *dev, uint8_t soc, Error **errp)
{
    Gen5WMicom *s = GEN5W_MICOM(dev);

    if (!micom_require_vehicle_peer(s, errp)) {
        return;
    }
    if (soc < 5 || soc > 100 || soc % 5) {
        error_setg(errp, "battery-soc must be 5..100 in steps of 5");
        return;
    }
    s->battery_soc = soc;
    micom_refresh_vehicle(s);
}

void gen5w_micom_set_range_km(DeviceState *dev, uint16_t range_km, Error **errp)
{
    Gen5WMicom *s = GEN5W_MICOM(dev);

    if (!micom_require_vehicle_peer(s, errp)) {
        return;
    }
    if (range_km > 999) {
        error_setg(errp, "ev-range-km must be between 0 and 999");
        return;
    }
    s->range_km = range_km;
    micom_refresh_vehicle(s);
}

static void micom_set_temp(Gen5WMicom *s, int8_t *slot, int8_t temp_c, Error **errp)
{
    if (!micom_require_vehicle_peer(s, errp)) {
        return;
    }
    if (temp_c < 14 || temp_c > 32) {
        error_setg(errp, "climate temperature must be between 14 and 32 C");
        return;
    }
    *slot = temp_c;
    micom_refresh_vehicle(s);
}

void gen5w_micom_set_ambient_c(DeviceState *dev, int8_t temp_c, Error **errp)
{
    micom_set_temp(GEN5W_MICOM(dev), &GEN5W_MICOM(dev)->ambient_c, temp_c, errp);
}

void gen5w_micom_set_driver_temp_c(DeviceState *dev, int8_t temp_c, Error **errp)
{
    micom_set_temp(GEN5W_MICOM(dev), &GEN5W_MICOM(dev)->driver_temp_c, temp_c, errp);
}

void gen5w_micom_set_passenger_temp_c(DeviceState *dev, int8_t temp_c, Error **errp)
{
    micom_set_temp(GEN5W_MICOM(dev), &GEN5W_MICOM(dev)->passenger_temp_c, temp_c, errp);
}

uint8_t gen5w_micom_battery_soc(DeviceState *dev)
{
    return GEN5W_MICOM(dev)->battery_soc;
}

uint16_t gen5w_micom_range_km(DeviceState *dev)
{
    return GEN5W_MICOM(dev)->range_km;
}

int8_t gen5w_micom_ambient_c(DeviceState *dev)
{
    return GEN5W_MICOM(dev)->ambient_c;
}

int8_t gen5w_micom_driver_temp_c(DeviceState *dev)
{
    return GEN5W_MICOM(dev)->driver_temp_c;
}

int8_t gen5w_micom_passenger_temp_c(DeviceState *dev)
{
    return GEN5W_MICOM(dev)->passenger_temp_c;
}

static void micom_init(Object *obj)
{
    Gen5WMicom *s = GEN5W_MICOM(obj);
    s->timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, micom_tick, s);
    s->uart_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, micom_uart_tick, s);
    s->vehicle_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, micom_vehicle_tick, s);
    s->battery_soc = 80;
    s->range_km = 320;
    s->ambient_c = 22;
    s->driver_temp_c = 22;
    s->passenger_temp_c = 22;
    qdev_init_gpio_in(DEVICE(obj), micom_request, 1);
}
static void micom_finalize(Object *obj)
{
    Gen5WMicom *s = GEN5W_MICOM(obj);
    g_free(s->uart_id);
    timer_free(s->timer);
    timer_free(s->uart_timer);
    timer_free(s->vehicle_timer);
}
/* Captured board cmdline identifies 0xbd. The remaining reply fields retain
 * the explicit BSP test profile; this does not emulate runtime MICOM firmware.
 * vehicle-code=128 preserves the original vendor LOCAL_TEST identity. */
static const Property micom_properties[] = {
    DEFINE_PROP_CHR("gpio-chardev", Gen5WMicom, request_chr),
    DEFINE_PROP_UINT8("vehicle-code", Gen5WMicom, vehicle_code, 0xbd),
    DEFINE_PROP_UINT8("country-code", Gen5WMicom, country_code, 0x06),
    DEFINE_PROP_UINT8("engine-type", Gen5WMicom, engine_type, 1),
    DEFINE_PROP_BOOL("vehicle-peer", Gen5WMicom, vehicle_peer, false),
};
static void micom_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, micom_reset);
    dc->vmsd = &micom_vmstate;
    device_class_set_props(dc, micom_properties);
}
static const TypeInfo micom_type = {
    .name = TYPE_GEN5W_MICOM, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WMicom), .instance_init = micom_init,
    .instance_finalize = micom_finalize, .class_init = micom_class_init,
};
static void micom_register(void) { type_register_static(&micom_type); }
type_init(micom_register)
