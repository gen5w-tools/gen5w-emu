#!/usr/bin/env python3
"""Verify command/data ordering, actual SDMA bytes, and reset cancellation."""
import argparse
from pathlib import Path
import struct
import subprocess
import tempfile
import time
from test_supervisor import QMP, connect


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    parser.add_argument('--split-boot', action='store_true')
    parser.add_argument('--combined-boot', action='store_true')
    parser.add_argument('--snapshot', action='store_true')
    args = parser.parse_args()
    if args.split_boot and args.combined_boot:
        parser.error('--split-boot and --combined-boot are mutually exclusive')
    if args.combined_boot and not args.snapshot:
        parser.error('--combined-boot requires --snapshot for writable-overlay verification')
    with tempfile.TemporaryDirectory(prefix='g5w-dma-phase-') as directory:
        root = Path(directory)
        rom = root / 'owned-wfi-rom.bin'
        rom.write_bytes(struct.pack('<II', 0xe320f003, 0xeafffffd).ljust(131072, b'\0'))
        expected = bytes((i * 13 + 7) & 255 for i in range(1024))
        card = root / 'card.raw'
        boot_size = 131072
        with card.open('wb') as stream:
            if args.combined_boot:
                stream.write(bytes([0x51]) * boot_size)
                stream.write(bytes([0x52]) * boot_size)
            stream.write(expected)
            stream.truncate((2 * boot_size if args.combined_boot else 0) + 4 * 1024**3)
        drive = f'format=raw,readonly=on,file={card}'
        if args.snapshot:
            overlay = root / 'overlay.qcow2'
            subprocess.run([str(args.qemu.resolve().with_name('qemu-img')), 'create',
                            '-f', 'qcow2', '-F', 'raw', '-b', str(card), str(overlay)],
                           check=True, stdout=subprocess.DEVNULL)
            drive = f'format=qcow2,node-name=emmc-state,file={overlay}'
        command = [str(args.qemu.resolve()), '-M', f'gen5w-tcc803x-v1,r5-rom={rom}',
                   '-m', '4G', '-smp', '3', '-display', 'none', '-serial', 'null',
                   '-monitor', 'none', '-S',
                   '-drive', f'if=none,id=gen5w-enumeration,{drive}',
                   '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                   '-qtest', f'unix:{root}/qtest,server=on,wait=off']
        if args.snapshot:
            command += ['-global', 'emmc.gen5w-partition-writes=on']
        if args.split_boot or args.combined_boot:
            command[2] += ',r5-boot-size=131072'
        if args.split_boot:
            for index in range(2):
                partition = root / f'boot{index}.raw'
                partition.write_bytes(bytes([0x51 + index]) * 131072)
                command += ['-drive', f'if=none,id=gen5w-boot{index},format=raw,readonly=on,file={partition}']
        with (root / 'host.log').open('w') as log:
            process = subprocess.Popen(command, stdout=log, stderr=log)
            qmp = None
            try:
                qmp = QMP(root / 'qmp', timeout=120 if args.snapshot else 5)
                with connect(root / 'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)
                    def call(command):
                        stream.write(command.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply
                    def read(off, width='l'):
                        return int(call(f'read{width} {0x16440000 + off:#x}').split()[1], 0)
                    def write(off, value, width='l'):
                        call(f'write{width} {0x16440000 + off:#x} {value:#x}')
                    def cmd(index, arg=0, flags=2):
                        write(0x30, 0xffffffff)
                        write(8, arg)
                        write(0xe, index << 8 | flags, 'w')
                        assert read(0x30) & 1
                        assert not read(0x32, 'w')
                        return read(0x10)
                    def finish_dma():
                        qmp.command('cont')
                        deadline = time.monotonic() + 3
                        while not read(0x30) & 2:
                            if time.monotonic() > deadline:
                                raise AssertionError('SDMA did not finish')
                            time.sleep(.002)
                        qmp.command('stop')

                    def snapshot(action):
                        qmp.command(f'snapshot-{action}', {
                            'tag': 'pending', 'job-id': action,
                            'vmstate': 'emmc-state', 'devices': ['emmc-state'],
                        })
                        deadline = time.monotonic() + 120
                        while time.monotonic() < deadline:
                            job = next(j for j in qmp.command('query-jobs') if j['id'] == action)
                            if job['status'] == 'concluded':
                                assert 'error' not in job, job
                                qmp.command('job-dismiss', {'id': action})
                                return
                            time.sleep(.02)
                        raise AssertionError(f'Snapshot {action} timed out')

                    if args.snapshot:
                        call('writel 0x16470004 0xedff9970')  # 4096-byte FIFO
                        call('writel 0x16470008 0x7')
                        call('writel 0x16470054 0x12345678')
                    write(0x2c, 7, 'w')
                    write(0x34, 0xffffffff)
                    cmd(0, flags=0)
                    cmd(1, 0x40ff8000)
                    cmd(2, flags=1)
                    cmd(3, 0x10000)
                    cmd(7, 0x10000, 3)
                    destination = 0x20010000
                    call(f'writel {destination:#x} 0x11223344')
                    write(0, destination)
                    write(4, 512 | 2 << 16)
                    write(0xc, 0x37, 'w')
                    cmd(18, 0, 0x3a)
                    # Repeated MMIO must not eagerly execute deferred DMA.
                    status = read(0x30)
                    assert status & 1 and not status & 2
                    assert not read(0x30) & 2
                    assert int(call(f'readl {destination:#x}').split()[1], 0) == 0x11223344
                    write(0x30, status)  # stock all-sampled-bits command acknowledgment
                    assert read(0x30) == 0
                    if args.snapshot:
                        snapshot('save')
                        qmp.command('human-monitor-command', {
                            'command-line': f'qemu-io emmc-state "write -P 0xaa {2 * boot_size if args.combined_boot else 0} 1024"',
                        })
                        finish_dma()
                        assert int(call(f'readl {destination:#x}').split()[1], 0) == 0xaaaaaaaa
                        qmp.command('system_reset')
                        assert read(0x40) != 0xedff9970
                        call(f'writel {destination:#x} 0xdeadbeef')
                        snapshot('load')
                        assert read(0x40) == 0xedff9970
                        assert read(0x44) == 7
                        assert int(call('readl 0x16470054').split()[1], 0) == 0x12345678
                        assert int(call(f'readl {destination:#x}').split()[1], 0) == 0x11223344
                    finish_dma()
                    assert not read(0x32, 'w')
                    actual = bytes.fromhex(call(f'read {destination:#x} 1024').split()[1].removeprefix('0x'))
                    assert actual == expected
                    assert read(6, 'w') == 0
                    # Cross a 4 KiB boundary. The guest acknowledges DMA,
                    # then writes SYSAD; the final sector must wait for that.
                    call(f'writel {destination + 4096:#x} 0xdeadbeef')
                    write(0, destination)
                    write(4, 512 | 9 << 16)
                    write(0xc, 0x37, 'w')
                    cmd(18, 0, 0x3a)
                    qmp.command('cont')
                    deadline = time.monotonic() + 3
                    while not read(0x30) & 8:
                        assert time.monotonic() < deadline
                        time.sleep(.002)
                    qmp.command('stop')
                    assert not read(0x30) & 2
                    assert int(call(f'readl {destination + 4096:#x}').split()[1], 0) == 0xdeadbeef
                    assert read(0) == destination + 4096
                    write(0x30, 8)
                    write(0, destination + 4096)
                    assert read(0x30) & 2
                    actual = bytes.fromhex(call(f'read {destination:#x} 4608').split()[1].removeprefix('0x'))
                    assert actual == expected + bytes(4608 - len(expected))
                    if args.split_boot:
                        for index in range(2):
                            cmd(6, 0x03b30000 | ((0x49 + index) << 8), 3)
                            write(0, destination)
                            write(4, 512 | 2 << 16)
                            write(0xc, 0x37, 'w')
                            cmd(18, 0, 0x3a)
                            qmp.command('cont')
                            deadline = time.monotonic() + 3
                            while not read(0x30) & 2:
                                assert time.monotonic() < deadline
                                time.sleep(.002)
                            qmp.command('stop')
                            actual = bytes.fromhex(call(f'read {destination:#x} 1024').split()[1].removeprefix('0x'))
                            assert actual == bytes([0x51 + index]) * 1024
                        cmd(6, 0x03b34800, 3)
                    if args.combined_boot:
                        for index in range(2):
                            cmd(6, 0x03b30000 | ((0x49 + index) << 8), 3)
                            write(0, destination)
                            write(4, 512 | 1 << 16)
                            write(0xc, 0x27, 'w')
                            call(f'memset {destination:#x} 512 {0x61 + index:#x}')
                            cmd(24, 0, 0x22)
                            qmp.command('cont')
                            deadline = time.monotonic() + 3
                            while not read(0x30) & 2:
                                assert time.monotonic() < deadline
                                time.sleep(.002)
                            qmp.command('stop')
                        cmd(6, 0x03b34800, 3)
                    # A reset before the scheduled data phase must cancel it.
                    call(f'writel {destination:#x} 0xaabbccdd')
                    write(0, destination)
                    write(4, 512 | 2 << 16)
                    write(0xc, 0x37, 'w')
                    cmd(18, 0, 0x3a)
                    qmp.command('system_reset')
                    qmp.command('cont')
                    time.sleep(.02)
                    qmp.command('stop')
                    assert int(call(f'readl {destination:#x}').split()[1], 0) == 0xaabbccdd
                    assert not read(0x30) & 2
                qmp.command('quit')
                process.wait(timeout=5)
            finally:
                if qmp:
                    qmp.close()
                if process.poll() is None:
                    process.kill()
                    process.wait()
        if args.combined_boot:
            with card.open('rb') as stream:
                for index in range(2):
                    stream.seek(index * boot_size)
                    assert stream.read(1024) == bytes([0x51 + index]) * 1024
            for index in range(2):
                source = (f'driver=raw,offset={index * boot_size},size=512,file.driver=qcow2,'
                          f'file.file.driver=file,file.file.filename={overlay}')
                actual = root / f'boot{index}-after.raw'
                subprocess.run([str(args.qemu.resolve().with_name('qemu-img')), 'convert',
                                '--image-opts', source, '-O', 'raw', str(actual)],
                               check=True, stdout=subprocess.DEVNULL)
                assert actual.read_bytes() == bytes([0x61 + index]) * 512, (index, actual.read_bytes()[:32].hex())
    if args.snapshot:
        print('Restored SDHCI capabilities, channel registers, RAM, disk and pending DMA')
    print('Distinct command/data completion, real 1024-byte SDMA read, and reset cancellation passed')


if __name__ == '__main__':
    main()
