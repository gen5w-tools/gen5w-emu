"""Welcome-video UART trigger and PL011 observer regression tests."""
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    'uart_tx_watch', ROOT / 'scripts/runtime/apply_uart_tx_watch.py')
watch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watch)


class MicomWelcomeTests(unittest.TestCase):
    def test_protocol_parser(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / 'welcome-parser'
            subprocess.run([
                'cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                '-I', str(ROOT / 'runtime/qemu/hw/arm'),
                str(ROOT / 'tests/diagnostics/micom-welcome-parser.c'),
                '-o', str(binary),
            ], check=True)
            subprocess.run([str(binary)], check=True)

    def test_tx_hook_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            header = source / 'include/hw/char/pl011.h'
            uart = source / 'hw/char/pl011.c'
            header.parent.mkdir(parents=True)
            uart.parent.mkdir(parents=True)
            header.write_text(
                '#define PL011_FIFO_DEPTH 16\n'
                'struct PL011State {\n'
                '    uint8_t padding_for_rust[16];\n'
                '};\n'
                'void pl011_enable_rx_burst(DeviceState *dev);\n')
            uart.write_text(
                'static void pl011_arm_rx_timeout(PL011State *s) {}\n'
                'static void pl011_write_txdata(PL011State *s, uint8_t data) {\n'
                '    qemu_chr_fe_write_all(&s->chr, &data, 1);\n'
                '}\n')
            watch.apply(source)
            first = (header.read_text(), uart.read_text())
            watch.apply(source)
            self.assertEqual(first, (header.read_text(), uart.read_text()))
            self.assertIn('PL011TxHandler tx_handler;', first[0])
            self.assertIn('s->tx_handler(s->tx_opaque, data);', first[1])


if __name__ == '__main__':
    unittest.main()
