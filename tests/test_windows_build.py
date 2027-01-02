"""Native build command and transitive runtime packaging regressions."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import subprocess
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

SPEC = importlib.util.spec_from_file_location(
    'windows_build_helpers', Path(__file__).resolve().parents[1] / 'scripts/runtime/windows.py')
windows = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(windows)


class WindowsBuildTests(unittest.TestCase):
    def test_native_configure_uses_shell_and_sdl_without_opengl(self):
        with patch.object(windows.sys, 'platform', 'win32'), patch.dict(os.environ, MSYSTEM='CLANG64'):
            command = windows.configure_command(Path('source with spaces'), ['--enable-tcg'])
        self.assertEqual(command[:3], ['bash', 'source with spaces/configure', '--enable-tcg'])
        self.assertIn('--enable-sdl', command)
        self.assertIn('--disable-opengl', command)
        self.assertEqual(windows.executable_targets('win32'),
                         ['qemu-system-aarch64.exe', 'qemu-img.exe', 'qemu-io.exe'])

    def test_non_windows_command_and_targets_are_unchanged(self):
        with patch.object(windows.sys, 'platform', 'linux'):
            self.assertEqual(windows.configure_command(Path('source'), ['--enable-tcg']),
                             [str(Path('source/configure')), '--enable-tcg'])
        self.assertEqual(windows.executable_targets('darwin'),
                         ['qemu-system-aarch64', 'qemu-img', 'qemu-io'])

    def test_rejects_wrong_windows_toolchain(self):
        with patch.object(windows.sys, 'platform', 'win32'), patch.dict(os.environ, MSYSTEM='MSYS'):
            with self.assertRaisesRegex(RuntimeError, 'CLANG64'):
                windows.configure_command(Path('source'), [])

    def test_windows_source_preparation_does_not_require_symlink_privileges(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            meson = source / 'meson.build'
            meson.write_text("meson.add_postconf_script(find_program('scripts/symlink-install-tree.py'))\n"
                             "depend_files: files('pc-bios/qemu-nsis.ico'),\n")
            (source / 'version.rc').write_text('#include <winver.h>\n')
            (source / 'ui').mkdir()
            sdl2 = source / 'ui/sdl2.c'
            sdl2.write_text(
                "        /* The SDL renderer is only used by sdl2-2D, when OpenGL is disabled */\n"
                "        scon->real_renderer = SDL_CreateRenderer(scon->real_window, -1, 0);\n")
            windows.prepare_source(source)
            prepared = meson.read_text()
            self.assertIn("if host_machine.system() != 'windows'", prepared)
            windows.prepare_source(source)
            self.assertEqual(meson.read_text(), prepared)
            self.assertIn("depend_files: files('pc-bios/qemu-nsis.ico', 'gen5w-windows.manifest')",
                          prepared)
            self.assertEqual((source / 'version.rc').read_text().count(
                '1 24 "gen5w-windows.manifest"'), 1)
            manifest = ET.parse(source / 'gen5w-windows.manifest')
            code_page = '{http://schemas.microsoft.com/SMI/2019/WindowsSettings}activeCodePage'
            self.assertEqual(manifest.findtext(f'.//{code_page}'), 'UTF-8')
            patched = sdl2.read_text()
            self.assertEqual(patched.count(
                "        scon->real_renderer = SDL_CreateRenderer(scon->real_window, -1,\n"
                "                                                 SDL_RENDERER_ACCELERATED);"), 1)
            self.assertEqual(patched.count(
                'scon->real_renderer = SDL_CreateRenderer(scon->real_window, -1, 0);'), 1)
            self.assertIn('if (!scon->real_renderer)', patched)

    @unittest.skipUnless(os.name == 'nt', 'Native Windows executable regression')
    def test_native_image_tools_preserve_unicode_filename(self):
        runtime = Path(__file__).resolve().parents[1] / '.build/windows-runtime'
        if not (runtime / 'qemu-img.exe').is_file():
            self.skipTest('Build the native Windows runtime first')
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / 'synthetic, Kia 한글.qcow2'
            def run(tool, *arguments):
                return subprocess.check_output([str(runtime / tool), *map(str, arguments)],
                                               text=True, encoding='utf-8', timeout=10)
            run('qemu-img.exe', 'create', '-f', 'qcow2', image, '1M')
            self.assertTrue(image.is_file())
            info = json.loads(run('qemu-img.exe', 'info', '--output=json', image))
            self.assertEqual(Path(info['filename']), image)
            run('qemu-io.exe', '-f', 'qcow2', '-c', 'write -P 0x5a 0 512', image)
            run('qemu-io.exe', '-r', '-f', 'qcow2', '-c', 'read -P 0x5a 0 512', image)

    @unittest.skipUnless(os.name == 'nt', 'Native Windows executable regression')
    def test_native_swift_core_uses_the_staged_qemu_without_toolchain_path(self):
        runtime = Path(__file__).resolve().parents[1] / '.build/windows-runtime'
        bridge = runtime / 'Gen5WWindowsCore.exe'
        if not bridge.is_file():
            self.skipTest('Stage the native Windows Swift core first')
        with tempfile.TemporaryDirectory() as temporary:
            vm = Path(temporary)
            request = {'operation': 'qemuArguments', 'runtimeDirectory': str(runtime),
                       'otp': str(vm / 'otp.bin'), 'overlay': str(vm / 'emmc.qcow2'), 'logs': str(vm)}
            env = {**os.environ, 'PATH': str(Path(os.environ['SystemRoot']) / 'System32')}
            output = subprocess.check_output([str(bridge)], input=json.dumps(request), env=env,
                                             text=True, encoding='utf-8', timeout=10)
        event = json.loads(output)
        self.assertEqual(event['type'], 'result')
        self.assertEqual(Path(event['result']['argv'][0]), runtime / 'qemu-system-aarch64.exe')

    def test_meson_uses_native_virtualenv_python(self):
        for directory in ('bin', 'Scripts'):
            with self.subTest(directory=directory), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                python = root / 'pyvenv' / directory / 'python.exe'
                python.parent.mkdir(parents=True)
                python.touch()
                self.assertEqual(windows.meson_command(root),
                                 [str(python), '-m', 'mesonbuild.mesonmain'])

    def test_packages_transitive_dlls_and_rejects_missing_import(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prefix, output, system = root / 'clang64', root / 'bundle', root / 'Windows'
            for directory in ('build', 'source/pc-bios/keymaps', 'clang64/bin',
                              'clang64/share/licenses', 'Windows/System32'):
                (root / directory).mkdir(parents=True)
            for name in [*windows.executable_targets('win32'), 'bootrom_r5.bin', 'bootstub-manifest.json']:
                (root / 'build' / name).write_bytes(b'artifact')
            for name in ('LICENSE', 'COPYING', 'COPYING.LIB'):
                (root / 'source' / name).write_text('license')
            (root / 'build-manifest.json').write_text('{}')
            (prefix / 'bin/A.dll').write_bytes(b'a')
            (prefix / 'bin/B.dll').write_bytes(b'b')
            (prefix / 'bin/SDL3.dll').write_bytes(b'sdl3')
            (system / 'System32/KERNEL32.dll').touch()
            imports = {'qemu-system-aarch64.exe': 'DLL Name: a.dll\nDLL Name: KERNEL32.dll',
                       'A.dll': 'DLL Name: B.dll', 'B.dll': 'DLL Name: A.dll'}
            def inspect(command, **kwargs):
                return imports.get(Path(command[-1]).name, '')
            with patch.dict(os.environ, SystemRoot=str(system)), patch.object(
                    windows.subprocess, 'check_output', side_effect=inspect):
                windows.package_runtime(root, output, prefix)
                self.assertEqual((output / 'A.dll').read_bytes(), b'a')
                self.assertEqual((output / 'B.dll').read_bytes(), b'b')
                self.assertEqual((output / 'SDL3.dll').read_bytes(), b'sdl3')
                self.assertFalse((output / 'KERNEL32.dll').exists())
                imports['B.dll'] = 'DLL Name: missing.dll'
                with self.assertRaisesRegex(RuntimeError, 'Unresolved DLL missing.dll'):
                    windows.package_runtime(root, output, prefix)


if __name__ == '__main__':
    unittest.main()
