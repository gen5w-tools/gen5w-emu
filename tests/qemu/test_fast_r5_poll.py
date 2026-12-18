#!/usr/bin/env python3
"""An owned R5 poll loop wakes on its virtual deadline or a timer write."""
import argparse
from pathlib import Path
import platform
import struct
import subprocess
import tempfile
import time

from test_supervisor import QMP, connect


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    args = parser.parse_args()
    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        return

    with tempfile.TemporaryDirectory(prefix='g5w-r5-poll-') as directory:
        root = Path(directory)
        rom = root / 'poll.bin'
        # movw/movt r3, timer; mov r0, #0x100000; ldr/cmp/blo;
        # store the observed counter in DDR, then park.
        code = (0xe3033000, 0xe3413b93, 0xe3a00601,
                0xe5932014, 0xe1520000, 0x3afffffc,
                0xe3001100, 0xe3421100, 0xe5812000, 0xe320f003, 0xeafffffd)
        rom.write_bytes(struct.pack(f'<{len(code)}I', *code).ljust(131072, b'\0'))

        for reprogram in (False, True):
            log = root / 'trace'
            command = [
                str(args.qemu.resolve()),
                '-M', f'gen5w-tcc803x-v1,r5-rom={rom},fast-mode=on',
                '-m', '4G', '-smp', '3', '-display', 'none', '-serial', 'null',
                '-monitor', 'none', '-S', '-trace', 'enable=gen5w_r5_poll_wait',
                '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                '-qtest', f'unix:{root}/qtest,server=on,wait=off',
            ]
            with log.open('w') as trace:
                process = subprocess.Popen(command, stdout=trace, stderr=trace)
                qmp = None
                try:
                    qmp = QMP(root / 'qmp')
                    with connect(root / 'qtest') as client, client.makefile('rwb') as io:
                        def call(command):
                            io.write((command + '\n').encode())
                            io.flush()
                            reply = io.readline().decode().strip()
                            assert reply.startswith('OK'), reply
                            return reply

                        # 24 MHz input, prescaled to 1 MHz in the reprogram run.
                        clock = 0x65000017 if reprogram else 0x65000000
                        call(f'writel 0x1b931078 {clock:#x}')
                        call('writel 0x1b933000 0x01000000')
                        qmp.command('cont')
                        timeout = time.monotonic() + 3
                        while 'gen5w_r5_poll_wait' not in log.read_text():
                            assert time.monotonic() < timeout, log.read_text()
                            time.sleep(.002)
                        if reprogram:
                            call('writel 0x1b933004 0x110000')
                        value = 0
                        while value == 0:
                            value = int(call('readl 0x21000100').split()[1], 0)
                            assert time.monotonic() < timeout, log.read_text()
                            time.sleep(.002)
                        assert value >= (0x110000 if reprogram else 0x100000)
                finally:
                    if qmp:
                        qmp.command('quit')
                        qmp.close()
                    else:
                        process.terminate()
                    process.wait(timeout=5)

    print('R5 timer polling resumes at the virtual deadline and after reprogramming')


if __name__ == '__main__':
    main()
