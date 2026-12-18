#!/usr/bin/env python3
"""Owned CPU instructions verify AP reset release, A32 entry and reset races.

This uses an owned WFI-only R5 ROM, never a patched stock firmware image.
"""
import argparse
from pathlib import Path
import struct
import subprocess
import tempfile
import time
from test_supervisor import QMP, GDB, connect


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='g5w-ap-reset-') as directory:
        root = Path(directory)
        rom = root / 'owned-wfi-rom.bin'
        rom.write_bytes(struct.pack('<II', 0xe320f003, 0xeafffffd).ljust(131072, b'\0'))
        command = [str(args.qemu.resolve()), '-M', f'gen5w-tcc803x-v1,r5-rom={rom}',
                   '-m', '4G', '-smp', '6', '-display', 'none', '-serial', 'null',
                   '-monitor', 'none', '-S',
                   '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                   '-qtest', f'unix:{root}/qtest,server=on,wait=off',
                   '-gdb', f'unix:{root}/gdb,server=on,wait=off']
        with (root / 'host.log').open('w') as log:
            process = subprocess.Popen(command, stdout=log, stderr=log)
            qmp = debugger = None
            try:
                qmp = QMP(root / 'qmp')
                assert len(qmp.command('query-cpus-fast')) == 6
                debugger = GDB(root / 'gdb')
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
                    def registers(cpu=0):
                        return qmp.command('human-monitor-command',
                                           {'command-line': 'info registers', 'cpu-index': cpu})
                    def until(predicate):
                        deadline = time.monotonic() + 3
                        while not predicate():
                            if time.monotonic() >= deadline:
                                raise AssertionError(registers())
                            time.sleep(.005)
                    # movw/movt r0,c1000100; mov r1,5a; str r1,[r0]; WFI; loop.
                    code = [0xe3000100, 0xe34c0100, 0xe3a0105a, 0xe5801000,
                            0xe320f003, 0xeafffffd]
                    for i, word in enumerate(code):
                        write(0xf1000000 + i * 4, word)
                    write(0x14400014, 0x10000005)
                    assert debugger.command('Hg1') == 'OK'
                    assert debugger.command('m0,4') == struct.pack('<I', code[0]).hex()
                    assert debugger.command('Hg5') == 'OK'
                    assert debugger.command('m0,4') == '03f020e3'  # R5 ROM remains its own view
                    write(0x17000004, 0xffffffff)
                    qmp.command('cont')
                    until(lambda: read(0xc1000100) == 0x5a)
                    assert 'svc32' in registers()
                    assert all('PSTATE=' in registers(i) for i in range(1, 4))
                    # Assert reset: the primary returns to its reset A64 state,
                    # not merely a parked A32 WFI instruction.
                    write(0x17000004, 0xffff7fff)
                    until(lambda: 'PSTATE=' in registers())
                    write(0xc1000100, 0)
                    write(0x17000004, 0xffffffff)
                    until(lambda: read(0xc1000100) == 0x5a)
                    # A pending release must not survive a system reset.
                    qmp.command('stop')
                    write(0x17000004, 0xffff7fff)
                    write(0xc1000100, 0)
                    write(0x17000004, 0xffffffff)
                    qmp.command('system_reset')
                    qmp.command('cont')
                    time.sleep(.03)
                    assert read(0xc1000100) == 0
                    assert 'PSTATE=' in registers()
                    # Both views and real guest execution still work afterward.
                    write(0x14400014, 0x10000005)
                    write(0x17000004, 0xffffffff)
                    until(lambda: read(0xc1000100) == 0x5a)
                    # Real virtual-time watchdog IRQ and machine reset, using
                    # the same password/count sequence as stock BL1.
                    qmp.command('stop')
                    write(0x1b934008, 0x1234)
                    assert read(0x1b934008) == 0xffff
                    write(0x1b934014, 0x8030ace5)
                    write(0x1b934008, 23999)
                    write(0x1b934014, 0x8030ace5)
                    write(0x1b93400c, 23999999)
                    write(0x1b934014, 0x8030ace5)
                    write(0x1b934000, 1)
                    qmp.command('cont')
                    until(lambda: bool(read(0x1b901204) & (1 << 29)))
                    qmp.command('stop')
                    write(0x1b934014, 0x8030ace5)
                    write(0x1b934000, 0)
                    assert read(0x1b934008) == 23999
                    write(0x1b934014, 0x8030ace5)
                    write(0x1b93400c, 239999)
                    write(0xc1000100, 0)
                    write(0x1b934014, 0x8030ace5)
                    write(0x1b934000, 1)
                    qmp.command('cont')
                    until(lambda: read(0x1b934000) == 0)
                    assert read(0x14400014) == 5
                    # CM4 reads its reset vectors from shared code SRAM;
                    # only executed owned Thumb code produces this marker.
                    write(0x19080000, 0x10080)
                    write(0x19080004, 9)
                    thumb = struct.pack('<6HI', 0x4802, 0x215a, 0x6001, 0xbf30,
                                        0xe7fd, 0xbf00, 0xc1000104)
                    for off in range(0, len(thumb), 4):
                        write(0x19080008 + off, int.from_bytes(thumb[off:off + 4], 'little'))
                    write(0xc1000104, 0)
                    write(0x19100018, 0xffffffff)
                    write(0x19100018, 0xfffffff9)
                    until(lambda: read(0xc1000104) == 0x5a)
                    write(0x19100018, 0xffffffff)
                    assert read(0xc1000100) == 0
                    # Native A64 reset consumes guest RVBAR and state strap.
                    arm64 = [0x580000c0, 0x528014c1, 0xb9000001,
                             0xd503207f, 0x17ffffff, 0xd503201f,
                             0xc1000108, 0]
                    for i, instruction in enumerate(arm64):
                        write(0xf000e000 + 4 * i, instruction)
                    write(0xc1000108, 0)
                    write(0x17100018, 1 << 24)
                    write(0x1710001c, 0)
                    write(0x17100020, 0xf000e000)
                    write(0x17100004, 0xfff1efff)
                    write(0x17100004, 0xfff1ffff)
                    until(lambda: read(0xc1000108) == 0xa6)
                    assert 'R15=' not in registers()
                    # SEVL satisfies the first WFE locally; only the second
                    # enters standby. CM4's SEV wakes it without an IRQ.
                    write(0x17100018, 0)
                    write(0x17100004, 0xfff1efff)
                    event_code = [0xe300010c, 0xe34c0100, 0xe320f005,
                                  0xe320f002, 0xe3a01001,
                                  0xe5801000, 0xe320f002, 0xe3a01002,
                                  0xe5801000, 0xe320f003, 0xeafffffd]
                    for i, instruction in enumerate(event_code):
                        write(0xf1000000 + 4 * i, instruction)
                    write(0xc100010c, 0)
                    write(0x14400014, 0x10000005)
                    write(0x17100004, 0xfff1ffff)
                    until(lambda: read(0x17100040) & (1 << 12))
                    assert read(0xc100010c) == 1
                    assert read(0x17100040) & 0xff000 == 0xe1000
                    write(0x19080008, 0xbf30bf40)  # SEV; WFI
                    write(0x1908000c, 0xbf00e7fd)
                    write(0x19100018, 0xfffffff9)
                    until(lambda: read(0xc100010c) == 2)
                    until(lambda: read(0x17100040) & (1 << 16))
                    assert not read(0x17100040) & (1 << 12)
                    # Each secondary consumes its own A64 reset vector and
                    # remains held until BOTH SMU and PMU release its resets.
                    qmp.command('stop')
                    write(0x14400044, 0x800007f8)
                    for core in range(1, 4):
                        base = 0xf000e100 + core * 0x100
                        marker = 0xc1000110 + core * 4
                        payload = [0x580000c0, 0x528014c1, 0xb9000001,
                                   0xd503207f, 0x17ffffff, 0xd503201f,
                                   marker, 0]
                        for i, instruction in enumerate(payload):
                            write(base + i * 4, instruction)
                        write(marker, 0)
                        write(0x1710001c + core * 8, 0)
                        write(0x17100020 + core * 8, base)
                    write(0x17100018, 0xe << 24)
                    write(0x17100004, 0xffffffff)
                    qmp.command('cont')
                    time.sleep(.01)
                    assert all(read(0xc1000110 + core * 4) == 0 for core in range(1, 4))
                    power = 0x800007f8
                    for core in range(1, 4):
                        power |= 1 << (10 + core)
                        write(0x14400044, power)
                        until(lambda: read(0xc1000110 + core * 4) == 0xa6)
                        assert all(read(0xc1000110 + j * 4) == 0 for j in range(core + 1, 4))
                    # A reset/release for CPU2 must not restart CPUs1 or3.
                    write(0xc1000114, 0x11)
                    write(0xc100011c, 0x33)
                    write(0x14400044, power & ~(1 << 12))
                    write(0xc1000118, 0)
                    write(0x14400044, power)
                    until(lambda: read(0xc1000118) == 0xa6)
                    assert read(0xc1000114) == 0x11 and read(0xc100011c) == 0x33
                    qmp.command('stop')
                    write(0x14400044, power & ~(1 << 12))
                    write(0xc1000118, 0)
                    write(0x14400044, power)
                    write(0x14400044, power & ~(1 << 12))
                    qmp.command('cont')
                    time.sleep(.01)
                    assert read(0xc1000118) == 0
                    # TC32 follows the programmed PLL source. Disabling it
                    # stops ticks; enabling it resumes without resetting count.
                    write(0x14000044, 0x85002004)  # 24 MHz * 128 / 4 = 768 MHz
                    write(0x140000d8, 0x6100003f)  # PLL1 / 64 = 12 MHz
                    write(0x14300080, 1 << 24)
                    first = read(0x14300094)
                    time.sleep(.002)
                    assert read(0x14300094) > first + 12000
                    write(0x14000044, 0x05002004)
                    stopped = read(0x14300094)
                    time.sleep(.002)
                    assert read(0x14300094) == stopped
                    write(0x14000044, 0x85002004)
                    time.sleep(.002)
                    assert read(0x14300094) > stopped + 12000

                    # An uncleared MICOM periodic match stays latched while
                    # the divider counter advances. Clearing it rearms it.
                    write(0x1b931078, 0x65000000)
                    write(0x1b933000, 0x01000000 | (239999))
                    until(lambda: read(0x1b933018) & (1 << 31))
                    first = read(0x1b933014)
                    until(lambda: read(0x1b933014) > first)
                    assert read(0x1b933018) == 1 << 31
                    qmp.command('stop')
                    write(0x1b933018, 1 << 31)
                    assert read(0x1b933018) == 0
                    qmp.command('cont')
                    until(lambda: read(0x1b933018) & (1 << 31))
                    write(0x1b933000, 0)

                    # The stock monitor configures the separate PMU watchdog
                    # through secure calls. Reload postpones an actual reset;
                    # disabling it cancels expiry rather than leaving stale work.
                    write(0x144000dc, 2399999)
                    write(0x144000e0, 2399999)
                    write(0x144000d8, 0x80000040)
                    assert read(0x144000e4) == 0
                    time.sleep(.02)
                    write(0x144000e4, 1)
                    time.sleep(.02)
                    assert read(0x144000d8) == 0x80000040
                    until(lambda: read(0x144000d8) == 0)
                    assert read(0x144000dc) == 0 and read(0x144000e0) == 0
                    # The stock Android monitor enables the counter without
                    # selecting a reset destination. Preserve the upper PMU
                    # scratch bits while starting a fresh LK boot session.
                    write(0x14400174, 0x101)
                    write(0x144000e0, 239999)
                    write(0x144000d8, 0x80000000)
                    until(lambda: read(0x144000d8) == 0)
                    assert read(0x14400174) == 0x100
                    write(0x144000e0, 239999)
                    write(0x144000d8, 0x80000040)
                    write(0x144000d8, 0)
                    time.sleep(.02)
                    assert read(0x144000e0) == 239999


                qmp.command('quit')
                process.wait(timeout=5)
            finally:
                if debugger:
                    debugger.socket.close()
                if qmp:
                    qmp.close()
                if process.poll() is None:
                    process.kill()
                    process.wait()
    print('AP A32/A64 reset, shared views, four-core reset gates and vectors, reset races, WFE/SEV, PLL timer clock, and watchdog IRQ/reset passed')


if __name__ == '__main__':
    main()
