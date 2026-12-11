"""Allow board code to observe PL011 bytes after they reach the wire."""
from pathlib import Path


def apply(source):
    source = Path(source)

    def edit(name, old, new):
        path = source / name
        contents = path.read_text()
        if new in contents:
            return
        if contents.count(old) != 1:
            raise RuntimeError(f'UART TX watch anchor changed: {name}')
        path.write_text(contents.replace(old, new))

    header = 'include/hw/char/pl011.h'
    uart = 'hw/char/pl011.c'
    edit(header, '#define PL011_FIFO_DEPTH 16\n',
         '#define PL011_FIFO_DEPTH 16\n\n'
         'typedef void (*PL011TxHandler)(void *opaque, uint8_t byte);')
    edit(header, '    uint8_t padding_for_rust[16];',
         '    uint8_t padding_for_rust[16];\n'
         '    PL011TxHandler tx_handler;\n'
         '    void *tx_opaque;')
    edit(header, 'void pl011_enable_rx_burst(DeviceState *dev);',
         'void pl011_enable_rx_burst(DeviceState *dev);\n'
         'void pl011_set_tx_handler(DeviceState *dev, PL011TxHandler handler,\n'
         '                          void *opaque);')
    edit(uart, 'static void pl011_arm_rx_timeout(PL011State *s)',
         '''void pl011_set_tx_handler(DeviceState *dev, PL011TxHandler handler,
                          void *opaque)
{
    PL011State *s = PL011(dev);

    s->tx_handler = handler;
    s->tx_opaque = opaque;
}

static void pl011_arm_rx_timeout(PL011State *s)''')
    edit(uart, '    qemu_chr_fe_write_all(&s->chr, &data, 1);',
         '    qemu_chr_fe_write_all(&s->chr, &data, 1);\n'
         '    if (s->tx_handler) {\n'
         '        s->tx_handler(s->tx_opaque, data);\n'
         '    }')


if __name__ == '__main__':
    import sys
    apply(sys.argv[1])
