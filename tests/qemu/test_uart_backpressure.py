#!/usr/bin/env python3
"""A full MICOM UART2 pipe must pause PL081 TX without blocking QMP."""
import argparse
import os
from pathlib import Path
import select
import subprocess
import tempfile
import time

from test_supervisor import QMP, connect


UART = 0x16620000
DMA = 0x16682000
BUFFER = 0x20410000
FIFO_FULL_AND_BUSY = 0x28


def fill_pipe(fd):
    os.set_blocking(fd, False)
    count = 0
    for size in (4096, 1):
        while True:
            try:
                count += os.write(fd, b'\x00' * size)
            except BlockingIOError:
                break
    return count


def read_exactly(fd, count):
    deadline = time.monotonic() + 5
    data = bytearray()
    while len(data) < count:
        remaining = deadline - time.monotonic()
        assert remaining > 0 and select.select([fd], [], [], remaining)[0], (
            f'UART stalled after {len(data)}/{count} bytes'
        )
        chunk = os.read(fd, count - len(data))
        assert chunk, 'QEMU closed UART output'
        data.extend(chunk)
    return data


def exercise(qemu, root, reader, writer):
    padding = fill_pipe(writer)
    assert padding > 0
    log = root / 'uart2.log'
    argv = [
        str(qemu.resolve()), '-M', 'gen5w-tcc803x-v1,lk-boot=on',
        '-nodefaults', '-display', 'none', '-monitor', 'none', '-S',
        '-serial', 'null', '-serial', 'null', '-serial', 'chardev:micom',
        '-chardev', f'stdio,id=micom,signal=off,logfile={log}',
        '-qmp', f'unix:{root}/qmp,server=on,wait=off',
        '-qtest', f'unix:{root}/qtest,server=on,wait=off',
    ]
    with (root / 'host.log').open('wb') as host:
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=writer, stderr=host)
        qmp = None
        try:
            qmp = QMP(root / 'qmp')
            with connect(root / 'qtest') as sock, sock.makefile('rwb', buffering=0) as stream:
                def call(command):
                    stream.write(command.encode() + b'\n')
                    reply = stream.readline().decode().strip()
                    assert reply.startswith('OK'), reply
                    return reply

                def read(address):
                    return int(call(f'readl {address:#x}').split()[1], 0)

                def write(address, value):
                    call(f'writel {address:#x} {value:#x}')

                payload = bytes(range(96))
                call(f'write {BUFFER:#x} {len(payload)} 0x{payload.hex()}')
                write(UART + 0x30, 0x301)  # UART, RX and TX enabled
                write(UART + 0x2c, 0x70)  # 8-bit words, FIFOs enabled
                write(UART + 0x48, 2)    # TX DMA enabled
                write(DMA + 0x30, 1)

                def start_dma():
                    write(DMA + 0x100, BUFFER)
                    write(DMA + 0x104, UART)
                    write(DMA + 0x10c, (1 << 31) | (1 << 26) | len(payload))
                    write(DMA + 0x110, (1 << 15) | (1 << 11) | (4 << 6) | 1)

                start_dma()
                assert read(UART + 0x18) & FIFO_FULL_AND_BUSY == FIFO_FULL_AND_BUSY
                assert read(DMA + 0x10c) & 0xfff == len(payload) - 16
                assert not read(DMA + 0x04) & 1
                assert qmp.command('query-status')['status'] == 'prelaunch'

                assert read_exactly(reader, padding + len(payload)) == bytes(padding) + payload
                assert read(DMA + 0x04) & 1
                assert read(UART + 0x18) & 0xa8 == 0x80  # TX empty and idle
                assert log.read_bytes() == payload
                write(DMA + 0x08, 1)

                assert fill_pipe(writer) > 0
                start_dma()
                assert read(UART + 0x18) & FIFO_FULL_AND_BUSY == FIFO_FULL_AND_BUSY
                qmp.command('quit')
                assert process.wait(timeout=5) == 0
        finally:
            if qmp:
                qmp.close()
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdin.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    args = parser.parse_args()
    reader, writer = os.pipe()
    try:
        with tempfile.TemporaryDirectory(prefix='g5w-uart-', dir='/tmp') as tmp:
            exercise(args.qemu, Path(tmp), reader, writer)
    finally:
        os.close(reader)
        os.close(writer)
    print('UART2 DMA paused, resumed in order, and QMP quit with the pipe full')


if __name__ == '__main__':
    main()
