#!/usr/bin/env python3
"""Build native Windows QEMU using a private, portable MSYS2 CLANG64 installation.

Run with Windows Python: python scripts/runtime/windows_build.py
Everything downloaded or built stays under .build; no admin or global PATH edits.
Rust/rustup must already be installed (armv7r-none-eabi target for the boot ROM).
Use --setup-only to download dependencies and prepare QEMU without compiling.
For the Swift bridge or a redistributable GUI ZIP, see python -m scripts.runtime.windows_package --help.
"""
import argparse
import hashlib
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import urllib.request

REPO = Path(__file__).resolve().parents[2]
BASE = 'msys2-base-x86_64-20261216.sfx.exe'
BASE_SHA256 = 'a05733f07e50a41649316ed7d850f50ecaf1750b2a1bfba3fd31f9d9dfe41024'
PACKAGES = ('clang', 'llvm', 'lld', 'python', 'python-pip', 'meson',
            'ninja', 'pkgconf', 'glib2', 'pixman', 'dtc', 'libjpeg-turbo',
            'ffmpeg', 'usbredir', 'SDL2', 'zlib', 'vulkan-headers', 'glslang')


def build_windows_core(vcpkg, scratch):
    """Build the x64 Windows bridge using Package.swift's dynamic vcpkg configuration."""
    if vcpkg.name.lower() != 'x64-windows':
        raise RuntimeError(f'Expected the dynamic vcpkg x64-windows triplet, got {vcpkg}')
    for name in ('include/archive.h', 'include/openssl/sha.h', 'lib/archive.lib',
                 'lib/libcrypto.lib', 'bin/archive.dll'):
        if not (vcpkg / name).is_file():
            raise RuntimeError(f'Missing vcpkg input: {vcpkg / name}; install libarchive and openssl for x64-windows')
    swift = shutil.which('swift.exe')
    if not swift:
        raise RuntimeError('Swift 6.2 or newer must be on PATH')
    version = subprocess.check_output([swift, '--version'], text=True, encoding='utf-8')
    match = re.search(r'\bSwift version (\d+)\.(\d+)', version, re.IGNORECASE)
    if not match or tuple(map(int, match.groups())) < (6, 2):
        raise RuntimeError(f'Swift 6.2 or newer is required: {version.strip()}')
    env = {**os.environ, 'VCPKG_INSTALLED_DIR': str(vcpkg.parent)}
    # SwiftPM also checks out macOS pins containing symlinks. Do not require Developer Mode.
    index = int(env.get('GIT_CONFIG_COUNT', 0))
    env.update(GIT_CONFIG_COUNT=str(index + 1))
    env[f'GIT_CONFIG_KEY_{index}'] = 'core.symlinks'
    env[f'GIT_CONFIG_VALUE_{index}'] = 'false'
    command = [swift, 'build', '--package-path', 'supervisor', '--product', 'Gen5WWindowsCore',
               '--disable-automatic-resolution', '-c', 'release', '--scratch-path', str(scratch)]
    subprocess.run(command, cwd=REPO, env=env, check=True)
    binary_dir = subprocess.check_output([*command, '--show-bin-path'], cwd=REPO, env=env,
                                         text=True, encoding='utf-8').strip()
    return Path(binary_dir) / 'Gen5WWindowsCore.exe'


def main():
    from windows import package_runtime
    from windows_image_tools import install_tools

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--jobs', type=int, default=4)
    parser.add_argument('--setup-only', action='store_true')
    args = parser.parse_args()
    if sys.platform != 'win32':
        parser.error('This helper requires native Windows Python')
    if args.jobs < 1:
        parser.error('--jobs must be positive')
    work = REPO / '.build'
    work.mkdir(exist_ok=True)
    install_tools(work / 'windows-runtime')
    msys = work / 'msys64'
    bash = msys / 'usr/bin/bash.exe'
    if not bash.exists():
        archive = work / BASE
        if not archive.exists():
            temporary = archive.with_suffix('.download')
            try:
                urllib.request.urlretrieve('https://repo.msys2.org/distrib/x86_64/' + BASE, temporary)
                temporary.rename(archive)
            finally:
                temporary.unlink(missing_ok=True)
        with archive.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != BASE_SHA256:
                raise RuntimeError(f'MSYS2 archive checksum mismatch: {archive}')
        subprocess.run([str(archive), '-y', '-o' + str(work)], check=True)
    env = os.environ.copy()
    env.update(MSYSTEM='CLANG64', CHERE_INVOKING='1', MSYS2_PATH_TYPE='inherit')
    # The login shell prepends CLANG64 and MSYS tools only for its child processes.
    def shell(command):
        subprocess.run([str(bash), '-lc', command], env=env, cwd=REPO, check=True)
    marker = msys / '.gen5w-dependencies'
    if not marker.exists() or marker.read_text() != '\n'.join(PACKAGES):
        shell('true')  # First login initializes pacman keys and the private home.
        shell('pacman -Syu --noconfirm')
        shell('pacman -Syu --noconfirm')  # MSYS runtime upgrades require a fresh shell.
        shell('pacman -S --needed --noconfirm make diffutils ' + ' '.join(
            'mingw-w64-clang-x86_64-' + package for package in PACKAGES))
        marker.write_text('\n'.join(PACKAGES))
    root = work / 'qemu-windows'
    if not (root / 'pin.json').exists():
        subprocess.run([sys.executable, str(REPO / 'scripts/runtime/prepare.py'), str(root)], check=True)
    # QEMU 10.1's file:// wheel URL is invalid on Windows. Keep its pinned wheel off MSYS2's managed site-packages.
    wheel = root / 'source/python/wheels/pycotap-1.3.1-py3-none-any.whl'
    python_packages = msys / 'gen5w-python'
    shell(shlex.join(['python', '-m', 'pip', '--isolated', 'install', '--no-index', '--no-deps',
                      '--upgrade', '--target', python_packages.as_posix(), wheel.as_posix()]))
    if args.setup_only:
        print(f'Prepared {root}; CLANG64 toolchain: {msys / "clang64"}')
        return
    if not shutil.which('rustup'):
        raise RuntimeError('Install Rust/rustup, then rerun this command')
    subprocess.run(['rustup', 'target', 'add', 'armv7r-none-eabi'], check=True)
    # QEMU's configure-time venv inherits this path and finds the pinned distribution there.
    env['PYTHONPATH'] = str(python_packages)
    command = ['python', (REPO / 'scripts/runtime/build.py').as_posix(), root.as_posix(),
               '--cc=clang', '--cxx=clang++', '--jobs', str(args.jobs), '--no-vnc']
    shell(shlex.join(command))
    package_runtime(root, work / 'windows-runtime', msys / 'clang64')
    print(f'Native SDL2 runtime: {work / "windows-runtime"}')


if __name__ == '__main__':
    main()
