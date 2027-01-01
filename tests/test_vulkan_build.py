"""Exercise optional Vulkan setup without an installed SDK or GPU."""
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    'vulkan_build_helpers',
    Path(__file__).resolve().parents[1] / 'scripts/runtime/compile_vulkan_shaders.py')
vulkan = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(vulkan)

BASE_MESON = "arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-gpu-identity.c'))\n"
LEGACY_MESON = ("if host_os == 'windows'\n"
                "  arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-gpu-vulkan.c'))\n"
                "endif\n")


class VulkanBuildTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.meson = root / 'meson.build'
        self.meson.write_text(BASE_MESON)
        self.header = root / 'gen5w-gpu-vulkan-spirv.h'
        self.private_bin = root / 'private'
        self.tools = {'pkg-config': 'test-pkg-config'}
        self.headers_available = True
        self.gmodule_available = True
        self.shader_compilers = []
        for replacement in (
            patch.object(vulkan, 'PRIVATE_GLSLANG_BIN', self.private_bin),
            patch.object(vulkan.shutil, 'which', side_effect=self.tools.get),
            patch.object(vulkan.subprocess, 'run', side_effect=self.run_tool),
            patch.dict(os.environ, CFLAGS='', PKG_CONFIG='pkg-config'),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)

    def run_tool(self, command, **kwargs):
        if command[0] == 'test-pkg-config':
            self.assertEqual(command[1:], ['--exists', 'gmodule-2.0'])
            return subprocess.CompletedProcess(command, 0 if self.gmodule_available else 1)
        if command[0] == 'test-cc':
            self.assertEqual(command[1:], ['-x', 'c', '-fsyntax-only', '-'])
            self.assertIn('#include <vulkan/vulkan.h>', kwargs['input'])
            return subprocess.CompletedProcess(command, 0 if self.headers_available else 1)
        self.shader_compilers.append(command[0])
        self.assertEqual(command[1:4], ['-V', '--target-env', 'vulkan1.1'])
        self.assertEqual(command[-2], '-o')
        Path(command[-1]).write_bytes(b'\x03\x02\x23\x07')
        return subprocess.CompletedProcess(command, 0)

    def test_linux_builds_vulkan_with_either_shader_compiler(self):
        for name in ('glslangValidator', 'glslang'):
            with self.subTest(name=name), patch.dict(self.tools, {name: name}):
                self.shader_compilers.clear()
                vulkan.prepare_vulkan(self.meson, 'test-cc', platform='linux')
                self.assertEqual(self.shader_compilers, [name] * 3)
                header = self.header.read_text()
                self.assertIn('#define GEN5W_VULKAN_LOADER "libvulkan.so.1"', header)
                for shader in ('clear', 'draw', 'shade'):
                    self.assertIn(f'gpu_vulkan_{shader}_spirv[] = {{ 0x07230203 }}', header)
                meson = self.meson.read_text()
                self.assertEqual(meson.count("files('gen5w-gpu-vulkan.c')"), 1)
                self.assertIn('-DGEN5W_VULKAN', meson)
                self.assertIn("dependency('gmodule-2.0'", meson)
                self.assertNotIn("dependency('vulkan'", meson)

    def test_windows_uses_path_then_private_shader_compiler(self):
        self.private_bin.mkdir()
        private = self.private_bin / 'glslangValidator.exe'
        private.touch()
        self.tools['glslang'] = 'on-path/glslang.exe'
        self.meson.write_text(BASE_MESON + LEGACY_MESON)
        vulkan.prepare_vulkan(self.meson, 'test-cc', platform='win32')
        self.assertEqual(self.shader_compilers, ['on-path/glslang.exe'] * 3)
        self.assertIn('#define GEN5W_VULKAN_LOADER "vulkan-1.dll"', self.header.read_text())
        self.assertEqual(self.meson.read_text().count("files('gen5w-gpu-vulkan.c')"), 1)

        del self.tools['glslang']
        self.shader_compilers.clear()
        vulkan.prepare_vulkan(self.meson, 'test-cc', platform='win32')
        self.assertEqual(self.shader_compilers, [str(private)] * 3)
        self.assertEqual(self.meson.read_text().count("files('gen5w-gpu-vulkan.c')"), 1)

    def test_compile_header_defaults_to_the_running_platform(self):
        with patch.object(vulkan.sys, 'platform', 'win32'):
            vulkan.compile_header(self.header, compiler='glslang')
        self.assertIn('#define GEN5W_VULKAN_LOADER "vulkan-1.dll"', self.header.read_text())

    def test_lost_dependency_removes_header_and_meson_entry(self):
        for platform in ('linux', 'win32'):
            for missing in ('headers', 'shader compiler', 'pkg-config', 'gmodule-2.0'):
                with (self.subTest(platform=platform, missing=missing),
                      patch.dict(self.tools, glslang='glslang')):
                    self.headers_available = self.gmodule_available = True
                    vulkan.prepare_vulkan(self.meson, 'test-cc', platform=platform)
                    self.assertTrue(self.header.is_file())
                    if missing == 'headers':
                        self.headers_available = False
                    elif missing == 'gmodule-2.0':
                        self.gmodule_available = False
                    elif missing == 'shader compiler':
                        del self.tools['glslang']
                    else:
                        del self.tools['pkg-config']
                    self.shader_compilers.clear()
                    vulkan.prepare_vulkan(self.meson, 'test-cc', platform=platform)
                    self.assertFalse(self.header.exists())
                    self.assertEqual(self.meson.read_text(), BASE_MESON)
                    self.assertEqual(self.shader_compilers, [])

    def test_macos_leaves_the_metal_entry_alone(self):
        metal = ("if host_os == 'darwin'\n"
                 "  arm_ss.add(when: 'CONFIG_GEN5W_TCC803X', if_true: files('gen5w-gpu-metal.m'))\n"
                 "endif\n")
        self.meson.write_text(BASE_MESON + metal + LEGACY_MESON)
        self.header.write_text('stale header')
        self.tools['glslangValidator'] = 'glslangValidator'
        vulkan.prepare_vulkan(self.meson, 'test-cc', platform='darwin')
        self.assertEqual(self.meson.read_text(), BASE_MESON + metal)
        self.assertFalse(self.header.exists())
        self.assertEqual(self.shader_compilers, [])


if __name__ == '__main__':
    unittest.main()
