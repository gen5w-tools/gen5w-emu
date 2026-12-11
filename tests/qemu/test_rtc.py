#!/usr/bin/env python3
"""RTC host/guest BCD time, tick/reset/VMState and exact access admission."""
import argparse
import calendar
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time
from test_supervisor import QMP, connect

BASE = 0x16480000
TIME_OFFSETS = [0x40, 0x3c, 0x34, 0x38, 0x30, 0x2c, 0x28]
STORAGE_OFFSETS = [0, 4, 8, 0xc, 0x10, 0x14, 0x18, 0x1c, 0x20, 0x24,
                   0x44, 0x48, 0x4c]


def check_access(output):
    # On this 32-bit target qtest readq/writeq are split before dispatch.
    # Compile the actual callback to test 8-byte rejection directly.
    source = (Path(__file__).resolve().parents[2] /
              'runtime/qemu/hw/arm/gen5w-rtc.c').read_text()
    callback = re.search(r'static bool rtc_accepts\([\s\S]+?\n\}', source).group()
    code = r"""
#include <assert.h>
#include <stdint.h>
#include <stdbool.h>
typedef uint64_t hwaddr;
typedef int MemTxAttrs;
enum { RTC_WORDS = 20 };
""" + callback + r"""
int main(void) {
    for (hwaddr off = 0; off <= 0x60; off++) {
        for (unsigned size = 1; size <= 8; size++) {
            bool expected = size == 4 && off % 4 == 0 && off <= 0x4c;
            assert(rtc_accepts(0, off, size, false, 0) == expected);
            assert(rtc_accepts(0, off, size, true, 0) == expected);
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


def from_bcd(value):
    return (value & 0xf) + 10 * ((value >> 4) & 0xf)


def timestamp(values):
    year, month, date, _weekday, hour, minute, second = values
    decoded = [from_bcd(second), from_bcd(minute), from_bcd(hour)]
    year = from_bcd(year >> 8) * 100 + from_bcd(year & 0xff)
    return calendar.timegm((year, from_bcd(month), from_bcd(date),
                            decoded[2], decoded[1], decoded[0], 0, 0, 0))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.qemu = args.qemu.resolve()
    args.output = args.output.resolve()
    args.output.mkdir(exist_ok=False)
    check_access(args.output)
    rejected = []
    with tempfile.TemporaryDirectory(prefix='g5w-rtc-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        command = [str(args.qemu), '-M', 'gen5w-tcc803x-v1', '-nodefaults',
                   '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
                   '-rtc', 'base=utc,clock=host',
                   '-d', 'unimp,guest_errors', '-D', str(args.output / 'faults.log'),
                   '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                   '-qtest', f'unix:{root}/qtest,server=on,wait=off']
        with (args.output / 'host.log').open('w') as log:
            process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
            qmp = None
            try:
                qmp = QMP(root / 'qmp')
                with connect(root / 'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)

                    def call(text):
                        stream.write(text.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), (text, reply)
                        return reply

                    def read(offset):
                        return int(call(f'readl {BASE + offset:#x}').split()[1], 0)

                    def write(offset, value):
                        call(f'writel {BASE + offset:#x} {value:#x}')

                    def rmw(offset, clear=0, setbits=0):
                        value = (read(offset) & ~clear) | setbits
                        write(offset, value)
                        assert read(offset) == value
                        actual.append([offset, value])

                    def gettime():
                        # Exact tca_rtc_gettime() lock/read/lock sequence.
                        rmw(0, setbits=2)
                        rmw(4, setbits=1)
                        rmw(0, clear=16)
                        while True:
                            seconds = read(0x28)
                            values = [read(offset) for offset in TIME_OFFSETS]
                            if values[-1] == seconds:
                                break
                        rmw(4, clear=1)
                        rmw(0, clear=2)
                        return values

                    offsets = list(range(0, 0x50, 4))
                    actual = []
                    assert all(read(offset) == 0 for offset in STORAGE_OFFSETS)
                    before_host = datetime.now(timezone.utc).timestamp()
                    initial = gettime()
                    after_host = datetime.now(timezone.utc).timestamp()
                    assert before_host - 2 <= timestamp(initial) <= after_host + 2

                    # Control and alarm words remain independent storage.
                    for offset in STORAGE_OFFSETS:
                        write(offset, 0xa5a50000 ^ offset)
                    assert all(read(offset) == (0xa5a50000 ^ offset)
                               for offset in STORAGE_OFFSETS)
                    qmp.command('system_reset')
                    assert all(read(offset) == (0xa5a50000 ^ offset)
                               for offset in STORAGE_OFFSETS)

                    # Same-generation probe RMW sequence.
                    rmw(0, setbits=2)
                    rmw(4, setbits=1)
                    rmw(0, setbits=1)
                    rmw(4, clear=0x8000)
                    rmw(4, clear=0x3000)
                    rmw(4, clear=0x700)
                    rmw(4, setbits=0x8000)
                    rmw(0, clear=0xc0)
                    rmw(8, clear=0xffffffff)
                    rmw(0x44, setbits=4)
                    rmw(0x44, clear=0xb)
                    rmw(0, clear=1)
                    rmw(0, clear=2)
                    rmw(4, clear=1)

                    # tca_rtc_settime(): halt, reset count, write BCD fields,
                    # then run. These values represent 2015-01-01 09:30:00 UTC.
                    rmw(0, setbits=2)
                    rmw(4, setbits=1)
                    rmw(0, setbits=1)
                    rmw(0, clear=16)
                    rmw(0, setbits=16)
                    for offset, value in [(0x28, 0), (0x2c, 0x30), (0x30, 9),
                                          (0x38, 4), (0x34, 1), (0x3c, 1),
                                          (0x40, 0x2015)]:
                        write(offset, value)
                    rmw(4, setbits=0x8000)
                    rmw(0, clear=1)
                    rmw(4, clear=1)
                    rmw(0, clear=2)
                    expected = [0x2015, 1, 1, 4, 9, 0x30, 0]
                    first = gettime()
                    assert first == expected, [hex(value) for value in first]
                    first_timestamp = timestamp(first)
                    time.sleep(1.15)
                    second = gettime()
                    assert 1 <= timestamp(second) - first_timestamp <= 2

                    # Battery-backed time and controls survive a warm reset.
                    qmp.command('system_reset')
                    after_reset = gettime()
                    assert 0 <= timestamp(after_reset) - timestamp(second) <= 2

                    # getalarm remains disabled/invalid diagnostic storage.
                    write(8, 0)
                    write(0x48, 0)
                    for offset in range(0xc, 0x28, 4):
                        write(offset, 0)
                    rmw(0, setbits=2)
                    rmw(4, setbits=1)
                    assert read(8) == read(0x48) == 0
                    rmw(4, clear=1)
                    rmw(0, clear=2)
                    assert [read(offset) for offset in range(0xc, 0x28, 4)] == [0] * 7

                    # Every byte position: holes and invalid widths/alignment.
                    before = [read(offset) for offset in STORAGE_OFFSETS]
                    for offset in range(0x50):
                        for width, size in [('b', 1), ('w', 2), ('l', 4)]:
                            if size == 4 and offset in offsets:
                                continue
                            if offset + size > 0x50:
                                continue
                            call(f'write{width} {BASE + offset:#x} 0xffffffff')
                            value = int(call(f'read{width} {BASE + offset:#x}').split()[1], 0)
                            assert value == 0, (offset, size, value)
                            rejected.append([offset, size])
                    assert [read(offset) for offset in STORAGE_OFFSETS] == before
                    for offset in [-4, 0x50]:
                        write(offset, 0xdeadbeef)
                        assert read(offset) == 0

                    for offset in STORAGE_OFFSETS:
                        write(offset, 0xffffffff)
                    qmp.command('system_reset')
                    assert all(read(offset) == 0xffffffff for offset in STORAGE_OFFSETS)
                qmp.command('quit')
                process.wait(timeout=5)
            finally:
                if qmp:
                    qmp.close()
                if process.poll() is None:
                    process.kill()
                    process.wait()
        dump = root / 'vmstate.json'
        subprocess.run([str(args.qemu), '-M', 'gen5w-tcc803x-v1',
                        '-nodefaults', '-display', 'none', '-serial', 'none',
                        '-dump-vmstate', str(dump)], check=True, capture_output=True)
        state = json.loads(dump.read_text())['gen5w-tcc803x-rtc']['Description']
        assert state['version_id'] == 2 and state['minimum_version_id'] == 1
        fields = {field['field']: field for field in state['Fields']}
        assert set(fields) - {'parent_obj'} == {'words', 'offset'}
        assert fields['words']['num'] == 20 and fields['words']['size'] == 4
        assert fields['offset']['size'] == 8
        (args.output / 'vmstate.json').write_text(json.dumps(state, indent=2) + '\n')
    result = {
        'schema_version': 2,
        'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
        'storage_offsets': STORAGE_OFFSETS,
        'holes': [-4, 0x50],
        'probe_rmw_writes': actual,
        'rejected_offset_widths': rejected,
        'passed': ['initial BCD time matches host UTC',
                   'guest halt/BCD/set/run sequence selects 2015-01-01 09:30:00 UTC',
                   'time advances and survives system reset with its host-clock offset',
                   'control/alarm storage and disabled invalid alarm behavior',
                   'holes, widths and alignment rejected without mutation',
                   'VMState v2 stores words and offset and accepts v1'],
        'migration': 'owned schema verified; full-board transfer not exercised',
    }
    (args.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
