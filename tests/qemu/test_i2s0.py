#!/usr/bin/env python3
"""Enabled I2S0/I2S3 exact-tuple storage, DAVC probe RMW, holes, reset and VMState."""
import argparse
import hashlib
import json
import re
from pathlib import Path
import subprocess
import tempfile
from test_supervisor import QMP, connect


def check_callbacks(output):
    source = (Path(__file__).resolve().parents[2] /
              'runtime/qemu/hw/arm/gen5w-i2s0.c').read_text()
    functions = '\n'.join(re.search(r'static (?:void|bool) ' + name +
                                   r'\([\s\S]+?\n\}', source).group()
                          for name in ['i2s0_reset', 'storage_accepts'])
    code = r"""
#include <assert.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
typedef uint64_t hwaddr;
typedef int MemTxAttrs;
typedef struct { uint32_t registers[20], gint[2], dclkdiv[1]; } Gen5WI2S0;
typedef Gen5WI2S0 DeviceState;
#define GEN5W_I2S0(s) (s)
""" + functions + r"""
int main(void) {
    Gen5WI2S0 s;
    memset(&s, 0xa5, sizeof(s));
    i2s0_reset(&s);
    for (unsigned i = 0; i < sizeof(s); i++) assert(((uint8_t *)&s)[i] == 0);
    for (hwaddr off = 0; off < 0x50; off++)
        for (unsigned size = 1; size <= 8; size++)
            for (int write = 0; write < 2; write++)
                assert(storage_accepts(0, off, size, write, 0) ==
                       (size == 4 && !(off & 3)));
    return 0;
}
"""
    c = output / 'callbacks.c'; c.write_text(code)
    binary = output / 'callbacks'
    subprocess.run(['/usr/bin/clang', '-Wall', '-Werror', str(c), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    a = ap.parse_args()
    a.qemu = a.qemu.resolve(); a.output = a.output.resolve()
    a.output.mkdir(exist_ok=False)
    check_callbacks(a.output)
    bases = [0x16100000, 0x16200000]
    holes = [0x16100ffc, 0x16101050, 0x16101058, 0x1610105c,
             0x1610007c, 0x16100088, 0x16100000, 0x161000fc, 0x161001fc]
    # Every aligned word in both sibling tuples and all seven SPDIF windows.
    for base in [0x16700000, 0x16800000, 0x16a00000, 0x16b00000, 0x16c00000]:
        holes += list(range(base+0x1000, base+0x1050, 4))
        holes += [base+0x80, base+0x84, base+0x1054]
    for base in [0x16100000, 0x16200000, 0x16700000, 0x16800000, 0x16a00000, 0x16b00000, 0x16c00000]:
        holes += list(range(base+0x2000, base+0x3000, 4))
    for base in bases:
        holes += [base+0xffc, base+0x1050, base+0x1058, base+0x105c,
                  base+0x7c, base+0x88, base, base+0xfc, base+0x1fc]
    holes = sorted(set(holes))
    with tempfile.TemporaryDirectory(prefix='g5w-i2s-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        cmd = [str(a.qemu), '-M', 'gen5w-tcc803x-v1', '-nodefaults',
               '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
               '-d', 'invalid_mem', '-qmp', f'unix:{root}/qmp,server=on,wait=off',
               '-qtest', f'unix:{root}/qtest,server=on,wait=off']
        with (a.output / 'host.log').open('w') as log:
            p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
            q = None
            try:
                q = QMP(root / 'qmp')
                with connect(root / 'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)
                    def call(command):
                        stream.write(command.encode()+b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply
                    def read(addr): return int(call(f'readl {addr:#x}').split()[1], 0)
                    def write(addr, value): call(f'writel {addr:#x} {value:#x}')
                    addresses = [addr for base in bases for addr in
                                 list(range(base+0x1000, base+0x1050, 4)) +
                                 [base+0x80, base+0x84, base+0x1054]]
                    assert all(read(addr) == 0 for addr in addresses)
                    for addr in addresses: write(addr, 0xa5a50000 ^ addr)
                    assert all(read(addr) == 0xa5a50000 ^ addr for addr in addresses)
                    for base in bases:
                        probe_base = base + 0x1000
                        # DAVC has no executed volume semantics: all 32-bit encodings latch.
                        for value in [0xffffffff, 0, 0x1001f, 0x80000010]:
                            write(probe_base+0x44, value)
                            assert read(probe_base+0x44) == value
                        # Exact admitted prefix, also preserve unrelated bits from nonzero state.
                        for seed in [0, 0xffffffff, 0xa5a5a5a5]:
                            for off in [0x40, 0x44, 0x48, 0x4c, 0x54]: write(probe_base+off, seed)
                            for off, mask, setbits in [(0x44, 0x1f, 0), (0x44, 0x10000, 0),
                                                       (0x40, 0xe000, 0), (0x48, 0, 0xf0000000)]:
                                addr = probe_base+off
                                value = (read(addr) & ~mask) | setbits
                                write(addr, value)
                                assert read(addr) == value
                            assert read(probe_base+0x44) == seed & ~0x1001f
                            assert read(probe_base+0x40) == seed & ~0xe000
                            assert read(probe_base+0x48) == seed | 0xf0000000
                            # Complete remaining decoded initializer, preserving unrelated bits.
                            for off, mask, bits in [(0x54, 0x703, 2), (0x48, 0x3000, 0),
                                                    (0x40, 0, 0xc0000), (0x40, 0, 0x300000),
                                                    (0x40, 0x10000000, 0), (0x40, 0, 0x20000000),
                                                    (0x4c, 0x1e00, 0), (0x40, 0, 0x8000000)]:
                                addr = probe_base+off
                                before_rmw = read(addr)
                                expected = (before_rmw & ~mask) | bits
                                write(addr, expected)
                                assert read(addr) == expected
                    before = [read(addr) for addr in addresses]
                    for addr in addresses:
                        for op in ['writeb', 'writew', 'writeq']:
                            call(f'{op} {addr:#x} 0xffffffffffffffff')
                        for delta in [1, 2, 3]: write(addr+delta, 0xffffffff)
                        for op, delta in [('readb', 0), ('readw', 0), ('readq', 0),
                                          ('readl', 1), ('readl', 2), ('readl', 3)]:
                            assert int(call(f'{op} {addr+delta:#x}').split()[1], 0) == 0
                    assert [read(addr) for addr in addresses] == before
                    for addr in holes:
                        write(addr, 0xdeadbeef)
                        assert read(addr) == 0
                    assert [read(addr) for addr in addresses] == before
                    # SPI0x51 = INTID113, GICD_ISPENDR3 bit17 stays clear.
                    assert read(0x1730120c) & ((1 << 17) | (1 << 19)) == 0
                    q.command('system_reset')
                    assert all(read(addr) == 0 for addr in addresses)
                q.command('quit'); p.wait(timeout=5)
            finally:
                if q: q.close()
                if p.poll() is None: p.kill(); p.wait()
        log_text = (a.output / 'host.log').read_text().lower()
        for addr in holes:
            for kind in ['read', 'write']:
                assert f'Invalid {kind} at addr {addr:#x}, size 4'.lower() in log_text
        dump = root / 'vmstate.json'
        subprocess.run([str(a.qemu), '-M', 'gen5w-tcc803x-v1', '-nodefaults',
                        '-display', 'none', '-serial', 'none', '-dump-vmstate', str(dump)],
                       check=True, capture_output=True)
        state = json.loads(dump.read_text())['gen5w-tcc803x-i2s0-storage']['Description']
        assert state['version_id'] == 2 and state['minimum_version_id'] == 1
        fields = {f['field']: f for f in state['Fields']}
        assert fields['registers']['num'] == 20 and fields['registers']['size'] == 4
        assert fields['dclkdiv']['num'] == 1 and fields['dclkdiv']['size'] == 4
        assert fields['gint']['num'] == 2 and fields['gint']['size'] == 4
        (a.output / 'vmstate.json').write_text(json.dumps(state, indent=2)+'\n')
    result = {'schema_version': 1, 'qemu_sha256': hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
              'passed': ['46 cross-instance independent aligned little-endian32 RW words across DT tuples plus DCLKDIV',
                         'DAVC raw encodings and complete probe RMW with zero/nonzero preservation',
                         'all five disabled sibling tuples and seven SPDIF windows remain holes; rejected-access receipts',
                         'DRMR+0x50, +0x58 onward and neighboring ADMA addresses remain holes',
                         'byte/half/unaligned/wide accesses rejected without mutation in either window',
                         'SPI0x51/0x53 silent; initial zero and actual reset of all46 words',
                         'compiled actual reset/admission callbacks',
                         'runtime VMState v2/min1 covers registers[20], gint[2], version2 dclkdiv[1]'],
              'hole_words_checked': len(holes),
              'migration': 'VMState schema verified; existing whole-board migration blockers remain; no full-board transfer claimed'}
    (a.output / 'result.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__': main()
