#!/usr/bin/env python3
"""Owned secure-clock SMC, timer gating and warm reset validation."""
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
freestanding(ROOT / 'tests/diagnostics/psci-entry.S', ROOT / 'tests/diagnostics/secure-clock.c', out / 'clock.bin',
             ['test_main', 'test_secondary', 'test_irq'])
assembly(ROOT / 'tests/diagnostics/secure-clock64.S', 'aarch64-none-elf', out / 'clock64.bin')
argv = [str(args.qemu.resolve()), '-M', 'gen5w-tcc803x-v1,diagnostic-psci=on,oss-secure-clock=on', '-accel', 'tcg,thread=single',
        '-smp', '4', '-m', '4G', '-nodefaults', '-nic', 'none', '-display', 'none', '-monitor', 'none',
        '-serial', 'stdio', '-semihosting-config', 'enable=on,target=native',
        '-device', f'loader,file={out}/clock.bin,addr=0x20200000,force-raw=on',
        '-device', f'loader,file={out}/entry64.bin,addr=0x20000000,cpu-num=0,force-raw=on']
tests = []
for name, expected in [('clock', 'C'), ('clock64', 'C')]:
    command = [a.replace('/clock.bin,', f'/{name}.bin,') for a in argv]
    if name == 'clock64':
        command = command[:-4] + ['-device', f'loader,file={out}/clock64.bin,addr=0x20200000,cpu-num=0,force-raw=on']
    try:
        r = subprocess.run(command, capture_output=True, text=True, timeout=15)
        case = {'name': name, 'argv': command, 'returncode': r.returncode, 'stdout': r.stdout, 'stderr': r.stderr}
    except subprocess.TimeoutExpired as error:
        case = {'name': name, 'argv': command, 'returncode': None, 'timeout_seconds': 15,
                'stdout': (error.stdout or b'').decode(errors='replace'),
                'stderr': (error.stderr or b'').decode(errors='replace')}
    tests.append(case)
    result = {'schema_version': 1, 'scope': 'owned secure-clock effects/reset; measured sibling boot state plus OSS behavior, not supplied monitor',
              'tests': tests, 'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest()}
    (out / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(tests[-1], indent=2), flush=True)
    if case['returncode'] != 0 or case['stdout'] != expected:
        raise SystemExit('secure-clock effect/reset test failed')
