"""Compare CPU, Metal and Vulkan fragment output using synthetic v7 submissions.

Run optimized end-to-end timing with `python3 tests/test_raster_executor.py --benchmark`
on Apple Silicon or a Linux/Windows host with Vulkan support.
"""
import importlib.util
import os
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
OVERLAY = ROOT / 'runtime/qemu/hw/arm'
PRIVATE_BIN = ROOT / '.build/msys64/clang64/bin'
WINDOWS = sys.platform == 'win32'
HAS_METAL = sys.platform == 'darwin' and platform.machine() == 'arm64'
VULKAN_PLATFORM = sys.platform in ('linux', 'win32')
METAL_FLAGS = ('-DGEN5W_GPU_METAL', str(OVERLAY / 'gen5w-gpu-metal.m'),
               '-framework', 'Metal', '-framework', 'Foundation')


def vulkan_flags(work, compiler, env):
    spec = importlib.util.spec_from_file_location(
        'vulkan_build_helpers', ROOT / 'scripts/runtime/compile_vulkan_shaders.py')
    vulkan = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vulkan)
    shader_compiler = vulkan.find_glslang(sys.platform)
    if not shader_compiler:
        raise unittest.SkipTest('requires glslangValidator or glslang')

    private = PRIVATE_BIN / 'pkgconf.exe'
    pkgconf = (str(private) if WINDOWS and private.is_file() else
               shutil.which('pkg-config') or shutil.which('pkgconf'))
    if not pkgconf:
        raise unittest.SkipTest('requires pkg-config or pkgconf for GModule')
    gmodule = subprocess.run([pkgconf, '--cflags', '--libs', 'gmodule-2.0'], env=env,
                             capture_output=True, text=True)
    if gmodule.returncode:
        raise unittest.SkipTest(f'requires GModule development files: {gmodule.stderr.strip()}')
    headers = subprocess.run([*compiler, '-E', '-x', 'c', '-'], env=env,
                             input='#include <vulkan/vulkan.h>\n', text=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if headers.returncode:
        raise unittest.SkipTest('requires Vulkan headers')

    vulkan.compile_header(work / vulkan.SPIRV_HEADER, compiler=shader_compiler)
    # The backend uses a quoted include; keep it next to this run's generated header.
    backend = work / 'gen5w-gpu-vulkan.c'
    shutil.copyfile(OVERLAY / backend.name, backend)
    return ('-DGEN5W_VULKAN', str(backend), *shlex.split(gmodule.stdout))


def run_raster(*flags, vulkan=False, benchmark=False):
    sanitizers = () if WINDOWS or benchmark else ('-fsanitize=address,undefined', '-fno-omit-frame-pointer')
    env = os.environ.copy()
    env.setdefault('PATH', os.defpath)
    private = PRIVATE_BIN / 'clang.exe'
    if WINDOWS and PRIVATE_BIN.is_dir():
        env['PATH'] = str(PRIVATE_BIN) + os.pathsep + env['PATH']
    default_cc = (str(private) if private.is_file() else 'clang') if WINDOWS else 'cc'
    cc = env.get('CC') or default_cc
    compiler = [cc] if Path(cc).is_file() else shlex.split(cc)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        binary = work / ('raster.exe' if WINDOWS else 'raster')
        if vulkan:
            flags = vulkan_flags(work, compiler, env)
        subprocess.run([*compiler, '-std=c11', '-O2', '-g', '-Wall', '-Wextra',
                        '-Wno-unused-parameter', '-Werror', '-UNDEBUG', *sanitizers,
                        '-I', str(OVERLAY), str(ROOT / 'tests/gpu_raster.c'),
                        '-o', str(binary), *flags, '-lm'], env=env, check=True)
        result = subprocess.run([str(binary), *(['--benchmark'] if benchmark else [])], env=env)
        if vulkan and result.returncode == 77:
            raise unittest.SkipTest('no Vulkan 1.1+ compute device with shaderInt64 and scalar block layout')
        result.check_returncode()


class RasterExecutorTests(unittest.TestCase):
    def test_triangle_pixels_and_failure_atomicity(self):
        run_raster()

    @unittest.skipUnless(HAS_METAL, 'requires Apple Silicon Metal')
    def test_metal_pixels_and_fallback(self):
        run_raster(*METAL_FLAGS)

    @unittest.skipUnless(VULKAN_PLATFORM, 'requires Linux or Windows Vulkan')
    def test_vulkan_pixels_and_fallback(self):
        run_raster(vulkan=True)


if __name__ == '__main__':
    if sys.argv[1:] == ['--benchmark']:
        try:
            if HAS_METAL:
                run_raster(*METAL_FLAGS, benchmark=True)
            elif VULKAN_PLATFORM:
                run_raster(vulkan=True, benchmark=True)
            else:
                raise unittest.SkipTest('requires Apple Silicon Metal or Linux/Windows Vulkan')
        except unittest.SkipTest as error:
            raise SystemExit(f'Benchmark unavailable: {error}') from None
    else:
        unittest.main()
