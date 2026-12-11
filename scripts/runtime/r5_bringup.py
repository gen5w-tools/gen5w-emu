#!/usr/bin/env python3
"""Bounded, unmodified R5 ROM execution with retained instruction/error trace."""
import argparse
import hashlib
import json
import re
from pathlib import Path
import subprocess
import shutil
import struct
import socket
import time
import tempfile
from serial_commands import SerialCommands
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tests/qemu'))
from test_supervisor import QMP, GDB
from guest_build import assembly


def capture_tzc(qmp, out):
    lines = []
    offsets = (0x00, 0x04, 0x08, 0x10, 0x20, 0x24, 0x28, 0x2c,
               0x110, 0x114, 0x120, 0x124, 0x128, 0x12c, 0x130, 0x134)
    for base in (0xe8330000, 0xe8340000, 0xe8350000):
        for off in offsets:
            lines.append(qmp.command('human-monitor-command',
                                     {'command-line': f'xp /1wx {base + off:#x}'}))
    (out / 'tzc-registers.txt').write_text(''.join(lines))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', type=Path, required=True)
    parser.add_argument('--rom', type=Path, required=True)
    parser.add_argument('--boot0', type=Path, help='stock eMMC boot0 partition')
    parser.add_argument('--boot1', type=Path, help='stock boot1; defaults to boot0 mirror')
    parser.add_argument('--emmc-image', type=Path, help='reuse a combined raw boot0+boot1+user-area image read-only')
    parser.add_argument('--writable-card', action='store_true', help='guest writes go into a disposable qcow2 user-area overlay')
    parser.add_argument('--writable-boot', action='store_true',
                        help='guest boot-area writes go into disposable qcow2 boot0/boot1 overlays; requires --user-area')
    parser.add_argument('--user-area', type=Path, help='raw or qcow2 eMMC user area; boot partitions use separate read-only backends')
    parser.add_argument('--micom-profile', choices=('absent', 'bsp-test'), default='absent', help='external MICOM UART peer; bsp-test is the existing vendor test identity model, not SPC560 execution')
    parser.add_argument('--storage-trace', action='store_true')
    parser.add_argument('--device-trace', action='store_true',
                        help='record verbose device register diagnostics (flushes each entry)')
    parser.add_argument('--instruction-trace', action='store_true',
                        help='record translated instruction assembly (large, potentially expensive trace)')
    parser.add_argument('--pause-tzc-violation', action='store_true',
                        help='stop after a denied DRAM access asserts TZCINT, before secure firmware handles it')
    parser.add_argument('--gpc25', choices=('unmodeled', 'low', 'high'), default='high', help='console-enable GPIO input, matching the existing LK diagnostic runner')
    parser.add_argument('--otp', type=Path, help='64 KiB logical OTP capture; default is fresh virtual OTP')
    parser.add_argument('--otp-persistent', action='store_true',
                        help='allow guest OTP programming and atomically persist it to the app-owned --otp image')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--stop-at-bl1', action='store_true', help='stop at ROM handoff and verify every loaded BL1 byte')
    parser.add_argument('--stop-at-optee', action='store_true', help='stop before the first OP-TEE instruction and verify entry and handoff')
    parser.add_argument('--optee-image', type=Path, help='raw secure partition image used to compare bytes at the OP-TEE entry')
    parser.add_argument('--verify-optee-smc', action='store_true',
                        help='stop at LK entry and verify actual OP-TEE UID and revision replies with an owned SMC stub')
    parser.add_argument('--require-bl1-banner', action='store_true')
    parser.add_argument('--shell-command', action='append', default=[], help='run a command through the stock Android UART shell; stop after all succeed')
    parser.add_argument('--ap-cpus', type=int, choices=range(1, 5), default=1)
    parser.add_argument('--capture-gpu-fault', type=int, choices=range(-1, 3),
                        help='capture an execution fault in a GPU slot (-1 selects any slot)')
    parser.add_argument('--capture-printk', action='store_true', help='retain stopped kernel RAM and decode actual printk records')
    parser.add_argument('--screendump', action='store_true', help='retain the VIOC display as a PPM image at stop')
    parser.add_argument('--seconds', type=float, default=2)
    tcg = parser.add_mutually_exclusive_group()
    tcg.add_argument('--mttcg', action='store_true', help='explicitly select multi-threaded TCG')
    tcg.add_argument('--single-thread-tcg', action='store_true', help='select single-threaded TCG for scheduling comparisons')
    args = parser.parse_args()
    entry_stop = args.stop_at_bl1 or args.stop_at_optee or args.verify_optee_smc
    if args.stop_at_bl1 and args.stop_at_optee:
        parser.error('--stop-at-bl1 and --stop-at-optee are mutually exclusive')
    if args.verify_optee_smc and (args.stop_at_bl1 or args.stop_at_optee):
        parser.error('--verify-optee-smc cannot be combined with another entry stop')
    if entry_stop and args.capture_gpu_fault is not None:
        parser.error('--capture-gpu-fault cannot be combined with an entry stop')
    if entry_stop and args.shell_command:
        parser.error('--shell-command cannot be combined with an entry stop')
    if args.stop_at_optee and not args.optee_image:
        parser.error('--stop-at-optee requires --optee-image')
    if args.seconds <= 0:
        parser.error('--seconds must be positive')
    if args.stop_at_bl1 and (not args.boot0 or args.require_bl1_banner):
        parser.error('--stop-at-bl1 requires --boot0 and cannot require a later UART banner')
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    # Removable media may support ordinary files but not Unix sockets (exFAT).
    control = out
    control_tmp = None
    probe_path = out / '.socket-probe'
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.bind(str(probe_path))
    except OSError:
        control_tmp = tempfile.TemporaryDirectory(prefix='g5w-control-')
        control = Path(control_tmp.name)
    finally:
        probe_path.unlink(missing_ok=True)
    (out / 'control.json').write_text(json.dumps(
        {name: str(control / name) for name in ('qmp', 'gdb', 'console')}, indent=2) + '\n')
    command = [str(args.qemu.resolve()), '-M',
               'gen5w-tcc803x-v1,r5-rom=' + str(args.rom.resolve()) + ',diagnostic-gpc25=' + args.gpc25 + ',display-strap=on',
               '-smp', str(args.ap_cpus + 2), '-m', '4G', '-display', 'none', '-serial', f'file:{out}/ap-uart.log',
               '-monitor', 'none', '-d', 'guest_errors,cpu_reset' +
               (',unimp' if args.device_trace or args.capture_gpu_fault is not None else '') +
               (',in_asm' if args.instruction_trace else ''),
               '-D', str(out / 'trace.log'),
               '-qmp', f'unix:{control}/qmp,server=on,wait=off']
    if args.capture_gpu_fault is not None:
        command += ['-global', 'gen5w-tcc803x-gpu-identity-status-storage.debug-fault-slot=' + str(4 if args.capture_gpu_fault == -1 else args.capture_gpu_fault)]
    if args.mttcg:
        command += ['-accel', 'tcg,thread=multi']
    elif args.single_thread_tcg:
        command += ['-accel', 'tcg,thread=single']
    if args.micom_profile == 'bsp-test':
        command[2] += ',diagnostic-micom=on'
    if args.pause_tzc_violation:
        command[2] += ',pause-tzc-violation=on'
    if args.storage_trace:
        for event in ('sdhci_send_command', 'sdhci_error', 'sdcard_normal_command', 'sdcard_read_block'):
            command += ['-trace', f'enable={event}']
    if args.otp:
        command[2] += ',r5-otp=' + str(args.otp.resolve())
        if args.otp_persistent:
            command[2] += ',r5-otp-persistent=on'
    elif args.otp_persistent:
        parser.error('--otp-persistent requires --otp')
    for channel in range(1, 5):
        command += ['-serial', f'file:{out}/ap-uart{channel}.log']
    command += ['-serial', f'file:{out}/r5-uart.log']
    if args.writable_card and not args.user_area:
        parser.error('--writable-card requires --user-area')
    if args.writable_boot and not args.user_area:
        parser.error('--writable-boot requires --user-area')
    if args.writable_boot and args.emmc_image:
        parser.error('--writable-boot requires separate --boot0/--boot1 sources, not --emmc-image')
    boot_receipt = None
    boot_overlays = None
    if args.boot0:
        boot1 = args.boot1 or args.boot0
        boot_size = args.boot0.stat().st_size
        if boot_size != boot1.stat().st_size or boot_size % 131072 or not 0 < boot_size <= 255 * 131072:
            parser.error('boot partitions must have equal, representable eMMC sizes')
        if args.emmc_image:
            if args.user_area:
                parser.error('--emmc-image and --user-area are mutually exclusive')
            backend = args.emmc_image.resolve()
            if backend.stat().st_size <= boot_size * 2:
                parser.error('combined image has no user area')
            with backend.open('rb') as image:
                for partition in (args.boot0, boot1):
                    if hashlib.sha256(image.read(boot_size)).digest() != hashlib.sha256(partition.read_bytes()).digest():
                        parser.error('combined image boot partitions differ from supplied captures')
            user_receipt = {'combined_image': str(backend), 'virtual_size': backend.stat().st_size - boot_size * 2}
        elif args.user_area:
            backend = args.user_area.resolve()
            image_tool = args.qemu.resolve().parent / 'qemu-img'
            info = json.loads(subprocess.check_output([str(image_tool), 'info', '--output=json', str(backend)]))
            user_source = backend
            if args.writable_card:
                backend = out / 'user-area-overlay.qcow2'
                subprocess.run([str(image_tool), 'create', '-f', 'qcow2', '-F', info['format'], '-b', str(user_source), str(backend)], check=True, stdout=subprocess.DEVNULL)
            if args.writable_card or args.writable_boot:
                command += ['-global', 'emmc.gen5w-partition-writes=on']
            user_receipt = {'path': str(user_source), 'overlay': str(backend) if args.writable_card else None, 'virtual_size': info['virtual-size'],
                            'format': info['format'], 'placement': 'separate eMMC user-area backend'}
            boot_overlays = []
            for index, partition in enumerate((args.boot0, boot1)):
                boot_backend = partition.resolve()
                if args.writable_boot:
                    boot_backend = out / f'boot{index}-overlay.qcow2'
                    subprocess.run([str(image_tool), 'create', '-f', 'qcow2', '-F', 'raw',
                                    '-b', str(partition.resolve()), str(boot_backend)],
                                   check=True, stdout=subprocess.DEVNULL)
                    boot_overlays.append(str(boot_backend))
                command += ['-drive', f'if=none,id=gen5w-boot{index},format={"qcow2" if args.writable_boot else "raw"},readonly={"off" if args.writable_boot else "on"},file={boot_backend}']
        else:
            backend = out / 'emmc-boot-only.raw'
            with backend.open('wb') as target:
                for partition in (args.boot0, boot1):
                    with partition.open('rb') as source:
                        shutil.copyfileobj(source, target)
                target.truncate(boot_size * 2 + 64 * 1024 * 1024)
            user_receipt = 'blank 64 MiB diagnostic area; no Android boot claim'
        command[2] += f',r5-boot-size={boot_size}'
        backend_format = 'qcow2' if args.writable_card else info['format'] if args.user_area else 'raw'
        command += ['-drive', f'if=none,id=gen5w-enumeration,format={backend_format},readonly={"off" if args.writable_card else "on"},file={backend}']
        boot_receipt = {'boot0_sha256': hashlib.sha256(args.boot0.read_bytes()).hexdigest(),
                        'boot1_sha256': hashlib.sha256(boot1.read_bytes()).hexdigest(),
                        'boot_partition_size': boot_size,
                        'user_area': user_receipt,
                        'boot_overlays': boot_overlays}
    if entry_stop:
        command += ['-S', '-gdb', f'unix:{control}/gdb,server=on,wait=off']
    exchange = SerialCommands(args.shell_command) if args.shell_command else None
    console = None
    stop_reason = 'timeout'
    if exchange:
        command[command.index('-serial') + 1] = 'chardev:console'
        command += ['-chardev', f'socket,id=console,path={control}/console,server=on,wait=off,logfile={out}/ap-uart.log']
    timed_out = False
    handoff = None
    optee_handoff = None
    optee_service = None
    qemu_digest = hashlib.sha256(args.qemu.read_bytes()).hexdigest()
    with (out / 'host.log').open('w') as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        qmp = None
        debugger = None
        try:
            if args.stop_at_bl1:
                qmp = QMP(control / 'qmp', timeout=args.seconds)
                debugger = GDB(control / 'gdb')
                debugger.socket.settimeout(args.seconds)
                assert debugger.command(f'Hg{args.ap_cpus + 1:x}') == 'OK'
                assert debugger.command('Z1,c0000200,4') == 'OK'
                reply = debugger.command('c')
                if not reply.startswith(('T05', 'S05')):
                    raise RuntimeError(f'unexpected debugger stop: {reply}')
                registers = qmp.command('human-monitor-command',
                                        {'command-line': 'info registers', 'cpu-index': args.ap_cpus})
                (out / 'r5-registers.txt').write_text(registers)
                if 'R15=c0000200' not in registers:
                    raise RuntimeError('debugger stopped outside ROM-to-BL1 entry')
                source = args.boot0.read_bytes()
                length = struct.unpack_from('<I', source, 4)[0]
                if not 0 < length <= 0x7fe00 or 0x200 + length > len(source):
                    raise ValueError('invalid BL1 payload length')
                loaded = bytearray()
                for offset in range(0, length, 1024):
                    count = min(1024, length - offset)
                    loaded.extend(bytes.fromhex(debugger.command(f'm{0xc0000200 + offset:x},{count:x}')))
                expected = source[0x200:0x200 + length]
                (out / 'loaded-bl1.bin').write_bytes(loaded)
                if loaded != expected:
                    raise RuntimeError('ROM-loaded BL1 differs from stock boot0 payload')
                handoff = {'entry': '0xc0000200', 'size': length,
                           'payload_sha256': hashlib.sha256(loaded).hexdigest(),
                           'matches_boot0': True,
                           'method': 'guest ROM eMMC load; debugger stops before first BL1 instruction'}
            elif args.stop_at_optee:
                qmp = QMP(control / 'qmp', timeout=args.seconds)
                debugger = GDB(control / 'gdb')
                debugger.socket.settimeout(args.seconds)
                assert debugger.command('Hg1') == 'OK'
                assert debugger.command('Z1,2e000000,4') == 'OK'
                reply = debugger.command('c')
                if not reply.startswith(('T05', 'S05')):
                    raise RuntimeError(f'unexpected OP-TEE debugger stop: {reply}')
                stop_reason = 'optee-entry'
                registers = qmp.command('human-monitor-command',
                                        {'command-line': 'info registers', 'cpu-index': 0})
                (out / 'ap-registers.txt').write_text(registers)
                if 'PC=000000002e000000' not in registers.replace(' ', ''):
                    raise RuntimeError('debugger stopped outside OP-TEE entry')
                loaded = bytes.fromhex(debugger.command('m2e000000,40'))
                source = args.optee_image.read_bytes()
                expected = source[0x12600:0x12640]
                if len(expected) != len(loaded) or loaded != expected:
                    raise RuntimeError('loaded OP-TEE entry bytes differ from the secure partition')
                handoff_value = int.from_bytes(bytes.fromhex(debugger.command('mf003f468,8')), 'little')
                if handoff_value != 0x2e000000:
                    raise RuntimeError(f'invalid BL32 handoff 0x{handoff_value:x}')
                (out / 'loaded-optee-entry.bin').write_bytes(loaded)
                capture_tzc(qmp, out)
                optee_handoff = {
                    'entry': '0x2e000000', 'handoff_address': '0xf003f468',
                    'handoff_value': hex(handoff_value),
                    'entry_sha256': hashlib.sha256(loaded).hexdigest(),
                    'matches_secure_partition': True,
                    'method': 'guest BL1 load and native monitor handoff; debugger stops before first OP-TEE instruction',
                }
            elif args.verify_optee_smc:
                qmp = QMP(control / 'qmp', timeout=args.seconds)
                debugger = GDB(control / 'gdb')
                debugger.socket.settimeout(args.seconds)
                assert debugger.command('Hg1') == 'OK'
                assert debugger.command('Z1,30000000,4') == 'OK'
                reply = debugger.command('c')
                if not reply.startswith(('T05', 'S05')):
                    raise RuntimeError(f'unexpected LK-entry debugger stop: {reply}')
                registers = qmp.command('human-monitor-command',
                                        {'command-line': 'info registers', 'cpu-index': 0})
                if 'R15=30000000' not in registers:
                    raise RuntimeError('debugger stopped outside LK entry after BL32 initialization')
                stub_path = out / 'optee-smc.bin'
                assembly(Path(__file__).resolve().parents[2] /
                         'tests/diagnostics/optee_smc.S', 'armv7-none-eabi', stub_path)
                stub = stub_path.read_bytes()
                assert debugger.command(f'Mf0038000,{len(stub):x}:{stub.hex()}') == 'OK'
                uid_end = 0xf003801c
                end = 0xf0038038
                assert debugger.command(f'Z1,{uid_end:x},4') == 'OK'
                assert debugger.command(f'Z1,{end:x},4') == 'OK'
                # RSP step-at-address uses gdb_set_cpu_pc and works across modes.
                reply = debugger.command('sf0038000')
                if not reply.startswith(('T05', 'S05')):
                    raise RuntimeError(f'unexpected OP-TEE stub single-step: {reply}')
                try:
                    reply = debugger.command('c')
                except TimeoutError:
                    registers = qmp.command('human-monitor-command',
                                            {'command-line': 'info registers', 'cpu-index': 0})
                    (out / 'ap-registers.txt').write_text(registers)
                    (out / 'optee-smc-replies.bin').write_bytes(
                        bytes.fromhex(debugger.command('mf0039000,20')))
                    capture_tzc(qmp, out)
                    raise
                if not reply.startswith(('T05', 'S05')):
                    raise RuntimeError(f'unexpected OP-TEE SMC debugger stop: {reply}')
                registers = qmp.command('human-monitor-command',
                                        {'command-line': 'info registers', 'cpu-index': 0})
                (out / 'optee-uid-registers.txt').write_text(registers)
                if f'R15={uid_end:08x}' not in registers:
                    raise RuntimeError('owned OP-TEE UID call did not reach its completion breakpoint')
                uid = tuple(int(value, 16) for value in re.findall(
                    r'R0[0-3]=([0-9a-f]{8})', registers))
                assert debugger.command(f'z1,{uid_end:x},4') == 'OK'
                assert debugger.command('c').startswith(('T05', 'S05'))
                registers = qmp.command('human-monitor-command',
                                        {'command-line': 'info registers', 'cpu-index': 0})
                (out / 'ap-registers.txt').write_text(registers)
                if f'R15={end:08x}' not in registers:
                    raise RuntimeError('owned OP-TEE revision call did not reach its completion breakpoint')
                revision = tuple(int(value, 16) for value in re.findall(
                    r'R0[0-2]=([0-9a-f]{8})', registers))
                expected_uid = (0x384fb3e0, 0xe7f811e3, 0xaf630002, 0xa5d5c51b)
                expected_revision = (3, 12, 0x88c73087)
                if uid != expected_uid or revision != expected_revision:
                    raise RuntimeError(f'OP-TEE identity mismatch: uid={uid!r} revision={revision!r}')
                stop_reason = 'optee-smc-verified'
                optee_service = {
                    'uid': [hex(value) for value in uid],
                    'revision': list(revision),
                    'matches_optee_api': True,
                    'matches_captured_version': True,
                    'method': 'owned A32 SMC stub at LK entry after BL32 initialization; no firmware image patched',
                }
            else:
                try:
                    if exchange or args.capture_gpu_fault is not None:
                        if exchange:
                            from test_supervisor import connect
                            console = connect(control / 'console')
                            console.setblocking(False)
                        if args.capture_gpu_fault is not None:
                            # Software GPU jobs execute under QEMU's device lock.
                            # A slow frame can delay QMP beyond its usual five
                            # seconds; use the requested diagnostic budget.
                            qmp = QMP(control / 'qmp', timeout=args.seconds)
                        deadline = time.monotonic() + args.seconds
                        next_status = 0
                        while process.poll() is None and time.monotonic() < deadline:
                            if exchange:
                                exchange.pump(console)
                                if exchange.complete:
                                    stop_reason = 'shell-commands-complete'
                                    break
                            if args.capture_gpu_fault is not None and time.monotonic() >= next_status:
                                next_status = time.monotonic() + .25
                                if qmp.command('query-status')['status'] == 'debug':
                                    stop_reason = 'gpu-execution-fault'
                                    break
                            time.sleep(.01)
                        if process.poll() is None:
                            raise subprocess.TimeoutExpired(command, args.seconds)
                    else:
                        process.wait(timeout=args.seconds)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    if qmp is None:
                        qmp = QMP(control / 'qmp', timeout=args.seconds)
                    qmp.command('stop')
                    if stop_reason == 'gpu-execution-fault':
                        from gpu_job_snapshot import capture
                        trace = (out / 'trace.log').read_text(errors='replace')
                        slot = args.capture_gpu_fault
                        if slot == -1:
                            events = re.findall(r'gen5w-gpu-exec: slot=(\d+) result=0x([0-9a-f]+)', trace)
                            if not events or int(events[-1][1], 16) == 1:
                                raise RuntimeError('debug stop did not retain a terminal GPU fault')
                            slot = int(events[-1][0])
                        capture(qmp, out, slot, trace, after_start=True)
                    cpus = qmp.command('query-cpus-fast')
                    registers = qmp.command('human-monitor-command',
                                            {'command-line': 'info registers', 'cpu-index': len(cpus) - 2})
                    (out / 'r5-registers.txt').write_text(registers)
                    ap_registers = qmp.command('human-monitor-command', {'command-line': 'info registers', 'cpu-index': 0})
                    (out / 'ap-registers.txt').write_text(ap_registers)
                    (out / 'registers-all.txt').write_text(qmp.command('human-monitor-command', {'command-line': 'info registers -a'}))
                    (out / 'cm4-registers.txt').write_text(qmp.command('human-monitor-command', {'command-line': 'info registers', 'cpu-index': len(cpus) - 1}))
                    qmp.command('pmemsave', {'val': 0x24000000, 'size': 0x20000, 'filename': str(out / 'dtb-at-end.bin')})
                    if args.capture_printk:
                        qmp.command('pmemsave', {'val': 0x20000000, 'size': 0x2000000, 'filename': str(out / 'kernel-ram.bin')})
                    qmp.command('pmemsave', {'val': 0xf0020000, 'size': 65536, 'filename': str(out / 'ap-workspace.bin')})
                    words = []
                    for address in (0x16440000, 0x16440004, 0x1644000c, 0x16440024, 0x16440028, 0x16440030, 0x16440034, 0x16440038):
                        words.append(qmp.command('human-monitor-command', {'command-line': f'xp /1wx {address:#x}'}))
                    (out / 'sdhci-registers.txt').write_text(''.join(words))
                    capture_tzc(qmp, out)
                    (out / 'r5-interrupts.txt').write_text(''.join(qmp.command('human-monitor-command', {'command-line': cmd}) for cmd in ('xp /5wx 0x1b901100', 'xp /5wx 0x1b901200', 'xp /5wx 0x1b901300', 'xp /4wx 0x1b902000', 'xp /6wx 0x1b934000')))
                    if args.screendump:
                        qmp.command('screendump', {'filename': str(out / 'display.ppm')})
        finally:
            if console:
                console.close()
            if debugger:
                debugger.socket.close()
            if qmp:
                qmp.close()
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if control_tmp:
                control_tmp.cleanup()
    result = {'command': command, 'rom_sha256': hashlib.sha256(args.rom.read_bytes()).hexdigest(),
              'qemu_sha256': qemu_digest,
              'virtual_board': {'ap_cpus': args.ap_cpus, 'ram_bytes': 4 * 1024**3,
                                'otp': ('persistent app-owned image' if args.otp_persistent else 'immutable capture') if args.otp else 'fresh virtual OTP',
                                'external_micom': args.micom_profile},
              'stop_reason': stop_reason, 'shell_commands': exchange.results if exchange else None,
              'emmc': boot_receipt, 'verified_rom_to_bl1': handoff, 'verified_optee_entry': optee_handoff,
               'verified_optee_service': optee_service,
               'bounded_stop': timed_out, 'returncode': process.returncode,
              'claim': 'ROM-to-BL1 verified' if handoff else 'OP-TEE UID/revision verified' if optee_service else 'OP-TEE entry verified' if optee_handoff else 'Android UART shell commands verified' if exchange and exchange.complete and all(r['exit'] == 0 for r in exchange.results) else 'bounded execution diagnostic; inspect UART and trace'}
    if args.otp:
        result['otp_sha256'] = hashlib.sha256(args.otp.read_bytes()).hexdigest()
    (out / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(out)
    if exchange and stop_reason != 'gpu-execution-fault' and (not exchange.complete or any(r['exit'] for r in exchange.results)):
        raise SystemExit('Android shell commands did not all complete successfully; inspect result.json')
    if args.require_bl1_banner and b'welcome to BL1' not in (out / 'r5-uart.log').read_bytes():
        raise SystemExit('stock BL1 UART banner was not observed')
    if not timed_out and not handoff and not optee_handoff and not optee_service:
        raise SystemExit('emulator exited before diagnostic timeout; inspect host.log')


if __name__ == '__main__':
    main()
