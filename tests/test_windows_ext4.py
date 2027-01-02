"""Regression tests for packaging the bundled Windows ext4 tools."""
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest import mock

from scripts.runtime.windows_image_tools import PACKAGES, extract_selected, install_tools


class Ext4ToolPackagingTests(unittest.TestCase):
    def test_existing_install_is_reused_and_incomplete_install_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime = Path(temporary)
            for _, _, _, selected in PACKAGES:
                for name in selected:
                    folder = 'etc' if name == 'etc/mke2fs.conf' else 'bin'
                    path = runtime / 'ext4' / folder / Path(name).name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b'fixture')
            with mock.patch('scripts.runtime.windows_image_tools.sys.platform', 'win32'), \
                 mock.patch('scripts.runtime.windows_image_tools.urllib.request.urlopen') as download:
                install_tools(runtime)
                (runtime / 'ext4/bin/mke2fs.exe').unlink()
                with self.assertRaisesRegex(RuntimeError, 'Incomplete image tools'):
                    install_tools(runtime)
                download.assert_not_called()

    def test_selected_archive_links_and_duplicates_are_rejected(self):
        for kind in ('symlink', 'duplicate'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                archive = root / 'package.tar.xz'
                name = 'usr/bin/tool.exe'
                with tarfile.open(archive, 'w:xz') as package:
                    entry = tarfile.TarInfo(name)
                    if kind == 'symlink':
                        entry.type = tarfile.SYMTYPE
                        entry.linkname = '../../outside'
                        package.addfile(entry)
                    else:
                        entry.size = 3
                        package.addfile(entry, io.BytesIO(b'one'))
                        package.addfile(entry, io.BytesIO(b'two'))
                (root / 'bin').mkdir()
                with self.assertRaisesRegex(RuntimeError, 'unique regular file'):
                    extract_selected(archive, (name,), root)

    def test_unselected_archive_paths_are_never_written(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / 'package.tar.xz'
            with tarfile.open(archive, 'w:xz') as package:
                for name in ('../../outside', 'C:/outside', 'usr/bin/CON', 'usr/bin/tool.exe'):
                    entry = tarfile.TarInfo(name)
                    entry.size = 3
                    package.addfile(entry, io.BytesIO(b'abc'))
            (root / 'bin').mkdir()
            extract_selected(archive, ('usr/bin/tool.exe',), root)
            self.assertEqual((root / 'bin/tool.exe').read_bytes(), b'abc')
            self.assertEqual(sorted(p.name for p in root.iterdir()), ['bin', 'package.tar.xz'])


if __name__ == '__main__':
    unittest.main()
