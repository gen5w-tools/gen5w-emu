#!/usr/bin/env python3
"""Compile owned guests and execute the new board. Semihosting only for owned tests."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import time
from guest_build import assembly, freestanding

REPO = Path(__file__).resolve().parents[2]
ap = argparse.ArgumentParser(description=__doc__)
ap.add_argument('qemu', type=Path)
ap.add_argument('output', type=Path)
args = ap.parse_args()
args.output.mkdir(parents=True, exist_ok=False)
for name, target in [('entry64', 'aarch64-none-elf'), ('core', 'armv7-none-eabi'), ('mmu', 'armv7-none-eabi')]:
    source = REPO / 'tests/diagnostics' / (name + '.S')
    if name == 'mmu':
        source = args.output / 'mmu.S'
        source.write_text((REPO / 'tests/diagnostics/mmu.S').read_text().replace('mov r0,#0x09000000', 'movw r0,#0\n    movt r0,#0x1660'))
    assembly(source, target, args.output / (name + '.bin'))
# No ELF linker is assumed installed. This owned program has no global data or
# absolute symbol addresses. Resolve local same-section calls in one assembly
# unit, then REQUIRE zero text relocations before emitting the raw payload.
freestanding(REPO / 'tests/diagnostics/peripherals-entry.S',
             REPO / 'tests/diagnostics/peripherals.c', args.output / 'peripherals.bin',
             ('test_main', 'test_irq'))
argv = [str(args.qemu.resolve()), '-M', 'gen5w-tcc803x-v1', '-accel', 'tcg,thread=single',
        '-m', '4G', '-smp', '1', '-nodefaults', '-nic', 'none', '-display', 'none',
        '-monitor', 'none', '-serial', 'stdio', '-semihosting-config', 'enable=on,target=native',
        '-device', f'loader,file={args.output.resolve()}/core.bin,addr=0x20200000,force-raw=on',
        '-device', f'loader,file={args.output.resolve()}/entry64.bin,addr=0x20000000,cpu-num=0,force-raw=on']
results = []
for guest, cpus, expected in [('core', 1, 'UGEN5W CORE PASS\n'), ('core', 4, 'UGEN5W CORE PASS\n'), ('mmu', 1, 'P'),
                              ('peripherals', 1, 'P')]:
    command = [a.replace('/core.bin,', f'/{guest}.bin,') for a in argv]
    command[command.index('-smp') + 1] = str(cpus)
    start = time.monotonic()
    r = subprocess.run(command, capture_output=True, text=True, timeout=20)
    result = {'guest': guest, 'cpus': cpus, 'argv': command, 'returncode': r.returncode,
              'stdout': r.stdout, 'stderr': r.stderr, 'wall_seconds': time.monotonic() - start}
    results.append(result)
    report = {'schema_version': 1, 'scope': 'owned board-core diagnostics; no firmware execution',
              'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest(), 'tests': results}
    (args.output / 'result.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(result, indent=2), flush=True)
    if r.returncode != 0 or r.stdout != expected:
        raise SystemExit('board diagnostic failed')
