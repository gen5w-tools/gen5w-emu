#!/usr/bin/env python3
"""GPIO/pinctrl storage, exact apertures, FUNC RMW, reset and VMState fields."""
import argparse
import hashlib
import json
import re
from pathlib import Path
import subprocess
import tempfile
from test_supervisor import QMP, connect

def check_lifecycle(output):
    # Execute the actual callbacks independently of full-board migration blockers.
    source = (Path(__file__).resolve().parents[2] /
              'runtime/qemu/hw/arm/gen5w-gpio.c').read_text()
    callbacks = '\n'.join(re.search(r'static (?:int|void) ' + name +
                                    r'\([\s\S]+?\n\}', source).group()
                          for name in ['gpio_reset', 'gpio_post_load'])
    admission = re.search(r'static bool gpma_accepts\([\s\S]+?\n\}', source).group()
    code = r"""
#include <assert.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
typedef uint64_t hwaddr;
typedef int MemTxAttrs;
typedef struct {
    int micom_request;
    uint32_t gpio_words[192], pmgpio_words[64], gpsd2_words[16], gpma_words[16];
    uint32_t gph_words[16], gpk_words[16], micom_pmu_words[1], uart_config_words[4];
    uint32_t gpc25_input;
    bool display_strap;
} Gen5WGPIO;
typedef Gen5WGPIO DeviceState;
#define GEN5W_GPIO(s) (s)
#define qemu_set_irq(irq, level) ((void)(irq), (void)(level))
""" + callbacks + '\n' + admission + r"""
int main(void) {
    Gen5WGPIO s;
    for (int version = 1; version <= 3; version++) {
        memset(&s, 0xa5, sizeof(s));
        assert(gpio_post_load(&s, version) == 0);
        for (int i = 0; i < 192; i++) assert(s.gpio_words[i] == 0xa5a5a5a5);
        for (int i = 0; i < 64; i++) assert(s.pmgpio_words[i] == 0xa5a5a5a5);
        for (int i = 0; i < 16; i++) {
            assert(s.gpsd2_words[i] == (version < 2 ? 0 : 0xa5a5a5a5));
            assert(s.gpma_words[i] == (version < 3 ? 0 : 0xa5a5a5a5));
        }
        /* Property defaults (not reset state); padding bytes excluded. */
        s.gpc25_input = 0;
        s.display_strap = false;
        gpio_reset(&s);
        s.micom_request = 0; /* Output connection is external to migrated storage. */
        for (int i = 0; i < 192; i++) assert(s.gpio_words[i] == 0);
        for (int i = 0; i < 64; i++) assert(s.pmgpio_words[i] == 0);
        for (int i = 0; i < 16; i++) {
            assert(s.gpsd2_words[i] == 0);
            assert(s.gpma_words[i] == 0);
            assert(s.gph_words[i] == 0);
            assert(s.gpk_words[i] == 0);
        }
        assert(s.micom_pmu_words[0] == 0);
        for (int i = 0; i < 4; i++) assert(s.uart_config_words[i] == 0);
    }
    for (hwaddr off = 0; off < 0x40; off++)
        for (unsigned size = 1; size <= 8; size++)
            for (int write = 0; write < 2; write++)
                assert(gpma_accepts(0, off, size, write, 0) ==
                       (size == 4 && !(off & 3)));
    return 0;
}
"""
    c = output / 'lifecycle.c'
    c.write_text(code)
    binary = output / 'lifecycle'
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
    check_lifecycle(a.output)
    with tempfile.TemporaryDirectory(prefix='g5w-gpio-', dir=tempfile.gettempdir()) as directory:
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
                    addresses = [base + off for base, size in
                                 [(0x14200000, 0x300), (0x14800800, 0x100),
                                  (0x14200600, 0x40), (0x142006c0, 0x40)]
                                 for off in range(0, size, 4)]
                    assert all(read(addr) == 0 for addr in addresses)
                    values = {addr: (0xa5a50000 ^ addr) for addr in addresses}
                    for addr, value in values.items():
                        call(f'writel {addr:#x} {value:#x}')
                    assert all(read(addr) == value for addr, value in values.items())
                    # DATA_OR/BIC, input enable and PMGPIO writes never affect DATA.
                    for base in [0x14200000, 0x14200080, 0x14800800, 0x14200600, 0x142006c0]:
                        call(f'writel {base:#x} 0x12345678')
                        for off in [4, 8, 12, 0x14, 0x1c, 0x20, 0x24]:
                            call(f'writel {base+off:#x} 0xffffffff')
                        assert read(base) == 0x12345678
                    # Exact prior fault: GPC10, uart18_data function 8; then GPC11.
                    reg = 0x14200000 + 0x80 + 0x30 + 4*(10//8)
                    assert reg == 0x142000b4
                    call(f'writel {reg:#x} 0x76543210')
                    for pin, expected in [(10, 0x76543810), (11, 0x76548810)]:
                        shift = 4*(pin % 8)
                        value = (read(reg) & ~(0xf << shift)) | (8 << shift)
                        call(f'writel {reg:#x} {value:#x}')
                        assert read(reg) == expected
                    # Faulting SDHC2 pattern: nibble FUNC RMW, pins 0..5.
                    reg = 0x14200630
                    call(f'writel {reg:#x} 0x76543210')
                    protected = {a: read(a) for a in [0x142000b0, 0x142000b4,
                                                       0x14800830, 0x14200634]}
                    expected = 0x76543210
                    for pin in range(6):
                        shift = 4 * pin
                        expected = (expected & ~(0xf << shift)) | (1 << shift)
                        value = (read(reg) & ~(0xf << shift)) | (1 << shift)
                        call(f'writel {reg:#x} {value:#x}')
                        assert read(reg) == expected
                        assert all(read(a) == v for a, v in protected.items())
                    # GPSD function >=100 uses a single-bit RMW in FUNC0.
                    call(f'writel {reg:#x} {read(reg) | (1 << 9):#x}')
                    assert read(reg) == expected | (1 << 9)
                    # Prior camera fault: GPMA pin0/function3 at FUNC0.
                    # Exercise all 30 pin nibbles across FUNC0..3, preserving banks.
                    protected = {a: read(a) for a in addresses
                                 if not 0x142006f0 <= a < 0x14200700}
                    for off in range(0x30, 0x40, 4):
                        call(f'writel {0x142006c0+off:#x} 0x76543210')
                    for pin in range(30):
                        reg = 0x142006f0 + 4*(pin//8)
                        shift = 4*(pin%8)
                        expected = (read(reg) & ~(0xf << shift)) | (3 << shift)
                        call(f'writel {reg:#x} {expected:#x}')
                        assert read(reg) == expected
                        assert all(read(a) == v for a, v in protected.items())
                    assert read(0x142006f0) == 0x33333333
                    assert read(0x142006f4) == 0x33333333
                    assert read(0x142006fc) == 0x76333333
                    before = [read(addr) for addr in addresses]
                    for base in [0x14200000, 0x14800800, 0x14200600, 0x142006c0]:
                        for command in [f'writeb {base:#x} 0xff',
                                        f'writew {base:#x} 0xffff',
                                        f'writel {base+1:#x} 0xffffffff']:
                            call(command)
                        for command in [f'readb {base:#x}', f'readw {base:#x}',
                                        f'readl {base+1:#x}']:
                            assert int(call(command).split()[1], 0) == 0, command
                    assert [read(addr) for addr in addresses] == before
                    # A wide transaction must not split into accepted GPSD2 writes.
                    for base in [0x14200600, 0x142006c0]:
                        call(f'writeq {base:#x} 0xdeadbeefcafefeed')
                        assert [read(addr) for addr in addresses] == before
                        assert int(call(f'readq {base:#x}').split()[1], 0) == 0
                    for addr in [0x142005fc, 0x14200700, 0x14200704,
                                 0x141ffffc, 0x14200300, 0x14200440,
                                 0x148007fc, 0x14800900]:
                        call(f'writel {addr:#x} 0xdeadbeef')
                        assert read(addr) == 0
                    # Exercise all GPIO INTIDs: writes must never raise a line.
                    assert read(0x17301004) & 0x1f  # GICD_TYPER proves mapped GIC.
                    assert read(0x17301104) & 0x7fff == 0
                    q.command('system_reset')
                    assert all(read(addr) == 0 for addr in addresses)
                q.command('quit')
                p.wait(timeout=5)
            finally:
                if q:
                    q.close()
                if p.poll() is None:
                    p.kill()
                    p.wait()
    with tempfile.TemporaryDirectory() as directory:
        dump = Path(directory) / 'vmstate.json'
        subprocess.run([str(a.qemu), '-M', 'gen5w-tcc803x-v1',
                        '-nodefaults', '-display', 'none', '-serial', 'none',
                        '-dump-vmstate', str(dump)], check=True, capture_output=True)
        state = json.loads(dump.read_text())['gen5w-tcc803x-gpio']['Description']
        assert state['version_id'] == 6 and state['minimum_version_id'] == 1
        fields = {field['field']: field for field in state['Fields']}
        assert fields['gpma_words']['num'] == 16
        assert fields['gpma_words']['size'] == 4
        assert fields['gpsd2_words']['num'] == 16
        assert fields['gpsd2_words']['size'] == 4
        assert fields['gpio_words']['num'] == 192
        assert fields['pmgpio_words']['num'] == 64
        assert fields['gpio_words']['size'] == fields['pmgpio_words']['size'] == 4
    for mode, level in [('low', 0), ('high', 1 << 25)]:
        with tempfile.TemporaryDirectory(prefix='g5w-gpio-', dir=tempfile.gettempdir()) as directory:
            root = Path(directory)
            cmd = [str(a.qemu), '-M', f'gen5w-tcc803x-v1,diagnostic-gpc25={mode}',
                   '-nodefaults', '-display', 'none', '-serial', 'none', '-S',
                   '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                   '-qtest', f'unix:{root}/qtest,server=on,wait=off']
            p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            q = None
            try:
                q = QMP(root / 'qmp')
                with connect(root / 'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)
                    def call(command):
                        stream.write(command.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply
                    for value in [0, 0xffffffff, 0x2000]:
                        call(f'writel 0x14200080 {value:#x}')
                        expected = (value & ~(1 << 25)) | level
                        assert int(call('readl 0x14200080').split()[1], 0) == expected
                    # Driving C25 as an output exposes its stored latch.
                    call('writel 0x14200084 0x02000000')
                    assert int(call('readl 0x14200080').split()[1], 0) == 0x2000
                    call('writel 0x14200084 0')
                    assert int(call('readl 0x14200080').split()[1], 0) == (0x2000 | level)
                    call('writel 0x142000b4 0x8800')
                    assert int(call('readl 0x142000b4').split()[1], 0) == 0x8800
                    q.command('system_reset')
                    assert int(call('readl 0x14200080').split()[1], 0) == level
                    assert int(call('readl 0x142000b4').split()[1], 0) == 0
                q.command('quit')
                p.wait(timeout=5)
            finally:
                if q:
                    q.close()
                if p.poll() is None:
                    p.kill()
                    p.wait()
    result = {'schema_version': 1,
              'qemu_sha256': hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
              'passed': ['zero initial profile across all four apertures',
                         'independent RW storage for every word',
                         'no DATA_OR/BIC/input/pull/drive semantics',
                         'GPC10/11 FUNC1 read-modify-write at 0x142000b4',
                         'invalid read/write widths and alignment rejected',
                         'GPSD2 FUNC0 nibble/bit RMW at 0x14200630; GPC/PMGPIO isolation',
                         'GPMA pin0/function3 FUNC0 RMW at 0x142006f0; all 30 nibbles and bank isolation',
                         'GPSD2/GPMA wide access rejected', 'neighbor holes', 'INTIDs 32..46 silent', 'full aperture reset',
                         'compiled actual reset/post_load callbacks: v1/v2 defaults, v3 preservation; admission widths1..8',
                         'QEMU VMState v6 fields retain GPIO bank storage (v1 compatible)',
                         'external low/high GPC25 input preserves other bits and writes; OE selects latch; reset retains input'],
              'migration': 'VMState schema verified; full-board transfer blocked by existing PSCI/SDHCI limitation'}
    (a.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))

if __name__ == '__main__':
    main()
