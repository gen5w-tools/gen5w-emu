"""Native Windows QEMU build and relocatable DLL packaging helpers."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


def prepare_source(source):
    # Windows bundle is assembled explicitly; QEMU's Unix symlink tree needs admin/Developer Mode.
    meson = source / 'meson.build'
    old = "meson.add_postconf_script(find_program('scripts/symlink-install-tree.py'))"
    new = "if host_machine.system() != 'windows'\n  " + old + "\nendif"
    text = meson.read_text()
    if new not in text:
        if text.count(old) != 1:
            raise RuntimeError('Unexpected QEMU symlink bundle hook')
        text = text.replace(old, new)
    old = "depend_files: files('pc-bios/qemu-nsis.ico'),"
    new = "depend_files: files('pc-bios/qemu-nsis.ico', 'gen5w-windows.manifest'),"
    if new not in text:
        if text.count(old) != 1:
            raise RuntimeError('Unexpected QEMU Windows resource hook')
        text = text.replace(old, new)
    if text != meson.read_text():
        meson.write_text(text)
    sdl2 = source / 'ui/sdl2.c'
    text = sdl2.read_text()
    old = ("        /* The SDL renderer is only used by sdl2-2D, when OpenGL is disabled */\n"
           "        scon->real_renderer = SDL_CreateRenderer(scon->real_window, -1, 0);")
    new = ("        /* The SDL renderer is only used by sdl2-2D, when OpenGL is disabled */\n"
           "        scon->real_renderer = SDL_CreateRenderer(scon->real_window, -1,\n"
           "                                                 SDL_RENDERER_ACCELERATED);\n"
           "        if (!scon->real_renderer) {\n"
           "            scon->real_renderer = SDL_CreateRenderer(scon->real_window, -1, 0);\n"
           "        }")
    if new not in text:
        if text.count(old) != 1:
            raise RuntimeError('Unexpected QEMU SDL2 renderer hook')
        sdl2.write_text(text.replace(old, new))
    # QEMU uses narrow argv and Win32 file APIs: opt every executable into UTF-8,
    # without changing the user's system-wide ANSI code page.
    shutil.copyfile(Path(__file__).with_name('windows.manifest'), source / 'gen5w-windows.manifest')
    resource = source / 'version.rc'
    entry = '1 24 "gen5w-windows.manifest"'
    text = resource.read_text()
    if entry not in text:
        resource.write_text(text + '\n' + entry + '\n')


def configure_command(source, arguments):
    if sys.platform == 'win32':
        if os.environ.get('MSYSTEM') != 'CLANG64':
            raise RuntimeError('Build Windows QEMU through scripts/runtime/windows_build.py (MSYS2 CLANG64)')
        return ['bash', (source / 'configure').as_posix(), *arguments,
                '--enable-sdl', '--disable-gtk', '--disable-opengl']
    return [str(source / 'configure'), *arguments]


def executable_targets(platform=sys.platform):
    suffix = '.exe' if platform == 'win32' else ''
    return [name + suffix for name in ('qemu-system-aarch64', 'qemu-img', 'qemu-io')]


def meson_command(build):
    # MinGW Python uses bin/, CPython uses Scripts/; neither needs shell execution.
    for directory in ('bin', 'Scripts'):
        for name in ('python.exe', 'python'):
            python = build / 'pyvenv' / directory / name
            if python.is_file():
                return [str(python), '-m', 'mesonbuild.mesonmain']
    raise RuntimeError(f'QEMU Meson virtualenv is missing in {build}')


def package_runtime(root, output, prefix):
    """Copy transitive MinGW DLL imports, rejecting unresolved non-system imports."""
    output.mkdir(parents=True, exist_ok=True)
    build = root / 'build'
    for name in [*executable_targets('win32'), 'bootrom_r5.bin', 'bootstub-manifest.json']:
        shutil.copy2(build / name, output / name)
    shutil.copy2(root / 'build-manifest.json', output / 'build-manifest.json')
    available = {p.name.lower(): p for p in (prefix / 'bin').glob('*.dll')}
    system = Path(os.environ['SystemRoot']) / 'System32'
    system_dlls = {p.name.lower() for p in system.glob('*.dll')}
    pending = [output / name for name in executable_targets('win32')]
    copied = set()
    # MSYS2's SDL2 compatibility library loads SDL3 dynamically, outside the PE import table.
    if 'sdl3.dll' in available:
        shutil.copy2(available['sdl3.dll'], output / available['sdl3.dll'].name)
        copied.add('sdl3.dll')
        pending.append(output / available['sdl3.dll'].name)
    while pending:
        binary = pending.pop()
        imports = subprocess.check_output(
            [str(prefix / 'bin/llvm-objdump.exe'), '-p', str(binary)], text=True)
        for name in re.findall(r'DLL Name:\s*(\S+)', imports):
            key = name.lower()
            if key in copied:
                continue
            if key in available:
                destination = output / available[key].name
                shutil.copy2(available[key], destination)
                copied.add(key)
                pending.append(destination)
            elif key not in system_dlls and not key.startswith(('api-ms-win-', 'ext-ms-win-')):
                raise RuntimeError(f'Unresolved DLL {name} imported by {binary.name}')
    shutil.copytree(root / 'source/pc-bios/keymaps', output / 'keymaps', dirs_exist_ok=True)
    licenses = output / 'licenses'
    licenses.mkdir(exist_ok=True)
    for name in ('LICENSE', 'COPYING', 'COPYING.LIB'):
        shutil.copy2(root / 'source' / name, licenses / name)
    shutil.copytree(prefix / 'share/licenses', licenses / 'msys2', dirs_exist_ok=True)
