#!/usr/bin/env python3
"""Owned mixed-state PSCI lifecycle validation; no vendor payloads."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
from guest_build import assembly, freestanding

ROOT = Path(__file__).resolve().parents[2]
ap = argparse.ArgumentParser(description=__doc__)
ap.add_argument('qemu', type=Path)
ap.add_argument('output', type=Path)
args = ap.parse_args()
out = args.output.resolve()
out.mkdir(parents=True, exist_ok=False)
assembly(ROOT / 'tests/diagnostics/entry64.S', 'aarch64-none-elf', out / 'entry64.bin')
freestanding(ROOT / 'tests/diagnostics/psci-entry.S', ROOT / 'tests/diagnostics/psci.c', out / 'psci.bin',
             ['test_main', 'test_secondary', 'test_irq'])
freestanding(ROOT / 'tests/diagnostics/psci-entry.S', ROOT / 'tests/diagnostics/psci-power.c', out / 'power.bin',
             ['test_main', 'test_secondary', 'test_irq'])
for name in ['psci64', 'sip64']:
    assembly(ROOT / f'tests/diagnostics/{name}.S', 'aarch64-none-elf', out / f'{name}.bin')
argv = [str(args.qemu.resolve()), '-M', 'gen5w-tcc803x-v1,diagnostic-psci=on', '-accel', 'tcg,thread=single',
        '-smp', '4', '-m', '4G', '-nodefaults', '-nic', 'none', '-display', 'none', '-monitor', 'none',
        '-serial', 'stdio', '-semihosting-config', 'enable=on,target=native',
        '-device', f'loader,file={out}/psci.bin,addr=0x20200000,force-raw=on',
        '-device', f'loader,file={out}/entry64.bin,addr=0x20000000,cpu-num=0,force-raw=on']
tests = []
for name, expected in [('psci', 'P'), ('power', 'R'), ('psci64', 'P'), ('sip64', 'S'), ('sip64-clock', 'S')]:
    guest = 'sip64' if name == 'sip64-clock' else name
    command = [a.replace('/psci.bin,', f'/{guest}.bin,') for a in argv]
    if guest in ('psci64', 'sip64'):
        command = command[:-4] + ['-device', f'loader,file={out}/{guest}.bin,addr=0x20200000,cpu-num=0,force-raw=on']
    if name == 'sip64-clock':
        command[2] += ',oss-secure-clock=on'
    command += ['-d', 'unimp', '-D', str(out / f'{name}-calls.log')]
    try:
        r = subprocess.run(command, capture_output=True, text=True, timeout=15)
        case = {'name': name, 'argv': command, 'returncode': r.returncode, 'stdout': r.stdout, 'stderr': r.stderr}
    except subprocess.TimeoutExpired as error:
        case = {'name': name, 'argv': command, 'returncode': None, 'timeout_seconds': 15,
                'stdout': (error.stdout or b'').decode(errors='replace'),
                'stderr': (error.stderr or b'').decode(errors='replace')}
    tests.append(case)
    result = {'schema_version': 1, 'scope': 'owned PSCI 0.2 lifecycle and stateless chip-info SMC replies; not supplied monitor',
              'tests': tests, 'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest()}
    (out / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(tests[-1], indent=2), flush=True)
    if case['returncode'] != 0 or case['stdout'] != expected:
        raise SystemExit('PSCI lifecycle test failed')
    if name in ['psci', 'sip64', 'sip64-clock']:
        lines = (out / f'{name}-calls.log').read_text().splitlines()
        for fid in range(0x82002000, 0x82002005):
            assert any(f'fn={fid:#x} ' in line and 'NOT_SUPPORTED (-1)' in line
                       for line in lines), hex(fid)
