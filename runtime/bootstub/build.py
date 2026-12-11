#!/usr/bin/env python3
"""Build the independent Rust R5 boot stub as a padded 128 KiB raw ROM."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from toolchain import llvm_tool, rust_tool

ROOT = Path(__file__).resolve().parent
IMAGE_SIZE = 128 * 1024


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='destination raw bootrom_r5.bin')
    parser.add_argument('--target-dir', type=Path,
                        default=ROOT / 'target', help='Cargo intermediate directory')
    parser.add_argument('--manifest', type=Path, help='optional build receipt JSON')
    args = parser.parse_args()
    output = args.output.resolve()
    target_dir = args.target_dir.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    target_dir.mkdir(parents=True, exist_ok=True)
    cargo = rust_tool('cargo')
    rustc = rust_tool('rustc')
    subprocess.run([cargo, 'build', '--locked', '--release',
                    '--manifest-path', str(ROOT / 'Cargo.toml'),
                    '--target-dir', str(target_dir)], cwd=ROOT, check=True)
    elf = target_dir / 'armv7r-none-eabi/release/gen5w-r5-bootstub'
    raw = output.with_suffix('.unpadded.bin')
    subprocess.run([llvm_tool('llvm-objcopy'), '-O', 'binary',
                    '--only-section=.text', str(elf), str(raw)], check=True)
    code = raw.read_bytes()
    raw.unlink()
    if not code or len(code) > IMAGE_SIZE:
        raise RuntimeError(f'boot stub is {len(code)} bytes; limit is {IMAGE_SIZE}')
    code += bytes((-len(code)) % 4)
    image = code.ljust(IMAGE_SIZE, b'\0')
    output.write_bytes(image)
    receipt = {
        'schema_version': 1,
        'name': 'gen5w-r5-bootstub',
        'license': 'GPL-2.0-or-later',
        'scope': 'non-secure zero-key-sealed BL1 from eMMC boot0',
        'target': 'armv7r-none-eabi',
        'code_bytes': len(code),
        'image_bytes': len(image),
        'sha256': hashlib.sha256(image).hexdigest(),
        'cargo': subprocess.check_output([cargo, '--version'], text=True, cwd=ROOT).strip(),
        'rustc': subprocess.check_output([rustc, '--version'], text=True, cwd=ROOT).strip(),
    }
    if args.manifest:
        args.manifest.resolve().write_text(json.dumps(receipt, indent=2) + '\n')
    print(json.dumps(receipt, indent=2))


if __name__ == '__main__':
    main()
