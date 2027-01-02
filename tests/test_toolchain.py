"""Toolchain lookup has to see Windows executables, which end in .exe."""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location(
    'toolchain', Path(__file__).resolve().parents[1] / 'scripts' / 'toolchain.py')
toolchain = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(toolchain)


class ToolchainTests(unittest.TestCase):
    def tearDown(self):
        os.environ.pop('GEN5W_RUST_BIN', None)
        toolchain.rust_tool.cache_clear()

    def test_rust_bin_finds_the_platform_executable(self):
        toolchain.rust_tool.cache_clear()
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp)
            exe = bin_dir / ('cargo.exe' if os.name == 'nt' else 'cargo')
            exe.write_bytes(b'')
            exe.chmod(0o755)
            os.environ['GEN5W_RUST_BIN'] = str(bin_dir)
            self.assertEqual(Path(toolchain.rust_tool('cargo')), exe)
