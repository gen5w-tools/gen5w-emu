#!/usr/bin/env python3
"""Bounded authentic stock-LK EL3 entry probe; not a validated earlier-loader handoff."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import re
import struct
import subprocess
import tempfile
import time
import sys

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root / 'tests/qemu'))
sys.path.insert(0, str(root / 'scripts'))
from test_supervisor import QMP
from toolchain import llvm_tool

ap = argparse.ArgumentParser(description=__doc__)
ap.add_argument('container', type=Path, help='stock LK firmware container (expected SHA-256)')
ap.add_argument('qemu', type=Path)
ap.add_argument('output', type=Path)
args = ap.parse_args()
out = args.output.resolve()
if shutil.disk_usage(out.parent).free < 8 * 1024**3:
    raise RuntimeError('8 GiB free space required in the output filesystem')
b = args.container.read_bytes()
if hashlib.sha256(b).hexdigest() != 'd19795f777430d50235a01ad07a3bb4c94c1d3665d17c49569eefecea9cf0800':
    raise ValueError('not the inspected stock LK container')
out.mkdir(exist_ok=False)
monitor = b[0x1ae00:0x2b200]
# CPU-ops absolute pointer -> matching stackless A53 reset function.
assert struct.unpack_from('<Q', monitor, 0xf1e8)[0] - 0xb524 == 0xf000e000
assert struct.unpack_from('<I', monitor, 0xb524)[0] == 0xaa1e03f3
(out / 'monitor.bin').write_bytes(monitor)
(out / 'monitor.S').write_text('.text\n' + ''.join(f'.inst 0x{word:08x}\n' for (word,) in struct.iter_unpack('<I', monitor)))
subprocess.run(['xcrun', 'clang', '-target', 'aarch64-none-elf', '-c', str(out / 'monitor.S'), '-o', str(out / 'monitor.o')], check=True)
dis = subprocess.check_output([llvm_tool('llvm-objdump'), '-d', '--start-address=0', '--stop-address=0x180', str(out / 'monitor.o')], text=True)
(out / 'entry-disassembly.txt').write_text(dis)
with tempfile.TemporaryDirectory(prefix='g5w-mon-', dir=tempfile.gettempdir()) as tmp:
    argv = [str(args.qemu.resolve()), '-M', 'gen5w-tcc803x-v1', '-accel', 'tcg,thread=single', '-smp', '1',
            '-m', '4G', '-nodefaults', '-nic', 'none', '-display', 'none', '-monitor', 'none', '-serial', f'file:{out}/serial.log',
            '-qmp', f'unix:{tmp}/qmp,server=on,wait=off', '-semihosting-config', 'enable=off', '-S',
            '-d', 'guest_errors,unimp,int', '-D', str(out / 'faults.log'),
            '-device', f'loader,file={out}/monitor.bin,addr=0xf000e000,cpu-num=0,force-raw=on']
    with (out / 'host.log').open('w') as host:
        p = subprocess.Popen(argv, stdout=host, stderr=subprocess.STDOUT)
        qmp = None
        try:
            qmp = QMP(Path(tmp) / 'qmp')
            qmp.command('cont')
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and p.poll() is None:
                time.sleep(.01)
                with (out / 'faults.log').open('rb') as f:
                    if b'[Data Abort]' in f.read(4096):
                        break
                if (out / 'faults.log').stat().st_size > 1024**2:
                    break
            qmp.command('stop')
            regs = qmp.command('human-monitor-command', {'command-line': 'info registers'})
            qmp.command('quit'); p.wait(timeout=5)
        finally:
            if qmp: qmp.close()
            if p.poll() is None: p.kill(); p.wait(timeout=5)
with (out / 'faults.log').open('rb') as f:
    prefix = f.read(4096).decode(errors='replace')
abort = re.search(r'with ESR ([^\n]+)\n.*?with FAR ([^\n]+)\n.*?with SPSR ([^\n]+)\n.*?with ELR ([^\n]+)', prefix, re.S)
result = {'schema_version': 1, 'scope': 'authentic monitor entry probe, earlier-loader state NOT established',
          'container_sha256': hashlib.sha256(b).hexdigest(), 'monitor_sha256': hashlib.sha256(monitor).hexdigest(),
          'file_range': ['0x1ae00', '0x2b200'], 'load_address': '0xf000e000',
          'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
          'address_evidence': {'cpu_ops_pointer_at_0xf1e8': '0xf0019524', 'reset_function_offset': '0xb524',
                               'text_data_lma_literal_at_0x104': hex(struct.unpack_from('<I', monitor, 0x104)[0]),'literal_at_0x108': hex(struct.unpack_from('<Q', monitor, 0x108)[0]),
                               'literal_at_0x110': hex(struct.unpack_from('<Q', monitor, 0x110)[0]),
                               'literal_at_0x120': hex(struct.unpack_from('<Q', monitor, 0x120)[0])},
          'argv': argv, 'registers': regs, 'serial': (out / 'serial.log').read_text(errors='replace'),
          'first_abort': dict(zip(['esr', 'far', 'spsr', 'elr'], abort.groups())) if abort else None,
          'fault_prefix': prefix}
(out / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
print(json.dumps(result, indent=2))
