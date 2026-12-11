#!/usr/bin/env python3
"""Timer channels, periodic interrupts, AP watchdog IRQ, kick and reset."""
import argparse
import hashlib
import json
import re
from pathlib import Path
import subprocess
import tempfile
import time
from test_supervisor import QMP, connect


def check_lifecycle(output):
    # Execute actual callbacks; board-wide migration is blocked elsewhere.
    source = (Path(__file__).resolve().parents[2] /
              'runtime/qemu/hw/arm/gen5w-timer-channels.c').read_text()
    functions = '\n'.join(re.search(r'static (?:int|void|bool) ' + name +
                                   r'\([\s\S]+?\n\}', source).group()
                          for name in ['update_irq', 'watchdog_update_irq',
                                       'channels_reset', 'channels_post_load',
                                       'watchdog_accepts'])
    code = r"""
#include <assert.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
typedef uint64_t hwaddr;
typedef int MemTxAttrs;
typedef int qemu_irq;
static void qemu_set_irq(qemu_irq line, bool level) {}
static void timer_del(void *timer) {}
typedef struct {
    uint32_t channels[24], tireq, watchdog[3];
    void *expiry[6];
    void *watchdog_expiry;
    qemu_irq irq[6];
    qemu_irq watchdog_irq;
} Gen5WTimerChannels;
typedef Gen5WTimerChannels DeviceState;
#define GEN5W_TIMER_CHANNELS(s) (s)
""" + functions + r"""
int main(void) {
    Gen5WTimerChannels s;
    for (int version = 1; version <= 5; version++) {
        memset(&s, 0xa5, sizeof(s));
        assert(channels_post_load(&s, version) == 0);
        for (int i = 0; i < 24; i++) assert(s.channels[i] == 0xa5a5a5a5);
        assert(s.tireq == 0xa5a5a5a5);
        for (int i = 0; i < 3; i++)
            assert(s.watchdog[i] == (version < 2 ? 0 : 0xa5a5a5a5));
        channels_reset(&s);
        for (unsigned i = 0; i < 24; i++) assert(s.channels[i] == 0);
        assert(s.tireq == 0);
        for (unsigned i = 0; i < 3; i++) assert(s.watchdog[i] == 0);
    }
    for (hwaddr off = 0; off < 12; off++)
        for (unsigned size = 1; size <= 8; size++)
            for (int write = 0; write < 2; write++)
                assert(watchdog_accepts(0, off, size, write, 0) ==
                       (size == 4 && !(off & 3)));
    return 0;
}
"""
    c = output / 'lifecycle.c'; c.write_text(code)
    binary = output / 'lifecycle'
    subprocess.run(['/usr/bin/clang', '-Wall', '-Werror', str(c), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
    assert 'VMSTATE_UINT32_ARRAY_V(watchdog, Gen5WTimerChannels, 3, 2)' in source
    assert 'VMSTATE_TIMER_PTR_V(watchdog_expiry, Gen5WTimerChannels, 5)' in source


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    a = ap.parse_args()
    a.qemu = a.qemu.resolve()
    a.output = a.output.resolve()
    a.output.mkdir(exist_ok=False)
    check_lifecycle(a.output)
    with tempfile.TemporaryDirectory(prefix='g5w-tc-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        (root / 'spin.bin').write_bytes(bytes.fromhex('00000014'))
        cmd = [str(a.qemu), '-M', 'gen5w-tcc803x-v1,diagnostic-psci=on', '-nodefaults',
               '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
               '-d', 'invalid_mem',
               '-device', f'loader,file={root}/spin.bin,addr=0x20000000,cpu-num=0,force-raw=on',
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
                        assert reply.startswith('OK'), reply
                        return reply
                    def read(addr):
                        return int(call(f'readl {addr:#x}').split()[1], 0)
                    def write(addr, value):
                        call(f'writel {addr:#x} {value:#x}')
                    base = 0x14300000
                    addresses = list(range(base, base+0x64, 4)) + list(range(base+0x70, base+0x7c, 4))
                    assert all(read(addr) == 0 for addr in addresses)
                    values = {addr: 0xa5a50000 ^ addr for addr in addresses}
                    for addr, value in values.items():
                        write(addr, value)
                    assert all(read(addr) == (value & ~0x7f7f if addr == base + 0x60
                                              else value)
                               for addr, value in values.items())
                    q.command('system_reset')
                    assert all(read(addr) == 0 for addr in addresses)
                    for channel in range(6):
                        b = base + channel*16
                        # timer.c:288-291: TCFG/TCNT/TMREF/TREF, then enable.
                        for off, value in [(0, channel << 4), (4, 0),
                                           (12, 0), (8, 6000+channel)]:
                            write(b+off, value)
                            assert read(b+off) == value
                        write(b, read(b) | 9)  # IEN bit3, EN bit0
                        write(b+4, 0x12340000+channel)
                        for _ in range(4):
                            assert read(b+4) == 0x12340000+channel
                        assert read(b) == (channel << 4) | 9
                        write(b, read(b) & ~9)
                        write(b+4, 0)
                        assert read(b) == channel << 4 and read(b+4) == 0
                    # Hardware flags clear on write-one; other bits latch.
                    for value in [0xffffffff, 0, 0x3f, 0x202, 0x4040, 0x80000000]:
                        write(base+0x60, value)
                        assert read(base+0x60) == value & ~0x7f7f
                    # Nonzero TWDCLR writes preserve the count. The stock
                    # driver's zero write kicks by reloading 0xffff without
                    # changing config or independently clearing TIREQ.
                    write(base+0x70, 0xa5a5a5a5)
                    write(base+0x78, 0x12345678)
                    write(base+0x74, 0xffffffff)
                    assert read(base+0x78) == 0x12345678
                    write(base+0x74, 0)
                    assert read(base+0x74) == 0
                    assert read(base+0x78) == 0xffff
                    assert read(base+0x70) == 0xa5a5a5a5
                    assert read(base+0x60) == 0x80000000
                    # Driver pretimeout RMW replaces only TCLKSEL bits6:4.
                    for selector in [4, 5, 6, 0]:
                        expected = (0xa5a5a5a5 & ~0x70) | (selector << 4)
                        write(base+0x70, (read(base+0x70) & ~0x70) | (selector << 4))
                        assert read(base+0x70) == expected
                    # Qtest is stopped, so arming cannot advance TWDCNT here.
                    write(base+0x70, read(base+0x70) | 9)
                    for _ in range(4):
                        assert read(base+0x78) == 0xffff
                    before = [read(addr) for addr in addresses]
                    for addr in addresses:
                        for op, value in [('writeb', 0xff), ('writew', 0xffff)]:
                            call(f'{op} {addr:#x} {value:#x}')
                        write(addr+1, 0xffffffff)
                        for op, offset in [('readb', 0), ('readw', 0), ('readl', 1)]:
                            assert int(call(f'{op} {addr+offset:#x}').split()[1], 0) == 0
                    assert [read(addr) for addr in addresses] == before
                    for addr in [base+0x70, base+0x74]:
                        call(f'writeq {addr:#x} 0xdeadbeefcafefeed')
                        assert int(call(f'readq {addr:#x}').split()[1], 0) == 0
                    assert [read(addr) for addr in addresses] == before
                    # TC32 owns +0x80..+0x9b.
                    write(base+0x88, 0x87654321)
                    assert read(base+0x88) == 0x87654321
                    for off in [-4, 0x64, 0x68, 0x6c, 0x7c, 0x9c, 0xa0]:
                        write(base+off, 0xdeadbeef)
                        assert read(base+off) == 0
                    assert read(base+0x88) == 0x87654321
                    assert [read(addr) for addr in addresses] == before
                    # All PMU watchdog words (and enclosing neighbors) stay holes.
                    # Positive control: invalid_mem must log these transactions.
                    for addr in range(0x144000d0, 0x144000f0, 4):
                        write(addr, 0xdeadbeef)
                        assert read(addr) == 0
                    assert [read(addr) for addr in addresses] == before
                    # A zero reference does not arm a periodic timer.
                    for channel in range(6):
                        write(base+channel*16, 9)
                    write(base+0x60, 0xffffffff)
                    assert read(0x17301208) & 0xfe == 0
                    q.command('system_reset')
                    assert all(read(addr) == 0 for addr in addresses)
                    # Stock video clock uses channel 1 with divide by 2
                    # and 6000 input ticks per interrupt.
                    write(0x17301108, 4)
                    write(base + 0x18, 6000)
                    write(base + 0x10, 9)
                    for _ in range(2):
                        q.command('cont')
                        time.sleep(.02)
                        q.command('stop')
                        assert read(base + 0x60) & 0x202 == 0x202
                        assert read(0x17301208) & 4
                        write(base + 0x60, 0x202)
                        write(0x17301288, 4)
                        assert read(base + 0x60) == 0
                        assert read(0x17301208) & 4 == 0
                    write(base + 0x10, 0)
                    q.command('cont')
                    time.sleep(.02)
                    q.command('stop')
                    assert read(base + 0x60) == 0
                    # The AP watchdog is timer channel 6. A 120-count,
                    # divide-by-two program expires after 20 us at 12 MHz.
                    write(0x17301288, 0x80)  # GICD_ICPENDR2, INTID71.
                    write(base + 0x60, 0x4040)
                    write(base + 0x78, 120)
                    write(0x17301108, 0x80)  # GICD_ISENABLER2, INTID71.
                    write(base + 0x70, 9)
                    q.command('cont')
                    time.sleep(.02)
                    q.command('stop')
                    assert read(base + 0x60) & 0x4040 == 0x4040
                    assert read(0x17301208) & 0x80
                    assert read(base + 0x78) == 0
                    write(base + 0x60, 0x4040)
                    write(0x17301288, 0x80)
                    assert read(base + 0x60) == 0
                    assert read(0x17301208) & 0x80 == 0
                    # Zero TWDCLR reloads 0xffff and rearms. A short count
                    # then proves the rearmed timer reaches INTID71 again.
                    write(base + 0x78, 120)
                    write(base + 0x74, 0)
                    assert read(base + 0x78) == 0xffff
                    write(base + 0x78, 120)
                    q.command('cont')
                    time.sleep(.02)
                    q.command('stop')
                    assert read(base + 0x60) & 0x4040 == 0x4040
                    assert read(0x17301208) & 0x80
                    write(base + 0x70, 0)
                    write(base + 0x60, 0x4040)
                    write(0x17301288, 0x80)
                    q.command('cont')
                    time.sleep(.02)
                    q.command('stop')
                    assert read(base + 0x60) == 0
                    assert read(0x17301208) & 0x80 == 0
                q.command('quit')
                p.wait(timeout=5)
            finally:
                if q:
                    q.close()
                if p.poll() is None:
                    p.kill()
                    p.wait()
        log_text = (a.output / 'host.log').read_text()
        for addr in [0x144000d8, 0x144000dc, 0x144000e0, 0x144000e4]:
            for kind in ['read', 'write']:
                assert f"Invalid {kind} at addr {addr:#x}, size 4".lower() in log_text.lower()
        dump = root / 'vmstate.json'
        subprocess.run([str(a.qemu), '-M', 'gen5w-tcc803x-v1',
                        '-nodefaults', '-display', 'none', '-serial', 'none',
                        '-dump-vmstate', str(dump)], check=True, capture_output=True)
        state = json.loads(dump.read_text())['gen5w-tcc803x-timer-channels']['Description']
        assert state['version_id'] == 5 and state['minimum_version_id'] == 1
        fields = {f['field']: f for f in state['Fields']}
        assert fields['channels']['num'] == 24 and fields['channels']['size'] == 4
        assert fields['tireq']['size'] == 4
        assert fields['watchdog']['num'] == 3 and fields['watchdog']['size'] == 4
        assert fields['expiry']['num'] == 6
        assert 'watchdog_expiry' in fields
    result = {'schema_version': 1,
              'qemu_sha256': hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
              'passed': ['six independent channel banks and shared TIREQ W1C',
                         'TCFG/TCNT/TMREF/TREF driver sequence; IEN/EN RMW',
                         'channel 1 periodic IRQ through GIC INTID66 and W1C',
                         'aligned 32-bit accesses only; holes around unchanged TC32',
                         'TWDCFG/TWDCLR RMW; zero kick reloads 0xffff without clearing TIREQ',
                         'PMU holes positive control: invalid_mem read/write receipts',
                         'watchdog countdown, one-shot TIREQ 6/14 and GIC INTID71; disable stops expiry',
                         'watchdog aligned 32-bit only; wide access rejected',
                         'zero initial profile and warm reset of all 28 words',
                         'compiled actual reset/post_load callbacks: v1 zero defaults, v2 preservation',
                         'VMState v5/min1 preserves channel and watchdog expiries'],
              'migration': 'schema verified; full-board transfer not claimed (existing PSCI/SDHCI limitation)'}
    (a.output / 'result.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
