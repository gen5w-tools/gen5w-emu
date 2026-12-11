#!/usr/bin/env python3
"""Check manual and Android-triggered Welcome injection with MICOM GPIO attached."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time
from test_supervisor import QMP, connect


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    args = ap.parse_args()
    args.output.mkdir(exist_ok=False)
    out = args.output.resolve()
    with tempfile.TemporaryDirectory(prefix='micom-welcome-', dir='/tmp') as tmp:
        root = Path(tmp)
        argv = [str(args.qemu.resolve()), '-M',
                'gen5w-tcc803x-v1,lk-boot=on,diagnostic-micom=on,diagnostic-psci=on',
                '-nodefaults', '-display', 'none', '-serial', 'none', '-serial', 'null',
                '-serial', f'unix:{root}/micom,server=on,wait=off', '-monitor', 'none', '-S',
                '-chardev', f'file,id=micom-gpio,path={out}/ap-request.gpio',
                '-global', 'gen5w-tcc803x-micom-bsp-test.gpio-chardev=micom-gpio',
                '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                '-qtest', f'unix:{root}/qtest,server=on,wait=off']
        with (out/'host.log').open('w') as host:
            process = subprocess.Popen(argv, stdout=host, stderr=subprocess.STDOUT)
            qmp = None
            try:
                qmp = QMP(root/'qmp')
                with connect(root/'qtest') as qtest, connect(root/'micom') as micom:
                    stream = qtest.makefile('rwb', buffering=0)

                    def call(command):
                        stream.write(command.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply

                    def read(address):
                        return int(call(f'readl {address:#x}').split()[1], 0)

                    def write(address, value):
                        call(f'writel {address:#x} {value:#x}')

                    uart = 0x16620000
                    write(uart + 0x30, 0x301)
                    write(uart + 0x2c, 0x70)
                    qmp.command('cont')
                    qmp.command('qom-set', {
                        'path': '/machine', 'property': 'start-virtual-welcome', 'value': True,
                    })
                    expected = bytes.fromhex('ff4dc300cd01000201be')
                    manual = bytes(read(uart) & 0xff for _ in range(10))
                    assert manual == expected
                    assert read(uart + 0x18) & 0x10

                    invalid = bytes.fromhex('ff8a010101fb0002018d')
                    for byte in invalid:
                        write(uart, byte)
                    assert micom.makefile('rb').read(len(invalid)) == invalid
                    assert read(uart + 0x18) & 0x10

                    # Match Android's PL081 UART2 TX path, not just PIO writes.
                    request = bytes.fromhex('ff8a010101fb0002018c')
                    dma = 0x16682000
                    send_pa = 0x20410000
                    call(f'write {send_pa:#x} {len(request)} 0x{request.hex()}')
                    write(dma + 0x30, 1)
                    for offset, value in (
                        (0x100, send_pa), (0x104, uart),
                        (0x10c, (1 << 31) | (1 << 26) | len(request)),
                        (0x110, (1 << 15) | (1 << 11) | (4 << 6) | 1),
                    ):
                        write(dma + offset, value)
                    assert not read(dma + 0x04) & 1
                    write(uart + 0x48, 2)
                    assert micom.makefile('rb').read(len(request)) == request
                    assert read(dma + 0x04) & 1
                    write(dma + 0x08, 1)
                    deadline = time.monotonic() + 1
                    while read(uart + 0x18) & 0x10:
                        assert time.monotonic() < deadline, 'DMA Welcome response timed out'
                        time.sleep(.001)
                    automatic = bytes(read(uart) & 0xff for _ in range(10))
                    assert automatic == expected
                    assert read(uart + 0x18) & 0x10
                    qmp.command('quit')
                    assert process.wait(timeout=5) == 0
                    assert 'Android 0x01fb triggered virtual cluster Welcome start' in (out/'host.log').read_text()
            finally:
                if qmp:
                    qmp.close()
                if process.poll() is None:
                    process.kill()
                    process.wait()
    result = {
        'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
        'passed': ['manual Welcome injection with MICOM GPIO attached',
                   'bad-checksum request rejection',
                   'Android 0x01fb PL081 DMA automatic Welcome injection with MICOM GPIO attached'],
    }
    (out/'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
