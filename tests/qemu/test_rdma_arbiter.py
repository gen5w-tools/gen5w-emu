#!/usr/bin/env python3
"""RDMA arbiter sparse storage, exhaustive holes, reset and VMState."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
from test_supervisor import QMP, connect


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    a = ap.parse_args()
    a.qemu = a.qemu.resolve()
    a.output = a.output.resolve()
    a.output.mkdir(exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='g5w-arb-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        cmd = [str(a.qemu), '-M', 'gen5w-tcc803x-v1', '-nodefaults',
               '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
               '-d', 'guest_errors', '-D', str(a.output / 'rejections.log'),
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
                    base = 0x12003f00
                    addresses = [base+i*0x20 for i in range(4)]
                    assert all(read(addr) == 0 for addr in addresses)
                    for i, addr in enumerate(addresses):
                        write(addr, 0x8002000a)
                        assert read(addr) == 0x8002000a
                        write(addr, 0x12345678+i)
                    before = [read(addr) for addr in addresses]
                    assert before == [0x12345678+i for i in range(4)]
                    # Qtest returns zero for failed reads; verify holes do not
                    # latch or change any of the four implemented words.
                    for off in range(0x80):
                        if off % 0x20:
                            write(base+off, 0xdeadbeef)
                            assert read(base+off) == 0
                    for off in range(0x80):
                        for op, value in [('writeb', 0xff), ('writew', 0xffff)]:
                            call(f'{op} {base+off:#x} {value:#x}')
                        for op in ['readb', 'readw']:
                            assert int(call(f'{op} {base+off:#x}').split()[1], 0) == 0
                    assert [read(addr) for addr in addresses] == before
                    q.command('system_reset')
                    assert all(read(addr) == 0 for addr in addresses)
                q.command('quit')
                p.wait(timeout=5)
            finally:
                if q:
                    q.close()
                if p.poll() is None:
                    p.kill()
                    p.wait()
        dump = root / 'vmstate.json'
        subprocess.run([str(a.qemu), '-M', 'gen5w-tcc803x-v1',
                        '-nodefaults', '-display', 'none', '-serial', 'none',
                        '-dump-vmstate', str(dump)], check=True, capture_output=True)
        state = json.loads(dump.read_text())['gen5w-tcc803x-rdma-arbiter']['Description']
        assert state['version_id'] == state['minimum_version_id'] == 1
        fields = {f['field']: f for f in state['Fields']}
        assert fields['words']['num'] == 4 and fields['words']['size'] == 4
        assert set(fields) == {'parent_obj', 'words'} or set(fields) == {'words'}
    result = {'schema_version': 1,
              'qemu_sha256': hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
              'passed': ['four independent offset-zero words; source expression writes',
                         'all other byte offsets reject reads/writes; byte/halfword rejection',
                         'zero initial profile and reset of all four words',
                         'VMState v1 owns words[4]'],
              'migration': 'schema verified; full-board transfer not claimed (existing SDHCI limitation)'}
    (a.output / 'result.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
