#include "CUSBRedir.h"

#include <libusb.h>
#include <usbredirparser.h>
#include <usbredirhost.h>
#include <usbredirproto.h>

#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

static void set_err(char *buf, size_t len, const char *msg) {
    if (buf && len > 0) {
        snprintf(buf, len, "%s", msg ? msg : "");
    }
}

static uint8_t map_libusb_speed(int speed) {
    switch (speed) {
    case LIBUSB_SPEED_LOW:   return usb_redir_speed_low;
    case LIBUSB_SPEED_FULL:  return usb_redir_speed_full;
    case LIBUSB_SPEED_HIGH:  return usb_redir_speed_high;
    case LIBUSB_SPEED_SUPER:
    case LIBUSB_SPEED_SUPER_PLUS:
        return usb_redir_speed_super;
    default:
        return usb_redir_speed_unknown;
    }
}

static void read_usb_string(libusb_device_handle *handle, uint8_t idx, char *dst, size_t dst_len) {
    dst[0] = '\0';
    if (!handle || idx == 0) {
        return;
    }
    unsigned char buf[128];
    int rc = libusb_get_string_descriptor_ascii(handle, idx, buf, (int)sizeof(buf) - 1);
    if (rc > 0) {
        buf[rc] = '\0';
        snprintf(dst, dst_len, "%s", (const char *)buf);
    }
}

int gen5w_usb_list_devices(gen5w_usb_device_info **out_list, int *out_count,
                           char *err_buf, size_t err_len) {
    if (!out_list || !out_count) {
        set_err(err_buf, err_len, "Invalid output arguments");
        return -1;
    }
    *out_list = NULL;
    *out_count = 0;

    libusb_context *ctx = NULL;
    int rc = libusb_init(&ctx);
    if (rc != 0) {
        if (err_buf && err_len > 0) {
            snprintf(err_buf, err_len, "libusb_init failed: %s", libusb_strerror(rc));
        }
        return -1;
    }

    libusb_device **devs = NULL;
    ssize_t cnt = libusb_get_device_list(ctx, &devs);
    if (cnt < 0) {
        if (err_buf && err_len > 0) {
            snprintf(err_buf, err_len, "libusb_get_device_list failed: %s", libusb_strerror((int)cnt));
        }
        libusb_exit(ctx);
        return -1;
    }

    gen5w_usb_device_info *list = calloc((size_t)(cnt > 0 ? cnt : 1), sizeof(gen5w_usb_device_info));
    if (!list) {
        libusb_free_device_list(devs, 1);
        libusb_exit(ctx);
        set_err(err_buf, err_len, "Out of memory");
        return -1;
    }

    int out = 0;
    for (ssize_t i = 0; i < cnt; i++) {
        struct libusb_device_descriptor desc;
        if (libusb_get_device_descriptor(devs[i], &desc) != 0) {
            continue;
        }
        /* Skip hubs: redirecting a hub is pointless and claiming one
         * always fails. (This subsumes the old root-hub-only skip.) */
        if (desc.bDeviceClass == LIBUSB_CLASS_HUB) {
            continue;
        }
        /* Skip anything exporting a mass-storage interface. On macOS the
         * system mass-storage driver owns those interfaces exclusively, so
         * libusb can never claim them (Access denied). Storage goes through
         * the AccessoryAccess host-device path on developer-signed builds,
         * never through this direct list. Listing them here only teases
         * entries that are guaranteed to fail. */
        /* Skip boot keyboards/mice for the same reason: macOS owns your
         * input devices and will not release the keyboard/mouse you are
         * using. Other HID devices stay listed; they may still fail, but
         * the error text below is tailored for them. */
        {
            struct libusb_config_descriptor *cfg = NULL;
            if (libusb_get_active_config_descriptor(devs[i], &cfg) != 0) {
                libusb_get_config_descriptor(devs[i], 0, &cfg);
            }
            int skip = 0;
            if (cfg) {
                for (int j = 0; j < cfg->bNumInterfaces && !skip; j++) {
                    for (int k = 0; k < cfg->interface[j].num_altsetting; k++) {
                        const struct libusb_interface_descriptor *alt = &cfg->interface[j].altsetting[k];
                        if (alt->bInterfaceClass == LIBUSB_CLASS_MASS_STORAGE) {
                            skip = 1;
                            break;
                        }
                        if (alt->bInterfaceClass == LIBUSB_CLASS_HID &&
                            alt->bInterfaceSubClass == 1 &&
                            (alt->bInterfaceProtocol == 1 || alt->bInterfaceProtocol == 2)) {
                            skip = 1;
                            break;
                        }
                    }
                }
                libusb_free_config_descriptor(cfg);
            }
            if (skip) {
                continue;
            }
        }
        gen5w_usb_device_info *info = &list[out];
        info->bus = libusb_get_bus_number(devs[i]);
        info->address = libusb_get_device_address(devs[i]);
        info->port = libusb_get_port_number(devs[i]);
        info->speed = map_libusb_speed(libusb_get_device_speed(devs[i]));
        info->vendor_id = desc.idVendor;
        info->product_id = desc.idProduct;
        info->bcd_device = desc.bcdDevice;
        info->device_class = desc.bDeviceClass;

        libusb_device_handle *handle = NULL;
        if (libusb_open(devs[i], &handle) == 0 && handle != NULL) {
            read_usb_string(handle, desc.iManufacturer, info->manufacturer, sizeof(info->manufacturer));
            read_usb_string(handle, desc.iProduct, info->product, sizeof(info->product));
            read_usb_string(handle, desc.iSerialNumber, info->serial, sizeof(info->serial));
            libusb_close(handle);
        }
        out++;
    }

    libusb_free_device_list(devs, 1);
    libusb_exit(ctx);
    *out_list = list;
    *out_count = out;
    return 0;
}

void gen5w_usb_free_device_list(gen5w_usb_device_info *list) {
    free(list);
}

struct gen5w_usbredir_server {
    libusb_context *usb_ctx;
    libusb_device_handle *usb_handle;
    struct usbredirhost *host;
    int listen_fd;
    int client_fd;
    int wake_pipe[2];
    pthread_t thread;
    int thread_started;
    gen5w_usbredir_event_cb cb;
    void *cb_ctx;
    uint8_t target_bus;
    uint8_t target_address;
    uint16_t target_vid;
    uint16_t target_pid;
};

static void wake_server(gen5w_usbredir_server *srv) {
    char b = 1;
    ssize_t unused = write(srv->wake_pipe[1], &b, 1);
    (void)unused;
}

static void srv_log(void *priv, int level, const char *msg) {
    gen5w_usbredir_server *srv = (gen5w_usbredir_server *)priv;
    if (srv->cb && level <= usbredirparser_info) {
        srv->cb(srv->cb_ctx, GEN5W_USBREDIR_EVENT_LOG, msg);
    }
}

static int srv_read_guest(void *priv, uint8_t *data, int count) {
    gen5w_usbredir_server *srv = (gen5w_usbredir_server *)priv;
    ssize_t r = read(srv->client_fd, data, (size_t)count);
    if (r < 0) {
        if (errno == EAGAIN || errno == EWOULDBLOCK) {
            return 0;
        }
        return -1;
    }
    if (r == 0) {
        return -1; /* EOF */
    }
    return (int)r;
}

static int srv_write_guest(void *priv, uint8_t *data, int count) {
    gen5w_usbredir_server *srv = (gen5w_usbredir_server *)priv;
    ssize_t r = write(srv->client_fd, data, (size_t)count);
    if (r < 0) {
        if (errno == EAGAIN || errno == EWOULDBLOCK) {
            return 0;
        }
        return -1;
    }
    return (int)r;
}

static void srv_flush_writes(void *priv) {
    gen5w_usbredir_server *srv = (gen5w_usbredir_server *)priv;
    wake_server(srv);
}

static void *srv_alloc_lock(void) {
    pthread_mutex_t *m = malloc(sizeof(pthread_mutex_t));
    if (m) {
        pthread_mutex_init(m, NULL);
    }
    return m;
}

static void srv_lock(void *lock) {
    pthread_mutex_lock((pthread_mutex_t *)lock);
}

static void srv_unlock(void *lock) {
    pthread_mutex_unlock((pthread_mutex_t *)lock);
}

static void srv_free_lock(void *lock) {
    if (lock) {
        pthread_mutex_destroy((pthread_mutex_t *)lock);
        free(lock);
    }
}

static int set_nonblock(int fd) {
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags < 0) return -1;
    return fcntl(fd, F_SETFL, flags | O_NONBLOCK);
}

/* usbredirhost_open_full returns NULL with no reason. Re-probe the device
 * with a fresh libusb context to tell the user whether it vanished after
 * the macOS consent popup, is claimed by a system driver, or failed to open. */
static void diagnose_open_failure(uint8_t bus, uint8_t address,
                                   uint16_t vid, uint16_t pid,
                                   char *out, size_t out_len) {
    libusb_context *ctx = NULL;
    int rc = libusb_init(&ctx);
    if (rc != 0) {
        snprintf(out, out_len, "libusb_init failed: %s", libusb_strerror(rc));
        return;
    }
    libusb_device **devs = NULL;
    ssize_t cnt = libusb_get_device_list(ctx, &devs);
    if (cnt < 0) {
        snprintf(out, out_len, "libusb_get_device_list failed: %s", libusb_strerror((int)cnt));
        libusb_exit(ctx);
        return;
    }
    libusb_device *target = NULL;
    for (ssize_t i = 0; i < cnt; i++) {
        struct libusb_device_descriptor desc;
        if (libusb_get_device_descriptor(devs[i], &desc) != 0) continue;
        if (bus != 0 || address != 0) {
            if (libusb_get_bus_number(devs[i]) == bus &&
                libusb_get_device_address(devs[i]) == address) {
                target = devs[i];
                break;
            }
        } else if (desc.idVendor == vid && desc.idProduct == pid) {
            target = devs[i];
            break;
        }
    }
    if (!target) {
        snprintf(out, out_len,
                 "device %04x:%04x no longer at bus %u addr %u; it re-enumerated after the consent popup. "
                 "Choose Refresh Host USB Devices and retry the new entry.",
                 vid, pid, bus, address);
        libusb_free_device_list(devs, 1);
        libusb_exit(ctx);
        return;
    }
    uint8_t cur_bus = libusb_get_bus_number(target);
    uint8_t cur_addr = libusb_get_device_address(target);
    libusb_device_handle *h = NULL;
    rc = libusb_open(target, &h);
    if (rc != 0 || !h) {
        snprintf(out, out_len,
                 "libusb_open bus %u addr %u (%04x:%04x) failed: %s. "
                 "If macOS showed a consent popup, allow it then Refresh and retry. "
                 "Otherwise the device is held by a system driver or another app.",
                 cur_bus, cur_addr, vid, pid, libusb_strerror(rc));
        libusb_free_device_list(devs, 1);
        libusb_exit(ctx);
        return;
    }
    libusb_set_auto_detach_kernel_driver(h, 1);
    struct libusb_device_descriptor desc;
    if (libusb_get_device_descriptor(target, &desc) != 0) {
        snprintf(out, out_len, "cannot read device descriptor for %04x:%04x; device may have been unplugged.",
                 vid, pid);
        libusb_close(h);
        libusb_free_device_list(devs, 1);
        libusb_exit(ctx);
        return;
    }
    struct libusb_config_descriptor *cfg = NULL;
    if (libusb_get_active_config_descriptor(target, &cfg) != 0) {
        /* Fall back to the first configuration when none is active yet. */
        if (libusb_get_config_descriptor(target, 0, &cfg) != 0) {
            snprintf(out, out_len,
                     "cannot read configuration for %04x:%04x (class %u). "
                     "The system driver may still hold it; unmount/eject it in macOS and retry.",
                     vid, pid, desc.bDeviceClass);
            libusb_close(h);
            libusb_free_device_list(devs, 1);
            libusb_exit(ctx);
            return;
        }
    }
    char claim_err[256] = "";
    int fail_if = -1;
    for (int i = 0; i < cfg->bNumInterfaces; i++) {
        int ifnum = cfg->interface[i].altsetting[0].bInterfaceNumber;
        rc = libusb_claim_interface(h, ifnum);
        if (rc != 0) {
            snprintf(claim_err, sizeof(claim_err),
                     "interface %d: %s", ifnum, libusb_strerror(rc));
            fail_if = ifnum;
            break;
        }
        libusb_release_interface(h, ifnum);
    }
    /* Look up the failing interface's class so the advice fits the device:
     * telling someone to unmount their keyboard is nonsense. */
    uint8_t fail_class = 0, fail_sub = 0, fail_proto = 0;
    if (fail_if >= 0) {
        for (int i = 0; i < cfg->bNumInterfaces; i++) {
            for (int a = 0; a < cfg->interface[i].num_altsetting; a++) {
                const struct libusb_interface_descriptor *alt = &cfg->interface[i].altsetting[a];
                if (alt->bInterfaceNumber == fail_if) {
                    fail_class = alt->bInterfaceClass;
                    fail_sub = alt->bInterfaceSubClass;
                    fail_proto = alt->bInterfaceProtocol;
                    break;
                }
            }
        }
    }
    uint8_t nif = cfg->bNumInterfaces;
    libusb_free_config_descriptor(cfg);
    libusb_close(h);
    libusb_free_device_list(devs, 1);
    libusb_exit(ctx);
    if (claim_err[0]) {
        if (fail_class == LIBUSB_CLASS_HID && fail_sub == 1 &&
            (fail_proto == 1 || fail_proto == 2)) {
            snprintf(out, out_len,
                     "cannot claim %04x:%04x bus %u addr %u (%s): it is your Mac's %s, "
                     "and macOS will not release the input you are using. "
                     "Passing your own keyboard/mouse to the guest is not possible here; "
                     "use a secondary device if you need input passthrough.",
                     vid, pid, cur_bus, cur_addr, claim_err,
                     fail_proto == 1 ? "keyboard" : "mouse");
        } else if (fail_class == LIBUSB_CLASS_HID) {
            snprintf(out, out_len,
                     "cannot claim %04x:%04x bus %u addr %u (%s). "
                     "macOS HID driver holds it; close any app using it, Refresh, then retry.",
                     vid, pid, cur_bus, cur_addr, claim_err);
        } else {
            snprintf(out, out_len,
                     "cannot claim %04x:%04x bus %u addr %u (%s). "
                     "macOS still holds it (mounted volume, in-use serial, or another app). "
                     "Unmount/eject or close it, Refresh, then retry.",
                     vid, pid, cur_bus, cur_addr, claim_err);
        }
    } else {
        snprintf(out, out_len,
                 "open probe passed for %04x:%04x bus %u addr %u with %u interface(s); "
                 "the failure was transient. Refresh Host USB Devices and retry.",
                 vid, pid, cur_bus, cur_addr, nif);
    }
}

static void *server_thread(void *arg) {
    gen5w_usbredir_server *srv = (gen5w_usbredir_server *)arg;

    /* Wait for client connection on listen_fd or wake_pipe */
    struct pollfd accept_fds[2] = {
        { .fd = srv->listen_fd, .events = POLLIN },
        { .fd = srv->wake_pipe[0], .events = POLLIN },
    };
    while (1) {
        int pr = poll(accept_fds, 2, -1);
        if (pr < 0) {
            if (errno == EINTR) continue;
            goto done;
        }
        if (accept_fds[1].revents & POLLIN) {
            goto done;
        }
        if (accept_fds[0].revents & POLLIN) {
            srv->client_fd = accept(srv->listen_fd, NULL, NULL);
            if (srv->client_fd >= 0) {
                set_nonblock(srv->client_fd);
                break;
            }
        }
    }

    close(srv->listen_fd);
    srv->listen_fd = -1;

    srv->host = usbredirhost_open_full(
        srv->usb_ctx, srv->usb_handle,
        srv_log, srv_read_guest, srv_write_guest, srv_flush_writes,
        srv_alloc_lock, srv_lock, srv_unlock, srv_free_lock,
        srv, "gen5w-usbredir 1.0", usbredirparser_warning, 0);
    if (!srv->host) {
        /* usbredirhost_open_full closes usb_handle on failure */
        srv->usb_handle = NULL;
        if (srv->cb) {
            char detail[768] = "";
            diagnose_open_failure(srv->target_bus, srv->target_address,
                                  srv->target_vid, srv->target_pid,
                                  detail, sizeof(detail));
            char msg[1024];
            snprintf(msg, sizeof(msg), "usbredirhost_open_full failed for %04x:%04x: %s",
                     srv->target_vid, srv->target_pid, detail);
            srv->cb(srv->cb_ctx, GEN5W_USBREDIR_EVENT_ERROR, msg);
        }
        goto done;
    }
    srv->usb_handle = NULL; /* owned by srv->host now */

    if (srv->cb) {
        srv->cb(srv->cb_ctx, GEN5W_USBREDIR_EVENT_CONNECTED, "USB redirection connected");
    }

    while (1) {
        const struct libusb_pollfd **usbfds = libusb_get_pollfds(srv->usb_ctx);
        int usb_count = 0;
        if (usbfds) {
            while (usbfds[usb_count]) usb_count++;
        }

        int nfds = 2 + usb_count;
        struct pollfd *fds = calloc((size_t)nfds, sizeof(struct pollfd));
        if (!fds) {
            libusb_free_pollfds(usbfds);
            break;
        }
        fds[0].fd = srv->wake_pipe[0];
        fds[0].events = POLLIN;
        fds[1].fd = srv->client_fd;
        fds[1].events = POLLIN | (usbredirhost_has_data_to_write(srv->host) > 0 ? POLLOUT : 0);
        for (int i = 0; i < usb_count; i++) {
            fds[2 + i].fd = usbfds[i]->fd;
            fds[2 + i].events = usbfds[i]->events;
        }
        libusb_free_pollfds(usbfds);

        struct timeval tv;
        int timeout_ms = 250;
        if (libusb_get_next_timeout(srv->usb_ctx, &tv) == 1) {
            int ms = (int)(tv.tv_sec * 1000 + (tv.tv_usec + 999) / 1000);
            if (ms < timeout_ms) timeout_ms = ms;
        }

        int pr = poll(fds, (nfds_t)nfds, timeout_ms);
        if (pr < 0) {
            free(fds);
            if (errno == EINTR) continue;
            break;
        }

        int stop_requested = (fds[0].revents & POLLIN) != 0;
        int client_in = (fds[1].revents & (POLLIN | POLLHUP | POLLERR)) != 0;
        int client_out = (fds[1].revents & POLLOUT) != 0;
        free(fds);

        if (stop_requested) {
            break;
        }
        if (client_in) {
            int rc = usbredirhost_read_guest_data(srv->host);
            if (rc == usbredirhost_read_device_lost) {
                if (srv->cb) {
                    srv->cb(srv->cb_ctx, GEN5W_USBREDIR_EVENT_DEVICE_LOST, "USB device disconnected");
                }
                break;
            } else if (rc == usbredirhost_read_device_rejected) {
                if (srv->cb) {
                    srv->cb(srv->cb_ctx, GEN5W_USBREDIR_EVENT_ERROR, "USB device rejected by guest");
                }
                break;
            } else if (rc == usbredirhost_read_io_error) {
                if (srv->cb) {
                    srv->cb(srv->cb_ctx, GEN5W_USBREDIR_EVENT_DEVICE_LOST, "QEMU usbredir socket closed");
                }
                break;
            }
        }
        if (client_out && usbredirhost_has_data_to_write(srv->host) > 0) {
            if (usbredirhost_write_guest_data(srv->host) == usbredirhost_write_io_error) {
                if (srv->cb) {
                    srv->cb(srv->cb_ctx, GEN5W_USBREDIR_EVENT_DEVICE_LOST, "QEMU usbredir socket write error");
                }
                break;
            }
        }
        struct timeval zero_tv = { 0, 0 };
        libusb_handle_events_timeout_completed(srv->usb_ctx, &zero_tv, NULL);
    }

done:
    if (srv->host) {
        usbredirhost_close(srv->host);
        srv->host = NULL;
    }
    if (srv->usb_handle) {
        libusb_close(srv->usb_handle);
        srv->usb_handle = NULL;
    }
    if (srv->client_fd >= 0) {
        close(srv->client_fd);
        srv->client_fd = -1;
    }
    if (srv->listen_fd >= 0) {
        close(srv->listen_fd);
        srv->listen_fd = -1;
    }
    return NULL;
}

gen5w_usbredir_server *gen5w_usbredir_server_start(
    const char *socket_path,
    uint8_t bus, uint8_t address,
    uint16_t vendor_id, uint16_t product_id,
    gen5w_usbredir_event_cb cb, void *cb_ctx,
    char *err_buf, size_t err_len) {
    if (!socket_path || strlen(socket_path) >= sizeof(((struct sockaddr_un *)0)->sun_path)) {
        set_err(err_buf, err_len, "Invalid Unix socket path");
        return NULL;
    }

    gen5w_usbredir_server *srv = calloc(1, sizeof(gen5w_usbredir_server));
    if (!srv) {
        set_err(err_buf, err_len, "Out of memory");
        return NULL;
    }
    srv->listen_fd = -1;
    srv->client_fd = -1;
    srv->wake_pipe[0] = -1;
    srv->wake_pipe[1] = -1;
    srv->cb = cb;
    srv->cb_ctx = cb_ctx;
    srv->target_bus = bus;
    srv->target_address = address;
    srv->target_vid = vendor_id;
    srv->target_pid = product_id;

    int rc = libusb_init(&srv->usb_ctx);
    if (rc != 0) {
        snprintf(err_buf, err_len, "libusb_init failed: %s", libusb_strerror(rc));
        free(srv);
        return NULL;
    }

    libusb_device **devs = NULL;
    ssize_t cnt = libusb_get_device_list(srv->usb_ctx, &devs);
    if (cnt < 0) {
        snprintf(err_buf, err_len, "libusb_get_device_list failed: %s", libusb_strerror((int)cnt));
        libusb_exit(srv->usb_ctx);
        free(srv);
        return NULL;
    }

    libusb_device *target = NULL;
    for (ssize_t i = 0; i < cnt; i++) {
        struct libusb_device_descriptor desc;
        if (libusb_get_device_descriptor(devs[i], &desc) != 0) continue;
        if (bus != 0 || address != 0) {
            if (libusb_get_bus_number(devs[i]) == bus &&
                libusb_get_device_address(devs[i]) == address) {
                target = devs[i];
                break;
            }
        } else if (desc.idVendor == vendor_id && desc.idProduct == product_id) {
            target = devs[i];
            break;
        }
    }

    if (!target) {
        libusb_free_device_list(devs, 1);
        libusb_exit(srv->usb_ctx);
        free(srv);
        set_err(err_buf, err_len, "USB device not found");
        return NULL;
    }

    rc = libusb_open(target, &srv->usb_handle);
    libusb_free_device_list(devs, 1);
    if (rc != 0 || !srv->usb_handle) {
        snprintf(err_buf, err_len, "Failed to open USB device: %s", libusb_strerror(rc));
        libusb_exit(srv->usb_ctx);
        free(srv);
        return NULL;
    }
    libusb_set_auto_detach_kernel_driver(srv->usb_handle, 1);

    if (pipe(srv->wake_pipe) != 0) {
        set_err(err_buf, err_len, "Failed to create wakeup pipe");
        libusb_close(srv->usb_handle);
        libusb_exit(srv->usb_ctx);
        free(srv);
        return NULL;
    }
    set_nonblock(srv->wake_pipe[0]);
    set_nonblock(srv->wake_pipe[1]);

    srv->listen_fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (srv->listen_fd < 0) {
        snprintf(err_buf, err_len, "socket() failed: %s", strerror(errno));
        goto fail;
    }
    unlink(socket_path);
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    snprintf(addr.sun_path, sizeof(addr.sun_path), "%s", socket_path);
    if (bind(srv->listen_fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        snprintf(err_buf, err_len, "bind(%s) failed: %s", socket_path, strerror(errno));
        goto fail;
    }
    if (listen(srv->listen_fd, 1) != 0) {
        snprintf(err_buf, err_len, "listen() failed: %s", strerror(errno));
        goto fail;
    }
    set_nonblock(srv->listen_fd);

    if (pthread_create(&srv->thread, NULL, server_thread, srv) != 0) {
        set_err(err_buf, err_len, "pthread_create failed");
        goto fail;
    }
    srv->thread_started = 1;
    return srv;

fail:
    if (srv->listen_fd >= 0) close(srv->listen_fd);
    close(srv->wake_pipe[0]);
    close(srv->wake_pipe[1]);
    libusb_close(srv->usb_handle);
    libusb_exit(srv->usb_ctx);
    free(srv);
    return NULL;
}

void gen5w_usbredir_server_stop(gen5w_usbredir_server *srv) {
    if (!srv) return;
    if (srv->thread_started) {
        wake_server(srv);
        pthread_join(srv->thread, NULL);
        srv->thread_started = 0;
    }
    if (srv->wake_pipe[0] >= 0) close(srv->wake_pipe[0]);
    if (srv->wake_pipe[1] >= 0) close(srv->wake_pipe[1]);
    if (srv->usb_ctx) libusb_exit(srv->usb_ctx);
    free(srv);
}

struct gen5w_usbredir_aa {
    int client_fd;
    struct usbredirparser *parser;
    gen5w_usbredir_aa_callbacks cbs;
    void *ctx;
    int hello_seen;
};

/* The parser's va_log calls log_func unconditionally; leaving it NULL
 * crashes the process the first time the library logs anything. */
static void aa_log_cb(void *priv, int level, const char *msg) {
    (void)priv;
    if (msg && level <= usbredirparser_info) {
        fprintf(stderr, "gen5w-aa-usbredir: %s\n", msg);
    }
}

static void aa_hello_cb(void *priv, struct usb_redir_hello_header *hdr) {
    gen5w_usbredir_aa *aa = (gen5w_usbredir_aa *)priv;
    (void)hdr;
    if (aa) aa->hello_seen = 1;
}

static void aa_disconnect_ack_cb(void *priv) {
    (void)priv;
}

/* No-op stubs for packet types we do not implement (iso, bulk streams,
 * bulk receiving, filtering). The parser must never call through a NULL
 * function pointer; QEMU only sends these when the matching capability
 * was negotiated, which we do not advertise. */
static void aa_noop_void_cb(void *priv) { (void)priv; }
static void aa_noop_id_cb(void *priv, uint64_t id) { (void)priv; (void)id; }
static void aa_noop_id_hdr_cb(void *priv, uint64_t id, const void *hdr) {
    (void)priv; (void)id; (void)hdr;
}
static void aa_noop_packet_cb(void *priv, uint64_t id, void *hdr,
                              uint8_t *data, int data_len) {
    gen5w_usbredir_aa *aa = (gen5w_usbredir_aa *)priv;
    (void)id; (void)hdr;
    if (data && aa && aa->parser) usbredirparser_free_packet_data(aa->parser, data);
    (void)data_len;
}

static int aa_read_cb(void *priv, uint8_t *data, int count) {
    gen5w_usbredir_aa *aa = (gen5w_usbredir_aa *)priv;
    ssize_t r = read(aa->client_fd, data, (size_t)count);
    if (r < 0) {
        return (errno == EAGAIN || errno == EWOULDBLOCK) ? 0 : -1;
    }
    return r == 0 ? -1 : (int)r;
}

static int aa_write_cb(void *priv, uint8_t *data, int count) {
    gen5w_usbredir_aa *aa = (gen5w_usbredir_aa *)priv;
    ssize_t r = write(aa->client_fd, data, (size_t)count);
    if (r < 0) {
        return (errno == EAGAIN || errno == EWOULDBLOCK) ? 0 : -1;
    }
    return (int)r;
}

static void aa_reset_cb(void *priv) {
    gen5w_usbredir_aa *aa = (gen5w_usbredir_aa *)priv;
    if (aa->cbs.on_reset) aa->cbs.on_reset(aa->ctx);
}

static void aa_set_config_cb(void *priv, uint64_t id, struct usb_redir_set_configuration_header *hdr) {
    gen5w_usbredir_aa *aa = (gen5w_usbredir_aa *)priv;
    if (aa->cbs.on_set_configuration && hdr) {
        aa->cbs.on_set_configuration(aa->ctx, id, hdr->configuration);
    }
}

static void aa_get_config_cb(void *priv, uint64_t id) {
    gen5w_usbredir_aa *aa = (gen5w_usbredir_aa *)priv;
    if (aa->cbs.on_get_configuration) aa->cbs.on_get_configuration(aa->ctx, id);
}

static void aa_set_alt_cb(void *priv, uint64_t id, struct usb_redir_set_alt_setting_header *hdr) {
    gen5w_usbredir_aa *aa = (gen5w_usbredir_aa *)priv;
    if (aa->cbs.on_set_alt_setting && hdr) {
        aa->cbs.on_set_alt_setting(aa->ctx, id, hdr->interface, hdr->alt);
    }
}

static void aa_get_alt_cb(void *priv, uint64_t id, struct usb_redir_get_alt_setting_header *hdr) {
    gen5w_usbredir_aa *aa = (gen5w_usbredir_aa *)priv;
    if (aa->cbs.on_get_alt_setting && hdr) {
        aa->cbs.on_get_alt_setting(aa->ctx, id, hdr->interface);
    }
}

static void aa_start_int_cb(void *priv, uint64_t id, struct usb_redir_start_interrupt_receiving_header *hdr) {
    gen5w_usbredir_aa *aa = (gen5w_usbredir_aa *)priv;
    if (aa->cbs.on_start_interrupt_receiving && hdr) {
        aa->cbs.on_start_interrupt_receiving(aa->ctx, id, hdr->endpoint);
    }
}

static void aa_stop_int_cb(void *priv, uint64_t id, struct usb_redir_stop_interrupt_receiving_header *hdr) {
    gen5w_usbredir_aa *aa = (gen5w_usbredir_aa *)priv;
    if (aa->cbs.on_stop_interrupt_receiving && hdr) {
        aa->cbs.on_stop_interrupt_receiving(aa->ctx, id, hdr->endpoint);
    }
}

static void aa_control_cb(void *priv, uint64_t id, struct usb_redir_control_packet_header *hdr,
                          uint8_t *data, int data_len) {
    gen5w_usbredir_aa *aa = (gen5w_usbredir_aa *)priv;
    if (aa->cbs.on_control_packet && hdr) {
        aa->cbs.on_control_packet(aa->ctx, id, hdr->endpoint, hdr->request, hdr->requesttype,
                                  hdr->status, hdr->value, hdr->index, hdr->length, data, data_len);
    }
    if (data) usbredirparser_free_packet_data(aa->parser, data);
}

static void aa_bulk_cb(void *priv, uint64_t id, struct usb_redir_bulk_packet_header *hdr,
                       uint8_t *data, int data_len) {
    gen5w_usbredir_aa *aa = (gen5w_usbredir_aa *)priv;
    if (aa->cbs.on_bulk_packet && hdr) {
        uint32_t total = (uint32_t)hdr->length | ((uint32_t)hdr->length_high << 16);
        aa->cbs.on_bulk_packet(aa->ctx, id, hdr->endpoint, hdr->status, total, data, data_len);
    }
    if (data) usbredirparser_free_packet_data(aa->parser, data);
}

static void aa_interrupt_cb(void *priv, uint64_t id, struct usb_redir_interrupt_packet_header *hdr,
                            uint8_t *data, int data_len) {
    gen5w_usbredir_aa *aa = (gen5w_usbredir_aa *)priv;
    if (aa->cbs.on_interrupt_packet && hdr) {
        aa->cbs.on_interrupt_packet(aa->ctx, id, hdr->endpoint, hdr->status, hdr->length, data, data_len);
    }
    if (data) usbredirparser_free_packet_data(aa->parser, data);
}

gen5w_usbredir_aa *gen5w_usbredir_aa_create(int client_fd,
                                            const gen5w_usbredir_aa_callbacks *cbs,
                                            void *ctx) {
    if (!cbs) return NULL;
    gen5w_usbredir_aa *aa = calloc(1, sizeof(gen5w_usbredir_aa));
    if (!aa) return NULL;
    aa->client_fd = client_fd;
    aa->cbs = *cbs;
    aa->ctx = ctx;

    aa->parser = usbredirparser_create();
    if (!aa->parser) {
        free(aa);
        return NULL;
    }

    aa->parser->priv = aa;
    aa->parser->log_func = aa_log_cb;
    aa->parser->hello_func = aa_hello_cb;
    aa->parser->device_disconnect_ack_func = aa_disconnect_ack_cb;
    aa->parser->device_disconnect_func = aa_noop_void_cb;
    aa->parser->start_iso_stream_func = (usbredirparser_start_iso_stream)aa_noop_id_hdr_cb;
    aa->parser->stop_iso_stream_func = (usbredirparser_stop_iso_stream)aa_noop_id_hdr_cb;
    aa->parser->iso_stream_status_func = (usbredirparser_iso_stream_status)aa_noop_id_hdr_cb;
    aa->parser->alloc_bulk_streams_func = (usbredirparser_alloc_bulk_streams)aa_noop_id_hdr_cb;
    aa->parser->free_bulk_streams_func = (usbredirparser_free_bulk_streams)aa_noop_id_hdr_cb;
    aa->parser->bulk_streams_status_func = (usbredirparser_bulk_streams_status)aa_noop_id_hdr_cb;
    aa->parser->cancel_data_packet_func = aa_noop_id_cb;
    aa->parser->filter_reject_func = aa_noop_void_cb;
    aa->parser->start_bulk_receiving_func = (usbredirparser_start_bulk_receiving)aa_noop_id_hdr_cb;
    aa->parser->stop_bulk_receiving_func = (usbredirparser_stop_bulk_receiving)aa_noop_id_hdr_cb;
    aa->parser->bulk_receiving_status_func = (usbredirparser_bulk_receiving_status)aa_noop_id_hdr_cb;
    aa->parser->iso_packet_func = (usbredirparser_iso_packet)aa_noop_packet_cb;
    aa->parser->buffered_bulk_packet_func = (usbredirparser_buffered_bulk_packet)aa_noop_packet_cb;
    aa->parser->read_func = aa_read_cb;
    aa->parser->write_func = aa_write_cb;
    aa->parser->reset_func = aa_reset_cb;
    aa->parser->set_configuration_func = aa_set_config_cb;
    aa->parser->get_configuration_func = aa_get_config_cb;
    aa->parser->set_alt_setting_func = aa_set_alt_cb;
    aa->parser->get_alt_setting_func = aa_get_alt_cb;
    aa->parser->start_interrupt_receiving_func = aa_start_int_cb;
    aa->parser->stop_interrupt_receiving_func = aa_stop_int_cb;
    aa->parser->control_packet_func = aa_control_cb;
    aa->parser->bulk_packet_func = aa_bulk_cb;
    aa->parser->interrupt_packet_func = aa_interrupt_cb;
    aa->parser->alloc_lock_func = srv_alloc_lock;
    aa->parser->lock_func = srv_lock;
    aa->parser->unlock_func = srv_unlock;
    aa->parser->free_lock_func = srv_free_lock;

    uint32_t caps[USB_REDIR_CAPS_SIZE];
    memset(caps, 0, sizeof(caps));
    usbredirparser_caps_set_cap(caps, usb_redir_cap_connect_device_version);
    usbredirparser_caps_set_cap(caps, usb_redir_cap_device_disconnect_ack);
    usbredirparser_caps_set_cap(caps, usb_redir_cap_ep_info_max_packet_size);
    usbredirparser_caps_set_cap(caps, usb_redir_cap_64bits_ids);
    usbredirparser_caps_set_cap(caps, usb_redir_cap_32bits_bulk_length);

    /* We are the side exporting the physical device (USB host); without
     * this flag the parser treats the connect/info packets we send as
     * wrong-direction and drops them ("packet type unknown"). */
    usbredirparser_init(aa->parser, "gen5w-aa-usbredir 1.0", caps, USB_REDIR_CAPS_SIZE,
                        usbredirparser_fl_usb_host);
    return aa;
}

void gen5w_usbredir_aa_destroy(gen5w_usbredir_aa *aa) {
    if (!aa) return;
    if (aa->parser) {
        usbredirparser_destroy(aa->parser);
        aa->parser = NULL;
    }
    free(aa);
}

/* Non-hello packets may only be sent after the peer's hello has been
 * parsed; the parser drops (and logs) packets sent before that. */
int gen5w_usbredir_aa_hello_received(gen5w_usbredir_aa *aa) {
    return aa && aa->hello_seen ? 1 : 0;
}

int gen5w_usbredir_aa_do_read(gen5w_usbredir_aa *aa) {
    return aa && aa->parser ? usbredirparser_do_read(aa->parser) : -1;
}

int gen5w_usbredir_aa_do_write(gen5w_usbredir_aa *aa) {
    return aa && aa->parser ? usbredirparser_do_write(aa->parser) : -1;
}

int gen5w_usbredir_aa_has_data_to_write(gen5w_usbredir_aa *aa) {
    return aa && aa->parser ? usbredirparser_has_data_to_write(aa->parser) : 0;
}

void gen5w_usbredir_aa_send_connect(gen5w_usbredir_aa *aa, uint8_t speed,
                                    const uint8_t *dev_desc, int dev_len,
                                    const uint8_t *cfg_desc, int cfg_len) {
    if (!aa || !aa->parser) return;

    struct usb_redir_interface_info_header iface_info;
    struct usb_redir_ep_info_header ep_info;
    memset(&iface_info, 0, sizeof(iface_info));
    memset(&ep_info, 0, sizeof(ep_info));
    for (int i = 0; i < 32; i++) {
        ep_info.type[i] = usb_redir_type_invalid;
    }

    if (cfg_desc && cfg_len >= 9) {
        int offset = 0;
        uint8_t current_iface = 0;
        uint32_t iface_seen = 0;
        uint32_t iface_count = 0;
        while (offset + 2 <= cfg_len) {
            uint8_t blen = cfg_desc[offset];
            uint8_t btype = cfg_desc[offset + 1];
            if (blen < 2 || offset + blen > cfg_len) break;
            if (btype == 4 && blen >= 9) { /* INTERFACE */
                uint8_t ifnum = cfg_desc[offset + 2];
                uint8_t alt = cfg_desc[offset + 3];
                current_iface = ifnum;
                if (alt == 0 && ifnum < 32 && !(iface_seen & (1u << ifnum)) && iface_count < 32) {
                    iface_seen |= (1u << ifnum);
                    iface_info.interface[iface_count] = ifnum;
                    iface_info.interface_class[iface_count] = cfg_desc[offset + 5];
                    iface_info.interface_subclass[iface_count] = cfg_desc[offset + 6];
                    iface_info.interface_protocol[iface_count] = cfg_desc[offset + 7];
                    iface_count++;
                }
            } else if (btype == 5 && blen >= 7) { /* ENDPOINT */
                uint8_t ep_addr = cfg_desc[offset + 2];
                uint8_t bm_attr = cfg_desc[offset + 3] & 0x03;
                uint16_t max_pkt = (uint16_t)cfg_desc[offset + 4] | ((uint16_t)cfg_desc[offset + 5] << 8);
                max_pkt &= 0x07FF;
                uint8_t interval = cfg_desc[offset + 6];
                int ep_idx = (ep_addr & 0x0F) + ((ep_addr & 0x80) ? 16 : 0);
                if (ep_idx < 32) {
                    ep_info.type[ep_idx] = bm_attr;
                    ep_info.interval[ep_idx] = interval;
                    ep_info.interface[ep_idx] = current_iface;
                    ep_info.max_packet_size[ep_idx] = max_pkt;
                }
            }
            offset += blen;
        }
        iface_info.interface_count = iface_count;
    }

    struct usb_redir_device_connect_header conn;
    memset(&conn, 0, sizeof(conn));
    conn.speed = speed;
    if (dev_desc && dev_len >= 18) {
        conn.device_class = dev_desc[4];
        conn.device_subclass = dev_desc[5];
        conn.device_protocol = dev_desc[6];
        conn.vendor_id = (uint16_t)dev_desc[8] | ((uint16_t)dev_desc[9] << 8);
        conn.product_id = (uint16_t)dev_desc[10] | ((uint16_t)dev_desc[11] << 8);
        conn.device_version_bcd = (uint16_t)dev_desc[12] | ((uint16_t)dev_desc[13] << 8);
    }

    usbredirparser_send_interface_info(aa->parser, &iface_info);
    usbredirparser_send_ep_info(aa->parser, &ep_info);
    usbredirparser_send_device_connect(aa->parser, &conn);
    if (aa->cbs.on_wake) aa->cbs.on_wake(aa->ctx);
}

void gen5w_usbredir_aa_send_configuration_status(gen5w_usbredir_aa *aa, uint64_t id,
                                                 uint8_t status, uint8_t configuration) {
    if (!aa || !aa->parser) return;
    struct usb_redir_configuration_status_header hdr = { .status = status, .configuration = configuration };
    usbredirparser_send_configuration_status(aa->parser, id, &hdr);
    if (aa->cbs.on_wake) aa->cbs.on_wake(aa->ctx);
}

void gen5w_usbredir_aa_send_alt_setting_status(gen5w_usbredir_aa *aa, uint64_t id,
                                               uint8_t status, uint8_t interface, uint8_t alt) {
    if (!aa || !aa->parser) return;
    struct usb_redir_alt_setting_status_header hdr = { .status = status, .interface = interface, .alt = alt };
    usbredirparser_send_alt_setting_status(aa->parser, id, &hdr);
    if (aa->cbs.on_wake) aa->cbs.on_wake(aa->ctx);
}

void gen5w_usbredir_aa_send_interrupt_receiving_status(gen5w_usbredir_aa *aa, uint64_t id,
                                                       uint8_t status, uint8_t endpoint) {
    if (!aa || !aa->parser) return;
    struct usb_redir_interrupt_receiving_status_header hdr = { .status = status, .endpoint = endpoint };
    usbredirparser_send_interrupt_receiving_status(aa->parser, id, &hdr);
    if (aa->cbs.on_wake) aa->cbs.on_wake(aa->ctx);
}

void gen5w_usbredir_aa_send_control_packet(gen5w_usbredir_aa *aa, uint64_t id,
                                           uint8_t endpoint, uint8_t request, uint8_t requesttype,
                                           uint8_t status, uint16_t value, uint16_t index,
                                           uint16_t length, const uint8_t *data, int data_len) {
    if (!aa || !aa->parser) return;
    struct usb_redir_control_packet_header hdr = {
        .endpoint = endpoint,
        .request = request,
        .requesttype = requesttype,
        .status = status,
        .value = value,
        .index = index,
        .length = length,
    };
    if (!data) data_len = 0;
    usbredirparser_send_control_packet(aa->parser, id, &hdr, (uint8_t *)data, data_len);
    if (aa->cbs.on_wake) aa->cbs.on_wake(aa->ctx);
}

void gen5w_usbredir_aa_send_bulk_packet(gen5w_usbredir_aa *aa, uint64_t id,
                                        uint8_t endpoint, uint8_t status, uint32_t length,
                                        const uint8_t *data, int data_len) {
    if (!aa || !aa->parser) return;
    struct usb_redir_bulk_packet_header hdr;
    memset(&hdr, 0, sizeof(hdr));
    hdr.endpoint = endpoint;
    hdr.status = status;
    hdr.length = (uint16_t)(length & 0xFFFF);
    hdr.length_high = (uint16_t)((length >> 16) & 0xFFFF);
    if (!data) data_len = 0;
    usbredirparser_send_bulk_packet(aa->parser, id, &hdr, (uint8_t *)data, data_len);
    if (aa->cbs.on_wake) aa->cbs.on_wake(aa->ctx);
}

void gen5w_usbredir_aa_send_interrupt_packet(gen5w_usbredir_aa *aa, uint64_t id,
                                             uint8_t endpoint, uint8_t status, uint16_t length,
                                             const uint8_t *data, int data_len) {
    if (!aa || !aa->parser) return;
    struct usb_redir_interrupt_packet_header hdr = {
        .endpoint = endpoint,
        .status = status,
        .length = length,
    };
    if (!data) data_len = 0;
    usbredirparser_send_interrupt_packet(aa->parser, id, &hdr, (uint8_t *)data, data_len);
    if (aa->cbs.on_wake) aa->cbs.on_wake(aa->ctx);
}
