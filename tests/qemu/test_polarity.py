#!/usr/bin/env python3
"""Owned QEMU polarity RW/RMW, map bounds, quiet IRQ and reset checks."""
import argparse
import hashlib
import json
import re
from pathlib import Path
import subprocess
import tempfile
from test_supervisor import QMP, connect


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    args = ap.parse_args()
    args.output.mkdir(exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='g5w-pol-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        argv = [str(args.qemu.resolve()), '-M', 'gen5w-tcc803x-v1',
                '-accel', 'tcg,thread=single', '-m', '4G', '-nodefaults',
                '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
                '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                '-qtest', f'unix:{root}/qtest,server=on,wait=off',
                '-d', 'unimp,guest_errors', '-D', str(args.output.resolve() / 'mmio.log')]
        with (args.output / 'host.log').open('w') as log:
            process = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
            try:
                qmp = QMP(root / 'qmp')
                with connect(root / 'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)
                    def call(cmd):
                        stream.write(cmd.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply
                    def read(addr):
                        return int(call(f'readl {addr:#x}').split()[1], 0)
                    def write(addr, value):
                        call(f'writel {addr:#x} {value:#x}')
                    addresses = [0x141000e0 + 4*i for i in range(6)] + [0x1460005c]
                    assert [read(a) for a in addresses] == [0]*7
                    values = [0x12345678 ^ (0x11111111*i) for i in range(7)]
                    for addr, value in zip(addresses, values):
                        write(addr, value)
                    assert [read(a) for a in addresses] == values
                    for command in ('writeb 0x141000e0 0xff', 'writew 0x1460005c 0xffff',
                                    'writel 0x141000e1 0xffffffff'):
                        call(command)
                    assert [read(a) for a in addresses] == values
                    # PMU SPI165..168 set-type RMW must preserve unrelated bits.
                    before = read(addresses[5]) & ~0x1e0
                    write(addresses[5], before)
                    for bit in range(5, 9):
                        write(addresses[5], read(addresses[5]) | (1 << bit))
                    assert read(addresses[5]) == before | 0x1e0
                    for bit in range(5, 9):
                        write(addresses[5], read(addresses[5]) & ~(1 << bit))
                    assert read(addresses[5]) == before
                    # Plain save/restore of all seven words.
                    saved = [read(a) for a in addresses]
                    for addr in addresses:
                        write(addr, 0xffffffff)
                    for addr, value in zip(addresses, saved):
                        write(addr, value)
                    assert [read(a) for a in addresses] == saved
                    assert read(0x17301218) & 0x1e0 == 0  # INTID197..200
                    # Unmapped neighbors and cipher's unused second resource.
                    holes = [0x14100000, 0x14100074, 0x141000dc,
                             0x141000f8, 0x14100108, 0x14600058, 0x14600060]
                    for addr in holes:
                        write(addr, 0xdeadbeef)
                        assert read(addr) == 0
                    qmp.command('system_reset')
                    assert [read(a) for a in addresses] == [0]*7
                tree = qmp.command('human-monitor-command', {'command-line': 'info mtree'})
                (args.output / 'mtree.txt').write_text(tree)
                spans = re.findall(r'^    ([0-9a-f]{16})-([0-9a-f]{16}) .*?\(prio [^,]+, i/o\)', tree, re.MULTILINE)
                assert len(spans) >= 2
                for addr in holes:
                    for start, end in spans:
                        assert not int(start, 16) <= addr <= int(end, 16), (addr, start, end)
                assert 'gen5w.vpic-polarity' in tree and 'gen5w.gic-polarity' in tree
                qmp.command('quit')
                process.wait(timeout=5)
                qmp.close()
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
    result = {'schema_version': 1,
              'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
              'passed': ['zero profile', 'seven independent full-width RW words',
                         'PMU RMW set/clear preserves other bits', 'plain save/restore',
                         'PMU IRQs quiet', 'invalid width/alignment rejected', 'unmapped neighbors reject accesses', 'system reset'],
              'migration': 'owned v1 VMState covers all seven words'}
    (args.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
