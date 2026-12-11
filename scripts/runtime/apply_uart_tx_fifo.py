"""Keep a blocked UART2 backend from stalling PL011 MMIO and PL081 DMA."""
from pathlib import Path


def apply(source):
    source = Path(source)

    def edit(name, old, new):
        path = source / name
        contents = path.read_text()
        if new in contents:
            return
        if contents.count(old) != 1:
            raise RuntimeError(f'UART TX FIFO anchor changed: {name}')
        path.write_text(contents.replace(old, new))

    uart = 'hw/char/pl011.c'
    header = 'include/hw/char/pl011.h'
    edit(header, '    void *tx_opaque;',
         '''    void *tx_opaque;
    bool tx_buffered;
    uint8_t tx_fifo[PL011_FIFO_DEPTH];
    uint8_t tx_count;
    guint tx_watch;''')
    edit(header, '                          void *opaque);',
         '''                          void *opaque);
void pl011_enable_tx_fifo(DeviceState *dev);''')
    edit(uart, '#define PL011_FLAG_RXFE 0x10',
         '''#define PL011_FLAG_RXFE 0x10
#define PL011_FLAG_BUSY  0x08''')
    edit(uart, '''    /* Synchronous writes leave space in the TX FIFO. */
    qemu_set_irq(s->dma_tx, enabled && (s->cr & CR_TXE) && (s->dmacr & 2));
    unsigned watermark = 1;''',
         '''    unsigned watermark = 1;

    qemu_set_irq(s->dma_tx, enabled && (s->cr & CR_TXE) &&
                            (s->dmacr & 2) && !(s->flags & PL011_FLAG_TXFF));''')
    edit(uart, '''static inline void pl011_reset_tx_fifo(PL011State *s)
{
    /* Reset FIFO flags */
    s->flags &= ~PL011_FLAG_TXFF;
    s->flags |= PL011_FLAG_TXFE;
}''',
         '''static void pl011_update_tx_flags(PL011State *s)
{
    s->flags &= ~(PL011_FLAG_TXFF | PL011_FLAG_TXFE | PL011_FLAG_BUSY);
    if (s->tx_count == 0) {
        s->flags |= PL011_FLAG_TXFE;
    } else {
        s->flags |= PL011_FLAG_BUSY;
        if (s->tx_count == pl011_get_fifo_depth(s)) {
            s->flags |= PL011_FLAG_TXFF;
        }
    }
    pl011_update_dma(s);
}

static void pl011_cancel_tx_watch(PL011State *s)
{
    if (s->tx_watch) {
        g_source_remove(s->tx_watch);
        s->tx_watch = 0;
    }
}

static void pl011_reset_tx_fifo(PL011State *s)
{
    pl011_cancel_tx_watch(s);
    s->tx_count = 0;
    pl011_update_tx_flags(s);
}

void pl011_enable_tx_fifo(DeviceState *dev)
{
    PL011(dev)->tx_buffered = true;
}''')
    edit(uart, 'static void pl011_write_txdata(PL011State *s, uint8_t data)',
         '''static gboolean pl011_tx_ready(void *unused, GIOCondition condition,
                               void *opaque);

static bool pl011_watch_tx(PL011State *s)
{
    s->tx_watch = qemu_chr_fe_add_watch(&s->chr, G_IO_OUT | G_IO_HUP | G_IO_ERR,
                                        pl011_tx_ready, s);
    return s->tx_watch != 0;
}

static void pl011_flush_tx(PL011State *s, bool wait_for_backend)
{
    unsigned sent = 0;

    while (sent < s->tx_count) {
        uint8_t data = s->tx_fifo[sent];
        int ret = qemu_chr_fe_write(&s->chr, &data, 1);

        if ((ret == 0 || (ret < 0 && errno == EAGAIN)) &&
            wait_for_backend && pl011_watch_tx(s)) {
            break;
        }

        /* As with the synchronous path, a disconnected sink discards TX. */
        if (s->tx_handler) {
            s->tx_handler(s->tx_opaque, data);
        }
        pl011_loopback_tx(s, data);
        sent++;
    }

    s->tx_count -= sent;
    memmove(s->tx_fifo, s->tx_fifo + sent, s->tx_count);
    if (sent && !s->tx_count) {
        s->int_level |= INT_TX;
    }
    pl011_update_tx_flags(s);
    pl011_update(s);
}

static gboolean pl011_tx_ready(void *unused, GIOCondition condition,
                               void *opaque)
{
    PL011State *s = opaque;

    s->tx_watch = 0;
    pl011_flush_tx(s, !(condition & (G_IO_HUP | G_IO_ERR | G_IO_NVAL)));
    return G_SOURCE_REMOVE;
}

static void pl011_write_txdata(PL011State *s, uint8_t data)''')
    edit(uart, '''    /*
     * XXX this blocks entire thread. Rewrite to use''',
         '''    if (s->tx_buffered) {
        if (s->tx_count == pl011_get_fifo_depth(s)) {
            return;
        }
        s->tx_fifo[s->tx_count++] = data;
        if (s->tx_watch) {
            pl011_update_tx_flags(s);
        } else {
            pl011_flush_tx(s, true);
        }
        return;
    }

    /*
     * XXX this blocks entire thread. Rewrite to use''')
    edit(uart, '''    s->fbrd &= FBRD_MASK;

    return 0;''',
         '''    s->fbrd &= FBRD_MASK;

    if (s->tx_count > pl011_get_fifo_depth(s) ||
        (s->tx_count && !s->tx_buffered)) {
        return -1;
    }
    if (s->tx_count && !pl011_watch_tx(s)) {
        pl011_flush_tx(s, false);
    }
    return 0;''')
    edit(uart, '''    if (s->rx_timeout) {
        timer_del(s->rx_timeout);
    }
    return 0;''',
         '''    pl011_cancel_tx_watch(s);
    s->tx_count = 0;
    if (s->rx_timeout) {
        timer_del(s->rx_timeout);
    }
    return 0;''')
    edit(uart, 'static const VMStateDescription vmstate_pl011 = {',
         '''static bool pl011_tx_fifo_needed(void *opaque)
{
    PL011State *s = opaque;

    return s->tx_count != 0;
}

static const VMStateDescription vmstate_pl011_tx_fifo = {
    .name = "pl011/tx-fifo",
    .version_id = 1,
    .minimum_version_id = 1,
    .needed = pl011_tx_fifo_needed,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT8(tx_count, PL011State),
        VMSTATE_UINT8_ARRAY(tx_fifo, PL011State, PL011_FIFO_DEPTH),
        VMSTATE_END_OF_LIST()
    }
};

static const VMStateDescription vmstate_pl011 = {''')
    edit(uart, '        &vmstate_pl011_rx_timeout,',
         '        &vmstate_pl011_rx_timeout,\n        &vmstate_pl011_tx_fifo,')
    edit(uart, '''    PL011State *s = PL011(obj);

    if (s->rx_timeout) {
        timer_free''',
         '''    PL011State *s = PL011(obj);

    pl011_cancel_tx_watch(s);
    if (s->rx_timeout) {
        timer_free''')
    edit('chardev/char.c', '    } else if (res < 0) {\n        /*\n         * If a fatal error',
         '    } else if (res < 0 && errno != EAGAIN) {\n        /*\n         * If a fatal error')
