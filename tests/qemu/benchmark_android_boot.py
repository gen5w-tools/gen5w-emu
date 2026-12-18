#!/usr/bin/env python3
"""Time stock Android boots without tracing, using disposable supervisor VMs."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import tempfile
import time
from urllib.parse import unquote, urlsplit
import uuid

from test_shared_supervisor import stop_supervisor
from test_supervisor import QMP


def boot(args, profile, fast, markers, tcg_control=None):
    with tempfile.TemporaryDirectory(prefix='g5w-bench-', dir='/tmp') as directory:
        root = Path(directory)
        env = dict(os.environ, GEN5W_SUPERVISOR_HOME=str(root / 'library'),
                   GEN5W_SUPERVISOR_DIR=str(root / 'run'),
                   GEN5W_QEMU_DIR=str((tcg_control or args.runtime).resolve()))
        library = root / 'library'
        library.mkdir()
        if args.rom:
            (library / 'AppSettings.json').write_text(
                json.dumps({'bootROM': str(args.rom.resolve())}))

        def cli(*words):
            result = subprocess.run([args.supervisor.resolve(), 'vm', *words],
                                    env=env, capture_output=True, text=True,
                                    check=True, timeout=40)
            return json.loads(result.stdout)

        vm = None
        try:
            settings = dict(profile, id=str(uuid.uuid4()), name='Android boot benchmark',
                            overlay=str(root / 'overlay.qcow2'), otp='', usbDevices=[],
                            debugger=True, startPaused=True, fastMode=fast)
            vm = cli('create', json.dumps({'profile': settings}))['profile']['id']
            cli('start', vm)
            deadline = time.monotonic() + 15
            while True:
                state = cli('inspect', vm)
                if state['status'] == 'paused':
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError(f'VM failed to pause at reset: {state}')
                time.sleep(.05)
            log_dir = Path(unquote(urlsplit(state['files']['logs']).path))
            uart = log_dir / 'uart0.log'
            pid = str(json.loads((log_dir / 'qemu.pid.json').read_text()))
            started = time.monotonic()
            cli('resume', vm)
            found = {}
            deadline = started + args.timeout
            while len(found) < len(markers):
                serial = uart.read_bytes() if uart.exists() else b''
                elapsed = time.monotonic() - started
                for marker, encoded in markers.items():
                    if marker not in found and encoded in serial:
                        found[marker] = round(elapsed, 3)
                if time.monotonic() >= deadline:
                    missing = sorted(markers.keys() - found.keys())
                    raise RuntimeError(f'Android markers not reached: {missing}')
                if len(found) < len(markers):
                    time.sleep(.05)
            cpu_time = subprocess.check_output(['/bin/ps', '-p', pid, '-o', 'time='],
                                               text=True).strip()
            if os.environ.get('GEN5W_BENCH_HOST_LOG'):
                shutil.copyfile(log_dir / 'qemu.log', os.environ['GEN5W_BENCH_HOST_LOG'])
            if os.environ.get('GEN5W_BENCH_UART_LOG'):
                shutil.copyfile(uart, os.environ['GEN5W_BENCH_UART_LOG'])
            mode = 'optimized_tcg' if tcg_control else 'fast' if fast else 'precision'
            result = {'mode': mode, 'markers': found,
                      'qemu_cpu_time': cpu_time}
            if getattr(args, 'handoff', False) or tcg_control:
                control = Path(unquote(urlsplit(state['files']['control']).path))
                with closing(QMP(control / 'qmp')) as qmp:
                    ns = qmp.command('qom-get', {'path': '/machine',
                                                'property': 'x-a32-handoff-ns'})
                    properties = qmp.command('qom-list', {'path': '/machine'})
                    if any(prop['name'] == 'x-a32-hvf-slices' for prop in properties):
                        result['a32_hvf_slices'] = qmp.command(
                            'qom-get', {'path': '/machine', 'property': 'x-a32-hvf-slices'})
                if tcg_control and result.get('a32_hvf_slices') != 0:
                    raise RuntimeError('TCG control must report zero AArch32 HVF slices')
            if getattr(args, 'handoff', False):
                if not ns:
                    raise RuntimeError('No nonsecure AArch32 MMU handoff was recorded')
                handoff = ns / 1e9
                result['handoff_seconds_after_reset'] = round(handoff, 3)
                result['markers_after_handoff'] = {
                    marker: round(elapsed - handoff, 3) for marker, elapsed in found.items()
                    if elapsed >= handoff
                }
            return result
        finally:
            if 'log_dir' in locals():
                if os.environ.get('GEN5W_BENCH_HOST_LOG') and (log_dir / 'qemu.log').exists():
                    shutil.copyfile(log_dir / 'qemu.log', os.environ['GEN5W_BENCH_HOST_LOG'])
                if os.environ.get('GEN5W_BENCH_UART_LOG') and uart.exists():
                    shutil.copyfile(uart, os.environ['GEN5W_BENCH_UART_LOG'])
            try:
                if vm:
                    cli('stop', vm)
                    deadline = time.monotonic() + 15
                    while cli('inspect', vm)['status'] not in ('stopped', 'failed'):
                        if time.monotonic() >= deadline:
                            raise RuntimeError(f'Benchmark VM {vm} did not stop')
                        time.sleep(.1)
            finally:
                stop_supervisor(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('supervisor', type=Path)
    parser.add_argument('runtime', type=Path)
    parser.add_argument('profile', type=Path, help='VM profile JSON for the stock image')
    parser.add_argument('--rom', type=Path, help='use this R5 ROM instead of the bundled one')
    parser.add_argument('--ready', required=True, help='firmware-specific Android-ready UART marker')
    parser.add_argument('--marker', action='append', default=[], help='additional milestone to time')
    parser.add_argument('--handoff', action='store_true',
                        help='also time from the first nonsecure AArch32 MMU handoff')
    parser.add_argument('--tcg-runtime', type=Path,
                        help='also run Fast Mode with a runtime signed without HVF')
    parser.add_argument('--runs', type=int, default=3)
    parser.add_argument('--timeout', type=int, default=180)
    args = parser.parse_args()
    if args.runs < 1 or args.timeout < 1:
        parser.error('--runs and --timeout must be positive')
    profile = json.loads(args.profile.read_text())
    markers = {marker: marker.encode() for marker in [*args.marker, args.ready]}
    samples = {'precision': [], 'fast': []}
    handoff_samples = {'precision': [], 'fast': []}
    variants = [(False, None), (True, None)]
    if args.tcg_runtime:
        variants.append((True, args.tcg_runtime))
        samples['optimized_tcg'] = []
        handoff_samples['optimized_tcg'] = []
    for run in range(args.runs):
        # Alternate order to reduce the impact of warm host filesystem caches.
        for fast, control in variants[::(-1 if run % 2 else 1)]:
            result = boot(args, profile, fast, markers, control)
            print(json.dumps(result), flush=True)
            samples[result['mode']].append(result['markers'][args.ready])
            if args.handoff:
                handoff_samples[result['mode']].append(result['markers_after_handoff'][args.ready])
    summary = {'ready_medians_seconds': {
        mode: statistics.median(times) for mode, times in samples.items()
    }}
    if args.handoff:
        summary['handoff_to_ready_medians_seconds'] = {
            mode: statistics.median(times) for mode, times in handoff_samples.items()
        }
    print(json.dumps(summary), flush=True)


if __name__ == '__main__':
    main()
