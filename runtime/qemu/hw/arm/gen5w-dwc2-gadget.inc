/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * TCC803x buffer-DMA peripheral mode and its virtual USB host. The host
 * enumerates the gadget and carries its ADB bulk transfers over a chardev.
 * Included by hcd-dwc2.c to share its global registers, DMA and IRQ.
 */

#define GEN5W_USB_EP_COUNT 16
#define GEN5W_USB_DEVICE_WORDS ((0xe00 - 0x800) / 4)
#define GEN5W_USB_FIFO_WORDS 256
#define GEN5W_ADB_HEADER_SIZE 24
#define GEN5W_ADB_MAX_PAYLOAD (1024 * 1024)
#define GEN5W_USB_ENUM_TIMEOUT_MS 5000
#define GEN5W_USB_DEBOUNCE_MS 100

typedef enum {
    GEN5W_USB_DISCONNECTED,
    GEN5W_USB_RESET,
    GEN5W_USB_ENUM_DONE,
    GEN5W_USB_SETUP,
    GEN5W_USB_DATA_IN,
    GEN5W_USB_STATUS_IN,
    GEN5W_USB_STATUS_OUT,
    GEN5W_USB_CONFIGURED,
} Gen5WUSBHostState;

typedef struct {
    uint8_t type;
    uint8_t request;
    uint16_t value;
    uint16_t length;
} Gen5WUSBRequest;

/* Read the device descriptor and full configuration, then select it. */
static const Gen5WUSBRequest gen5w_usb_requests[] = {
    { USB_DIR_IN, USB_REQ_GET_DESCRIPTOR, USB_DT_DEVICE << 8, 18 },
    { 0, USB_REQ_SET_ADDRESS, 1, 0 },
    { USB_DIR_IN, USB_REQ_GET_DESCRIPTOR, USB_DT_CONFIG << 8, 512 },
    { 0, USB_REQ_SET_CONFIGURATION, 0, 0 },
};

struct DWC2Gen5WGadget {
    uint32_t reg[GEN5W_USB_DEVICE_WORDS];
    uint32_t fifo[15];
    bool device_mode;
    bool attached;
    Gen5WUSBHostState host_state;
    QEMUTimer *timer;
    int64_t enum_deadline_ms;
    int64_t attach_ready_ms;

    unsigned request;
    unsigned control_length;
    uint8_t control[512];
    uint8_t config;
    uint8_t bulk_in;
    uint8_t bulk_out;

    GByteArray *from_host;
    unsigned from_host_offset;
    unsigned payload_left;
    unsigned transfer_left;
    bool sending_payload;
    GByteArray *to_host;
    unsigned to_host_offset;
};

#define gadget_reg(g, addr) ((g)->reg[((addr) - 0x800) / 4])

static void gen5w_usb_update_irq(DWC2State *s)
{
    DWC2Gen5WGadget *g = s->gadget;
    uint32_t pending = 0;

    for (unsigned ep = 0; ep < GEN5W_USB_EP_COUNT; ep++) {
        if (gadget_reg(g, DIEPINT(ep)) & gadget_reg(g, DIEPMSK)) {
            pending |= BIT(ep);
        }
        if (gadget_reg(g, DOEPINT(ep)) & gadget_reg(g, DOEPMSK)) {
            pending |= BIT(ep + 16);
        }
    }
    gadget_reg(g, DAINT) = pending;
    pending &= gadget_reg(g, DAINTMSK);
    s->gintsts &= ~(GINTSTS_IEPINT | GINTSTS_OEPINT);
    if (g->device_mode) {
        if (pending & 0xffff) {
            s->gintsts |= GINTSTS_IEPINT;
        }
        if (pending >> 16) {
            s->gintsts |= GINTSTS_OEPINT;
        }
    }
    dwc2_update_irq(s);
}

static void gen5w_usb_schedule(DWC2State *s)
{
    DWC2Gen5WGadget *g = s->gadget;

    if (g->attached && g->device_mode && !timer_pending(g->timer)) {
        int64_t next = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) + 1;

        timer_mod(g->timer, MAX(next, g->attach_ready_ms));
    }
}

static void gen5w_usb_clear_transfers(DWC2Gen5WGadget *g)
{
    g->host_state = GEN5W_USB_DISCONNECTED;
    g->enum_deadline_ms = 0;
    g->request = 0;
    g->control_length = 0;
    g->config = 0;
    g->bulk_in = 0;
    g->bulk_out = 0;
    g->from_host_offset = 0;
    g->to_host_offset = 0;
    g->payload_left = 0;
    g->transfer_left = 0;
    g->sending_payload = false;
    g_byte_array_set_size(g->from_host, 0);
    g_byte_array_set_size(g->to_host, 0);
    timer_del(g->timer);
}

static void gen5w_usb_reset_registers(DWC2Gen5WGadget *g)
{
    memset(g->reg, 0, sizeof(g->reg));
    gadget_reg(g, DCTL) = DCTL_SFTDISCON;
    for (unsigned i = 0; i < ARRAY_SIZE(g->fifo); i++) {
        g->fifo[i] = (GEN5W_USB_FIFO_WORDS << 16) | (256 + i * 256);
    }
}

static void gen5w_usb_session(DWC2State *s)
{
    DWC2Gen5WGadget *g = s->gadget;

    s->gotgctl &= ~(GOTGCTL_BSESVLD | GOTGCTL_ASESVLD);
    if (g->device_mode && g->attached) {
        s->gotgctl |= GOTGCTL_BSESVLD;
    }
    if (!g->device_mode) {
        s->gotgctl |= GOTGCTL_ASESVLD;
    }
}

static void gen5w_usb_role(DWC2State *s)
{
    DWC2Gen5WGadget *g = s->gadget;
    bool device = s->gusbcfg & GUSBCFG_FORCEDEVMODE;

    if (!(s->gusbcfg & (GUSBCFG_FORCEDEVMODE | GUSBCFG_FORCEHOSTMODE)) ||
        g->device_mode == device) {
        return;
    }
    g->device_mode = device;
    if (device) {
        dwc2_bus_stop(s);
        s->gintsts &= ~(GINTSTS_CURMODE_HOST | GINTSTS_HCHINT | GINTSTS_PRTINT);
    } else {
        s->gintsts |= GINTSTS_CURMODE_HOST;
        s->gintsts &= ~(GINTSTS_USBRST | GINTSTS_ENUMDONE | GINTSTS_USBSUSP);
        if (g->host_state != GEN5W_USB_DISCONNECTED) {
            qemu_chr_fe_disconnect(&s->adb);
        }
        gen5w_usb_clear_transfers(g);
    }
    gen5w_usb_session(s);
    gen5w_usb_update_irq(s);
    gen5w_usb_schedule(s);
    trace_usb_dwc2_gadget_stage(device ? "device mode" : "host mode");
}

static unsigned gen5w_usb_size(DWC2Gen5WGadget *g, unsigned ep, bool in)
{
    uint32_t size = gadget_reg(g, in ? DIEPTSIZ(ep) : DOEPTSIZ(ep));

    return size & (ep ? DXEPTSIZ_XFERSIZE_MASK : DIEPTSIZ0_XFERSIZE_MASK);
}

static bool gen5w_usb_ready(DWC2Gen5WGadget *g, unsigned ep, bool in)
{
    uint32_t ctl = gadget_reg(g, in ? DIEPCTL(ep) : DOEPCTL(ep));

    return (ctl & DXEPCTL_EPENA) && !(ctl & DXEPCTL_STALL);
}

static bool gen5w_usb_dma(DWC2State *s, unsigned ep, bool in,
                          uint8_t *bytes, unsigned len)
{
    DWC2Gen5WGadget *g = s->gadget;
    uint32_t addr = gadget_reg(g, in ? DIEPDMA(ep) : DOEPDMA(ep));
    MemTxResult result;

    if (!len) {
        return true;
    }
    if (!(s->gahbcfg & GAHBCFG_DMA_EN)) {
        return false;
    }
    if (in) {
        result = dma_memory_read(&s->dma_as, addr, bytes, len,
                                 (MemTxAttrs) { .memory = true });
    } else {
        result = dma_memory_write(&s->dma_as, addr, bytes, len,
                                  (MemTxAttrs) { .memory = true });
    }
    if (result != MEMTX_OK) {
        gadget_reg(g, in ? DIEPINT(ep) : DOEPINT(ep)) |= DXEPINT_AHBERR;
        gen5w_usb_update_irq(s);
        return false;
    }
    return true;
}

static void gen5w_usb_complete(DWC2State *s, unsigned ep, bool in,
                               unsigned len)
{
    DWC2Gen5WGadget *g = s->gadget;
    uint32_t *ctl = &gadget_reg(g, in ? DIEPCTL(ep) : DOEPCTL(ep));
    uint32_t *size = &gadget_reg(g, in ? DIEPTSIZ(ep) : DOEPTSIZ(ep));
    unsigned remaining = gen5w_usb_size(g, ep, in) - len;

    *ctl &= ~DXEPCTL_EPENA;
    if (ep || in) {
        *size &= ~(DXEPTSIZ_PKTCNT_MASK | DXEPTSIZ_XFERSIZE_MASK);
    } else {
        *size &= ~(DOEPTSIZ0_PKTCNT | DOEPTSIZ0_XFERSIZE_MASK);
    }
    *size |= remaining;
    gadget_reg(g, in ? DIEPINT(ep) : DOEPINT(ep)) |= DXEPINT_XFERCOMPL;
    trace_usb_dwc2_gadget_transfer(ep, in, len, remaining);
    gen5w_usb_update_irq(s);
}

static bool gen5w_usb_setup(DWC2State *s)
{
    DWC2Gen5WGadget *g = s->gadget;
    const Gen5WUSBRequest *req = &gen5w_usb_requests[g->request];
    uint8_t setup[8] = { req->type, req->request };
    uint32_t *size = &gadget_reg(g, DOEPTSIZ0);

    if (!gen5w_usb_ready(g, 0, false) || gen5w_usb_size(g, 0, false) < 8 ||
        !(*size & DOEPTSIZ0_SUPCNT_MASK)) {
        return false;
    }
    stw_le_p(setup + 2, req->request == USB_REQ_SET_CONFIGURATION
                       ? g->config : req->value);
    stw_le_p(setup + 6, req->length);
    if (!gen5w_usb_dma(s, 0, false, setup, sizeof(setup))) {
        return false;
    }
    *size -= DOEPTSIZ0_SUPCNT(1) + sizeof(setup);
    gadget_reg(g, DOEPCTL(0)) &= ~DXEPCTL_EPENA;
    gadget_reg(g, DIEPCTL(0)) &= ~DXEPCTL_EPENA;
    gadget_reg(g, DOEPINT(0)) |= DXEPINT_SETUP;
    g->control_length = 0;
    g->host_state = req->length ? GEN5W_USB_DATA_IN : GEN5W_USB_STATUS_IN;
    gen5w_usb_update_irq(s);
    trace_usb_dwc2_gadget_transfer(0, false, sizeof(setup), *size);
    return true;
}

static bool gen5w_usb_config_descriptor(DWC2Gen5WGadget *g)
{
    const uint8_t *desc = g->control;
    unsigned length = g->control_length;
    bool adb = false;

    if (length < 9 || desc[1] != USB_DT_CONFIG ||
        lduw_le_p(desc + 2) > length || !desc[5]) {
        return false;
    }
    g->config = desc[5];
    for (unsigned pos = 0; pos + 2 <= length; pos += desc[pos]) {
        const uint8_t *item = desc + pos;

        if (item[0] < 2 || item[0] > length - pos) {
            return false;
        }
        if (item[1] == USB_DT_INTERFACE && item[0] >= 9) {
            if (g->bulk_in && g->bulk_out) {
                break;
            }
            g->bulk_in = 0;
            g->bulk_out = 0;
            adb = item[3] == 0 && item[5] == USB_CLASS_VENDOR_SPEC &&
                  item[6] == 0x42 && item[7] == 1;
        }
        if (adb && item[1] == USB_DT_ENDPOINT && item[0] >= 7 &&
            (item[3] & 3) == USB_ENDPOINT_XFER_BULK) {
            if (item[2] & USB_DIR_IN) {
                g->bulk_in = item[2] & 15;
            } else {
                g->bulk_out = item[2] & 15;
            }
        }
    }
    return g->bulk_in && g->bulk_out;
}

static void gen5w_usb_next_request(DWC2State *s)
{
    DWC2Gen5WGadget *g = s->gadget;

    if (++g->request == ARRAY_SIZE(gen5w_usb_requests)) {
        g->host_state = GEN5W_USB_CONFIGURED;
        g->enum_deadline_ms = 0;
        trace_usb_dwc2_gadget_stage("ADB interface configured");
    } else {
        g->host_state = GEN5W_USB_SETUP;
    }
}

static bool gen5w_usb_control_in(DWC2State *s, bool status)
{
    DWC2Gen5WGadget *g = s->gadget;
    const Gen5WUSBRequest *req = &gen5w_usb_requests[g->request];
    unsigned len = gen5w_usb_size(g, 0, true);

    if (!gen5w_usb_ready(g, 0, true)) {
        return false;
    }
    if ((status && len) || len > sizeof(g->control) - g->control_length) {
        qemu_chr_fe_disconnect(&s->adb);
        return false;
    }
    if (!gen5w_usb_dma(s, 0, true, g->control + g->control_length, len)) {
        return false;
    }
    gen5w_usb_complete(s, 0, true, len);
    g->control_length += len;
    if (status) {
        gen5w_usb_next_request(s);
    } else if (len % (64 >> (gadget_reg(g, DIEPCTL(0)) & 3)) ||
               !len || g->control_length == req->length) {
        if ((req->value >> 8) == USB_DT_CONFIG &&
            !gen5w_usb_config_descriptor(g)) {
            trace_usb_dwc2_gadget_stage("configuration has no ADB interface");
            qemu_chr_fe_disconnect(&s->adb);
            return false;
        }
        g->host_state = GEN5W_USB_STATUS_OUT;
    }
    return true;
}

static void gen5w_usb_bulk_out(DWC2State *s)
{
    DWC2Gen5WGadget *g = s->gadget;
    unsigned available = g->from_host->len - g->from_host_offset;
    uint8_t *data;
    unsigned ep = g->bulk_out;
    unsigned length;

    if (!available || !gen5w_usb_ready(g, ep, false)) {
        return;
    }
    data = g->from_host->data + g->from_host_offset;
    if (!g->transfer_left) {
        if (g->sending_payload) {
            g->transfer_left = g->payload_left;
            g->sending_payload = false;
        } else {
            if (available < GEN5W_ADB_HEADER_SIZE) {
                return;
            }
            g->payload_left = ldl_le_p(data + 12);
            if (g->payload_left > GEN5W_ADB_MAX_PAYLOAD ||
                ldl_le_p(data + 20) != ~ldl_le_p(data)) {
                qemu_chr_fe_disconnect(&s->adb);
                return;
            }
            g->sending_payload = g->payload_left > 0;
            g->transfer_left = GEN5W_ADB_HEADER_SIZE;
        }
    }
    length = MIN(g->transfer_left, gen5w_usb_size(g, ep, false));
    if (available < length || !gen5w_usb_dma(s, ep, false, data, length)) {
        return;
    }
    gen5w_usb_complete(s, ep, false, length);
    g->transfer_left -= length;
    g->from_host_offset += length;
    if (g->from_host_offset == g->from_host->len) {
        g_byte_array_set_size(g->from_host, 0);
        g->from_host_offset = 0;
    }
    qemu_chr_fe_accept_input(&s->adb);
}

static void gen5w_usb_bulk_in(DWC2State *s)
{
    DWC2Gen5WGadget *g = s->gadget;
    unsigned ep = g->bulk_in;
    int written;

    if (!g->to_host->len && gen5w_usb_ready(g, ep, true)) {
        unsigned len = gen5w_usb_size(g, ep, true);

        g_byte_array_set_size(g->to_host, len);
        if (!gen5w_usb_dma(s, ep, true, g->to_host->data, len)) {
            g_byte_array_set_size(g->to_host, 0);
            return;
        }
        gen5w_usb_complete(s, ep, true, len);
    }
    if (g->to_host_offset == g->to_host->len) {
        return;
    }
    written = qemu_chr_fe_write(&s->adb, g->to_host->data + g->to_host_offset,
                              g->to_host->len - g->to_host_offset);
    if (written > 0) {
        g->to_host_offset += written;
        if (g->to_host_offset == g->to_host->len) {
            g_byte_array_set_size(g->to_host, 0);
            g->to_host_offset = 0;
        }
    }
}

static void gen5w_usb_host_step(void *opaque)
{
    DWC2State *s = opaque;
    DWC2Gen5WGadget *g = s->gadget;

    if (!g->attached || !g->device_mode ||
        (gadget_reg(g, DCTL) & DCTL_SFTDISCON)) {
        return;
    }
    if (g->enum_deadline_ms &&
        qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) >= g->enum_deadline_ms) {
        trace_usb_dwc2_gadget_stage("USB enumeration timed out");
        qemu_chr_fe_disconnect(&s->adb);
        return;
    }

    switch (g->host_state) {
    case GEN5W_USB_DISCONNECTED:
        if (!(s->gintmsk & GINTSTS_USBRST) ||
            !(s->gahbcfg & GAHBCFG_GLBL_INTR_EN)) {
            return;
        }
        g->host_state = GEN5W_USB_RESET;
        g->enum_deadline_ms = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) +
                              GEN5W_USB_ENUM_TIMEOUT_MS;
        gadget_reg(g, DCFG) &= ~DCFG_DEVADDR_MASK;
        gadget_reg(g, DSTS) = 0; /* High speed */
        dwc2_raise_global_irq(s, GINTSTS_USBRST);
        trace_usb_dwc2_gadget_stage("USB reset");
        break;
    case GEN5W_USB_RESET:
        if (!(s->gintsts & GINTSTS_USBRST)) {
            g->host_state = GEN5W_USB_ENUM_DONE;
            dwc2_raise_global_irq(s, GINTSTS_ENUMDONE);
            trace_usb_dwc2_gadget_stage("high-speed enumeration");
        }
        break;
    case GEN5W_USB_ENUM_DONE:
        if (!(s->gintsts & GINTSTS_ENUMDONE)) {
            g->host_state = GEN5W_USB_SETUP;
        }
        break;
    case GEN5W_USB_SETUP:
        gen5w_usb_setup(s);
        break;
    case GEN5W_USB_DATA_IN:
        gen5w_usb_control_in(s, false);
        break;
    case GEN5W_USB_STATUS_IN:
        gen5w_usb_control_in(s, true);
        break;
    case GEN5W_USB_STATUS_OUT:
        /* The vendor buffer-DMA driver retains SUPCNT and replaces the
         * 24-byte setup buffer with a max-packet status buffer. */
        if (!(gadget_reg(g, DIEPINT(0)) & DXEPINT_XFERCOMPL) &&
            gen5w_usb_ready(g, 0, false) &&
            (!(gadget_reg(g, DOEPTSIZ0) & DOEPTSIZ0_SUPCNT_MASK) ||
             gen5w_usb_size(g, 0, false) != 24)) {
            gen5w_usb_complete(s, 0, false, 0);
            gen5w_usb_next_request(s);
        }
        break;
    case GEN5W_USB_CONFIGURED:
        gen5w_usb_bulk_out(s);
        if (g->attached) {
            gen5w_usb_bulk_in(s);
        }
        if (!g->to_host->len) {
            return;
        }
        break;
    }
    gen5w_usb_schedule(s);
}

static int gen5w_usb_can_read(void *opaque)
{
    DWC2State *s = opaque;
    DWC2Gen5WGadget *g = s->gadget;

    return GEN5W_ADB_MAX_PAYLOAD + GEN5W_ADB_HEADER_SIZE -
           (g->from_host->len - g->from_host_offset);
}

static void gen5w_usb_read(void *opaque, const uint8_t *buf, int len)
{
    DWC2State *s = opaque;
    DWC2Gen5WGadget *g = s->gadget;

    if (g->from_host_offset >= 65536) {
        g_byte_array_remove_range(g->from_host, 0, g->from_host_offset);
        g->from_host_offset = 0;
    }
    g_byte_array_append(g->from_host, buf, len);
    gen5w_usb_schedule(s);
}

static void gen5w_usb_event(void *opaque, QEMUChrEvent event)
{
    DWC2State *s = opaque;
    DWC2Gen5WGadget *g = s->gadget;

    switch (event) {
    case CHR_EVENT_OPENED:
        g->attached = true;
        g->attach_ready_ms = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) +
                             GEN5W_USB_DEBOUNCE_MS;
        gen5w_usb_session(s);
        gen5w_usb_schedule(s);
        trace_usb_dwc2_gadget_stage("virtual cable connected");
        break;
    case CHR_EVENT_CLOSED:
        g->attached = false;
        g->attach_ready_ms = 0;
        if (g->device_mode && g->host_state != GEN5W_USB_DISCONNECTED) {
            s->gotgint |= GOTGINT_SES_END_DET;
            dwc2_raise_global_irq(s, GINTSTS_OTGINT);
        }
        gen5w_usb_session(s);
        gen5w_usb_clear_transfers(g);
        trace_usb_dwc2_gadget_stage("virtual cable disconnected");
        break;
    default:
        break;
    }
}

static void gen5w_usb_gadget_realize(DWC2State *s)
{
    DWC2Gen5WGadget *g;

    if (!qemu_chr_fe_backend_connected(&s->adb)) {
        return;
    }
    s->gadget = g = g_new0(DWC2Gen5WGadget, 1);
    g->timer = timer_new_ms(QEMU_CLOCK_VIRTUAL, gen5w_usb_host_step, s);
    g->from_host = g_byte_array_new();
    g->to_host = g_byte_array_new();
    qemu_chr_fe_set_handlers(&s->adb, gen5w_usb_can_read, gen5w_usb_read,
                             gen5w_usb_event, NULL, s, NULL, true);
}

static void gen5w_usb_gadget_unrealize(DWC2State *s)
{
    DWC2Gen5WGadget *g = s->gadget;

    if (g) {
        qemu_chr_fe_deinit(&s->adb, false);
        timer_free(g->timer);
        g_byte_array_unref(g->from_host);
        g_byte_array_unref(g->to_host);
        g_clear_pointer(&s->gadget, g_free);
    }
}

static void gen5w_usb_gadget_reset(DWC2State *s)
{
    DWC2Gen5WGadget *g = s->gadget;

    g->device_mode = false;
    gen5w_usb_clear_transfers(g);
    gen5w_usb_reset_registers(g);
    gen5w_usb_session(s);
    s->ghwcfg2 &= ~(GHWCFG2_OP_MODE_MASK | GHWCFG2_NUM_DEV_EP_MASK |
                    GHWCFG2_HS_PHY_TYPE_MASK | GHWCFG2_FS_PHY_TYPE_MASK);
    s->ghwcfg2 |= GHWCFG2_OP_MODE_NO_HNP_SRP_CAPABLE |
                  (15 << GHWCFG2_NUM_DEV_EP_SHIFT) |
                  (GHWCFG2_HS_PHY_TYPE_UTMI << GHWCFG2_HS_PHY_TYPE_SHIFT) |
                  (GHWCFG2_FS_PHY_TYPE_SHARED_UTMI << GHWCFG2_FS_PHY_TYPE_SHIFT);
    s->ghwcfg4 = GHWCFG4_UTMI_PHY_DATA_WIDTH_16 |
                 (15 << GHWCFG4_NUM_IN_EPS_SHIFT) | GHWCFG4_DED_FIFO_EN;
}

static void gen5w_usb_gadget_write(DWC2State *s, hwaddr addr, uint32_t val)
{
    DWC2Gen5WGadget *g = s->gadget;
    uint32_t *reg = &gadget_reg(g, addr);
    unsigned offset = addr & 0x1f;

    trace_usb_dwc2_gadget_reg(addr, val, true);
    if (addr == DAINT || addr == DSTS) {
        return;
    }
    if (addr >= DIEPCTL(0) && offset == 8) {
        *reg &= ~val; /* Endpoint interrupts are W1C */
    } else if (addr >= DIEPCTL(0) && !offset) {
        uint32_t nak = *reg & DXEPCTL_NAKSTS;
        uint32_t enabled = *reg & DXEPCTL_EPENA;

        if (val & DXEPCTL_CNAK) {
            nak = 0;
        } else if (val & DXEPCTL_SNAK) {
            nak = DXEPCTL_NAKSTS;
        }
        if (val & DXEPCTL_EPDIS) {
            val &= ~DXEPCTL_EPENA;
            if (enabled) {
                gadget_reg(g, addr + 8) |= DXEPINT_EPDISBLD;
            }
        }
        *reg = (val & ~(DXEPCTL_EPDIS | DXEPCTL_NAKSTS |
                        DXEPCTL_SNAK | DXEPCTL_CNAK)) | nak;
    } else if (addr == DCTL) {
        bool pulled_up = !(*reg & DCTL_SFTDISCON);
        uint32_t nak = *reg & (DCTL_GOUTNAKSTS | DCTL_GNPINNAKSTS);

        if (val & DCTL_SGOUTNAK) {
            nak |= DCTL_GOUTNAKSTS;
            s->gintsts |= GINTSTS_GOUTNAKEFF;
        }
        if (val & DCTL_CGOUTNAK) {
            nak &= ~DCTL_GOUTNAKSTS;
            s->gintsts &= ~GINTSTS_GOUTNAKEFF;
        }
        if (val & DCTL_SGNPINNAK) {
            nak |= DCTL_GNPINNAKSTS;
            s->gintsts |= GINTSTS_GINNAKEFF;
        }
        if (val & DCTL_CGNPINNAK) {
            nak &= ~DCTL_GNPINNAKSTS;
            s->gintsts &= ~GINTSTS_GINNAKEFF;
        }
        *reg = (val & ~(DCTL_SGOUTNAK | DCTL_CGOUTNAK |
                        DCTL_SGNPINNAK | DCTL_CGNPINNAK |
                        DCTL_GOUTNAKSTS | DCTL_GNPINNAKSTS)) | nak;
        if (pulled_up && (val & DCTL_SFTDISCON) &&
            g->host_state != GEN5W_USB_DISCONNECTED) {
            qemu_chr_fe_disconnect(&s->adb);
        } else if (!pulled_up && !(val & DCTL_SFTDISCON) && g->attached) {
            g->attach_ready_ms = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) +
                                 GEN5W_USB_DEBOUNCE_MS;
            timer_del(g->timer);
        }
    } else {
        *reg = val;
    }
    gen5w_usb_update_irq(s);
    gen5w_usb_schedule(s);
}

static uint32_t gen5w_usb_gadget_read(DWC2State *s, hwaddr addr)
{
    DWC2Gen5WGadget *g = s->gadget;
    uint32_t val = gadget_reg(g, addr);

    if (addr >= DTXFSTS(0) && addr <= DTXFSTS(15) &&
        (addr & 0x1f) == 0x18) {
        val = GEN5W_USB_FIFO_WORDS;
    } else if (addr == DSTS && g->attached &&
               g->host_state >= GEN5W_USB_ENUM_DONE) {
        val |= DSTS_SOFFN((qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) * 8) &
                         DSTS_SOFFN_LIMIT);
    }
    trace_usb_dwc2_gadget_reg(addr, val, false);
    return val;
}

static int gen5w_usb_pre_save(void *opaque)
{
    DWC2State *s = opaque;

    return s->gadget && s->gadget->attached ? -EBUSY : 0;
}

static bool gen5w_usb_gadget_needed(void *opaque)
{
    DWC2State *s = opaque;

    return s->gadget != NULL;
}

static int gen5w_usb_gadget_pre_load(void *opaque)
{
    DWC2State *s = opaque;

    return s->gadget && !s->gadget->attached ? 0 : -EINVAL;
}

static const VMStateDescription gen5w_usb_gadget_registers = {
    .name = "dwc2/gen5w-gadget/registers",
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(reg, DWC2Gen5WGadget, GEN5W_USB_DEVICE_WORDS),
        VMSTATE_UINT32_ARRAY(fifo, DWC2Gen5WGadget, 15),
        VMSTATE_BOOL(device_mode, DWC2Gen5WGadget),
        VMSTATE_END_OF_LIST()
    },
};

static const VMStateDescription gen5w_usb_gadget_vmstate = {
    .name = "dwc2/gen5w-gadget",
    .version_id = 1,
    .minimum_version_id = 1,
    .needed = gen5w_usb_gadget_needed,
    .pre_load = gen5w_usb_gadget_pre_load,
    .fields = (const VMStateField[]) {
        VMSTATE_STRUCT_POINTER(gadget, DWC2State,
                               gen5w_usb_gadget_registers, DWC2Gen5WGadget),
        VMSTATE_END_OF_LIST()
    },
};
