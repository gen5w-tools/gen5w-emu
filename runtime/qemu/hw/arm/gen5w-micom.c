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
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WMicom, GEN5W_MICOM)
struct Gen5WMicom {
    SysBusDevice parent_obj;
    char *uart_id;
    CharBackend request_chr;
    QEMUTimer *timer;
    QEMUTimer *uart_timer;
    uint8_t uart_tx[sizeof(gen5w_micom_android_startup_reply)];
    uint32_t uart_tx_size;
    uint32_t uart_tx_position;
    bool uart_tx_startup;
    uint32_t position;
    uint8_t vehicle_code;
    uint8_t country_code;
    uint8_t engine_type;
    bool request;
    bool notify_reset;
    bool cold_started; /* Local to this connection, never migrated. */
    Gen5WMicomWelcomeParser welcome_parser;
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
/* Keep reset ordered with GPA22 levels on the same AP request stream. */
enum { MICOM_AP_RESET = 2 };

static void micom_send_event(Gen5WMicom *s, uint8_t wire)
{
    if (qemu_chr_fe_write_all(&s->request_chr, &wire, 1) != 1) {
        error_report("MICOM: could not forward AP event %u", wire);
    }
}

static void micom_request(void *opaque, int line, int level)
{
    Gen5WMicom *s = opaque;
    if (qemu_chr_fe_get_driver(&s->request_chr)) {
        if (s->request != !!level) {
            micom_send_event(s, !!level);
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
static void micom_reset(Object *obj, ResetType type)
{
    Gen5WMicom *s = GEN5W_MICOM(obj);

    timer_del(s->timer);
    timer_del(s->uart_timer);
    s->uart_tx_size = 0;
    s->uart_tx_position = 0;
    s->uart_tx_startup = false;
    s->position = 0;
    s->startup_position = 0;
    gen5w_micom_welcome_parser_reset(&s->welcome_parser);
    micom_request(s, 0, 0);

    /* The companion is already fresh on power-up. A snapshot load only
     * replays the saved pin level in micom_post_load(). */
    if (type == RESET_TYPE_COLD && qemu_chr_fe_get_driver(&s->request_chr)) {
        if (s->cold_started && s->notify_reset) {
            micom_send_event(s, MICOM_AP_RESET);
        }
        s->cold_started = true;
    }
}
static int micom_post_load(void *opaque, int version_id)
{
    Gen5WMicom *s = opaque;

    if (qemu_chr_fe_get_driver(&s->request_chr)) {
        timer_del(s->timer);
        micom_send_event(s, s->request);
    }
    return 0;
}
static const VMStateDescription micom_vmstate = {
    .name = TYPE_GEN5W_MICOM, .version_id = 3, .minimum_version_id = 1,
    .post_load = micom_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32(position, Gen5WMicom), VMSTATE_BOOL(request, Gen5WMicom),
        VMSTATE_TIMER_PTR(timer, Gen5WMicom),
        VMSTATE_UINT8_ARRAY_V(welcome_parser.data, Gen5WMicom,
                              GEN5W_MICOM_WELCOME_REQUEST_SIZE, 2),
        VMSTATE_UINT32_V(welcome_parser.position, Gen5WMicom, 2),
        VMSTATE_UINT8_V(startup_position, Gen5WMicom, 3),
        VMSTATE_TIMER_PTR_V(uart_timer, Gen5WMicom, 3),
        VMSTATE_UINT8_ARRAY_V(uart_tx, Gen5WMicom,
                              sizeof(gen5w_micom_android_startup_reply), 3),
        VMSTATE_UINT32_V(uart_tx_size, Gen5WMicom, 3),
        VMSTATE_UINT32_V(uart_tx_position, Gen5WMicom, 3),
        VMSTATE_BOOL_V(uart_tx_startup, Gen5WMicom, 3),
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
        s->uart_tx_size = 0;
        s->uart_tx_position = 0;
        if (s->uart_tx_startup) {
            info_report("MICOM: lightweight peer answered Android 0x0101");
        }
        s->uart_tx_startup = false;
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

    micom_send(s, request, sizeof(request), false, errp);
}

void gen5w_micom_start_welcome(DeviceState *dev, Error **errp)
{
    micom_start_welcome(GEN5W_MICOM(dev), errp);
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
}

void gen5w_micom_watch_uart(DeviceState *dev, DeviceState *uart)
{
    pl011_set_tx_handler(uart, micom_uart_tx, GEN5W_MICOM(dev));
}

static void micom_init(Object *obj)
{
    Gen5WMicom *s = GEN5W_MICOM(obj);
    s->timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, micom_tick, s);
    s->uart_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, micom_uart_tick, s);
    qdev_init_gpio_in(DEVICE(obj), micom_request, 1);
}
static void micom_finalize(Object *obj)
{
    Gen5WMicom *s = GEN5W_MICOM(obj);
    g_free(s->uart_id);
    timer_free(s->timer);
    timer_free(s->uart_timer);
}
/* Captured board cmdline identifies 0xbd. The remaining reply fields retain
 * the explicit BSP test profile; this does not emulate runtime MICOM firmware.
 * vehicle-code=128 preserves the original vendor LOCAL_TEST identity. */
static const Property micom_properties[] = {
    DEFINE_PROP_BOOL("notify-reset", Gen5WMicom, notify_reset, true),
    DEFINE_PROP_CHR("gpio-chardev", Gen5WMicom, request_chr),
    DEFINE_PROP_UINT8("vehicle-code", Gen5WMicom, vehicle_code, 0xbd),
    DEFINE_PROP_UINT8("country-code", Gen5WMicom, country_code, 0x06),
    DEFINE_PROP_UINT8("engine-type", Gen5WMicom, engine_type, 1),
};
static void micom_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    ResettableClass *rc = RESETTABLE_CLASS(oc);

    rc->phases.hold = micom_reset;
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
