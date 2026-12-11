#!/usr/bin/env python3
"""PMU secure-info storage, strict aperture, sticky-latch reset behavior."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time
from test_supervisor import QMP, connect

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    a = ap.parse_args()
    a.qemu = a.qemu.resolve()
    a.output = a.output.resolve()
    a.output.mkdir(exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='g5w-info-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        cmd = [str(a.qemu), '-M', 'gen5w-tcc803x-v1', '-nodefaults',
               '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
               '-qmp', f'unix:{root}/qmp,server=on,wait=off',
               '-qtest', f'unix:{root}/qtest,server=on,wait=off']
        with (a.output / 'host.log').open('w') as log:
            p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
            q = None
            try:
                q = QMP(root / 'qmp')
                with connect(root / 'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)
                    def call(cmd):
                        stream.write(cmd.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply
                    def read(addr):
                        return int(call(f'readl {addr:#x}').split()[1], 0)
                    assert [read(0x144001c0), read(0x144001c4)] == [0, 0]
                    extra = [0x14400164, 0x14400168, 0x1440016c, 0x14400170, 0x14400174, 0x13500034, 0x140000b4]
                    for addr in extra:
                        assert read(addr) == 0
                        call(f'writel {addr:#x} 0x12345678')
                        call(f'writeb {addr:#x} 0xff')
                        assert read(addr) == 0x12345678
                    call('writel 0x144001c0 0x87654321')
                    call('writel 0x144001c4 0xabcdef01')
                    for cmd in ['writeb 0x144001c0 0xff', 'writew 0x144001c4 0xffff',
                                'writel 0x144001c1 0xffffffff']:
                        call(cmd)
                    assert [read(0x144001c0), read(0x144001c4)] == [0x87654321, 0xabcdef01]
                    for addr in [0x144001bc, 0x144001c8]:
                        call(f'writel {addr:#x} 0xdeadbeef')
                        assert read(addr) == 0
                    saved = [read(0x144001c0), read(0x144001c4)]
                    call('writel 0x144001c0 0')
                    call('writel 0x144001c4 0')
                    for addr, value in zip([0x144001c0, 0x144001c4], saved):
                        call(f'writel {addr:#x} {value:#x}')
                    assert [read(0x144001c0), read(0x144001c4)] == saved
                    q.command('system_reset')
                    assert [read(0x144001c0), read(0x144001c4)] == saved
                    # RST_STS/PMU_USER are sticky latches diagnosed across warm
                    # reset; only the unrelated MBUS QoS/SDMA words clear.
                    assert all(read(addr) == 0x12345678 for addr in extra[:5])
                    assert all(read(addr) == 0 for addr in extra[5:])
                q.command('quit')
                p.wait(timeout=5)
            finally:
                if q: q.close()
                if p.poll() is None:
                    p.kill(); p.wait()
    result = {'schema_version': 1,
              'qemu_sha256': hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
              'passed': ['unmeasured zero POR profile', 'two independent full-width RW words',
                         'invalid widths/alignment rejected', 'neighbors remain unmapped',
                         'system reset preserves secure-info/RST_STS/PMU_USER sticky latches',
                         'PMU reset-status/user RW with width rejection (sticky, no reset); MBUS QoS/SDMA latches: RW, width rejection, reset'],
              'migration': 'owned v3 PMU and v1 MBUS VMState; manual storage round trip tested'}
    (a.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))

if __name__ == '__main__':
    main()
