"""Keep function observations bound to the task and stack that made the call."""
import importlib.util
from pathlib import Path
import struct
import unittest

SPEC = importlib.util.spec_from_file_location('trace', Path(__file__).resolve().parents[1] /
                                             'scripts/runtime/kernel_function_trace.py')
trace = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(trace)

ENTRY, RETURN, SP, TASK = 0xc0100000, 0xc0200000, 0xc1001f00, 0xc2000000


def bank(pc, sp=SP, r0=0, lr=RETURN, cmd=0xc0048000, arg=0x1000, psr=0x13):
    regs = {i: 0 for i in range(16)}
    regs.update({0: r0, 1: cmd, 2: arg, 13: sp, 14: lr, 15: pc})
    return ' '.join(f'R{i:02}={v:08x}' for i, v in regs.items()) + f' PSR={psr:08x}'


class Debugger:
    def __init__(self):
        self.commands = []
        self.memory = {ENTRY: bytes.fromhex('0dc0a0e1'),
                       (SP & ~8191)+12: struct.pack('<I', TASK),
                       TASK+0x320: struct.pack('<I', 150),
                       TASK+0x324: struct.pack('<I', 150),
                       TASK+0x410: b'surfaceflinger\0\0', 0x1000: b'\x0b\0\0\0'}
        self.step = 'T05'

    def command(self, cmd):
        self.commands.append(cmd)
        if cmd.startswith('m'):
            address, size = (int(v, 16) for v in cmd[1:].split(','))
            data = self.memory.get(address, b'')
            return data[:size].hex() if len(data) >= size else 'E14'
        return self.step if cmd == 's' else 'OK'


class KernelFunctionTraceTests(unittest.TestCase):
    def setUp(self):
        self.debugger, self.events = Debugger(), []
        self.profile = dict(max_calls=2, task_layout=dict(thread_info_task=12,
                            pid=0x320, tgid=0x324, comm=0x410), functions=[
                            dict(name='ioctl', address=hex(ENTRY),
                                 instruction_hex='0dc0a0e1', ioctl=True)])
        self.observer = trace.KernelFunctionTrace(self.debugger, self.profile, self.events.append)

    def test_signed_return_and_buffer_before_after(self):
        self.assertTrue(self.observer.stop(bank(ENTRY)))
        self.debugger.memory[0x1000] = b'\x0b\0\x01\0'
        self.assertTrue(self.observer.stop(bank(RETURN, r0=0xfffffff4)))
        self.assertEqual(self.events[0]['buffer']['hex'], '0b000000')
        self.assertEqual(self.events[1]['buffer']['hex'], '0b000100')
        self.assertEqual(self.events[1]['result'], -12)
        self.assertEqual(self.observer.pending, [])
        self.assertNotIn(RETURN, self.observer.breakpoints)
        self.assertTrue(all(c[0] in 'mZzs' for c in self.debugger.commands))

    def test_shared_return_cannot_complete_another_task_or_stack(self):
        self.observer.stop(bank(ENTRY))
        self.debugger.memory[TASK+0x320] = struct.pack('<I', 151)
        self.observer.stop(bank(RETURN))
        self.assertEqual(len(self.events), 1)
        self.debugger.memory[TASK+0x320] = struct.pack('<I', 150)
        self.observer.stop(bank(RETURN, sp=SP-4))
        self.assertEqual(len(self.events), 1)
        self.observer.stop(bank(RETURN))
        self.assertEqual(len(self.events), 2)

    def test_limit_drains_pending_returns(self):
        self.observer.limit = 1
        self.observer.stop(bank(ENTRY))
        self.assertEqual(self.observer.breakpoints, {RETURN})
        self.observer.stop(bank(RETURN))
        self.assertEqual(self.observer.breakpoints, set())

    def test_wrong_instruction_fails_before_step(self):
        self.debugger.memory[ENTRY] = b'\0'*4
        with self.assertRaisesRegex(ValueError, 'instruction'):
            self.observer.stop(bank(ENTRY))
        self.assertNotIn('s', self.debugger.commands)
        self.assertEqual(self.events, [])

    def test_unavailable_ioctl_buffer_is_explicit(self):
        self.observer.stop(bank(ENTRY, arg=0x2000))
        self.assertIn('error', self.events[0]['buffer'])
        self.assertNotIn('hex', self.events[0]['buffer'])

    def test_wrong_mode_and_step_error_stop_observation(self):
        with self.assertRaisesRegex(ValueError, 'SVC'):
            self.observer.stop(bank(ENTRY, psr=0x33))
        self.debugger.step = 'E01'
        with self.assertRaisesRegex(RuntimeError, 'single step'):
            self.observer.stop(bank(ENTRY))


if __name__ == '__main__':
    unittest.main()
