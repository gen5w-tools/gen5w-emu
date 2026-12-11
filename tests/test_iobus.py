"""Portable monitor-decoded IOBUS transitions, ordering and saved context."""
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class IOBusTests(unittest.TestCase):
    def test_monitor_semantics(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            observer = root / 'observer.h'
            observer.write_text('#include <stdbool.h>\nstruct Gen5WIOBus;\n'
                                'void gen5w_iobus_observe(struct Gen5WIOBus *, bool, unsigned);\n')
            binary = root / 'iobus'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                            '-fsanitize=undefined', '-DGEN5W_CLOCK_STANDALONE',
                            '-DGEN5W_IOBUS_OBSERVER', '-include', str(observer),
                            '-I', str(ROOT / 'runtime/qemu/hw/arm'),
                            str(ROOT / 'runtime/qemu/hw/arm/gen5w-clock.c'),
                            str(ROOT / 'tests/diagnostics/iobus-model.c'),
                            '-o', str(binary)], check=True)
            subprocess.run([str(binary)], check=True)
