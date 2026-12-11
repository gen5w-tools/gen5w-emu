#!/usr/bin/env python3
"""Build an explicit guest diagnostic for the vendor display-update lock.

This does not run the helper or alter firmware. The helper issues open/ioctl/exit
in the guest; the emulator does not intercept or manufacture their results.
"""
import argparse
import hashlib
import shlex
from pathlib import Path
import struct
import subprocess
import tempfile
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tests/qemu'))
from guest_build import assembly, LLVM


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--shell-command-output', type=Path,
                        help='write a stock-mksh transfer command with a required nonempty-file check')
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[2] / 'tests/diagnostics/fb-unlock.S'
    with tempfile.TemporaryDirectory(prefix='gen5w-fb-unlock-') as directory:
        binary = Path(directory) / 'unlock.bin'
        assembly(source, 'armv7-none-eabi', binary)
        relocations = subprocess.check_output(
            [str(LLVM / 'llvm-readobj'), '--relocations', str(binary.with_suffix('.o'))], text=True)
        if '.rel.text' in relocations or '.rela.text' in relocations:
            raise RuntimeError('unresolved diagnostic text relocations')
        code = binary.read_bytes()
    size = 84 + len(code)
    # ELF32 ARM EABI5; one writable, executable PT_LOAD, no interpreter.
    header = struct.pack('<16sHHIIIIIHHHHHH', b'\x7fELF\x01\x01\x01' + bytes(9),
                         2, 40, 1, 0x10054, 52, 0, 0x5000000, 52, 32, 1, 0, 0, 0)
    segment = struct.pack('<IIIIIIII', 1, 0, 0x10000, 0x10000, size, size, 7, 4096)
    elf = header + segment + code
    args.output.write_bytes(elf)
    if args.shell_command_output:
        # Stock Android has echo but no printf. An empty executable can otherwise
        # fall back to the shell and report success without issuing any syscall.
        target = '/data/local/tmp/gen5w-fb-unlock'
        escaped = ''.join('\\0%03o' % byte for byte in elf)
        command = (f'echo -ne {shlex.quote(escaped)} > {target} && '
                   f'test -s {target} && ls -l {target} && '
                   f'chmod 755 {target} && {target}')
        args.shell_command_output.write_text(command + '\n')
    print(f'{args.output}: {len(elf)} bytes, sha256 {hashlib.sha256(elf).hexdigest()}')


if __name__ == '__main__':
    main()
