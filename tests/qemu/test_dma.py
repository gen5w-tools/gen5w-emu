#!/usr/bin/env python3
"""Minimal board integration: real PL081 IDs, memory copy and combined SPI routes."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
from test_supervisor import QMP, connect


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    a = ap.parse_args()
    a.output.mkdir(exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='g5w-dma-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        argv = [str(a.qemu.resolve()), '-M', 'gen5w-tcc803x-v1,diagnostic-psci=on',
                '-accel', 'tcg,thread=single', '-m', '4G', '-nodefaults',
                '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
                '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                '-qtest', f'unix:{root}/qtest,server=on,wait=off']
        with (a.output / 'host.log').open('w') as log:
            p = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
            try:
                q = QMP(root / 'qmp')
                with connect(root / 'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)
                    def call(command):
                        stream.write(command.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply
                    def read(addr):
                        return int(call(f'readl {addr:#x}').split()[1], 0)
                    def write(addr, value):
                        call(f'writel {addr:#x} {value:#x}')
                    bases = [0x16680000 + i * 0x1000 for i in range(4)]
                    mask = 0xf << 20  # INTIDs 116..119
                    pending = 0x1730120c
                    write(0x1730110c, mask)
                    assert read(pending) & mask == 0
                    for i, base in enumerate(bases):
                        assert [read(base + 0xfe0 + 4*j) for j in range(8)] == [
                            0x81, 0x10, 0x04, 0x0a, 0x0d, 0xf0, 0x05, 0xb1]
                        assert read(base) == 0
                        # Channel 1 proves the two-channel subtype, using real RAM
                        # and memory-to-memory flow. No peripheral request input.
                        src, dest = 0x21000000, 0x21000100
                        write(src, 0x12345678 ^ i)
                        write(dest, 0)
                        write(base + 0x120, src)
                        write(base + 0x124, dest)
                        write(base + 0x12c, 0x80000000 | (2 << 18) | (2 << 21) | 1)
                        write(base + 0x130, 0x8001)  # terminal-count mask + enable
                        write(base + 0x30, 1)  # controller enable runs the transfer
                        assert read(dest) == 0x12345678 ^ i
                        assert read(base + 4) == 2
                        assert read(pending) & mask == 1 << (20 + i)
                        assert all(read(other) == 0 for other in bases if other != base)
                        write(base + 8, 2)
                        assert read(base) == 0
                        write(0x1730128c, mask)  # clear latched GIC pending
                        assert read(pending) & mask == 0
                q.command('quit')
                p.wait(timeout=5)
                q.close()
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()
    result = {'schema_version': 1,
              'qemu_sha256': hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
              'passed': ['all four fixed PL081 rev0 IDs', 'quiet initial IRQs',
                         'channel1 RAM copies on all four instances',
                         'combined IRQs route independently to INTID116..119',
                         'terminal-count clear deasserts IRQs']}
    (a.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
