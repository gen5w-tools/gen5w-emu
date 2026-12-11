#!/usr/bin/env python3
"""Pinned EHCI PHY window, probe sequence, completion, rejection/reset/VMState."""
import argparse
import hashlib
import json
import re
from pathlib import Path
import subprocess
import tempfile
from test_supervisor import QMP, connect

BASE = 0x11da00dc
# phy-tcc-ehci.c CONFIG_ARCH_TCC803X, mux supplied DT branch.
PROBE = [(4, 0x83000025), (8, 0xe31c237f), (12, 0), (16, 0),
         (20, 0), (28, 0x30048020), (4, 0x83000025),
         (28, 0x00048020), (4, 0x82000025), (4, 0x02000025),
         (20, 0x40000000), (20, 0x48001400), (28, 0x30048020)]


def check_access(output):
    # On this 32-bit target qtest readq/writeq are split by address_space_rw
    # before MemoryRegion dispatch. Exercise the actual admission callback to
    # verify 8-byte rejection, rather than mistaking two word ops for one.
    source = (Path(__file__).resolve().parents[2] /
              'runtime/qemu/hw/arm/gen5w-mux-host-phy.c').read_text()
    callback = re.search(r'static bool phy_accepts\([\s\S]+?\n\}', source).group()
    code = r"""
#include <assert.h>
#include <stdint.h>
#include <stdbool.h>
typedef uint64_t hwaddr;
typedef int MemTxAttrs;
enum { PHY_WORDS = 8 };
""" + callback + r"""
int main(void) {
    for (hwaddr off = 0; off <= 0x34; off++) {
        for (unsigned size = 1; size <= 8; size++) {
            bool expected = size == 4 && off % 4 == 0 && off <= 0x1c;
            assert(phy_accepts(0, off, size, false, 0) == expected);
            assert(phy_accepts(0, off, size, true, 0) == expected);
        }
    }
    return 0;
}
"""
    c = output / 'access.c'
    c.write_text(code)
    binary = output / 'access'
    subprocess.run(['/usr/bin/clang', '-Wall', '-Werror', str(c), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    a = ap.parse_args()
    a.qemu = a.qemu.resolve()
    a.output = a.output.resolve()
    a.output.mkdir(exist_ok=False)
    check_access(a.output)
    rejected = []
    with tempfile.TemporaryDirectory(prefix='g5w-ehci-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        cmd = [str(a.qemu), '-M', 'gen5w-tcc803x-v1', '-nodefaults',
               '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
               '-d', 'unimp,guest_errors', '-D', str(a.output / 'faults.log'),
               '-qmp', f'unix:{root}/qmp,server=on,wait=off',
               '-qtest', f'unix:{root}/qtest,server=on,wait=off']
        with (a.output / 'host.log').open('w') as log:
            p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
            q = None
            try:
                q = QMP(root / 'qmp')
                with connect(root / 'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)
                    def call(command):
                        stream.write(command.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), (command, reply)
                        return reply
                    def read(off):
                        return int(call(f'readl {BASE+off:#x}').split()[1], 0)
                    def write(off, value):
                        call(f'writel {BASE+off:#x} {value:#x}')
                    offsets = list(range(0, 0x20, 4))
                    assert all(read(off) == 0 for off in offsets)
                    # Full word independent storage, including bcfg/sts/lcfg0.
                    for off in offsets:
                        value = 0xa5a50000 ^ off
                        write(off, value)
                    assert all(read(off) == (0xa5a50000 ^ off) for off in offsets)
                    call('writel 0x11da0128 0xa5a50001')
                    mux = int(call('readl 0x11da0128').split()[1], 0)
                    call(f'writel 0x11da0128 {(mux & ~0x19) | 0x18:#x}')
                    assert int(call('readl 0x11da0128').split()[1], 0) == 0xa5a50018
                    write(20, 0)
                    write(4, 1 << 20)
                    assert read(20) == 0  # OTG rule must not leak into mux EHCI
                    assert int(call('readl 0x11da0014').split()[1], 0) == 0
                    # Only bit30 at pcfg4 produces completion; arbitrary bits survive.
                    write(20, 0x81234567)
                    assert read(20) == 0x81234567
                    write(20, 0xc1234567)
                    assert read(20) == 0xc9234567
                    write(20, 0)
                    assert read(20) == 0
                    q.command('system_reset')
                    assert all(read(off) == 0 for off in offsets)
                    # Full init in probe order, with driver-shaped RMWs.
                    actual = []
                    def probe(off, value):
                        actual.append((off, value))
                        write(off, value)
                    for off, value in PROBE[:6]:
                        probe(off, value)
                    probe(4, read(4) | (1 << 31))  # POR
                    probe(28, read(28) & 0xcfffffff)  # core reset
                    probe(4, read(4) & ~(1 << 24))  # SIDDQ
                    probe(4, read(4) & ~(1 << 31))  # release POR
                    probe(20, read(20) | (1 << 30))  # valid enable
                    assert read(20) == 0x48000000  # first read sees valid
                    probe(20, read(20) | 0x1400)  # DP/DM pull-down
                    polls = 0
                    for i in range(10000):
                        polls += 1
                        if read(20) & (1 << 27):
                            break
                    printed = 'EHCI PHY valid check ' + ('fail!' if i >= 9999 else 'pass.')
                    assert polls == 1 and printed == 'EHCI PHY valid check pass.'
                    probe(28, read(28) | 0x30000000)  # release core reset
                    assert actual == PROBE
                    assert [read(off) for off in offsets] == [0, 0x02000025,
                        0xe31c237f, 0, 0, 0x48001400, 0, 0x30048020]
                    # Every byte position: holes, all invalid widths and alignment.
                    before = [read(off) for off in offsets]
                    for off in range(0x20):
                        for width, size in [('b', 1), ('w', 2), ('l', 4)]:
                            if size == 4 and off in offsets:
                                continue
                            # Do not cross the device boundary into a neighbor.
                            if off + size > 0x20:
                                continue
                            call(f'write{width} {BASE+off:#x} 0xffffffff')
                            value = int(call(f'read{width} {BASE+off:#x}').split()[1], 0)
                            assert value == 0, (off, size, value)
                            rejected.append([off, size])
                    assert [read(off) for off in offsets] == before
                    for off in [-4, 0x20]:
                        write(off, 0xdeadbeef)
                        assert read(off) == 0
                    # Dirty every word and reset; completed status clears too.
                    for off in offsets:
                        write(off, 0xffffffff)
                    q.command('system_reset')
                    assert all(read(off) == 0 for off in offsets)
                q.command('quit')
                p.wait(timeout=5)
            finally:
                if q:
                    q.close()
                if p.poll() is None:
                    p.kill()
                    p.wait()
        dump = root / 'vmstate.json'
        subprocess.run([str(a.qemu), '-M', 'gen5w-tcc803x-v1',
                        '-nodefaults', '-display', 'none', '-serial', 'none',
                        '-dump-vmstate', str(dump)], check=True, capture_output=True)
        state = json.loads(dump.read_text())['gen5w-tcc803x-mux-host-phy']['Description']
        assert state['version_id'] == state['minimum_version_id'] == 1
        fields = {f['field']: f for f in state['Fields']}
        assert set(fields) - {'parent_obj'} == {'words'}
        assert fields['words']['num'] == 8 and fields['words']['size'] == 4
        (a.output / 'vmstate.json').write_text(json.dumps(state, indent=2)+'\n')
    result = {'schema_version': 1,
              'qemu_sha256': hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
              'storage_offsets': offsets, 'holes': [0x20],
              'probe': PROBE, 'poll_reads': polls, 'print': printed,
              'rejected_offset_widths': rejected,
              'admission_callback': 'actual callback compiled and checked for all offsets 0..0x34, widths 1..8, read/write; qtest splits 64-bit accesses on 32-bit target',
              'passed': ['all eight named words zero profile and independent full-word RW',
                         'pcfg4 bit30 synchronous bit27 with unrelated bits preserved; plain RW clear',
                         'full mux TCC803x init sequence in probe order with RMWs',
                         'valid poll first read; byte-identical pass. text',
                         'holes, widths and alignment rejected without state change',
                         'neighbor holes; reset owns all eight words and valid status',
                         'VMState v1 exact eight-word schema'],
              'migration': 'owned schema verified; full-board migration remains blocked by existing devices; no transfer claimed'}
    (a.output / 'result.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
