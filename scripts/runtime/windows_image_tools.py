#!/usr/bin/env python3
"""Install private native Windows ext4 tools, independently of the QEMU build.

Hashes and package paths are pinned from the Cygwin x86_64 setup.xz index at
https://mirrors.kernel.org/sourceware/cygwin/x86_64/setup.xz (2026-12-26).
Only named regular files are copied; archive paths never become output paths.
"""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

REPO = Path(__file__).resolve().parents[2]
MIRROR = 'https://mirrors.kernel.org/sourceware/cygwin/'
PACKAGES = (
    ('x86_64/release/cygwin/cygwin-3.6.12-1-x86_64.tar.xz', 1621132,
     'c2ceaed3f6fb6c52c30c3fc06fe0ace4b5d9c452dc0a20fd31ffbeb46fd3f98cdea82136ff2feb6d889cb56731336808925f93b85bd9315f5fd544848a2bc582',
     ('usr/bin/cygwin1.dll',)),
    ('x86_64/release/e2fsprogs/e2fsprogs-1.44.5-1.tar.xz', 783804,
     '32730dee0384e1dd8557982133c98e896ceda8e445e0a794413cda32349ac429997dbc7a338d34480b22bafe624a83454fb8d22fbb3b90c771eb95ed345814e1',
     ('etc/mke2fs.conf', 'usr/sbin/debugfs.exe', 'usr/sbin/dumpe2fs.exe', 'usr/sbin/mke2fs.exe')),
    ('x86_64/release/util-linux/libblkid1/libblkid1-2.40.2-2.tar.xz', 120936,
     'd931c47cce5a7caf18799a16ed526e0f0d0f82c0f6d0af952420d50d88f1e0f0ea9d6c07be72f9d0baa06a3299b2db8c3bd3c43d13d94400edc816e7c00da148',
     ('usr/bin/cygblkid-1.dll',)),
    ('x86_64/release/e2fsprogs/libcom_err2/libcom_err2-1.44.5-1.tar.xz', 4132,
     '3344fbc09364d789e92a81af5ba1e830dd47cef3392a1ee389a2fd49a9cc56a63afc78bebefb92c025d8222e6e454c114d572f0f395e5e20ede2b2266b0fe709',
     ('usr/bin/cygcom_err-2.dll',)),
    ('x86_64/release/e2fsprogs/libe2p2/libe2p2-1.44.5-1.tar.xz', 10024,
     '9d56cd56ffc2488806588bce243761ce5a8719492ee974b6140a09253024a3e35242b398b92c80e873799ed7b909a14bb8d0f410879d83ab457d6db5dbb14430',
     ('usr/bin/cyge2p-2.dll',)),
    ('x86_64/release/e2fsprogs/libext2fs2/libext2fs2-1.44.5-1.tar.xz', 126164,
     '55e1ccb30354f84ac88762db54efc4d4d8d7475062935214795a26a48b7a72e897d4a870ff72c82ae3a7cd6924ff903ec52773f0b004d490a759b2cb2d7907ce',
     ('usr/bin/cygext2fs-2.dll',)),
    ('x86_64/release/gcc/libgcc1/libgcc1-14.4.0-1-x86_64.tar.zst', 59166,
     '5ac8a56e5eee285efcd6dbd05a473e795e181021d7194b8a98dfe2fa201a71f0abe2908e0b4c81490eb5ef472efaeac8e56a61a5f289eee4ad6e90e52a844ff8',
     ('usr/bin/cyggcc_s-seh-1.dll',)),
    ('x86_64/release/libiconv/libiconv2/libiconv2-1.19-2-x86_64.tar.xz', 555664,
     'a1b23e24e0a495e7163923bcf40a4b933403e0826cfc0d9bde785bc92c909b8c4fb94b1e6b2c0242f4328a723855e72ff3baab9f557ef855b7fe7a7d901b0943',
     ('usr/bin/cygiconv-2.dll',)),
    ('x86_64/release/gettext/libintl8/libintl8-0.26-2-x86_64.tar.xz', 61224,
     '0c3fd1d1ff836e2b0dbfb4e7396c3b0edc55d3c09fb053c8a512340b197ebb5e751a146e40c42caee96df2ea097a4755dc2cf2aebbab9a688dcd7767b5bb62e5',
     ('usr/bin/cygintl-8.dll',)),
    ('x86_64/release/e2fsprogs/libss2/libss2-1.44.5-1.tar.xz', 8132,
     'a434560c0b52e5a13ee035346a6d3217d8d39026abe9f4f3cfafed7a16daef33c1322a18bbd99fcfd89fd702812e3463fafa521e78617f478600846a46c5ca9e',
     ('usr/bin/cygss-2.dll',)),
    ('x86_64/release/util-linux/libuuid1/libuuid1-2.40.2-2.tar.xz', 12532,
     '3ba0c5d5a401c88796077e9f45164532408882f2f5d9f0ab99b2fdf6eb915917250124cde3653a7c53b648866e091aa3baf3304d0b243337f0d4e254a7631f55',
     ('usr/bin/cyguuid-1.dll',)),
)


def extract_selected(archive: Path, selected: tuple[str, ...], destination: Path) -> None:
    # Windows' inbox bsdtar handles the one zstd package on Python 3.13.
    if archive.suffix == '.zst':
        tar = Path(os.environ['SystemRoot']) / 'System32/tar.exe'
        for name in selected:
            listing = subprocess.check_output([str(tar), '-tvf', str(archive), name], text=True)
            lines = listing.splitlines()
            if len(lines) != 1 or not lines[0].startswith('-'):
                raise RuntimeError(f'Package entry is not a unique regular file: {name}')
            with (destination / 'bin' / Path(name).name).open('xb') as output:
                subprocess.run([str(tar), '-xOf', str(archive), name], stdout=output, check=True)
        return
    with tarfile.open(archive, 'r:xz') as package:
        remaining = set(selected)
        for entry in package:
            if entry.name not in selected:
                continue
            if entry.name not in remaining or not entry.isfile():
                raise RuntimeError(f'Package entry is not a unique regular file: {entry.name}')
            remaining.remove(entry.name)
            folder = 'etc' if entry.name == 'etc/mke2fs.conf' else 'bin'
            with package.extractfile(entry) as source, (destination / folder / Path(entry.name).name).open('xb') as output:
                shutil.copyfileobj(source, output, 1024 * 1024)
        if remaining:
            raise RuntimeError(f'Missing package entries: {sorted(remaining)}')


def install_tools(runtime_dir: Path) -> None:
    if sys.platform != 'win32':
        raise RuntimeError('This helper requires native Windows Python')
    runtime_dir = runtime_dir.resolve()
    target = runtime_dir / 'ext4'
    if target.exists():
        for _, _, _, selected in PACKAGES:
            for name in selected:
                folder = 'etc' if name == 'etc/mke2fs.conf' else 'bin'
                if not (target / folder / Path(name).name).is_file():
                    raise RuntimeError(f'Incomplete image tools in {target}; remove that directory and rerun setup')
        print(f'Windows image tools already installed: {target}')
        return
    runtime_dir.mkdir(parents=True, exist_ok=True)
    cache = REPO / '.build/cygwin-packages'
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.ext4-', dir=runtime_dir) as temporary:
        stage = Path(temporary) / 'ext4'
        (stage / 'bin').mkdir(parents=True)
        (stage / 'etc').mkdir()
        for path, size, digest, selected in PACKAGES:
            archive = cache / Path(path).name
            if not archive.exists():
                with urllib.request.urlopen(MIRROR + path, timeout=60) as response, archive.open('xb') as output:
                    try:
                        shutil.copyfileobj(response, output, 1024 * 1024)
                    except BaseException:
                        output.close()
                        archive.unlink(missing_ok=True)
                        raise
            with archive.open('rb') as stream:
                valid = archive.stat().st_size == size and hashlib.file_digest(stream, 'sha512').hexdigest() == digest
            if not valid:
                raise RuntimeError(f'Cygwin package SHA512/size mismatch; remove and retry: {archive}')
            extract_selected(archive, selected, stage)
        # Windows rename fails rather than overwriting a concurrently installed directory.
        stage.rename(target)
    print(f'Installed Windows image tools: {target}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dir', type=Path, default=REPO / '.build/windows-runtime')
    args = parser.parse_args()
    install_tools(args.runtime_dir)


if __name__ == '__main__':
    main()
