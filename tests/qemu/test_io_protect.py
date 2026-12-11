#!/usr/bin/env python3
"""I/O Protect base register: RW/reset/VM state and strict map bounds."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import struct
import subprocess
import tempfile
from test_supervisor import QMP, connect


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.mkdir(exist_ok=False)
    base = 0x16052000
    with tempfile.TemporaryDirectory(prefix='g5w-io-protect-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        rom = root / 'owned-wfi-rom.bin'
        rom.write_bytes(struct.pack('<II', 0xe320f003, 0xeafffffd).ljust(131072, b'\0'))
        argv = [str(args.qemu.resolve()), '-M', f'gen5w-tcc803x-v1,r5-rom={rom}',
                '-accel', 'tcg,thread=single', '-m', '4G', '-smp', '3', '-nodefaults',
                '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
                '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                '-qtest', f'unix:{root}/qtest,server=on,wait=off',
                '-d', 'invalid_mem', '-D', str(args.output.resolve() / 'mmio.log')]
        with (args.output / 'host.log').open('w') as log:
            process = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
            qmp = None
            try:
                qmp = QMP(root / 'qmp')
                with connect(root / 'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)

                    def call(command):
                        stream.write(command.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply

                    def read(address):
                        return int(call(f'readl {address:#x}').split()[1], 0)

                    def write(address, value):
                        call(f'writel {address:#x} {value:#x}')

                    for offset in range(0, 0x10, 4):
                        assert read(base + offset) == 0
                    for offset in range(0, 0x10, 4):
                        value = 0x12345678 ^ (offset * 0x01010101)
                        write(base + offset, value)
                        assert read(base + offset) == value
                    write(base + 8, 0x89abcdef)
                    write(base + 0xc, 0x01234567)
                    assert int(call(f'readq {base + 8:#x}').split()[1], 0) == 0x0123456789abcdef
                    write(base, 0xcafebabe)
                    call(f'writeb {base:#x} 0xff')
                    call(f'writel {base + 1:#x} 0xffffffff')
                    assert read(base) == 0xcafebabe
                    qmp.command('system_reset')
                    for offset in range(0, 0x10, 4):
                        assert read(base + offset) == 0
                    # DiPO's sibling library needs only one 0x3f challenge write.
                    write(base, 0x3f)
                    assert read(base) == 0x3f
                    assert read(base + 0xc) == 6
                    write(base + 8, 0x89abcdef)
                    assert int(call(f'readq {base + 8:#x}').split()[1], 0) == 0x0000000689abcdef
                    # DiPO redundantly writes the same challenge eight times.
                    for _ in range(7):
                        write(base, 0x3f)
                    assert read(base + 0xc) == 6
                    qmp.command('system_reset')
                    for offset in range(0, 0x10, 4):
                        assert read(base + offset) == 0
                tree = qmp.command('human-monitor-command', {'command-line': 'info mtree'})
                (args.output / 'mtree.txt').write_text(tree)
                assert 'gen5w-io-protect' in tree
                spans = re.findall(
                    r'^    ([0-9a-f]{16})-([0-9a-f]{16}) .*?\(prio [^,]+, i/o\): gen5w-io-protect\r?$',
                    tree, re.MULTILINE)
                assert len(spans) == 2  # Non-secure and secure A53 views.
                for start, end in spans:
                    assert int(start, 16) == base
                    assert int(end, 16) == base + 0xf
                qmp.command('quit')
                process.wait(timeout=5)
            finally:
                if qmp:
                    qmp.close()
                if process.poll() is None:
                    process.kill()
                    process.wait()
        schema_path = root / 'vmstate.json'
        subprocess.run([str(args.qemu.resolve()), '-M', 'gen5w-tcc803x-v1',
                        '-nodefaults', '-display', 'none', '-serial', 'none',
                        '-dump-vmstate', str(schema_path)], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        schema = json.loads(schema_path.read_text())['gen5w-io-protect']['Description']
        assert schema['version_id'] == schema['minimum_version_id'] == 1
        assert [(field['field'], field['size'], field.get('num', 1))
                for field in schema['Fields']] == [('words', 4, 4)]
        (args.output / 'vmstate.json').write_text(json.dumps(schema, indent=2) + '\n')
    result = {
        'schema_version': 1,
        'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
        'passed': ['four-word aligned32 read/write and split aligned64 status read',
                   'single 0x3f challenge produces response 6; repeated challenges preserve it',
                   'invalid width and alignment preserve value',
                   'zero on system reset', 'adjacent aperture words remain unmapped',
                   'VMState v1 words field'],
    }
    (args.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
