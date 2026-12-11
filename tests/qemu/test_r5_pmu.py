#!/usr/bin/env python3
"""PMU MICOM user fields, timed SIL readiness, and guest-reset retention."""
import argparse
from pathlib import Path
import struct
import subprocess
import tempfile
import time
from test_supervisor import QMP, connect


PMU_MICOM_USER = 0x14400178
SIL_READY = 1 << 7
CORE_RESET_SIGNATURE = 0x5 << 12
TZC_WRITE_PROTECT = 0x7 << 28
UNRELATED_FIELDS = 0x00020005


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='g5w-r5-pmu-') as directory:
        root = Path(directory)
        rom = root / 'owned-wfi-rom.bin'
        rom.write_bytes(struct.pack('<II', 0xe320f003, 0xeafffffd).ljust(131072, b'\0'))
        command = [str(args.qemu.resolve()), '-M',
                   f'gen5w-tcc803x-v1,r5-rom={rom}', '-m', '4G', '-smp', '3',
                   '-nodefaults', '-display', 'none', '-serial', 'none',
                   '-monitor', 'none', '-S',
                   '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                   '-qtest', f'unix:{root}/qtest,server=on,wait=off']
        with (root / 'host.log').open('w') as log:
            process = subprocess.Popen(command, stdout=log, stderr=log)
            qmp = None
            try:
                qmp = QMP(root / 'qmp')
                with connect(root / 'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)

                    def call(text):
                        stream.write(text.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply

                    def read():
                        return int(call(f'readl {PMU_MICOM_USER:#x}').split()[1], 0)

                    def write(value):
                        call(f'writel {PMU_MICOM_USER:#x} {value:#x}')

                    # Object initialization and the reset profile both start
                    # with no core-reset signature before the guest writes one.
                    assert read() == 0
                    stored = CORE_RESET_SIGNATURE | TZC_WRITE_PROTECT | UNRELATED_FIELDS
                    write(stored | SIL_READY)
                    assert read() & ~SIL_READY == stored, hex(read())

                    # SIL readiness is derived from virtual time, not latched
                    # from the guest's write, and does not disturb stored fields.
                    qmp.command('cont')
                    time.sleep(.02)
                    qmp.command('stop')
                    assert read() == stored | SIL_READY

                    # The SDK's canonical signature survives the same legacy
                    # reset used by guest reset requests. Every unrelated field,
                    # including the TZC write-protect field, still clears.
                    qmp.command('system_reset')
                    assert read() & ~SIL_READY == CORE_RESET_SIGNATURE
                    qmp.command('system_reset')
                    assert read() & ~SIL_READY == CORE_RESET_SIGNATURE

                    # No hardware evidence supports retaining other field values.
                    non_signature = TZC_WRITE_PROTECT | UNRELATED_FIELDS | (0x4 << 12)
                    write(non_signature)
                    assert read() & ~SIL_READY == non_signature
                    qmp.command('system_reset')
                    assert read() & ~SIL_READY == 0
                qmp.command('quit')
                process.wait(timeout=5)
            finally:
                if qmp:
                    qmp.close()
                if process.poll() is None:
                    process.kill()
                    process.wait()
    print('PMU MICOM user readback, SIL timing, TZC fields and core-reset retention passed')


if __name__ == '__main__':
    main()
