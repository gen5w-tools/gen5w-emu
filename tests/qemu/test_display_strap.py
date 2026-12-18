#!/usr/bin/env python3
"""Stock panel straps, SerDes transactions, and SW17700 input delivery."""
import argparse
from pathlib import Path
import struct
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
    with tempfile.TemporaryDirectory(prefix='g5w-strap-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        cmd = [str(a.qemu), '-M', 'gen5w-tcc803x-v1,display-strap=on,diagnostic-psci=on', '-nodefaults',
               '-device', 'loader,addr=0x20000000,cpu-num=0',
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

                    def call(command):
                        stream.write(command.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply

                    def read(addr):
                        return int(call(f'readl {addr:#x}').split()[1], 0)

                    def write(addr, value):
                        call(f'writel {addr:#x} {value:#x}')

                    # Stock LK straps: GPB24 (LK OEM) and GPB16 (kernel OEM)
                    # high; GPB13 (LK MON / kernel factory) and GPC14 low.
                    gpb = read(0x14200040)
                    assert gpb & (1 << 24), hex(gpb)
                    assert gpb & (1 << 16), hex(gpb)
                    assert not (gpb & (1 << 13)), hex(gpb)
                    assert not (read(0x14200080) & (1 << 14))
                    # LK raises boot_ok after sampling the monitor strap.
                    write(0x14200040, gpb | (1 << 11))
                    assert read(0x14200040) & (1 << 13)
                    # A reset restores the LK monitor strap.
                    q.command('system_reset')
                    assert read(0x14200040) & (1 << 24)
                    assert not (read(0x14200040) & (1 << 13))
                    # SerDes link-fault read on MASTER1 (bus 1): program
                    # slave+cmd1+cmd2, START, repeated START, read byte.
                    b1 = 0x16310000
                    assert read(0x163c000c) == 0
                    write(b1 + 0x08, 0x80)
                    write(b1 + 0x0c, 0x90)
                    assert read(0x163c000c) & (1 << 1)
                    write(b1 + 0x0c, 0x91)
                    assert read(0x163c000c) & (1 << 1) == 0
                    write(b1 + 0x08, 0x00)
                    write(b1 + 0x0c, 0x10)
                    write(b1 + 0x0c, 0x11)
                    write(b1 + 0x08, 0x04)
                    write(b1 + 0x0c, 0x10)
                    write(b1 + 0x0c, 0x11)
                    write(b1 + 0x08, 0x81)
                    write(b1 + 0x0c, 0x90)
                    write(b1 + 0x0c, 0x91)
                    write(b1 + 0x0c, 0x28)
                    assert read(b1 + 0x10) == 0x2a
                    assert read(b1 + 0x14) == 0x00
                    write(b1 + 0x0c, 0x29)
                    write(b1 + 0x0c, 0x40)
                    write(b1 + 0x0c, 0x41)
                    # Link-lock read returns the stock locked byte.
                    write(b1 + 0x08, 0x80)
                    write(b1 + 0x0c, 0x90)
                    write(b1 + 0x0c, 0x91)
                    write(b1 + 0x08, 0x00)
                    write(b1 + 0x0c, 0x10)
                    write(b1 + 0x0c, 0x11)
                    write(b1 + 0x08, 0x13)
                    write(b1 + 0x0c, 0x10)
                    write(b1 + 0x0c, 0x11)
                    write(b1 + 0x08, 0x81)
                    write(b1 + 0x0c, 0x90)
                    write(b1 + 0x0c, 0x91)
                    write(b1 + 0x0c, 0x28)
                    assert read(b1 + 0x10) == 0xde
                    write(b1 + 0x0c, 0x29)
                    write(b1 + 0x0c, 0x40)
                    write(b1 + 0x0c, 0x41)
                    # Write/readback echo: program then read back.
                    write(b1 + 0x08, 0x90)
                    write(b1 + 0x0c, 0x90)
                    write(b1 + 0x0c, 0x91)
                    write(b1 + 0x08, 0x02)
                    write(b1 + 0x0c, 0x10)
                    write(b1 + 0x0c, 0x11)
                    write(b1 + 0x08, 0x42)
                    write(b1 + 0x0c, 0x10)
                    write(b1 + 0x0c, 0x11)
                    write(b1 + 0x08, 0x77)
                    write(b1 + 0x0c, 0x10)
                    write(b1 + 0x0c, 0x11)
                    write(b1 + 0x0c, 0x40)
                    write(b1 + 0x0c, 0x41)
                    write(b1 + 0x08, 0x90)
                    write(b1 + 0x0c, 0x90)
                    write(b1 + 0x0c, 0x91)
                    write(b1 + 0x08, 0x02)
                    write(b1 + 0x0c, 0x10)
                    write(b1 + 0x0c, 0x11)
                    write(b1 + 0x08, 0x42)
                    write(b1 + 0x0c, 0x10)
                    write(b1 + 0x0c, 0x11)
                    write(b1 + 0x08, 0x91)
                    write(b1 + 0x0c, 0x90)
                    write(b1 + 0x0c, 0x91)
                    write(b1 + 0x0c, 0x28)
                    assert read(b1 + 0x10) == 0x77
                    write(b1 + 0x0c, 0x29)
                    write(b1 + 0x0c, 0x40)
                    write(b1 + 0x0c, 0x41)
                    def command(code, byte=None):
                        if byte is not None:
                            write(b1 + 8, byte)
                        write(b1 + 12, code)
                        write(b1 + 12, code | 1)

                    def serdes_write(address, reg, payload=b''):
                        command(0x90, address)
                        for byte in reg.to_bytes(2, 'big') + payload:
                            command(0x10, byte)
                        command(0x40)

                    def serdes_read(address, reg):
                        # The Linux driver uses separate write/read transfers.
                        serdes_write(address, reg)
                        command(0x90, address | 1)
                        command(0x28)
                        byte = read(b1 + 0x10)
                        command(0x40)
                        return byte

                    assert serdes_read(0x90, 0x20f) == 0x89
                    serdes_write(0x80, 0x215, b'\xa3')
                    serdes_write(0x90, 0x215, b'\x24')
                    assert serdes_read(0x80, 0x215) == 0xa3
                    assert serdes_read(0x90, 0x215) == 0x24

                    def transfer(reg, payload=b'', size=0):
                        command(0x90, 0x50)
                        command(0x10, reg >> 8 | (0x20 if size > 4 else 0))
                        command(0x10, reg & 0xff)
                        for byte in payload:
                            command(0x10, byte)
                        result = bytearray()
                        if size:
                            command(0x90, 0x51)
                            for index in range(size):
                                command(0x28 if index == size - 1 else 0x20)
                                result.append(read(b1 + 0x10))
                        command(0x40)
                        return result

                    assert transfer(0x100, size=4) == b'0771'
                    assert transfer(0x244, size=8) == b'LA123WF7'
                    transfer(0xc01, payload=struct.pack('<I', 1))

                    # INTID 35 is the polarity-adjusted external interrupt 3.
                    gic = 0x17301000
                    write(gic + 0x820, 0x01010101)  # Target INTIDs 32–35 at CPU0.
                    write(gic + 0x104, 1 << 3)
                    write(gic + 0xc08, 0x80)  # Edge-triggered INTID 35.
                    write(0x20000000, 0x14000000)  # Loop while QMP delivers input.
                    def send_touch(x, y, down=None):
                        events = [
                            {'type': 'abs', 'data': {'axis': 'x', 'value': x}},
                            {'type': 'abs', 'data': {'axis': 'y', 'value': y}},
                        ]
                        if down is not None:
                            events.append({'type': 'btn', 'data': {'button': 'left', 'down': down}})
                        q.command('input-send-event', {'events': events})

                    q.command('cont')
                    send_touch(0, 0, True)
                    send_touch(32767, 32767)
                    send_touch(32767, 32767, False)
                    q.command('stop')

                    # Simulate IRQ acknowledgement before the guest's threaded
                    # I2C handler runs. An unread report must not re-latch INTID 35.
                    assert read(gic + 0x204) & (1 << 3)
                    write(gic + 0x284, 1 << 3)
                    q.command('cont')
                    time.sleep(.08)
                    q.command('stop')
                    assert not (read(gic + 0x204) & (1 << 3))
                    report = transfer(0x200, size=24)
                    assert report[9] == 1 and report[12] >> 4 == 1
                    assert struct.unpack_from('<HH', report, 14) == (0, 0)

                    for phase in (2, 3):
                        assert read(gic + 0x204) & (1 << 3)
                        write(gic + 0x284, 1 << 3)
                        report = transfer(0x200, size=24)
                        assert report[9] == 1
                        assert report[12] >> 4 == phase
                        assert struct.unpack_from('<HH', report, 14) == (1920, 720)
                    assert not (read(gic + 0x204) & (1 << 3))
                    assert transfer(0x200, size=24)[9] == 0

                    # Fill the FIFO while the guest is busy. A second press
                    # must leave the first release intact and follow it once
                    # the guest starts reading, even without more host input.
                    q.command('cont')
                    send_touch(0, 0, True)
                    for x in range(1, 63):
                        send_touch(x * 100, 0)
                    send_touch(6500, 0, False)
                    send_touch(7000, 0, True)
                    q.command('stop')
                    phases = [transfer(0x200, size=24)[12] >> 4 for _ in range(65)]
                    assert phases == [1] + [2] * 62 + [3, 1], phases
                    q.command('cont')
                    send_touch(7000, 0, False)
                    q.command('stop')
                    assert transfer(0x200, size=24)[12] >> 4 == 3
                    write(gic + 0x284, 1 << 3)

                    transfer(0x274, payload=struct.pack('<I', 1))
                    q.command('cont')
                    deadline = time.monotonic() + 3
                    while not (read(gic + 0x204) & (1 << 3)):
                        assert time.monotonic() < deadline, 'Missing SW17700 alive IRQ'
                        time.sleep(.01)
                    q.command('stop')
                    heartbeat = transfer(0x200, size=24)
                    assert (heartbeat[6] & 0xf) == 8
                    assert heartbeat[9] == 0
                q.command('quit')
                p.wait(timeout=5)
            finally:
                if q:
                    q.close()
                if p.poll() is None:
                    p.kill()
                    p.wait()
    (a.output / 'result.json').write_text(
        '{"passed": ["GPB24+GPB16 strapped, GPB13/GPC14 low", '
        '"line-fault 0x2a and link-lock 0xde served with IRQ completion", '
        '"write/readback echo on bus 1", "SW17700 identity, touch reports and alive IRQ"]}\n')
    print('display strap passed')


if __name__ == '__main__':
    main()
