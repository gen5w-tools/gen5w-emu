#!/usr/bin/env python3
"""Exercise the DWC2 USB ADB path without firmware or a real ADB server."""
import argparse
import socket
from pathlib import Path
import struct
import subprocess
import tempfile
import time

from test_supervisor import QMP, connect

BASE = 0x11980000
BUFFER = 0x26001000
IN_ENABLE = (1 << 31) | (1 << 26)
SETUP_SIZE = (3 << 29) | (1 << 19) | 24

DEVICE = bytes.fromhex('1201000200000040 d118 014e 0001 00000001')
CONFIG = bytes.fromhex(
    '090220000101008032'      # Configuration
    '0904000002ff420100'      # ADB interface
    '07058102000200'          # Bulk IN 1
    '07050202000200'          # Bulk OUT 2
)


class Registers:
    def __init__(self, stream):
        self.stream = stream

    def call(self, line):
        self.stream.write(line.encode() + b'\n')
        result = self.stream.readline().split()
        assert result and result[0] == b'OK', (line, result)
        return result[1:]

    def get(self, offset):
        return int(self.call(f'readl {BASE + offset:#x}')[0], 0)

    def set(self, offset, value):
        self.call(f'writel {BASE + offset:#x} {value:#x}')

    def buffer(self, length):
        data, = self.call(f'read {BUFFER:#x} {length}')
        return bytes.fromhex(data[2:].decode())

    def fill(self, data):
        self.call(f'write {BUFFER:#x} {len(data)} 0x{data.hex()}')

    def wait(self, offset, mask, value):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            current = self.get(offset)
            if current & mask == value:
                return current
            time.sleep(.002)
        raise AssertionError(f'{offset:#x}: {current:#x} & {mask:#x} != {value:#x}')

    def setup(self, request):
        self.set(0xb10, SETUP_SIZE)
        self.set(0xb14, BUFFER)
        self.set(0xb00, IN_ENABLE)
        self.wait(0xb08, 8, 8)
        assert self.buffer(8) == request
        assert self.get(0xb10) & (3 << 29) == (2 << 29)
        self.set(0xb08, 8)

    def control_in(self, payload):
        if payload:
            self.fill(payload)
        self.set(0x910, (1 << 19) | len(payload))
        self.set(0x914, BUFFER)
        self.set(0x900, IN_ENABLE)
        self.wait(0x908, 1, 1)
        self.set(0x908, 1)

    def status_out(self):
        self.set(0xb10, (2 << 29) | (1 << 19) | 64)
        self.set(0xb14, BUFFER)
        self.set(0xb00, IN_ENABLE)
        self.wait(0xb08, 1, 1)
        self.set(0xb08, 1)

    def bulk_out(self, payload, capacity):
        self.set(0xb50, (2 << 19) | capacity)
        self.set(0xb54, BUFFER)
        self.set(0xb40, IN_ENABLE)
        self.wait(0xb48, 1, 1)
        assert self.buffer(len(payload)) == payload
        assert self.get(0xb50) & 0x7ffff == capacity - len(payload)
        self.set(0xb48, 1)


def exercise(regs, port):
    assert regs.get(0x14) & 1
    regs.set(0xc, (regs.get(0xc) & ~(1 << 29)) | (1 << 30))
    assert not regs.get(0x14) & 1
    assert not regs.get(0) & (1 << 19)

    regs.set(0x08, 0x21)  # DMA and global interrupts
    regs.set(0x18, 0x000c3000)
    regs.set(0x810, 1)
    regs.set(0x814, 9)
    regs.set(0x81c, 0x00050003)
    regs.set(0x804, 0)  # Guest pullup
    with socket.create_connection(('127.0.0.1', port), timeout=3) as host:
        regs.wait(0, 1 << 19, 1 << 19)
        regs.wait(0x14, 1 << 12, 1 << 12)
        regs.set(0x14, 1 << 12)
        regs.wait(0x14, 1 << 13, 1 << 13)
        regs.set(0x14, 1 << 13)

        regs.setup(bytes.fromhex('8006000100001200'))
        regs.control_in(DEVICE)
        regs.status_out()
        regs.setup(bytes.fromhex('0005010000000000'))
        regs.set(0x800, 1 << 4)
        regs.control_in(b'')
        regs.setup(bytes.fromhex('8006000200000002'))
        regs.control_in(CONFIG)
        regs.status_out()
        regs.setup(bytes.fromhex('0009010000000000'))
        regs.control_in(b'')

        payload = bytes(range(256)) * 2
        header = struct.pack('<4s5I', b'WRTE', 1, 2, len(payload), 0, 0xbaabada8)
        host.sendall(header[:11])
        host.sendall(header[11:] + payload)
        regs.bulk_out(header, 512)
        regs.bulk_out(payload, 1024)

        regs.fill(header)
        regs.set(0x930, (1 << 19) | len(header))
        regs.set(0x934, BUFFER)
        regs.set(0x920, IN_ENABLE)
        assert host.recv(len(header), socket.MSG_WAITALL) == header
        regs.wait(0x928, 1, 1)
        regs.set(0x928, 1)

    regs.wait(0, 1 << 19, 0)
    regs.set(0xc, (regs.get(0xc) & ~(1 << 30)) | (1 << 29))
    assert regs.get(0x14) & 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='g5w-gadget-', dir='/tmp') as temporary:
        root = Path(temporary)
        idle = root / 'idle'
        idle.write_bytes(struct.pack('<I', 0x14000000))  # AArch64 branch to self
        qmp_path, qtest_path = root / 'qmp', root / 'qtest'
        cmd = [str(args.qemu.resolve()), '-M',
               'gen5w-tcc803x-v1,diagnostic-psci=on,usb-adb-chardev=adb',
               '-nodefaults', '-display', 'none', '-serial', 'none', '-monitor', 'none',
               '-device', f'loader,file={idle},addr=0x26000000,force-raw=on,cpu-num=0',
               '-chardev', 'socket,id=adb,host=127.0.0.1,port=0,server=on,wait=off',
               '-qmp', f'unix:{qmp_path},server=on,wait=off',
               '-qtest', f'unix:{qtest_path},server=on,wait=off', '-S']
        with subprocess.Popen(cmd, stderr=subprocess.DEVNULL) as process:
            qmp = None
            try:
                qmp = QMP(qmp_path)
                adb = next(d['filename'] for d in qmp.command('query-chardev') if d['label'] == 'adb')
                port = int(adb.split(',')[0].rsplit(':', 1)[1])
                assert adb == f'disconnected:tcp:127.0.0.1:{port},server=on'
                with connect(qtest_path) as peer, peer.makefile('rwb', buffering=0) as stream:
                    qmp.command('cont')
                    exercise(Registers(stream), port)
                qmp.command('quit')
            finally:
                if qmp:
                    qmp.close()
                if process.poll() is None:
                    process.terminate()
    print('DWC2 role, cable, USB enumeration, and ADB bulk DMA passed')


if __name__ == '__main__':
    main()
