#!/usr/bin/env python3
"""Exercise the open non-secure R5 boot stub with real boot-area records."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from test_supervisor import QMP


def wait_for(path, needle, process, deadline):
    while time.monotonic() < deadline:
        if path.exists() and needle.encode() in path.read_bytes():
            return
        if process.poll() is not None:
            raise RuntimeError(f'QEMU exited with {process.returncode}: {path.read_bytes()!r}')
        time.sleep(.02)
    raise TimeoutError(f'{needle!r} not present in {path}')


def run_case(args, boot0, name, otp=None, require=(), require_lk=False):
    out = args.output / name
    out.mkdir()
    boot1 = args.boot1 or boot0
    if args.user_area:
        user_format = 'raw' if args.user_area.suffix == '.raw' else 'qcow2'
        drives = [
            '-drive', f'if=none,id=gen5w-boot0,format=raw,readonly=on,file={boot0}',
            '-drive', f'if=none,id=gen5w-boot1,format=raw,readonly=on,file={boot1}',
            '-drive', f'if=none,id=gen5w-enumeration,format={user_format},readonly=on,file={args.user_area}',
        ]
    else:
        backend = out / 'emmc.raw'
        with backend.open('wb') as target:
            for partition in (boot0, boot1):
                with partition.open('rb') as source:
                    shutil.copyfileobj(source, target)
            target.truncate(boot0.stat().st_size * 2 + 64 * 1024 * 1024)
        drives = ['-drive', f'if=none,id=gen5w-enumeration,format=raw,readonly=on,file={backend}']
    control = Path(tempfile.mkdtemp(prefix='g5w-bs-', dir=tempfile.gettempdir()))
    qmp_path = control / 'qmp'
    machine = (f'gen5w-tcc803x-v1,r5-rom={args.rom.resolve()},'
               f'diagnostic-gpc25=high,display-strap=on,r5-boot-size={boot0.stat().st_size}')
    if otp:
        machine += f',r5-otp={otp}'
    command = [str(args.qemu.resolve()), '-M', machine, '-smp', '3', '-m', '4G',
               '-display', 'none', '-monitor', 'none',
               '-serial', f'file:{out}/ap-uart.log',
               '-serial', 'null', '-serial', 'null', '-serial', 'null', '-serial', 'null',
               '-serial', f'file:{out}/r5-uart.log',
               '-qmp', f'unix:{qmp_path},server=on,wait=off',
               *drives,
               '-trace', 'enable=sdhci_send_command', '-trace', 'enable=sdcard_read_block']
    (out / 'argv.json').write_text(json.dumps(command, indent=2) + '\n')
    with (out / 'host.log').open('w') as host:
        process = subprocess.Popen(command, stdout=host, stderr=subprocess.STDOUT)
        try:
            qmp = QMP(qmp_path, timeout=args.seconds)
            deadline = time.monotonic() + args.seconds
            try:
                for needle in require:
                    wait_for(out / 'r5-uart.log', needle, process, deadline)
                if require_lk:
                    wait_for(out / 'ap-uart.log', 'welcome to lk', process, deadline)
            except Exception:
                qmp.command('stop')
                lines = []
                for address in (0xc0000000, 0xc00001f0, 0xc0000200, 0x13530000,
                                0x13530004, 0x1353000c, 0x13530010, 0x13530100, 0x13530110):
                    lines.append(qmp.command('human-monitor-command',
                        {'command-line': f'xp /16wx {address:#x}'}))
                (out / 'debug-memory.txt').write_text(''.join(lines))
                raise
            qmp.command('quit')
            process.wait(timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            shutil.rmtree(control, ignore_errors=True)
    return (out / 'r5-uart.log').read_bytes()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    parser.add_argument('rom', type=Path)
    parser.add_argument('boot0', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--boot1', type=Path)
    parser.add_argument('--user-area', type=Path,
                        help='optional full raw/qcow2 user area; boot partitions stay separate')
    parser.add_argument('--seconds', type=float, default=30)
    parser.add_argument('--positive-only', action='store_true')
    parser.add_argument('--require-lk', action='store_true',
                        help='also require the stock LK banner on the AP UART')
    parser.add_argument('--oem-control', action='store_true',
                        help='do not require the open stub’s own UART markers')
    args = parser.parse_args()
    if args.rom.stat().st_size != 128 * 1024:
        parser.error('boot stub must be exactly 128 KiB')
    if args.seconds <= 0:
        parser.error('seconds must be positive')
    args.output.mkdir(parents=True, exist_ok=False)
    before = hashlib.sha256(args.boot0.read_bytes()).hexdigest()
    required = ('welcome to BL1',) if args.oem_control else (
        '[open-r5] BL1 verified; entering', 'welcome to BL1')
    uart = run_case(args, args.boot0, 'valid', require=required,
                    require_lk=args.require_lk)
    result = {'rom_sha256': hashlib.sha256(args.rom.read_bytes()).hexdigest(),
              'boot0_sha256_before': before,
              'positive': {'verified': True, 'bl1_entered': True,
                           'lk_entered': args.require_lk or None}}
    if not args.positive_only:
        corrupt = args.output / 'corrupt-body.img'
        data = bytearray(args.boot0.read_bytes())
        data[0x400] ^= 1
        corrupt.write_bytes(data)
        uart = run_case(args, corrupt, 'corrupt-body',
                        require=('BL1 integrity check failed',))
        assert b'welcome to BL1' not in uart
        result['corrupt_body_rejected'] = True

        corrupt = args.output / 'corrupt-header.img'
        data = bytearray(args.boot0.read_bytes())
        data[0x100] ^= 1
        corrupt.write_bytes(data)
        uart = run_case(args, corrupt, 'corrupt-header',
                        require=('BL1 integrity check failed',))
        assert b'welcome to BL1' not in uart
        result['corrupt_header_rejected'] = True

        otp = args.output / 'secure-otp.bin'
        secure = bytearray(64 * 1024)
        secure[0x14] = 1
        otp.write_bytes(secure)
        uart = run_case(args, args.boot0, 'secure-otp', otp=otp,
                        require=('secure-boot VMs require an OEM R5 ROM override',))
        assert b'welcome to BL1' not in uart
        result['secure_boot_rejected'] = True
    assert hashlib.sha256(args.boot0.read_bytes()).hexdigest() == before
    result['source_unchanged'] = True
    (args.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
