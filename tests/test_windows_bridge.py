"""Exercise the installed Windows Swift bridge with synthetic inputs only."""

from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

from supervisor.windows.core import request


RUNTIME = Path(__file__).resolve().parents[1] / '.build/windows-runtime'
IMAGE_SIZE = 24 * 1024**3
BOOT_AREA = 33_030_144
USER_AREA = 2 * BOOT_AREA
GPT_BOOT = USER_AREA + 128 * 512
GPT_MIRROR = USER_AREA + 256 * 512
OTP_SIZE = 65_536


def synthetic_raw(path):
    # Mark the raw fixture sparse before growing it to combined eMMC size.
    import ctypes
    from ctypes import wintypes
    import msvcrt

    table = bytearray(17_408)
    table[510:520] = b'\x55\xaaEFI PART'
    struct.pack_into('<II', table, 592, 128, 128)
    for index, name in enumerate(('boot', 'boot_mirror', 'recovery', 'recovery_mirror', 'splash', 'splash_mirror')):
        entry = 1024 + index * 128
        lba = 128 * (index + 1)
        table[entry] = 1
        struct.pack_into('<QQ', table, entry + 32, lba, lba)
        encoded = name.encode('utf-16-le')
        table[entry + 56:entry + 56 + len(encoded)] = encoded
    with path.open('wb') as image:
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(image.fileno()))
        returned = wintypes.DWORD()
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        if not kernel.DeviceIoControl(handle, 0x000900C4, None, 0, None, 0, ctypes.byref(returned), None):
            raise ctypes.WinError(ctypes.get_last_error())
        image.write(b'\x5a' * 512)
        image.seek(USER_AREA)
        image.write(table)
        image.seek(GPT_BOOT)
        image.write(b'\x6b' * 512)


@unittest.skipUnless(sys.platform == 'win32' and (RUNTIME / 'Gen5WWindowsCore.exe').is_file(),
                     'Native Windows Swift bridge is not installed')
class WindowsBridgeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='gen5w bridge, 한글 ')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def tool(self, name, *args):
        # QEMU tools build the fixtures and independently examine guest-visible sectors.
        return subprocess.check_output([str(RUNTIME / name), *map(str, args)], cwd=self.root,
                                       stderr=subprocess.STDOUT, timeout=30)

    def assert_sector(self, image, fmt, offset, byte):
        output = self.tool('qemu-io.exe', '-r', '-f', fmt, '-c', f'read -P {byte:#x} {offset} 512', image)
        self.assertIn(b'read 512/512 bytes', output)
        self.assertNotIn(b'verification failed', output.lower())

    def test_usb_adb_only_accepts_loopback_listener(self):
        listening = request(RUNTIME, 'adbEndpoint', filename='disconnected:tcp:localhost:5555,server=on')
        self.assertEqual(listening, {'address': '127.0.0.1:5555', 'port': 5555, 'connected': False})
        connected = request(RUNTIME, 'adbEndpoint',
                            filename='tcp:127.0.0.1:5555,server=on <-> 127.0.0.1:55318')
        self.assertEqual(connected, {'address': '127.0.0.1:5555', 'port': 5555, 'connected': True})
        for address in ('0.0.0.0:5555', 'localhost.example:5555', 'localhost:0', '127.0.0.1:65536'):
            with self.subTest(address=address), self.assertRaisesRegex(RuntimeError, 'Invalid local USB ADB'):
                request(RUNTIME, 'adbEndpoint', filename=f'tcp:{address},server=on')

    def test_combined_images_prepare_and_preserve_vm_state(self):
        if not all((RUNTIME / tool).is_file() for tool in ('qemu-img.exe', 'qemu-io.exe')):
            self.skipTest('Native Windows QEMU image tools are not installed')
        raw = self.root / 'combined, 원본.raw'
        qcow = self.root / 'combined, 원본.qcow2'
        synthetic_raw(raw)
        # Convert before extending the fixtures so conversion never scans a 24 GiB disk.
        self.tool('qemu-img.exe', 'convert', '-f', 'raw', '-O', 'qcow2', raw, qcow)
        # Windows CRT truncate zero-fills the entire extension even on a sparse file.
        with raw.open('r+b') as image:
            image.seek(IMAGE_SIZE - 1)
            image.write(b'\0')
        self.tool('qemu-img.exe', 'resize', '-f', 'qcow2', qcow, IMAGE_SIZE)
        self.tool('qemu-io.exe', '-f', 'qcow2', '-c', f'write -P 0x7c {GPT_MIRROR} 512', qcow)
        wrong = self.root / 'other.qcow2'
        self.tool('qemu-img.exe', 'create', '-f', 'qcow2', wrong, IMAGE_SIZE)
        bad_seed = self.root / 'short seed.bin'
        bad_seed.write_bytes(b'short')
        seed = self.root / 'seed, 초기.bin'
        seed.write_bytes(b'\x34' * OTP_SIZE)
        new_seed = self.root / 'replacement seed.bin'
        new_seed.write_bytes(b'\xe1' * OTP_SIZE)

        for fmt, base, base_mirror in (('raw', raw, 0), ('qcow2', qcow, 0x7c)):
            with self.subTest(format=fmt):
                initial = base.stat()
                info = request(RUNTIME, 'inspectImage', image=str(base))
                self.assertEqual((info['format'], info['virtualSize']), (fmt, IMAGE_SIZE))
                vm = self.root / f'VM, 상태 {fmt}'
                vm.mkdir()
                fields = {'image': str(base), 'vmDirectory': str(vm)}
                with self.assertRaisesRegex(RuntimeError, '65536-byte'):
                    request(RUNTIME, 'prepareStorage', **fields, otpSeed=str(bad_seed))
                self.assertEqual(list(vm.iterdir()), [])

                result = request(RUNTIME, 'prepareStorage', **fields, otpSeed=str(seed))
                overlay, otp = Path(result['overlay']), Path(result['otp'])
                self.assertEqual((overlay, otp), (vm / 'emmc.qcow2', vm / 'otp.bin'))
                self.assertEqual(otp.read_bytes(), seed.read_bytes())
                self.assert_sector(overlay, 'qcow2', BOOT_AREA, 0x5a)
                self.assert_sector(overlay, 'qcow2', GPT_MIRROR, base_mirror or 0x6b)
                with self.assertRaisesRegex(RuntimeError, 'self-contained'):
                    request(RUNTIME, 'inspectImage', image=str(overlay))

                self.tool('qemu-io.exe', '-f', 'qcow2', '-c', 'write -P 0xa4 0 512', overlay)
                saved_overlay = overlay.read_bytes()
                saved_otp = b'\x93' + seed.read_bytes()[1:]
                otp.write_bytes(saved_otp)
                request(RUNTIME, 'prepareStorage', **fields, otpSeed=str(new_seed))
                if fmt == 'qcow2':
                    with self.assertRaisesRegex(RuntimeError, 'matching base'):
                        request(RUNTIME, 'prepareStorage', image=str(wrong), vmDirectory=str(vm))
                self.assertEqual(otp.read_bytes(), saved_otp)
                self.assertEqual(overlay.read_bytes(), saved_overlay)
                otp.unlink()
                with self.assertRaisesRegex(RuntimeError, 'missing its OTP'):
                    request(RUNTIME, 'prepareStorage', **fields, otpSeed=str(new_seed))
                self.assertFalse(otp.exists())
                self.assertEqual(overlay.read_bytes(), saved_overlay)
                self.assert_sector(base, fmt, 0, 0x5a)
                self.assert_sector(base, fmt, GPT_MIRROR, base_mirror)
                current = base.stat()
                self.assertEqual((current.st_size, current.st_mtime_ns), (initial.st_size, initial.st_mtime_ns))

    def test_rejects_noncombined_images(self):
        if not (RUNTIME / 'qemu-img.exe').is_file():
            self.skipTest('Native Windows qemu-img is not installed')
        short = self.root / 'short.raw'
        short.write_bytes(bytes(512))
        update = self.root / 'update.zip'
        update.write_bytes(b'PK\x03\x04synthetic')
        # Relative sidecar names keep QEMU's option syntax independent of the temp path.
        self.tool('qemu-img.exe', 'create', '-f', 'qcow2', '-o', 'data_file=external.raw', 'external.qcow2', IMAGE_SIZE)
        for image, error in ((short, 'too small'), (update, 'update ZIP'),
                             (self.root / 'external.qcow2', 'self-contained')):
            with self.subTest(image=image.name), self.assertRaisesRegex(RuntimeError, error):
                request(RUNTIME, 'inspectImage', image=str(image))

    def test_rejects_incomplete_source_and_will_not_replace_existing_output(self):
        (self.root / 'new_system_package_TEST.tar').write_bytes(b'synthetic')
        fields = {'package': str(self.root), 'credentials': '0' * 32 + ':' + '1' * 32}
        with self.assertRaisesRegex(RuntimeError, 'new_extra_package_TEST.tar'):
            request(RUNTIME, 'inspectSource', **fields)
        output = self.root / 'saved, 보존.qcow2'
        output.write_bytes(b'existing image')
        with self.assertRaisesRegex(RuntimeError, r'new \.qcow2'):
            request(RUNTIME, 'buildImage', **fields, output=str(output))
        self.assertEqual(output.read_bytes(), b'existing image')


if __name__ == '__main__':
    unittest.main()
