"""Behavioral tests of the release payload without a Windows SDK or firmware."""
from contextlib import nullcontext
from importlib.util import find_spec
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from scripts.runtime.windows_package import stage_core, stage_runtime, system_dll_reader, write_release


class WindowsPackageTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.source = self.root / 'developer-runtime'
        self.destination = self.root / 'Gen5W/runtime'
        self.swift = self.root / 'swift'
        self.swift_support = self.root / 'swift-support'
        self.vcpkg_bin = self.root / 'installed/x64-windows/bin'
        self.bridge = self.put(self.root / 'build/Gen5WWindowsCore.exe')
        self.put(self.source / 'bootrom_r5.bin', b'\0' * 131072)
        for name in ('qemu-system-aarch64.exe', 'qemu-img.exe', 'qemu-io.exe',
                     'licenses/LICENSE', 'licenses/COPYING', 'licenses/COPYING.LIB',
                     'ext4/bin/mke2fs.exe', 'ext4/bin/debugfs.exe', 'ext4/bin/dumpe2fs.exe',
                     'ext4/etc/mke2fs.conf', 'ext4/bin/cygwin1.dll', 'ext4/bin/cygblkid-1.dll',
                     'ext4/bin/cygcom_err-2.dll', 'ext4/bin/cyge2p-2.dll',
                     'ext4/bin/cygext2fs-2.dll', 'ext4/bin/cyggcc_s-seh-1.dll',
                     'ext4/bin/cygiconv-2.dll', 'ext4/bin/cygintl-8.dll',
                     'ext4/bin/cygss-2.dll', 'ext4/bin/cyguuid-1.dll'):
            self.put(self.source / name)
        self.imports = {
            self.bridge: ('swiftcore.DLL', 'swiftDispatch.dll', 'archive.dll'),
            self.put(self.swift / 'SwiftCore.dll'): ('KERNEL32.dll',),
            self.put(self.swift / 'swiftDispatch.dll'): ('DISPATCH.dll',),
            self.put(self.swift_support / 'dispatch.dll'): ('swiftdispatch.dll', 'api-ms-win-crt-runtime-l1-1-0.dll'),
            self.put(self.vcpkg_bin / 'archive.dll'): ('z.dll',),
            self.put(self.vcpkg_bin / 'z.dll'): ('KERNEL32.dll',),
            self.source / 'qemu-system-aarch64.exe': ('qemu-dep.dll',),
            self.put(self.source / 'qemu-dep.dll'): ('KERNEL32.dll',),
            self.source / 'ext4/bin/mke2fs.exe': ('cygwin1.dll',),
        }

    @staticmethod
    def put(path, data=b'fixture'):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def stage(self):
        # Substitute only PE parsing; dependency resolution and release staging are real.
        stage_runtime(self.source, self.destination, self.bridge, (self.swift, self.swift_support), self.vcpkg_bin, (),
                      self.read_imports, self.is_system)

    def read_imports(self, path):
        return self.imports.get(path, ())

    @staticmethod
    def is_system(name):
        return name == 'kernel32.dll'

    def test_release_includes_transitive_imports_but_not_developer_files(self):
        self.imports[self.put(self.source / 'SDL3.dll')] = ('sdl-extra.dll',)
        self.put(self.vcpkg_bin / 'unneeded.dll', b'not imported')
        self.put(self.source / 'sdl-extra.dll')
        self.put(self.source / 'licenses/msys2/SDL2/LICENSE.txt', b'SDL notice')
        self.put(self.source / 'licenses/msys2/ffmpeg/COPYING.LGPLv2.1', b'FFmpeg notice')
        for name in ('image.dat', 'system.img', 'launcher.json', 'cache/temp', 'unneeded.dll',
                     'ext4/etc/private.pem', 'licenses/msys2/SDL2/private.pem',
                     'licenses/msys2/SDL2/LICENSE.private.txt', 'licenses/msys2/SDL2/private/LICENSE',
                     'licenses/msys2/LICENSE'):
            self.put(self.source / name, b'not for distribution')
        self.put(self.destination.parent / 'Gen5W.exe')
        self.stage()
        output = self.root / 'release.zip'
        write_release(self.destination.parent, output)
        with ZipFile(output) as release:
            names = {name.lower() for name in release.namelist()}
            self.assertTrue({'gen5w/gen5w.exe', 'gen5w/runtime/gen5wwindowscore.exe',
                             'gen5w/runtime/swiftcore.dll', 'gen5w/runtime/swiftdispatch.dll',
                             'gen5w/runtime/dispatch.dll', 'gen5w/runtime/qemu-dep.dll',
                             'gen5w/runtime/archive.dll', 'gen5w/runtime/z.dll',
                             'gen5w/runtime/sdl3.dll', 'gen5w/runtime/sdl-extra.dll',
                             'gen5w/runtime/bootrom_r5.bin',
                             'gen5w/runtime/ext4/bin/cygwin1.dll'} <= names)
            notices = 'Gen5W/runtime/licenses/msys2/'
            self.assertEqual({name for name in release.namelist() if name.startswith(notices)},
                             {notices + 'SDL2/LICENSE.txt', notices + 'ffmpeg/COPYING.LGPLv2.1'})
            self.assertEqual(release.read(notices + 'SDL2/LICENSE.txt'), b'SDL notice')
            for secret in ('image.dat', 'system.img', 'launcher.json', 'temp', 'unneeded.dll',
                           'private.pem', 'kernel32.dll'):
                self.assertFalse(any(name.endswith('/' + secret) for name in names))

    def test_only_the_verified_windows_property_system_is_accepted_as_propsys(self):
        root = self.root.resolve()
        system32 = root / 'System32'
        microsoft = b'Microsoft Corporation'
        search = b'Windows\xc2\xae Search'
        metadata = {
            self.put(system32 / 'propsys.dll'): (microsoft, search, b'PROPSYS.dll'),
            self.put(system32 / 'other.dll'): (microsoft, search, b'propsys.dll'),
            self.put(system32 / 'vcruntime140.dll'): (microsoft, b'Microsoft Visual Studio', b'vcruntime140.dll'),
            self.put(system32 / 'kernel32.dll'): (microsoft, b'Microsoft Windows Operating System', b'kernel32.dll'),
            self.put(root / 'kernel32.dll'): (microsoft, b'Microsoft Windows Operating System', b'kernel32.dll'),
        }

        def read_pe(path, *, fast_load):
            company, product, original = metadata[Path(path).resolve()]
            table = SimpleNamespace(entries={
                b'CompanyName': company, b'ProductName': product, b'OriginalFilename': original,
            })
            return nullcontext(SimpleNamespace(
                FileInfo=[[SimpleNamespace(StringTable=[table])]], parse_data_directories=lambda **_: None))

        pefile = SimpleNamespace(PE=read_pe, DIRECTORY_ENTRY={'IMAGE_DIRECTORY_ENTRY_RESOURCE': 2})
        with patch.dict(sys.modules, pefile=pefile):
            is_system = system_dll_reader(system32)
            self.assertTrue(is_system('propsys.dll'))
            self.assertTrue(is_system('kernel32.dll'))
            for name in ('other.dll', 'vcruntime140.dll', '../kernel32.dll', str(system32 / 'kernel32.dll')):
                with self.subTest(name=name):
                    self.assertFalse(is_system(name))
            for identity in ((microsoft, search, b'other.dll'),
                             (b'Other Company', search, b'propsys.dll'),
                             (microsoft, b'Microsoft Visual Studio', b'propsys.dll')):
                with self.subTest(identity=identity):
                    metadata[system32 / 'propsys.dll'] = identity
                    self.assertFalse(system_dll_reader(system32)('propsys.dll'))
            (system32 / 'propsys.dll').unlink()
            self.assertFalse(system_dll_reader(system32)('propsys.dll'))

    def test_missing_transitive_dll_fails_even_if_in_an_unrelated_runtime(self):
        (self.swift_support / 'dispatch.dll').unlink()
        self.put(self.source / 'dispatch.dll')
        with self.assertRaisesRegex(RuntimeError, 'dispatch.dll.*swiftDispatch.dll'):
            self.stage()

    def test_conflicting_qemu_and_swift_dlls_cannot_ship_together(self):
        qemu_dispatch = self.put(self.source / 'dispatch.dll', b'other ABI')
        self.imports[qemu_dispatch] = ('KERNEL32.dll',)
        self.imports[self.source / 'qemu-dep.dll'] = ('dispatch.dll',)
        with self.assertRaisesRegex(RuntimeError, r'Conflicting DLL dispatch\.dll'):
            self.stage()

    def test_developer_stage_does_not_overwrite_a_qemu_dll_on_collision(self):
        qemu_dll = self.put(self.source / 'z.dll', b'other ABI')
        with self.assertRaisesRegex(RuntimeError, r'Conflicting DLL z\.dll'):
            stage_core(self.bridge, self.source, (self.swift, self.swift_support), self.vcpkg_bin, {},
                       self.read_imports, self.is_system)
        self.assertEqual(qemu_dll.read_bytes(), b'other ABI')
        self.assertFalse((self.source / 'Gen5WWindowsCore.exe').exists())
        self.assertFalse((self.source / 'archive.dll').exists())

    def test_missing_dynamically_loaded_sdl3_is_rejected(self):
        self.put(self.source / 'SDL2.dll', b'compat library with SDL3.dll\0 in its data')
        self.imports[self.source / 'qemu-system-aarch64.exe'] = ('SDL2.dll',)
        with self.assertRaisesRegex(RuntimeError, 'sdl3.dll.*SDL2.dll'):
            self.stage()

    def test_partial_ext4_install_is_rejected(self):
        (self.source / 'ext4/etc/mke2fs.conf').unlink()
        with self.assertRaisesRegex(RuntimeError, 'mke2fs.conf'):
            self.stage()

    def test_bad_boot_stub_is_rejected(self):
        self.put(self.source / 'bootrom_r5.bin')
        with self.assertRaisesRegex(RuntimeError, 'bootrom_r5.bin'):
            self.stage()

    def test_existing_release_is_never_overwritten(self):
        output = self.put(self.root / 'release.zip', b'previous release')
        with self.assertRaises(FileExistsError):
            write_release(self.destination.parent, output)
        self.assertEqual(output.read_bytes(), b'previous release')

    @unittest.skipUnless(find_spec('_tkinter'), 'Tkinter not installed')
    def test_frozen_gui_defaults_to_the_runtime_beside_the_executable(self):
        from supervisor.windows.gui import default_runtime_dir

        executable = self.root / 'extracted release/Gen5W.exe'
        with (patch.object(sys, 'frozen', True, create=True),
              patch.object(sys, 'executable', str(executable)),
              patch.dict(os.environ, GEN5W_QEMU_DIR=str(self.source))):
            self.assertEqual(default_runtime_dir(), str(executable.parent / 'runtime'))


if __name__ == '__main__':
    unittest.main()
