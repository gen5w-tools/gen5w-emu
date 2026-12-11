#!/usr/bin/env python3
"""Repeatable LK bring-up with UART capture and bounded execution.

Use the retained handoff manifest for loader addresses. Firmware stays external.
Guest writes, when enabled, go to a disposable overlay. No instructions are patched.
"""
import argparse
import hashlib
import json
import re
import shlex
import socket
import struct
from pathlib import Path
import subprocess
import tempfile
import time
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tests/qemu'))
from test_supervisor import QMP, GDB
from serial_commands import SerialCommands
from kernel_function_trace import KernelFunctionTrace
from gpu_job_snapshot import capture as capture_gpu_job, select_submission


def file_digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def prepare_card(args, out):
    """Prepare stock boot-image storage and console metadata in a disposable overlay."""
    tools = args.qemu.resolve().parent
    manifest = json.loads((args.card.parent/'manifest.json').read_text())
    boot = next(p for p in manifest['partitions'] if p['name'] == 'boot')
    offset = boot['first_lba'] * 512
    header = out/'boot-header.bin'
    commands = [
        [str(tools/'qemu-img'), 'dd', '-f', 'qcow2', f'if={args.card.resolve()}',
         f'of={header}', 'bs=512', f'skip={boot["first_lba"]}', f'count={boot["first_lba"] + 4}'],
    ]
    if args.boot_image:
        with args.boot_image.open('rb') as stream:
            header.write_bytes(stream.read(2048))
        commands = []
        if args.boot_image.stat().st_size > boot['bytes']:
            raise ValueError('boot image exceeds card partition')
    else:
        # QEMU 10.1 dd treats count as the input end block, including skip.
        subprocess.run(commands[0], check=True, stdout=subprocess.DEVNULL)
    data = bytearray(header.read_bytes())
    if data[:8] != b'ANDROID!' or len(data) != 2048:
        raise ValueError('expected stock Android boot header')
    old = data[64:576].split(b'\0')[0]
    if args.kernel_console and not old.startswith(b'console=null '):
        raise ValueError('expected console=null in boot-header metadata')
    new = old.replace(b'console=null', b'console=ttyTCC0,115200n8', 1) if args.kernel_console else old
    data[64:576] = new.ljust(512, b'\0')
    header.write_bytes(data)
    overlay = out/'console-card.qcow2'
    create = [str(tools/'qemu-img'), 'create', '-f', 'qcow2', '-F', 'qcow2',
              '-b', str(args.card.resolve()), str(overlay)]
    commands.append(create)
    subprocess.run(create, check=True, stdout=subprocess.DEVNULL)
    if args.boot_image:
        commands.append([str(tools/'qemu-io'), '-f', 'qcow2', '-c',
                         f'write -s {shlex.quote(str(args.boot_image.resolve()))} {offset} {args.boot_image.stat().st_size}', str(overlay)])
        subprocess.run(commands[-1], check=True, stdout=subprocess.DEVNULL)
    commands.append([str(tools/'qemu-io'), '-f', 'qcow2', '-c',
                     f'write -s {shlex.quote(str(header))} {offset} 2048', str(overlay)])
    subprocess.run(commands[-1], check=True, stdout=subprocess.DEVNULL)
    receipt = {'profile': 'stock boot image plus optional UART console boot-header metadata',
               'base': str(args.card.resolve()), 'overlay': str(overlay),
               'guest_readonly': not getattr(args, 'writable_card', False), 'header_offset': offset,
               'old_cmdline': old.decode(), 'new_cmdline': new.decode(),
               'header_sha256': hashlib.sha256(data).hexdigest(), 'commands': commands}
    if args.boot_image:
        receipt['boot_image'] = str(args.boot_image.resolve())
        receipt['boot_image_sha256'] = hashlib.sha256(args.boot_image.read_bytes()).hexdigest()
    kernel_size, ramdisk_size, page = (struct.unpack_from('<I', data, off)[0] for off in (8, 16, 36))
    receipt['payloads'] = [dict(name='kernel', address=0x20008000, size=kernel_size, offset=page),
                           dict(name='ramdisk', address=0x22000000, size=ramdisk_size,
                                offset=page + ((kernel_size + page-1)//page)*page)]
    if args.boot_image:
        with args.boot_image.open('rb') as stream:
            for payload in receipt['payloads']:
                stream.seek(payload['offset'])
                payload['sha256'] = hashlib.sha256(stream.read(payload['size'])).hexdigest()
    (out/'console-card.json').write_text(json.dumps(receipt, indent=2)+'\n')
    return overlay

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--qemu', type=Path, required=True)
    ap.add_argument('--handoff', type=Path, required=True)
    ap.add_argument('--card', type=Path, required=True)
    ap.add_argument('--output', type=Path, required=True)
    ap.add_argument('--seconds', type=float, default=10)
    ap.add_argument('--uart-grace', type=float, default=.25,
                    help='capture this many seconds after the first serial byte')
    ap.add_argument('--require-kernel-console', action='store_true',
                    help='fail unless LK handoff and Linux UART milestones occur in order')
    ap.add_argument('--require-cache-mount', action='store_true',
                    help='also require the manifest cache partition to mount as ext4')
    ap.add_argument('--require-mount', action='append', default=[], metavar='PARTITION',
                    help='require a named manifest partition to mount as ext4; repeatable')
    ap.add_argument('--require-serial-shell', action='store_true',
                    help='require Android init to reach the serial shell prompt')
    ap.add_argument('--require-clean-storage', action='store_true',
                    help='fail on MMC command timeouts, I/O errors or aborted ext4 journals')
    ap.add_argument('--shell-command', action='append', default=[], metavar='COMMAND',
                    help='run a command after the Android shell prompt; repeatable; require zero exit status')
    ap.add_argument('--run-until-timeout', action='store_true',
                    help='ignore UART grace and capture until timeout or debugger stop')
    ap.add_argument('--gpc25', choices=('unmodeled', 'low', 'high'), default='high',
                    help='external console-enable strap (default: high)')
    ap.add_argument('--boot-image', type=Path, help='stock Android boot image to place in a new card overlay')
    ap.add_argument('--kernel-console', action='store_true',
                    help='configure ttyTCC0 via boot-header metadata in a new card overlay')
    ap.add_argument('--writable-card', action='store_true',
                    help='allow guest writes only to a fresh disposable qcow2 overlay')
    ap.add_argument('--no-staged-boot-data', action='store_true',
                    help='omit staged kernel/ramdisk; require LK to load them from the card')
    ap.add_argument('--screendump', action='store_true', help='retain the VIOC display as a PPM image')
    ap.add_argument('--micom-bsp-test', action='store_true',
                    help='GPA22/UART2 peripheral using the vendor BSP LOCAL_TEST response')
    ap.add_argument('--log-exceptions', action=argparse.BooleanOptionalAction, default=True,
                    help='log every CPU exception; disable for rendering runs to reduce host I/O')
    ap.add_argument('--trace-event', action='append', default=[], metavar='EVENT',
                    help='enable a QEMU trace event; repeatable (output in faults.log)')
    ap.add_argument('--capture-gpu-job', type=int, choices=range(3), metavar='SLOT',
                    help='read-only staged job/MMU snapshot at a terminal breakpoint before START')
    ap.add_argument('--capture-gpu-job-submission', type=int, default=1, metavar='N',
                    help='capture the Nth submission in the selected GPU slot (default: 1)')
    ap.add_argument('--capture-gpu-job-after-start', action='store_true',
                    help='inspect submitted job and outputs at the pinned START helper return (0xc057cd9c)')
    ap.add_argument('--capture-gpu-job-on-fault', action='store_true',
                    help='stop at the first selected-slot fault without pausing successful jobs; capture after START')
    ap.add_argument('--breakpoint', type=lambda s: int(s, 0))
    ap.add_argument('--trace-kernel-functions', type=Path,
                    help='observe pinned A32 kernel function arguments and returns (JSON profile)')
    args = ap.parse_args()
    if args.capture_gpu_job is not None and args.breakpoint is None:
        ap.error('--capture-gpu-job requires a terminal --breakpoint before START')
    if args.capture_gpu_job_after_start and (args.capture_gpu_job is None or args.breakpoint != 0xc057cd9c):
        ap.error('--capture-gpu-job-after-start requires --capture-gpu-job SLOT --breakpoint 0xc057cd9c')
    if args.capture_gpu_job_on_fault and not args.capture_gpu_job_after_start:
        ap.error('--capture-gpu-job-on-fault requires --capture-gpu-job-after-start')
    if args.capture_gpu_job_on_fault and args.capture_gpu_job_submission != 1:
        ap.error('--capture-gpu-job-on-fault captures the first fault; omit --capture-gpu-job-submission')
    if args.capture_gpu_job_submission < 1 or (args.capture_gpu_job_submission != 1 and args.capture_gpu_job is None):
        ap.error('--capture-gpu-job-submission requires a selected slot and positive N')
    if args.seconds <= 0 or args.uart_grace < 0:
        ap.error('seconds must be positive and uart-grace must be nonnegative')
    if args.trace_kernel_functions:
        args.run_until_timeout = True
    if args.shell_command:
        args.require_serial_shell = True
        if any('\n' in command or '\r' in command for command in args.shell_command):
            ap.error('shell commands must be single lines')
    if args.require_serial_shell or args.require_clean_storage:
        args.run_until_timeout = True
        args.require_kernel_console = True
    required_mounts = {}
    if args.require_cache_mount:
        args.require_mount.append('cache')
    if args.require_mount:
        args.run_until_timeout = True
        args.require_kernel_console = True
        partitions = json.loads((args.card.parent/'manifest.json').read_text())['partitions']
        for name in args.require_mount:
            partition = next((p for p in partitions if p['name'] == name), None)
            if partition is None:
                ap.error(f'partition absent from manifest: {name}')
            required_mounts[name] = f'mmcblk0p{partition["index"]}'
    args.output.mkdir(parents=True, exist_ok=False)
    out = args.output.resolve()
    manifest = json.loads(args.handoff.read_text())
    report = {'reason': 'setup', 'uart0_bytes': 0, 'gpc25': args.gpc25,
              'card_readonly': not args.writable_card, 'micom_bsp_test': args.micom_bsp_test, 'kernel_console': args.kernel_console,
              'no_staged_boot_data': args.no_staged_boot_data, 'assets': []}
    trace_profile = None
    if args.trace_kernel_functions:
        trace_profile = json.loads(args.trace_kernel_functions.read_text())
        (out/'kernel-function-profile.json').write_text(json.dumps(trace_profile, indent=2)+'\n')
        report['kernel_function_trace'] = {'profile_sha256': file_digest(args.trace_kernel_functions)}
    assets = [a for a in manifest['assets'] if not (args.no_staged_boot_data and
              a['address'] in (0x20008000, 0x22000000))]
    card = prepare_card(args, out) if (args.kernel_console or args.boot_image or args.writable_card) else args.card.resolve()
    report['log_exceptions'] = args.log_exceptions
    report['base_card_sha256_before'] = file_digest(args.card)
    for asset in assets:
        path = Path(asset['path'])
        report['assets'].append({'path': str(path), 'address': asset['address'],
                                 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
    report['qemu_sha256'] = hashlib.sha256(args.qemu.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory(prefix='lk-', dir='/tmp') as sockets:
        qpath, gpath = Path(sockets)/'qmp', Path(sockets)/'gdb'
        spath = Path(sockets)/'serial'
        argv = [str(args.qemu.resolve()), '-M',
                f'gen5w-tcc803x-v1,lk-boot=on,diagnostic-gpc25={args.gpc25},display-strap=on,diagnostic-psci=on,oss-secure-clock=on,diagnostic-micom={"on" if args.micom_bsp_test else "off"}',
                '-accel', 'tcg,thread=single', '-m', '4G', '-smp', '1',
                '-nodefaults', '-nic', 'none', '-display', 'none', '-monitor', 'none',
                '-serial', f'file:{out}/uart0.log',
                '-qmp', f'unix:{qpath},server=on,wait=off',
                '-gdb', f'unix:{gpath},server=on,wait=off', '-S',
                '-semihosting-config', 'enable=off',
                '-d', 'guest_errors,unimp,invalid_mem' + (',int' if args.log_exceptions else ''),
                '-D', str(out/'faults.log'),
                '-drive', f'if=none,id=gen5w-enumeration,format=qcow2,readonly={"off" if args.writable_card else "on"},file={card}']
        for event in args.trace_event:
            argv += ['-trace', f'enable={event}']
        if args.shell_command:
            serial_index = argv.index('-serial')
            argv[serial_index:serial_index+2] = [
                '-chardev', f'socket,id=console,path={spath},server=on,wait=off,logfile={out}/uart0.log',
                '-serial', 'chardev:console']
        if args.capture_gpu_job_on_fault:
            argv += ['-global', 'gen5w-tcc803x-gpu-identity-status-storage.debug-fault-slot=' + str(args.capture_gpu_job)]
        if args.writable_card:
            argv += ['-global', 'emmc.gen5w-partition-writes=on']
        for asset in assets:
            cpu = ',cpu-num=0' if asset['address'] == 0x26000000 else ''
            argv += ['-device', f"loader,file={asset['path']},addr={asset['address']:#x}{cpu},force-raw=on"]
        (out/'argv.json').write_text(json.dumps(argv, indent=2)+'\n')
        qmp = debugger = console = None
        function_trace = trace_stream = None
        exchange = SerialCommands(args.shell_command)
        with (out/'host.log').open('w') as host:
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=host, stderr=subprocess.STDOUT)
            try:
                qmp = QMP(qpath)
                debugger = GDB(gpath)
                if trace_profile:
                    trace_stream = (out/'kernel-functions.jsonl').open('w', buffering=1)
                    function_trace = KernelFunctionTrace(debugger, trace_profile,
                        lambda event: trace_stream.write(json.dumps(event)+'\n'))
                if args.shell_command:
                    console = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    console.connect(str(spath))
                    console.setblocking(False)
                if args.breakpoint is not None and not args.capture_gpu_job_on_fault:
                    if debugger.command(f'Z1,{args.breakpoint:x},4') != 'OK':
                        raise RuntimeError('breakpoint refused')
                qmp.command('cont')
                deadline = time.monotonic() + args.seconds
                uart_deadline = None
                gpu_selected_submissions = 0
                while time.monotonic() < deadline:
                    if console:
                        exchange.pump(console)
                    status = qmp.command('query-status')['status']
                    if status != 'running':
                        if args.capture_gpu_job is not None and status == 'debug':
                            capture_regs = qmp.command('human-monitor-command',
                                {'command-line': 'info registers'})
                            bank = {int(n): int(v, 16) for n, v in
                                    re.findall(r'R(\d+)=([0-9a-fA-F]+)', capture_regs)}
                            selected = bank.get(1) == 0x1860 + args.capture_gpu_job * 0x80
                            if args.capture_gpu_job_after_start:
                                # Only the latest completion is needed here. Bound
                                # per-stop I/O even when an Android boot has hundreds
                                # of successful draws and a large exception log.
                                with (out/'faults.log').open('rb') as log:
                                    log.seek(0, 2)
                                    log.seek(max(0, log.tell() - 65536))
                                    tail = log.read().decode(errors='replace')
                                selected = select_submission(tail, args.capture_gpu_job,
                                    after_start=True, on_fault=args.capture_gpu_job_on_fault)
                            if args.capture_gpu_job_on_fault:
                                if not selected:
                                    raise RuntimeError('device fault stop lacks a matching failed GPU submission')
                                report['gpu_fault_observed'] = True
                                report['reason'] = status
                                break
                            if bank.get(15) == args.breakpoint and selected:
                                gpu_selected_submissions += 1
                                selected = gpu_selected_submissions >= args.capture_gpu_job_submission
                            if bank.get(15) == args.breakpoint and not selected:
                                # Observe the requested slot's first START. Other slots
                                # execute their original instruction once, without patches.
                                if debugger.command(f'z1,{args.breakpoint:x},4') != 'OK':
                                    raise RuntimeError('GPU capture breakpoint removal refused')
                                if not debugger.command('s').startswith(('T05', 'S05')):
                                    raise RuntimeError('GPU capture single step failed')
                                if debugger.command(f'Z1,{args.breakpoint:x},4') != 'OK':
                                    raise RuntimeError('GPU capture breakpoint restore refused')
                                qmp.command('cont')
                                continue
                        if function_trace and status == 'debug':
                            regs = qmp.command('human-monitor-command', {'command-line': 'info registers'})
                            # A requested terminal stop takes precedence over observation.
                            stopped_pc = re.search(r'R15=([0-9a-fA-F]+)', regs)
                            terminal = (args.breakpoint is not None and
                                stopped_pc is not None and int(stopped_pc[1], 16) == args.breakpoint)
                            if not terminal and function_trace.stop(regs):
                                qmp.command('cont')
                                continue
                        report['reason'] = status
                        break
                    if (out/'uart0.log').stat().st_size:
                        if uart_deadline is None:
                            uart_deadline = time.monotonic() + args.uart_grace
                        if not args.run_until_timeout and time.monotonic() >= uart_deadline:
                            report['reason'] = 'uart-output'
                            break
                    time.sleep(.02)
                else:
                    report['reason'] = 'timeout'
                qmp.command('stop')
                if console:
                    exchange.pump(console)
                capture = out/'dtb-at-end.bin'
                result = qmp.command('human-monitor-command', {'command-line':
                    f'pmemsave 0x24000000 0x10000 "{capture}"'})
                if not capture.exists() or capture.stat().st_size != 0x10000:
                    raise RuntimeError(f'DTB RAM capture failed: {result}')
                registers = qmp.command('human-monitor-command', {'command-line': 'info registers -a'})
                (out/'registers.txt').write_text(registers)
                pc = re.search(r'R15=([0-9a-fA-F]+)', registers)
                if pc:
                    report['pc'] = f'0x{pc[1]}'
                    (out/'code.txt').write_text(qmp.command('human-monitor-command', {'command-line': f'x /16wx 0x{pc[1]}'}))
                capture_requested = args.capture_gpu_job is not None
                if args.capture_gpu_job_on_fault and not report.get('gpu_fault_observed'):
                    report['gpu_fault_observed'] = False
                    capture_requested = False
                if capture_requested:
                    if report.get('reason') != 'debug' or (not args.capture_gpu_job_on_fault and int(report.get('pc', '0'), 16) != args.breakpoint):
                        raise RuntimeError('GPU snapshot requires the requested terminal debugger stop')
                    expected_register = 0x1860 + args.capture_gpu_job * 0x80
                    stopped_regs = {int(n): int(v, 16) for n, v in
                                    re.findall(r'R(\d+)=([0-9a-fA-F]+)', registers)}
                    if not args.capture_gpu_job_after_start and (stopped_regs.get(1) != expected_register or stopped_regs.get(2) != 1):
                        raise RuntimeError('GPU snapshot requires a staged START register/value in r1/r2')
                    capture_gpu_job(qmp, out, args.capture_gpu_job,
                                    (out/'faults.log').read_text(errors='replace'),
                                    after_start=args.capture_gpu_job_after_start)
                    report['gpu_job_snapshot'] = 'gpu-job.json'
                if args.screendump:
                    display = []
                    for address, count in ((0x12000000, 24), (0x12000400, 16),
                                           (0x12000500, 16), (0x12000600, 16),
                                           (0x12000700, 16), (0x12001800, 19),
                                           (0x12001850, 3), (0x12001860, 3),
                                           (0x1210020c, 1),
                                           (0x1200a000, 3), (0x1200a010, 3),
                                           (0x1200a400, 3), (0x1200a410, 3)):
                        display.append(qmp.command('human-monitor-command',
                            {'command-line': f'xp /{count}wx {address:#x}'}))
                    (out/'vioc-registers.txt').write_text('\n'.join(display))
                    qmp.command('screendump', {'filename': str(out/'display.ppm')})
                if (args.breakpoint == 0x20008000 and report.get('pc') == '0x20008000'
                        and (out/'console-card.json').exists()):
                    receipt = json.loads((out/'console-card.json').read_text())
                    report['handoff_memory'] = []
                    for payload in receipt['payloads']:
                        capture = out/(payload['name']+'-at-entry.bin')
                        qmp.command('human-monitor-command', {'command-line':
                            f'pmemsave {payload["address"]:#x} {payload["size"]} "{capture}"'})
                        digest = hashlib.sha256(capture.read_bytes()).hexdigest()
                        report['handoff_memory'].append(dict(payload, sha256_at_entry=digest,
                            matches_boot_image=digest == payload.get('sha256')))
                qmp.command('quit')
                process.wait(timeout=10)
                report['exit'] = process.returncode
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)
                if debugger:
                    debugger.socket.close()
                if qmp:
                    qmp.close()
                if console:
                    console.close()
                if function_trace:
                    report['kernel_function_trace'].update(calls=function_trace.calls,
                        pending_returns=len(function_trace.pending))
                if trace_stream:
                    trace_stream.close()
                if args.shell_command:
                    report['shell_commands'] = [
                        {'command': result['command'], 'exit': result['exit'],
                         'output_bytes': len(result['output'].encode()),
                         'output_sha256': hashlib.sha256(result['output'].encode()).hexdigest()}
                        for result in exchange.results]
                    report['shell_commands_complete'] = exchange.complete
                    (out/'shell-commands.json').write_text(json.dumps(exchange.results, indent=2)+'\n')
                report['uart0_bytes'] = (out/'uart0.log').stat().st_size if (out/'uart0.log').exists() else 0
                serial = (out/'uart0.log').read_text(errors='replace') if (out/'uart0.log').exists() else ''
                report['lk_banner'] = 'welcome to lk' in serial
                report['linux_banner'] = 'Booting Linux' in serial
                report['linux_console'] = 'console [ttyTCC0] enabled' in serial
                report['lk_handoff'] = 'booting linux @ 0x20008000' in serial
                markers = ['welcome to lk', 'booting linux @ 0x20008000',
                           'Booting Linux', 'console [ttyTCC0] enabled']
                positions = [serial.find(marker) for marker in markers]
                report['ordered_kernel_console'] = all(p >= 0 for p in positions) and positions == sorted(positions)
                report['serial_shell'] = bool(re.search(r'shell@[^\r\n]+:/ \$ ', serial))
                report['storage_errors'] = re.findall(
                    r'[^\r\n]*(?:timed out sending r/w cmd|command error, retrying|'
                    r'Buffer I/O error|blk_update_request: I/O error|'
                    r'EXT4-fs error|Aborting journal|Detected aborted journal)[^\r\n]*', serial)
                report['guest_halted'] = 'HALT: spinning forever' in serial
                report['ext4_mounts'] = re.findall(r'EXT4-fs \(([^)]+)\): mounted filesystem', serial)
                report['required_mounts'] = {name: device in report['ext4_mounts']
                                             for name, device in required_mounts.items()}
                if args.require_cache_mount:
                    report['cache_mounted'] = report['required_mounts']['cache']
                report['base_card_sha256_after'] = file_digest(args.card)
                report['base_card_unchanged'] = report['base_card_sha256_before'] == report['base_card_sha256_after']
                (out/'outcome.json').write_text(json.dumps(report, indent=2)+'\n')
    print(json.dumps({k: v for k, v in report.items() if k != 'assets'}))
    if args.require_kernel_console and (not report['ordered_kernel_console'] or report['guest_halted']):
        raise SystemExit(1)
    if args.require_serial_shell and not report['serial_shell']:
        raise SystemExit(1)
    if args.shell_command and (not exchange.complete or any(r['exit'] for r in exchange.results)):
        raise SystemExit(1)
    if args.require_clean_storage and report['storage_errors']:
        raise SystemExit(1)
    if args.require_cache_mount and not report.get('cache_mounted'):
        raise SystemExit(1)
    if not all(report['required_mounts'].values()):
        raise SystemExit(1)
    if not report['base_card_unchanged'] or report.get('exit') != 0 or (not report['uart0_bytes'] and args.breakpoint is None):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
