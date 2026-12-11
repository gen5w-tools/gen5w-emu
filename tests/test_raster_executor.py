"""Compare CPU and Metal fragment output using synthetic v7 submissions.

Run the optimized end-to-end timing on Apple Silicon with
`python3 tests/test_raster_executor.py --benchmark`.
"""
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
OVERLAY = ROOT / 'runtime/qemu/hw/arm'
HAS_METAL = platform.system() == 'Darwin' and platform.machine() == 'arm64'
METAL_FLAGS = ('-DGEN5W_GPU_METAL', str(OVERLAY / 'gen5w-gpu-metal.m'),
               '-framework', 'Metal', '-framework', 'Foundation')


def run_raster(*flags, benchmark=False):
    sanitizers = () if benchmark else ('-fsanitize=address,undefined', '-fno-omit-frame-pointer')
    with tempfile.TemporaryDirectory() as tmp:
        binary = Path(tmp) / 'raster'
        subprocess.run(['cc', '-std=c11', '-O2', '-g', '-Wall', '-Wextra',
                        '-Wno-unused-parameter', '-Werror', *sanitizers, '-I', str(OVERLAY),
                        str(ROOT / 'tests/gpu_raster.c'), '-o', str(binary), '-lm', *flags], check=True)
        subprocess.run([str(binary), *(['--benchmark'] if benchmark else [])], check=True)


class RasterExecutorTests(unittest.TestCase):
    def test_triangle_pixels_and_failure_atomicity(self):
        run_raster()

    @unittest.skipUnless(HAS_METAL, 'requires Apple Silicon Metal')
    def test_metal_pixels_and_fallback(self):
        run_raster(*METAL_FLAGS)


if __name__ == '__main__':
    if sys.argv[1:] == ['--benchmark']:
        if not HAS_METAL:
            raise SystemExit('Benchmark requires Apple Silicon Metal')
        run_raster(*METAL_FLAGS, benchmark=True)
    else:
        unittest.main()
