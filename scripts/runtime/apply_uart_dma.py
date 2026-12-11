"""Connect PL011 DMA requests to the pinned QEMU PL08x controller."""
from pathlib import Path


def apply(source):
    source = Path(source)

    def edit(name, old, new):
        path = source / name
        contents = path.read_text()
        if new in contents:
            return
        if contents.count(old) != 1:
            raise RuntimeError(f'UART DMA anchor changed: {name}')
        path.write_text(contents.replace(old, new))

    uart = 'hw/char/pl011.c'
    rx_burst_installed = 'static void pl011_rx_timeout' in (source / uart).read_text()
    edit('include/hw/char/pl011.h', '    qemu_irq irq[6];',
         '    qemu_irq irq[6];\n    qemu_irq dma_tx, dma_rx;')
    if 'static void pl011_update_dma' not in (source / uart).read_text():
        edit(uart, 'static bool pl011_loopback_enabled(PL011State *s)',
         '''static void pl011_update_dma(PL011State *s)
{
    bool enabled = s->cr & CR_UARTEN;

    /* Synchronous writes leave space in the TX FIFO. */
    qemu_set_irq(s->dma_tx, enabled && (s->cr & CR_TXE) && (s->dmacr & 2));
    qemu_set_irq(s->dma_rx, enabled && (s->cr & CR_RXE) &&
                            (s->dmacr & 1) && s->read_count != 0);
}

static bool pl011_loopback_enabled(PL011State *s)''')
    if not rx_burst_installed:
        edit(uart, '    s->flags |= PL011_FLAG_RXFE;\n}\n',
             '    s->flags |= PL011_FLAG_RXFE;\n    pl011_update_dma(s);\n}\n')
        edit(uart, '        pl011_update(s);\n    }\n}\n\nstatic void pl011_loopback_tx',
             '        pl011_update(s);\n    }\n    pl011_update_dma(s);\n'
             '}\n\nstatic void pl011_loopback_tx')
    edit(uart, '    s->rsr = c >> 8;\n    pl011_update(s);',
         '    s->rsr = c >> 8;\n    pl011_update(s);\n    pl011_update_dma(s);')
    edit(uart, '        s->cr = value;\n',
         '        s->cr = value;\n        pl011_update_dma(s);\n')
    edit(uart, '''        s->dmacr = value;
        if (value & 3) {
            qemu_log_mask(LOG_UNIMP, "pl011: DMA not implemented\\n");
        }
''', '''        s->dmacr = value;
        if (((value & 2) && !s->dma_tx) || ((value & 1) && !s->dma_rx)) {
            qemu_log_mask(LOG_UNIMP, "pl011: unconnected DMA request\\n");
        }
        pl011_update_dma(s);
''')
    edit(uart, '    s->clk = qdev_init_clock_in(DEVICE(obj),',
         '''    qdev_init_gpio_out_named(DEVICE(obj), &s->dma_tx, "dma-tx", 1);
    qdev_init_gpio_out_named(DEVICE(obj), &s->dma_rx, "dma-rx", 1);
    s->clk = qdev_init_clock_in(DEVICE(obj),''')

    if not rx_burst_installed:
        # Apply the FIFO burst watermark on UART2 so the PL011 idle
        # interrupt can deliver a short or partially DMA-transferred packet.
        edit('include/hw/char/pl011.h', '    bool migrate_clk;',
             '    bool migrate_clk;\n    QEMUTimer *rx_timeout;')
        edit('include/hw/char/pl011.h', 'DeviceState *pl011_create(hwaddr addr, qemu_irq irq, Chardev *chr);',
             'DeviceState *pl011_create(hwaddr addr, qemu_irq irq, Chardev *chr);\n'
             'void pl011_enable_rx_burst(DeviceState *dev);')
        edit(uart, '#include "qemu/osdep.h"', '#include "qemu/osdep.h"\n#include "qemu/timer.h"')
        edit(uart, '    qemu_set_irq(s->dma_rx, enabled && (s->cr & CR_RXE) &&\n'
             '                            (s->dmacr & 1) && s->read_count != 0);',
             '''    unsigned watermark = 1;

    if (s->rx_timeout && (s->lcr & LCR_FEN)) {
        static const uint8_t watermarks[] = { 2, 4, 8, 12, 14, 14, 14, 14 };
        watermark = watermarks[(s->ifl >> 3) & 7];
    }
    qemu_set_irq(s->dma_rx, enabled && (s->cr & CR_RXE) &&
                            (s->dmacr & 1) && s->read_count >= watermark);''')
        edit(uart, 'static void pl011_fifo_rx_put(void *opaque, uint32_t value)',
             '''static void pl011_rx_timeout(void *opaque)
{
    PL011State *s = opaque;

    if (s->read_count && (s->cr & CR_UARTEN) && (s->cr & CR_RXE)) {
        s->int_level |= INT_RT;
        pl011_update(s);
    }
}

void pl011_enable_rx_burst(DeviceState *dev)
{
    PL011State *s = PL011(dev);

    s->rx_timeout = timer_new_ns(QEMU_CLOCK_VIRTUAL, pl011_rx_timeout, s);
}

static void pl011_arm_rx_timeout(PL011State *s)
{
    uint64_t uartclk = clock_get_hz(s->clk);
    uint32_t divisor = 64 * s->ibrd + s->fbrd;

    if (!s->rx_timeout || !divisor || !s->read_count ||
        !(s->cr & CR_UARTEN) || !(s->cr & CR_RXE)) {
        return;
    }
    /* Use the board UART's 48 MHz input when the clock is unconnected. */
    uint64_t ns = muldiv64(8 * divisor, NANOSECONDS_PER_SECOND,
                           uartclk ? uartclk : 48000000);
    timer_mod_ns(s->rx_timeout, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + ns);
}

static void pl011_fifo_rx_put(void *opaque, uint32_t value)''')
        edit(uart, '    pl011_update_dma(s);\n}\n\nstatic void pl011_loopback_tx',
             '    pl011_update_dma(s);\n    pl011_arm_rx_timeout(s);\n}\n\nstatic void pl011_loopback_tx')
        edit(uart, '        s->flags |= PL011_FLAG_RXFE;\n    }',
             '''        s->flags |= PL011_FLAG_RXFE;
        if (s->rx_timeout) {
            timer_del(s->rx_timeout);
            s->int_level &= ~INT_RT;
        }
    }''')
        edit(uart, '    s->flags |= PL011_FLAG_RXFE;\n    pl011_update_dma(s);',
             '''    s->flags |= PL011_FLAG_RXFE;
    if (s->rx_timeout) {
        timer_del(s->rx_timeout);
        s->int_level &= ~INT_RT;
    }
    pl011_update_dma(s);''')
        edit(uart, '        s->ifl = value;\n        pl011_set_read_trigger(s);',
             '        s->ifl = value;\n        pl011_set_read_trigger(s);\n        pl011_update_dma(s);')
        edit(uart, '        s->int_level &= ~value;\n        pl011_update(s);',
             '''        s->int_level &= ~value;
        if (value & INT_RT) {
            pl011_arm_rx_timeout(s);
        }
        pl011_update(s);''')
        edit(uart, 'static const VMStateDescription vmstate_pl011 = {',
             '''static bool pl011_rx_timeout_needed(void *opaque)
{
    PL011State *s = opaque;

    return s->rx_timeout != NULL;
}

static int pl011_pre_load(void *opaque)
{
    PL011State *s = opaque;

    if (s->rx_timeout) {
        timer_del(s->rx_timeout);
    }
    return 0;
}

static const VMStateDescription vmstate_pl011_rx_timeout = {
    .name = "pl011/rx-timeout",
    .version_id = 1,
    .minimum_version_id = 1,
    .needed = pl011_rx_timeout_needed,
    .fields = (const VMStateField[]) {
        VMSTATE_TIMER_PTR(rx_timeout, PL011State),
        VMSTATE_END_OF_LIST()
    }
};

static const VMStateDescription vmstate_pl011 = {''')
        edit(uart, '    .post_load = pl011_post_load,',
             '    .pre_load = pl011_pre_load,\n    .post_load = pl011_post_load,')
        edit(uart, '        &vmstate_pl011_clock,', '        &vmstate_pl011_clock,\n        &vmstate_pl011_rx_timeout,')
        edit(uart, 'static void pl011_class_init(ObjectClass *oc, const void *data)',
             '''static void pl011_finalize(Object *obj)
{
    PL011State *s = PL011(obj);

    if (s->rx_timeout) {
        timer_free(s->rx_timeout);
    }
}

static void pl011_class_init(ObjectClass *oc, const void *data)''')
        edit(uart, '    .instance_init = pl011_init,',
             '    .instance_init = pl011_init,\n    .instance_finalize = pl011_finalize,')

    dma = 'hw/dma/pl080.c'
    edit('include/hw/dma/pl080.h', '    uint32_t req_single;',
         '    QEMUBH *request_bh;\n    uint32_t req_single;')
    edit(dma, '#include "qemu/module.h"',
         '#include "qemu/module.h"\n#include "qemu/main-loop.h"')
    edit(dma, 'static uint64_t pl080_read(void *opaque,',
         '''static void pl080_run_requests(void *opaque)
{
    PL080State *s = opaque;

    pl080_run(s);
    pl080_update(s);
}

static void pl080_request(void *opaque, int line, int level)
{
    PL080State *s = opaque;
    uint32_t bit = 1u << line;

    if (!level) {
        s->req_single &= ~bit;
    } else if (!(s->req_single & bit)) {
        s->req_single |= bit;
        /* Run after the requesting peripheral has exited MMIO. */
        qemu_bh_schedule(s->request_bh);
    }
}

static uint64_t pl080_read(void *opaque,''')
    edit(dma, '    s->req_single = 0;',
         '    qemu_bh_cancel(s->request_bh);\n    s->req_single = 0;')
    edit(dma, '    s->nchannels = 8;',
         '''    s->request_bh = qemu_bh_new(pl080_run_requests, s);
    qdev_init_gpio_in_named(DEVICE(obj), pl080_request, "request", 16);
    s->nchannels = 8;''')
    edit(dma, 'static void pl080_realize(DeviceState *dev, Error **errp)',
         '''static void pl080_finalize(Object *obj)
{
    PL080State *s = PL080(obj);

    qemu_bh_delete(s->request_bh);
}

static void pl080_realize(DeviceState *dev, Error **errp)''')
    edit(dma, '    .instance_init = pl080_init,',
         '    .instance_init = pl080_init,\n    .instance_finalize = pl080_finalize,')
