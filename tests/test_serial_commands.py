"""Completion requires a real shell response, including fragmented UART input."""
import importlib.util
from pathlib import Path
import unittest

SPEC = importlib.util.spec_from_file_location(
    'serial_commands', Path(__file__).resolve().parents[1]/'scripts/runtime/serial_commands.py')
serial = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(serial)


class SerialCommandTests(unittest.TestCase):
    def test_fragmented_prompt_echo_and_completion(self):
        exchange = serial.SerialCommands(['id', 'false'])
        exchange.feed(b'Booting Linux\r\n')
        self.assertFalse(exchange.pending)
        for byte in b'shell@board:/ $ ':
            exchange.feed(bytes([byte]))
        first = exchange.active
        self.assertIn(b'eval id;', exchange.pending)
        # Terminal echo contains the token but must not complete the command.
        exchange.feed(exchange.pending.replace(b'\n', b'\r\n'))
        self.assertEqual(exchange.results, [])
        for byte in f'uid=2000(shell)\r\n{first}:0\r\nshell@board:/ $ '.encode():
            exchange.feed(bytes([byte]))
        self.assertEqual(exchange.results[0]['exit'], 0)
        self.assertIn('uid=2000', exchange.results[0]['output'])
        self.assertIn(b'eval false;', exchange.pending)
        self.assertFalse(exchange.complete)
        exchange.feed(f'\n{exchange.active}:1\r\n'.encode())
        self.assertTrue(exchange.complete)
        self.assertEqual(exchange.results[1]['exit'], 1)

    def test_printk_interrupts_completion_newline(self):
        exchange = serial.SerialCommands(['cat /proc/mounts', 'id'])
        exchange.feed(b'shell@board:/ $ ')
        first = exchange.active
        exchange.feed(f'\n{first}:0'.encode())
        self.assertEqual(exchange.results, [])
        for byte in b'[   25.269529] HEVC driver initializing\r\n\r\nshell@board:/ $ ':
            exchange.feed(bytes([byte]))
        self.assertEqual(exchange.results[0]['exit'], 0)
        self.assertIn(b'eval id;', exchange.pending)

    def test_missing_completion_stays_incomplete(self):
        exchange = serial.SerialCommands(['sleep 100'])
        exchange.feed(b'shell@board:/ $ ')
        exchange.feed(b'kernel output\r\nshell@board:/ $ ')
        self.assertFalse(exchange.complete)
        self.assertEqual(exchange.results, [])

    def test_socket_partial_send_and_backpressure(self):
        class Connection:
            received = [b'shell@board:/ $ ']
            sent = b''
            blocked = True

            def recv(self, size):
                if self.received:
                    return self.received.pop(0)
                raise BlockingIOError()

            def send(self, data):
                if self.blocked:
                    self.blocked = False
                    raise BlockingIOError()
                self.sent += data[:3]
                return len(data[:3])

        exchange = serial.SerialCommands(['id'])
        connection = Connection()
        exchange.pump(connection)
        expected = exchange.pending
        self.assertTrue(expected)
        while exchange.pending:
            exchange.pump(connection)
        self.assertEqual(connection.sent, expected)


if __name__ == '__main__':
    unittest.main()
