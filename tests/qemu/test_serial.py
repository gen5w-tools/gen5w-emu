#!/usr/bin/env python3
"""Built-in PL011 integration: host bytes, FIFO, each routed SPI and reset."""
import argparse
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import time
from test_supervisor import QMP


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    args = ap.parse_args()
    args.output.mkdir(exist_ok=False)
    observations = []
    spis = [88, 89, 90, 91, 69]
    with tempfile.TemporaryDirectory(prefix='g5w-uart-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        argv = [str(args.qemu.resolve()), '-M', 'gen5w-tcc803x-v1,diagnostic-psci=on',
                '-accel', 'tcg,thread=single', '-m', '4G', '-nodefaults',
                '-display', 'none', '-monitor', 'none', '-S',
                '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                '-qtest', f'unix:{root}/qtest,server=on,wait=off']
        for i in range(len(spis)):
            argv += ['-chardev', f'socket,id=u{i},path={root}/u{i},server=on,wait=off',
                     '-serial', f'chardev:u{i}']
        with (args.output / 'host.log').open('w') as log:
            process = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
            qmp, hosts = None, []
            try:
                qmp = QMP(root / 'qmp')
                for i in range(len(spis)):
                    host = socket.socket(socket.AF_UNIX)
                    host.settimeout(5)
                    host.connect(str(root / f'u{i}'))
                    hosts.append(host)
                with socket.socket(socket.AF_UNIX) as peer:
                    peer.settimeout(5)
                    peer.connect(str(root / 'qtest'))
                    stream = peer.makefile('rwb', buffering=0)
                    def call(command):
                        stream.write(command.encode() + b'\n')
                        response = stream.readline().decode().strip()
                        assert response.startswith('OK'), response
                        return response
                    def read(addr):
                        return int(call(f'readl {addr:#x}').split()[1], 0)
                    def write(addr, value):
                        call(f'writel {addr:#x} {value:#x}')
                    def until(predicate):
                        deadline = time.monotonic() + 3
                        while not predicate():
                            if time.monotonic() > deadline:
                                raise AssertionError('device did not reach expected state')
                            time.sleep(.005)
                    for i, host in enumerate(hosts):
                        base = 0x16600000 + i * 0x10000
                        identity = [read(base + 0xfe0 + j * 4) for j in range(8)]
                        assert identity == [0x11, 0x10, 0x14, 0, 0xd, 0xf0, 5, 0xb1]
                        assert read(base + 0x18) & 0x10  # RX empty
                        bit = 1 << (spis[i] - 64)  # INTID120..123/101, pending word3
                        assert not read(0x1730120c) & bit
                        write(0x1730110c, bit)
                        write(base + 0x30, 0x301)  # UART/RX/TX enable, FIFO off
                        write(base + 0x38, 0x10)   # RX interrupt mask
                        host.sendall(bytes([0x61 + i]))
                        until(lambda: read(base + 0x40) & 0x10)
                        until(lambda: read(0x1730120c) & bit)
                        assert read(base) == 0x61 + i
                        assert read(base + 0x18) & 0x10
                        assert read(base + 0x40) == 0
                        write(base, 0x41 + i)
                        assert host.recv(1) == bytes([0x41 + i])
                        write(base + 0x24, 0x1234)
                        observations.append({'mmio': hex(base), 'spi': spis[i],
                                             'intid': 32 + spis[i], 'identity': identity,
                                             'host_rx': chr(0x61 + i), 'host_tx': chr(0x41 + i)})
                    qmp.command('system_reset')
                    for i in range(len(spis)):
                        base = 0x16600000 + i * 0x10000
                        assert read(base + 0x24) == 0
                        assert read(base + 0x38) == 0
                        assert read(base + 0x40) == 0
                        assert read(base + 0x18) & 0x10
                qmp.command('quit')
                process.wait(timeout=5)
            finally:
                for host in hosts:
                    host.close()
                if qmp:
                    qmp.close()
                if process.poll() is None:
                    process.kill()
                    process.wait()
    result = {'schema_version': 1, 'scope': 'owned qtest host input/output; no stock or fabricated guest output',
              'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
              'ports': observations,
              'passed': ['ARM PL011 rev1 identity', 'host RX bytes through FIFO',
                         'each RX combined IRQ reaches documented GIC SPI',
                         'RX consume clears UART level', 'DR TX reaches matching host backend',
                         'system reset clears divisor, masks and FIFO']}
    (args.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
