#ifndef GEN5W_CUSBREDIR_H
#define GEN5W_CUSBREDIR_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

enum {
    GEN5W_USB_SPEED_LOW = 0,
    GEN5W_USB_SPEED_FULL = 1,
    GEN5W_USB_SPEED_HIGH = 2,
    GEN5W_USB_SPEED_SUPER = 3,
    GEN5W_USB_SPEED_UNKNOWN = 255,
};

enum {
    GEN5W_USB_STATUS_SUCCESS = 0,
    GEN5W_USB_STATUS_CANCELLED = 1,
    GEN5W_USB_STATUS_INVAL = 2,
    GEN5W_USB_STATUS_IOERROR = 3,
    GEN5W_USB_STATUS_STALL = 4,
    GEN5W_USB_STATUS_TIMEOUT = 5,
    GEN5W_USB_STATUS_BABBLE = 6,
};

typedef struct {
    uint8_t bus;
    uint8_t address;
    uint8_t port;
    uint8_t speed; /* GEN5W_USB_SPEED_* */
    uint16_t vendor_id;
    uint16_t product_id;
    uint16_t bcd_device;
    uint8_t device_class;
    char manufacturer[128];
    char product[128];
    char serial[128];
} gen5w_usb_device_info;

int gen5w_usb_list_devices(gen5w_usb_device_info **out_list, int *out_count,
                           char *err_buf, size_t err_len);
void gen5w_usb_free_device_list(gen5w_usb_device_info *list);

enum {
    GEN5W_USBREDIR_EVENT_CONNECTED = 1,
    GEN5W_USBREDIR_EVENT_DEVICE_LOST = 2,
    GEN5W_USBREDIR_EVENT_ERROR = 3,
    GEN5W_USBREDIR_EVENT_LOG = 4,
};

typedef struct gen5w_usbredir_server gen5w_usbredir_server;
typedef void (*gen5w_usbredir_event_cb)(void *ctx, int event, const char *message);

gen5w_usbredir_server *gen5w_usbredir_server_start(
    const char *socket_path,
    uint8_t bus, uint8_t address,
    uint16_t vendor_id, uint16_t product_id,
    gen5w_usbredir_event_cb cb, void *cb_ctx,
    char *err_buf, size_t err_len);

void gen5w_usbredir_server_stop(gen5w_usbredir_server *srv);

/* Generic usbredirparser bridge for non-libusb host backends (e.g. macOS AccessoryAccess). */
typedef struct gen5w_usbredir_aa gen5w_usbredir_aa;

typedef struct {
    void (*on_reset)(void *ctx);
    void (*on_set_configuration)(void *ctx, uint64_t id, uint8_t configuration);
    void (*on_get_configuration)(void *ctx, uint64_t id);
    void (*on_set_alt_setting)(void *ctx, uint64_t id, uint8_t interface, uint8_t alt);
    void (*on_get_alt_setting)(void *ctx, uint64_t id, uint8_t interface);
    void (*on_start_interrupt_receiving)(void *ctx, uint64_t id, uint8_t endpoint);
    void (*on_stop_interrupt_receiving)(void *ctx, uint64_t id, uint8_t endpoint);
    void (*on_control_packet)(void *ctx, uint64_t id, uint8_t endpoint,
                              uint8_t request, uint8_t requesttype, uint8_t status,
                              uint16_t value, uint16_t index, uint16_t length,
                              const uint8_t *data, int data_len);
    void (*on_bulk_packet)(void *ctx, uint64_t id, uint8_t endpoint,
                           uint8_t status, uint32_t length,
                           const uint8_t *data, int data_len);
    void (*on_interrupt_packet)(void *ctx, uint64_t id, uint8_t endpoint,
                                uint8_t status, uint16_t length,
                                const uint8_t *data, int data_len);
    void (*on_wake)(void *ctx);
} gen5w_usbredir_aa_callbacks;

gen5w_usbredir_aa *gen5w_usbredir_aa_create(int client_fd,
                                            const gen5w_usbredir_aa_callbacks *cbs,
                                            void *ctx);
void gen5w_usbredir_aa_destroy(gen5w_usbredir_aa *aa);
int gen5w_usbredir_aa_hello_received(gen5w_usbredir_aa *aa);
int gen5w_usbredir_aa_do_read(gen5w_usbredir_aa *aa);
int gen5w_usbredir_aa_do_write(gen5w_usbredir_aa *aa);
int gen5w_usbredir_aa_has_data_to_write(gen5w_usbredir_aa *aa);

void gen5w_usbredir_aa_send_connect(gen5w_usbredir_aa *aa, uint8_t speed,
                                    const uint8_t *dev_desc, int dev_len,
                                    const uint8_t *cfg_desc, int cfg_len);
void gen5w_usbredir_aa_send_configuration_status(gen5w_usbredir_aa *aa, uint64_t id,
                                                 uint8_t status, uint8_t configuration);
void gen5w_usbredir_aa_send_alt_setting_status(gen5w_usbredir_aa *aa, uint64_t id,
                                               uint8_t status, uint8_t interface, uint8_t alt);
void gen5w_usbredir_aa_send_interrupt_receiving_status(gen5w_usbredir_aa *aa, uint64_t id,
                                                       uint8_t status, uint8_t endpoint);
void gen5w_usbredir_aa_send_control_packet(gen5w_usbredir_aa *aa, uint64_t id,
                                           uint8_t endpoint, uint8_t request, uint8_t requesttype,
                                           uint8_t status, uint16_t value, uint16_t index,
                                           uint16_t length, const uint8_t *data, int data_len);
void gen5w_usbredir_aa_send_bulk_packet(gen5w_usbredir_aa *aa, uint64_t id,
                                        uint8_t endpoint, uint8_t status, uint32_t length,
                                        const uint8_t *data, int data_len);
void gen5w_usbredir_aa_send_interrupt_packet(gen5w_usbredir_aa *aa, uint64_t id,
                                             uint8_t endpoint, uint8_t status, uint16_t length,
                                             const uint8_t *data, int data_len);

#ifdef __cplusplus
}
#endif

#endif
