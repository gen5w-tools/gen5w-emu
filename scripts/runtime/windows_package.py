r"""Stage the Windows Swift bridge for development or build a portable x64 GUI ZIP.

Run in x64 Developer PowerShell with Swift 6.2+, Git, vcpkg, Visual Studio 2022
C++ Build Tools and a Windows SDK. Use x64 CPython 3.11+ with Tcl/Tk.
Recipients do not need Python, Swift, vcpkg or other build tools.

    python -m pip install pefile 'pyinstaller>=6'
    & "$env:VCPKG_ROOT\vcpkg.exe" install --triplet x64-windows libarchive openssl
    python scripts/runtime/windows_build.py --jobs 4
    $native = @(
        '--vcpkg-triplet', "$env:VCPKG_ROOT\installed\x64-windows"
        '--swift-runtime-dir', "$env:SystemDrive\Library\Swift\bin"
        '--vc-runtime-dir', "$env:VCToolsRedistDir\x64\Microsoft.VC143.CRT"
    )
    python -m scripts.runtime.windows_package @native --stage-core
    python -m supervisor.windows.gui
    python -m scripts.runtime.windows_package @native --output dist\Gen5W-windows-x64.zip

Use the actual x64 Swift runtime DLL directory if installed elsewhere.
PyInstaller is needed only for the ZIP. The stage-core command adds
Gen5WWindowsCore.exe and its DLLs to the existing .build/windows-runtime. The
QEMU build also requires its documented Rust/rustup and download prerequisites.
Extract the entire ZIP and run Gen5W/Gen5W.exe. Supply firmware separately.
Review third-party notices and corresponding-source obligations before publishing.
"""
import argparse
from filecmp import cmp
from functools import lru_cache
from importlib.util import find_spec
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile

from .windows import executable_targets
from .windows_build import REPO, build_windows_core
from .windows_image_tools import PACKAGES


QEMU = executable_targets('win32')
EXT4 = tuple(Path('ext4', 'etc' if name == 'etc/mke2fs.conf' else 'bin', Path(name).name)
             for _, _, _, files in PACKAGES for name in files)
QEMU_NOTICES = tuple(Path('licenses', name) for name in ('LICENSE', 'COPYING', 'COPYING.LIB'))
MSYS2_NOTICE_NAMES = {
    'license', 'license.txt', 'license.md', 'license-apache', 'license-mit',
    'copying', 'copying.lib', 'copying.txt', 'copying.md', 'copying.runtime', 'copying.0bsd',
    'copying.gplv2', 'copying.gplv3', 'copying.lgplv2.1', 'copying.lgplv3',
    'copyright', 'copyright.txt', 'copyright.md', 'notice', 'notice.txt', 'notice.md', 'patents',
}
PE_IMPORT_NAME = re.compile(r'[a-z0-9_.+-]+\.(?:dll|drv)')


def require_file(path):
    info = path.lstat() if path.exists() else None
    if (info is None or not stat.S_ISREG(info.st_mode) or not info.st_size
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise RuntimeError(f'Missing or invalid package input: {path}')
    return info


def plain_directory(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return (stat.S_ISDIR(info.st_mode)
            and not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def msys2_notices(source):
    licenses = source / 'licenses'
    msys2 = licenses / 'msys2'
    if plain_directory(licenses) and plain_directory(msys2):
        for package in msys2.iterdir():
            if plain_directory(package):
                for notice in package.iterdir():
                    if notice.name.lower() in MSYS2_NOTICE_NAMES:
                        yield notice.relative_to(source)


def dll_index(*directories):
    indexed = {}
    for directory in directories:
        for path in directory.iterdir():
            if path.suffix.lower() != '.dll':
                continue
            key = path.name.lower()
            first = indexed.setdefault(key, path)
            if first != path and not cmp(first, path, shallow=False):
                raise RuntimeError(f'Conflicting DLL {key}: {first} and {path}')
    return indexed


def dll_closure(roots, available, imports, is_system):
    pending = list(roots)
    resolved = {}
    while pending:
        binary = pending.pop()
        require_file(binary)
        for name in imports(binary):
            key = name.lower()
            if not PE_IMPORT_NAME.fullmatch(key):
                raise RuntimeError(f'Invalid PE import {name!r} in {binary.name}')
            if key in resolved or key.startswith(('api-ms-win-', 'ext-ms-win-')):
                continue
            if key in available:
                resolved[key] = available[key]
                pending.append(available[key])
            elif not is_system(key):
                raise RuntimeError(f'Unresolved DLL {key} imported by {binary.name}')
    return resolved


def copy_dlls(dlls, destination):
    existing = dll_index(destination)
    for key, source in dlls.items():
        current = existing.get(key)
        if current is not None and current != source and not cmp(current, source, shallow=False):
            raise RuntimeError(f'Conflicting DLL {key}: {current} and {source}')
    for key, source in dlls.items():
        if key not in existing:
            shutil.copyfile(source, destination / source.name)


def stage_core(bridge, destination, swift_dirs, vcpkg_bin, vc, imports, is_system):
    available = vc | dll_index(*swift_dirs, vcpkg_bin)
    target = destination / 'Gen5WWindowsCore.exe'
    if os.path.lexists(target):
        require_file(target)
    copy_dlls(dll_closure([bridge], available, imports, is_system), destination)
    shutil.copyfile(bridge, target)
    return target


def stage_runtime(source, destination, bridge, swift_dirs, vcpkg_bin, vc_dirs, imports, is_system):
    boot = Path('bootrom_r5.bin')
    if require_file(source / boot).st_size != 131072:
        raise RuntimeError(f'Invalid boot stub size: {source / boot}')
    require_file(bridge)
    inputs = (*QEMU, boot, *EXT4, *QEMU_NOTICES, *msys2_notices(source))
    for name in inputs:
        require_file(source / name)
    destination.mkdir(parents=True)
    for name in inputs:
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, target)

    vc = dll_index(*vc_dirs)
    qemu = vc | dll_index(source)
    roots = [source / name for name in QEMU]
    # The MSYS2 SDL2 compatibility library can load SDL3 outside the PE import table.
    sdl3 = qemu.get('sdl3.dll')
    if sdl3:
        roots.append(sdl3)
    qemu_dlls = dll_closure(roots, qemu, imports, is_system)
    if sdl3:
        qemu_dlls['sdl3.dll'] = sdl3
    else:
        sdl2 = qemu_dlls.get('sdl2.dll')
        if sdl2 and re.search(br'SDL3\.dll\x00', sdl2.read_bytes(), re.IGNORECASE):
            raise RuntimeError(f'Unresolved DLL sdl3.dll loaded by {sdl2.name}')
    copy_dlls(qemu_dlls, destination)

    stage_core(bridge, destination, swift_dirs, vcpkg_bin, vc, imports, is_system)

    ext4 = [source / name for name in EXT4 if name.suffix in ('.exe', '.dll')]
    ext4_dlls = vc | {path.name.lower(): path for path in ext4 if path.suffix == '.dll'}
    copy_dlls(dll_closure(ext4, ext4_dlls, imports, is_system), destination / 'ext4/bin')


def write_release(app, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    stream = output.open('xb')
    try:
        with stream, ZipFile(stream, 'w', ZIP_DEFLATED) as archive:
            for path in sorted(app.rglob('*')):
                info = path.lstat()
                if (stat.S_ISLNK(info.st_mode)
                        or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    raise RuntimeError(f'Unexpected link in release staging: {path}')
                if stat.S_ISREG(info.st_mode):
                    archive.write(path, Path('Gen5W') / path.relative_to(app))
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def pe_imports(path):
    import pefile

    try:
        with pefile.PE(str(path), fast_load=True) as pe:
            if pe.FILE_HEADER.Machine != pefile.MACHINE_TYPE['IMAGE_FILE_MACHINE_AMD64']:
                raise RuntimeError(f'Expected an x64 Windows binary: {path}')
            tables = ('DIRECTORY_ENTRY_IMPORT', 'DIRECTORY_ENTRY_DELAY_IMPORT')
            pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY['IMAGE_' + name] for name in tables])
            return [item.dll.decode('ascii') for table in tables for item in getattr(pe, table, ())]
    except (pefile.PEFormatError, UnicodeError) as exc:
        raise RuntimeError(f'Cannot read PE imports from {path}: {exc}') from exc


def system_dll_reader(system32):
    import pefile

    @lru_cache(maxsize=None)
    def is_system(name):
        name = name.lower()
        if not PE_IMPORT_NAME.fullmatch(name) or not plain_directory(system32):
            return False
        path = system32 / name
        try:
            require_file(path)
        except RuntimeError:
            return False
        # System32 can also contain software installed by the build machine, notably VC redists.
        try:
            with pefile.PE(str(path), fast_load=True) as pe:
                pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY['IMAGE_DIRECTORY_ENTRY_RESOURCE']])
                for group in getattr(pe, 'FileInfo', None) or ():
                    for entry in group:
                        for table in getattr(entry, 'StringTable', ()):
                            product = table.entries.get(b'ProductName', b'').lower()
                            if table.entries.get(b'CompanyName') != b'Microsoft Corporation':
                                continue
                            if b'windows' in product and b'operating system' in product:
                                return True
                            # The Windows Property System reports Windows Search, not Windows OS.
                            if (name == 'propsys.dll' and product == b'windows\xc2\xae search'
                                    and table.entries.get(b'OriginalFilename', b'').lower() == b'propsys.dll'):
                                return True
        except pefile.PEFormatError:
            pass
        return False

    return is_system


def freeze_gui(work, vc_dir, is_system):
    env = os.environ.copy()
    env['PYINSTALLER_CONFIG_DIR'] = str(work / 'pyinstaller-cache')
    subprocess.run([sys.executable, '-m', 'PyInstaller', '--noconfirm', '--onedir', '--windowed',
                    '--name', 'Gen5W', '--paths', str(REPO), '--contents-directory', '_internal',
                    '--distpath', str(work / 'dist'), '--workpath', str(work / 'freeze'),
                    '--specpath', str(work), str(REPO / 'supervisor/windows/gui.py')],
                   cwd=work, env=env, check=True)
    app = work / 'dist/Gen5W'
    internal = app / '_internal'
    python_dll = f'python{sys.version_info.major}{sys.version_info.minor}.dll'
    for name in (python_dll, '_tkinter.pyd', '_tcl_data/init.tcl', '_tk_data/tk.tcl'):
        require_file(internal / name)
    vc = dll_index(vc_dir)
    imports = lru_cache(maxsize=None)(pe_imports)
    copy_dlls(dll_closure([app / 'Gen5W.exe'], vc, imports, is_system), app)
    # PyInstaller collects extension-specific DLLs. Resolve any omitted VC runtime imports
    # without permitting unresolved dependencies to fall back to the build host's PATH.
    internal_dlls = dll_index(internal)
    needed_vc = {}
    for binary in internal.rglob('*'):
        if binary.suffix.lower() not in ('.dll', '.pyd'):
            continue
        local = dll_index(binary.parent) if binary.parent != internal else internal_dlls
        dependencies = dll_closure([binary], vc | internal_dlls | local, imports, is_system)
        needed_vc.update((key, path) for key, path in dependencies.items() if path.parent == vc_dir)
    copy_dlls(needed_vc, internal)
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--runtime-dir', type=Path, default=REPO / '.build/windows-runtime',
                        help='directory produced by windows_build.py')
    parser.add_argument('--vcpkg-triplet', type=Path, required=True,
                        help='vcpkg installed/x64-windows directory')
    parser.add_argument('--swift-runtime-dir', type=Path, action='append', required=True,
                        help='matching x64 Swift runtime DLL directory (repeatable)')
    parser.add_argument('--vc-runtime-dir', type=Path, required=True,
                        help='redistributable x64 Microsoft.VC143.CRT directory from Visual Studio')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--stage-core', action='store_true', help='build and stage the Swift bridge in --runtime-dir')
    mode.add_argument('--output', type=Path, help='new ZIP path; existing files are never replaced')
    args = parser.parse_args()
    if sys.platform != 'win32' or sysconfig.get_platform() != 'win-amd64' or sys.version_info < (3, 11):
        parser.error('Requires native x64 Windows CPython 3.11 or newer')
    if find_spec('pefile') is None:
        parser.error('Install pefile in the build Python environment')
    if args.output is not None:
        if args.output.suffix.lower() != '.zip':
            parser.error('--output must end in .zip')
        # Do not resolve the final component: an existing symlink is also an occupied output path.
        output = args.output.absolute()
        if os.path.lexists(output):
            parser.error(f'Output already exists: {output}')
        if any(find_spec(name) is None for name in ('PyInstaller', '_tkinter')):
            parser.error('Install x64 Python with Tcl/Tk and PyInstaller 6+')

    try:
        runtime = args.runtime_dir.resolve(strict=True)
        vcpkg = args.vcpkg_triplet.resolve(strict=True)
        swift_dirs = tuple(path.resolve(strict=True) for path in args.swift_runtime_dir)
        vc_dir = args.vc_runtime_dir.resolve(strict=True)
        if not any('swiftcore.dll' in dll_index(path) for path in swift_dirs):
            raise RuntimeError('swiftCore.dll not found in the supplied Swift runtime directories')
        require_file(vc_dir / 'vcruntime140.dll')
        is_system = system_dll_reader(Path(os.environ['SystemRoot']) / 'System32')
        vcpkg_bin = vcpkg / 'bin'
        if args.stage_core:
            for name in QEMU:
                require_file(runtime / name)
            bridge = build_windows_core(vcpkg, REPO / '.build/swift-windows')
            print(stage_core(bridge, runtime, swift_dirs, vcpkg_bin, dll_index(vc_dir), pe_imports, is_system))
            return
        with tempfile.TemporaryDirectory(prefix='gen5w-release-') as temporary:
            work = Path(temporary)
            bridge = build_windows_core(vcpkg, work / 'swift-build')
            app = freeze_gui(work, vc_dir, is_system)
            stage_runtime(runtime, app / 'runtime', bridge, swift_dirs, vcpkg_bin, (vc_dir,), pe_imports, is_system)
            shutil.copyfile(REPO / 'runtime/bootstub/COPYING', app / 'runtime/licenses/bootstub-COPYING')
            for notice in (vcpkg / 'share').glob('*/copyright'):
                require_file(notice)
                target = app / 'runtime/licenses/vcpkg' / notice.parent.name / notice.name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(notice, target)
            write_release(app, output)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f'Windows packaging failed: {exc}\n')
    print(output)


if __name__ == '__main__':
    main()
