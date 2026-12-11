#!/usr/bin/env python3
"""Verify app-owned OTP across snapshots and cold QEMU process restarts."""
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
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='g5w-otp-persistent-') as directory:
        root = Path(directory)
        rom = root / 'owned-wfi-rom.bin'
        rom.write_bytes(struct.pack('<II', 0xe320f003, 0xeafffffd).ljust(131072, b'\0'))
        otp = root / 'OTP.bin'
        otp.write_bytes(bytes(65536))
        card = root / 'card.qcow2'
        subprocess.run([str(args.qemu.resolve().with_name('qemu-img')), 'create',
                        '-f', 'qcow2', str(card), '4G'], check=True, stdout=subprocess.DEVNULL)

        def run(persistent, action):
            machine = f'gen5w-tcc803x-v1,r5-rom={rom},r5-otp={otp}'
            if persistent:
                machine += ',r5-otp-persistent=on'
            command = [str(args.qemu.resolve()), '-M', machine, '-m', '4G', '-smp', '3',
                       '-S', '-display', 'none', '-serial', 'null', '-monitor', 'none',
                       '-drive', f'if=none,id=gen5w-enumeration,node-name=emmc-state,format=qcow2,file={card}',
                       '-global', 'emmc.gen5w-partition-writes=on',
                       '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                       '-qtest', f'unix:{root}/qtest,server=on,wait=off']
            with (root / 'host.log').open('a') as log:
                process = subprocess.Popen(command, stdout=log, stderr=log)
                qmp = None
                try:
                    qmp = QMP(root / 'qmp', timeout=120)
                    with connect(root / 'qtest') as peer:
                        stream = peer.makefile('rwb', buffering=0)

                        def call(text):
                            stream.write(text.encode() + b'\n')
                            reply = stream.readline().decode().strip()
                            assert reply.startswith('OK'), reply
                            return reply

                        def read(address):
                            return int(call(f'readl {address:#x}').split()[1], 0)

                        def otp_read():
                            call('writel 0xe0004010 0x3200')
                            call('writel 0xe0004014 0xf1')
                            assert read(0xe0004014) == 0x10000
                            return read(0xe0004020)

                        def program(value):
                            call('writel 0x19101000 0')
                            call(f'writel 0xe0004040 {value:#x}')
                            call('writel 0xe0004014 0xa1')

                        def snapshot(operation):
                            qmp.command(f'snapshot-{operation}', {
                                'tag': 'otp-check', 'job-id': operation,
                                'vmstate': 'emmc-state', 'devices': ['emmc-state'],
                            })
                            deadline = time.monotonic() + 120
                            while time.monotonic() < deadline:
                                job = next(j for j in qmp.command('query-jobs') if j['id'] == operation)
                                if job['status'] == 'concluded':
                                    assert 'error' not in job, job
                                    qmp.command('job-dismiss', {'id': operation})
                                    return
                                time.sleep(.02)
                            raise AssertionError(f'Snapshot {operation} timed out')

                        action(otp_read, program, snapshot)
                    qmp.command('quit')
                    process.wait(timeout=5)
                finally:
                    if qmp:
                        qmp.close()
                    if process.poll() is None:
                        process.kill()
                        process.wait()

        def first(otp_read, program, snapshot):
            assert otp_read() == 0
            program(0x12345678)
            assert otp_read() == 0x12345678
            assert struct.unpack_from('<I', otp.read_bytes(), 0x3200)[0] == 0x12345678
            snapshot('save')
            program(1)
            assert otp_read() == 0x12345679
            assert struct.unpack_from('<I', otp.read_bytes(), 0x3200)[0] == 0x12345679
            snapshot('load')
            assert otp_read() == 0x12345678
            assert struct.unpack_from('<I', otp.read_bytes(), 0x3200)[0] == 0x12345678

        def second(otp_read, program, snapshot):
            assert otp_read() == 0x12345678
            program(0)
            assert otp_read() == 0x12345678

        def immutable(otp_read, program, snapshot):
            assert otp_read() == 0x12345678
            program(2)
            assert otp_read() == 0x12345678

        run(True, first)
        run(True, second)
        run(False, immutable)
    print('Persistent OTP programming, snapshot rollback, cold restart and immutable capture passed')


if __name__ == '__main__':
    main()
