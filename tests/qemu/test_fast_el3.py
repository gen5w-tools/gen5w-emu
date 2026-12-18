#!/usr/bin/env python3
"""Differential EL3 execution with an owned AArch64 -> AArch32 guest."""
import argparse
from pathlib import Path
import platform
import re
import statistics
import subprocess
import tempfile
import time

from guest_build import assembly, llvm_tool


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    parser.add_argument('--benchmark', type=int, metavar='RUNS',
                        help='time an owned hot EL3 region without tracing')
    args = parser.parse_args()
    if args.benchmark is not None and args.benchmark < 1:
        parser.error('--benchmark needs at least one run')
    qemu = args.qemu.resolve()
    machine = 'gen5w-tcc803x-v1'
    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        result = subprocess.run([qemu, '-M', f'{machine},fast-mode=on',
                                 '-display', 'none', '-S'],
                                capture_output=True, text=True, timeout=10)
        assert result.returncode and 'Apple Silicon macOS runtime' in result.stderr, result
        print('Fast Mode is unavailable on this host')
        return

    diagnostics = Path(__file__).resolve().parents[1] / 'diagnostics'
    with tempfile.TemporaryDirectory(prefix='g5w-fast-el3-') as directory:
        root = Path(directory)
        entry = root / 'entry.bin'
        ns = root / 'ns.bin'
        if args.benchmark:
            assembly(diagnostics / 'fast-el3-bench.S', 'aarch64-none-elf', entry)
        else:
            assembly(diagnostics / 'fast-el3.S', 'aarch64-none-elf', entry)
            assembly(diagnostics / 'fast-el3-ns.S', 'armv7-none-eabi', ns)
            symbols = subprocess.check_output([llvm_tool('llvm-nm'), ns.with_suffix('.o')],
                                              text=True)
            native_memory = {
                f'{0x20200000 + int(offset, 16):x}'
                for offset, _ in re.findall(r'^([0-9a-f]+) T (hvf_\w+)$', symbols, re.M)
            }
            assert len(native_memory) == 4, symbols

        for fast_mode in (False, True):
            options = machine + (',fast-mode=on' if fast_mode else '')
            command = [
                qemu, '-M', options, '-accel', 'tcg,thread=multi',
                '-m', '4G', '-smp', '1', '-nodefaults', '-nic', 'none',
                '-display', 'none', '-monitor', 'none',
                '-semihosting-config', 'enable=on,target=native',
                '-device', f'loader,file={entry},addr=0x20000000,cpu-num=0,force-raw=on',
            ]
            if args.benchmark:
                times = []
                for _ in range(args.benchmark):
                    start = time.perf_counter()
                    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
                    times.append(time.perf_counter() - start)
                    assert result.returncode == 0 and 'using TCG' not in result.stderr, result
                mode = 'Fast Mode' if fast_mode else 'Precision'
                print(f'{mode} median {statistics.median(times):.3f} s '
                      f'({", ".join(f"{sample:.3f}" for sample in times)})')
                continue
            command += ['-trace', 'enable=gen5w_fast_el3_exec',
                        '-trace', 'enable=gen5w_fast_a32_*',
                        '-trace', 'enable=gen5w_hvf_a32_*',
                        '-device', f'loader,file={ns},addr=0x20200000,force-raw=on']
            result = subprocess.run(command, capture_output=True, text=True, timeout=15)
            assert result.returncode == 0, (fast_mode, result.stderr)
            entries = re.findall(r'gen5w_fast_el3_exec cpu=0 pc=0x([0-9a-f]+) '
                                 r'next=0x([0-9a-f]+)', result.stderr)
            if fast_mode:
                assert entries, result.stderr
                assert all(0x20000000 <= int(pc, 16) < 0x20000000 + entry.stat().st_size
                           for pc, _ in entries), result.stderr
                assert ('20000008', '20000008') in entries, result.stderr
                assert ('20000100', '20000118') in entries, result.stderr
                assert ('20000180', '20000198') in entries, result.stderr
                assert entries.count(('20000220', '20000238')) == 2, result.stderr
                arm = re.findall(r'gen5w_hvf_a32_exec cpu=0 pc=0x([0-9a-f]+) '
                                 r'next=0x[0-9a-f]+ thumb=([01]) insns=', result.stderr)
                memory = set(re.findall(r'gen5w_hvf_a32_memory cpu=0 pc=0x([0-9a-f]+)',
                                        result.stderr))
                assert native_memory <= memory, result.stderr
                assert {thumb for pc, thumb in arm if pc in memory} == {'0', '1'}, result.stderr
                assert any(thumb == '1' for _, thumb in arm), result.stderr
                assert 'gen5w_hvf_a32_fallback ' in result.stderr, result.stderr
                assert 'gen5w_hvf_a32_write_map cpu=0 va=0x20204000' in result.stderr, result.stderr
                write_pages = {
                    int(addr, 16) for addr in
                    re.findall(r'gen5w_hvf_a32_write_map cpu=0 va=0x([0-9a-f]+)',
                               result.stderr)
                }
                pressure_pages = {page for page in write_pages
                                  if 0x20240000 <= page < 0x20340000}
                assert len(pressure_pages) > 128, result.stderr
                assert result.stderr.count('gen5w_fast_a32_svc ') == 2, result.stderr
                assert result.stderr.count('gen5w_fast_a32_counter ') == 2, result.stderr
                assert result.stderr.count('gen5w_fast_a32_ldm ') == 2, result.stderr
                assert re.search(r'gen5w_fast_a32_asid retained=[1-9]\d*\b',
                                 result.stderr), result.stderr
                assert 'using TCG' not in result.stderr, result.stderr
            else:
                assert not entries, result.stderr
                assert 'gen5w_fast_a32_' not in result.stderr, result.stderr
                assert 'gen5w_hvf_a32_' not in result.stderr, result.stderr
        if not args.benchmark:
            print('Precision and Fast Mode agree through ARM and Thumb hardware loops, '
                  'mirrored loads and stores, precise faults, ASID switches, TLBI, '
                  'self-modifying code, Thumb SVC and VFP/NEON')


if __name__ == '__main__':
    main()
