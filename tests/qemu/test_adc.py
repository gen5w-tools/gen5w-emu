#!/usr/bin/env python3
"""ADC capture/profile values, AIN0..6 completion, boundaries and VMState."""
import argparse
import datetime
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
    utc_start = datetime.datetime.now(datetime.timezone.utc).isoformat()
    a = ap.parse_args()
    a.qemu = a.qemu.resolve()
    a.output = a.output.resolve()
    a.output.mkdir(exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='g5w-adc-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        cmd = [str(a.qemu), '-M', 'gen5w-tcc803x-v1', '-nodefaults',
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
                    def call(cmd):
                        stream.write(cmd.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply
                    def read(addr):
                        return int(call(f'readl {addr:#x}').split()[1], 0)
                    addresses = [base + off for base, size in
                                 [(0x1b700000, 0xac), (0x1b931074, 4)]
                                 for off in range(0, size, 4)]
                    profile = {addr: 0 for addr in addresses}
                    profile.update({0x1b700000: 0x80100001,
                                    0x1b700080: 0x3b6, 0x1b931074: 0xe5000000})
                    assert all(read(addr) == value for addr, value in profile.items())
                    values = {addr: (0xa5a50000 ^ addr) for addr in addresses}
                    values[0x1b700000] = 0x12500000  # no conversion request
                    for addr, value in values.items():
                        call(f'writel {addr:#x} {value:#x}')
                    assert all(read(addr) == value for addr, value in values.items())
                    # adc_power_ctrl: preserve unrelated bits on both on/off paths.
                    clock = 0x1b931074
                    original = 0x81234567
                    call(f'writel {clock:#x} {original:#x}')
                    call(f'writel {clock:#x} {read(clock) | 0x60000000:#x}')
                    assert read(clock) == original | 0x60000000
                    call(f'writel {clock:#x} {read(clock) & ~0x60000000:#x}')
                    assert read(clock) == original
                    # Requests update DATA0 low 12 bits; other data bits remain storage.
                    samples = {0: 0x3b6, 1: 0x71c, 2: 0xba9, 3: 0xba7, 4: 0xb05, 5: 0x176, 6: 0x3b6}
                    assert (samples[1] + 1) * 1800 // 4095 == 800
                    for sample in [0x3b6, 0x12345678]:
                        call(f'writel 0x1b700080 {sample:#x}')
                        for channel in samples:
                            request = 0x12500000 | (1 << channel)
                            call(f'writel 0x1b700000 {request:#x}')
                            assert read(0x1b700000) == request | 0x80000000
                            assert read(0x1b700080) == (sample & ~0xfff) | samples[channel]
                            # LK bitfield RMW preserves the preceding DONE bit.
                            request = (read(0x1b700000) & ~0x3ff) | (1 << channel)
                            call(f'writel 0x1b700000 {request:#x}')
                            assert read(0x1b700000) == request
                    # Unsupported/multiple channels cannot inherit stale DONE.
                    data_before_unsupported = read(0x1b700080)
                    for channels in [128, 256, 512, 12, 0x3ff]:
                        call(f'writel 0x1b700000 {0x92500000 | channels:#x}')
                        assert read(0x1b700000) == 0x12500000 | channels
                        assert read(0x1b700080) == data_before_unsupported
                    call('writel 0x1b700000 0x12500000')
                    assert read(0x1b700000) == 0x12500000
                    before = [read(addr) for addr in addresses]
                    for base in [0x1b700000, 0x1b931074]:
                        for command in [f'writeb {base:#x} 0xff',
                                        f'writew {base:#x} 0xffff',
                                        f'writel {base+1:#x} 0xffffffff']:
                            call(command)
                        for command in [f'readb {base:#x}', f'readw {base:#x}',
                                        f'readl {base+1:#x}']:
                            assert int(call(command).split()[1], 0) == 0, command
                    assert [read(addr) for addr in addresses] == before
                    for addr in [0x1b6ffffc, 0x1b7000ac, 0x1b931070, 0x1b931078]:
                        call(f'writel {addr:#x} 0xdeadbeef')
                        assert read(addr) == 0
                    q.command('system_reset')
                    assert all(read(addr) == value for addr, value in profile.items())
                q.command('quit')
                p.wait(timeout=5)
            finally:
                if q:
                    q.close()
                if p.poll() is None:
                    p.kill()
                    p.wait()
    with tempfile.TemporaryDirectory() as directory:
        dump = Path(directory) / 'vmstate.json'
        subprocess.run([str(a.qemu), '-M', 'gen5w-tcc803x-v1',
                        '-nodefaults', '-display', 'none', '-serial', 'none',
                        '-dump-vmstate', str(dump)], check=True, capture_output=True)
        state = json.loads(dump.read_text())['gen5w-tcc803x-adc']['Description']
        assert state['version_id'] == state['minimum_version_id'] == 1
        fields = {field['field']: field for field in state['Fields']}
        assert fields['adc_words']['num'] == 43
        assert fields['clock_words']['num'] == 1
        assert fields['adc_words']['size'] == fields['clock_words']['size'] == 4
    result = {'schema_version': 1, 'utc_start': utc_start,
              'utc_end': datetime.datetime.now(datetime.timezone.utc).isoformat(),
              'qemu_sha256': hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
              'passed': ['post-boot capture-profile and independent storage across both windows',
                         'clock on/off RMW preserves unrelated bits',
                         'AIN0..6 completion; capture/derived/policy samples; DATA0 upper bits; LK RMW',
                         'AIN1 policy profile is exactly 800 mV; AIN0 retains captured sample',
                         'AIN7..9 remain incomplete without changing DATA0',
                         'unsupported/multiple requests clear stale DONE',
                         'byte/halfword and misaligned reads/writes rejected',
                         'neighbor holes', 'full aperture reset',
                         'QEMU VMState v1 covers 43 + 1 uint32 words'],
              'migration': 'VMState schema verified; full-board transfer blocked by existing PSCI/SDHCI limitation'}
    (a.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))

if __name__ == '__main__':
    main()
