"""The host observer must follow applied GPU tables without touching guest memory."""
import hashlib
import importlib.util
from pathlib import Path
import struct
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location('snapshot', Path(__file__).resolve().parents[1] /
                                             'scripts/runtime/gpu_job_snapshot.py')
snapshot = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(snapshot)


class GPUJobSnapshotTests(unittest.TestCase):
    def test_fault_boundary_selection_uses_latest_submission(self):
        trace = 'gen5w-gpu-exec: slot=0 result=0x40 head=0x1000\n'
        self.assertTrue(snapshot.select_submission(trace, 0, True, True))
        self.assertFalse(snapshot.select_submission(trace, 1, True, True))
        trace += 'gen5w-gpu-exec: slot=0 result=0x1 head=0x0\n'
        self.assertFalse(snapshot.select_submission(trace, 0, True, True))
        self.assertTrue(snapshot.select_submission(trace, 0, True))
        trace += 'gen5w-gpu-exec: slot=1 result=0x40 head=0x2000\n'
        self.assertFalse(snapshot.select_submission(trace, 0, True, True))
        self.assertTrue(snapshot.select_submission(trace, 1, True, True))
        self.assertFalse(snapshot.select_submission('', 0, True, True))
        with self.assertRaises(ValueError):
            snapshot.select_submission(trace, 0, False, True)

    def test_vendor_fragment_header_layout(self):
        data = bytearray(64)
        struct.pack_into('<IIQ', data, 0, 0, 0, 0)
        data[16] = 9 << 1 | 1
        struct.pack_into('<HHH', data, 18, 1, 0, 0)
        struct.pack_into('<IIQ', data, 32, 0, 119 | (44 << 16), 0x1b0009e03)
        decoded = snapshot.decode_header(data)
        self.assertEqual(decoded['type_name'], 'fragment')
        self.assertTrue(decoded['descriptor_64bit'])
        self.assertEqual(decoded['index'], 1)
        self.assertEqual(decoded['dependencies'], [0, 0])
        self.assertEqual(decoded['next_job'], '0x0')
        self.assertEqual(decoded['fragment']['tile_max'], [119, 44])
        self.assertEqual(decoded['fragment']['framebuffer_va'], '0x1b0009e00')
        self.assertTrue(decoded['fragment']['multiple_framebuffer'])
        data[16] = 9 << 1
        self.assertEqual(snapshot.decode_header(data)['fragment']['framebuffer_va'], '0xb0009e00')
        with self.assertRaises(ValueError): snapshot.decode_header(data[:32])

    def fixture(self, head=0x1b3f5b000):
        # Tables and leaf pages live above 4 GiB, unlike GPU VA and host pointers.
        tables = [0x1a0100000 + i * 4096 for i in range(4)]
        pages = {p: bytearray(4096) for p in tables + [0x1b0000000, 0x1b0002000]}
        for level, shift in enumerate((39, 30, 21, 12)):
            target = tables[level+1] if level < 3 else 0x1b0000000
            struct.pack_into('<Q', pages[tables[level]], ((head >> shift) & 511)*8, target | 3)
        # Map the next VA page to a physically non-contiguous page.
        struct.pack_into('<Q', pages[tables[3]], (((head >> 12) + 1) & 511)*8, 0x1b0002003)
        expected = bytes(range(64))
        first = min(64, 4096 - (head & 4095))
        pages[0x1b0000000][head & 4095:(head & 4095)+first] = expected[:first]
        pages[0x1b0002000][:64-first] = expected[first:]
        applied = [tables[0] & 0xffffffff, tables[0] >> 32, 0, 0, 6, 0]
        words = {0x40: head & 0xffffffff, 0x44: head >> 32, 0x50: 1, 0x54: 0, 0x58: 0x83300}
        reads = []
        def read(address, size):
            reads.append((address, size))
            return bytes(pages[address & ~4095][address & 4095:(address & 4095)+size])
        return pages, applied, words, read, reads

    def test_real_gpu_va_and_high_pa_walk(self):
        pages, applied, words, read, reads = self.fixture()
        before = {pa: bytes(data) for pa, data in pages.items()}
        result = snapshot.inspect_job(read, applied, words)
        self.assertEqual(result['header_hex'], bytes(range(64)).hex())
        self.assertEqual(result['walks'][0]['pa'], '0x1b0000000')
        self.assertEqual(len(result['walks'][0]['entries']), 4)
        self.assertEqual(len(reads), 5)
        self.assertEqual(before, pages)
        self.assertFalse(result['gpu_execution'])

    def test_optional_framebuffer_observation_is_read_only(self):
        pages, applied, words, read, _ = self.fixture()
        head = words[0x40] | words[0x44] << 32
        page = pages[0x1b0000000]
        page[:64] = bytes(64)
        page[16] = 9 << 1 | 1
        struct.pack_into('<II', page, 32, 3 << 16, (1 << 31) | (4 << 16) | 17)
        struct.pack_into('<Q', page, 40, (head + 128) | 1)
        struct.pack_into('<QI', page, 48, head + 512, 8)
        page[128:384] = bytes(range(256))
        page[520:522] = bytes([0x34, 0x01])
        page[528:530] = bytes([0x12, 0x00])
        before = {pa: bytes(data) for pa, data in pages.items()}
        result = snapshot.inspect_job(read, applied, words, include_framebuffer=True)
        self.assertEqual(result['framebuffer_hex'], bytes(range(256)).hex())
        self.assertEqual(result['tile_enable_map']['rows_hex'], ['3401', '1200'])
        self.assertEqual(pages, before)
        self.assertEqual(len(result['walks']), 4)
        struct.pack_into('<Q', page, 40, 1 << 33 | 1)
        with self.assertRaisesRegex(ValueError, 'framebuffer outside'):
            snapshot.inspect_job(read, applied, words, include_framebuffer=True)
        struct.pack_into('<Q', page, 40, (head + 128) | 1)
        def short_read(address, size):
            data = read(address, size)
            return data[:16] if size == 256 else data
        with self.assertRaisesRegex(ValueError, 'short framebuffer'):
            snapshot.inspect_job(short_read, applied, words, include_framebuffer=True)

    def test_completed_store_pass_followed_by_render_is_observed(self):
        pages, applied, words, read, _ = self.fixture()
        head = words[0x40] | words[0x44] << 32
        page = pages[0x1b0000000]
        page[:] = bytes(4096)
        for offset, fb_offset, following in ((0, 256, head + 64), (64, 512, 0)):
            struct.pack_into('<I', page, offset, 1)
            page[offset + 16] = 9 << 1 | 1
            struct.pack_into('<Q', page, offset + 24, following)
            struct.pack_into('<Q', page, offset + 40, (head + fb_offset) | 1)
            struct.pack_into('<I', page, fb_offset + 32, 15 | 15 << 16)
        struct.pack_into('<Q', page, 512 + 56, head + 2048)
        struct.pack_into('<I', page, 512 + 132, 1 | 19 << 3 | 2 << 8 | 0x688 << 16)
        struct.pack_into('<QI', page, 512 + 160, head + 1024, 64)
        page[1024:2048] = struct.pack('<I', 0xff0000ff) * 256
        before = bytes(page)
        result = snapshot.inspect_job(read, applied, words, include_framebuffer=True,
                                      include_shader_resources=True, after_start=True)
        self.assertFalse(result['framebuffer_output']['supported_observation'])
        self.assertTrue(result['following_framebuffer_output']['supported_observation'])
        self.assertEqual(result['following_framebuffer_output']['colors'], ['0xff0000ff'])
        self.assertTrue(result['rendering'])
        self.assertFalse(result['full_android_rendering'])
        self.assertEqual(page, before)

    def test_header_crosses_noncontiguous_pages(self):
        _, applied, words, read, _ = self.fixture(0x1b3f5bff0)
        result = snapshot.inspect_job(read, applied, words)
        self.assertEqual(result['header_hex'], bytes(range(64)).hex())
        self.assertEqual([w['pa'] for w in result['walks']], ['0x1b0000ff0', '0x1b0002000'])

    def test_invalid_or_block_pte_never_reads_descriptor(self):
        for kind in (0, 1, 2):
            pages, applied, words, read, reads = self.fixture()
            struct.pack_into('<Q', pages[0x1a0100000], 0, 0x1b0000000 | kind)
            with self.assertRaisesRegex(ValueError, 'level 0'):
                snapshot.inspect_job(read, applied, words)
            self.assertEqual(len(reads), 1)

    def test_invalid_config_has_no_physical_reads(self):
        for change in ('mode', 'as', 'null', 'unaligned', 'va', 'pa'):
            _, applied, words, read, reads = self.fixture()
            if change == 'mode': applied[4] = 0
            if change == 'as': words[0x58] |= 1
            if change == 'null': words[0x40] = words[0x44] = 0
            if change == 'unaligned': words[0x40] |= 1
            if change == 'va': words[0x44] = 2
            if change == 'pa': applied[1] = 0x100
            with self.assertRaises(ValueError):
                snapshot.inspect_job(read, applied, words)
            self.assertEqual(reads, [])

    def test_update_snapshot_and_slot_isolation(self):
        lines = [f'gen5w-gpu-as: write offset=0x{reg:x} value=0x{value:08x} locked=0'
                 for reg, value in zip(snapshot.AS_REGS, (0xa0100000, 1, 2, 3, 6, 0))]
        lines += ['gen5w-gpu-as: write offset=0x2418 value=0x00000001 locked=0',
                  'gen5w-gpu-as: write offset=0x2400 value=0x00000000 locked=0']
        lines += [f'gen5w-gpu-job: write offset=0x{0x1800 + slot*0x80 + reg:x} value=0x{slot*16+i:08x}'
                  for slot in range(3) for i, reg in enumerate(snapshot.NEXT_REGS)]
        applied, words = snapshot.staged_state('\n'.join(lines), 1)
        self.assertEqual(applied, [0xa0100000, 1, 2, 3, 6, 0])
        self.assertEqual(words[0x40], 16)
        with self.assertRaises(ValueError): snapshot.staged_state('', 0)
        with self.assertRaises(ValueError): snapshot.staged_state('\n'.join(lines), 3)

    def test_submitted_producer_ignores_later_staging_and_as_switch(self):
        lines = [f'gen5w-gpu-as: write offset=0x{reg:x} value=0x{value:08x}'
                 for reg, value in zip(snapshot.AS_REGS, (0xa0100000, 1, 2, 3, 6, 0))]
        lines += ['gen5w-gpu-as: write offset=0x2418 value=0x00000001']
        lines += [f'gen5w-gpu-job: write offset=0x{0x1880 + reg:x} value=0x{value:08x}'
                  for reg, value in ((0x40, 0xb0000000), (0x44, 0), (0x50, 1),
                                     (0x54, 0), (0x58, 0))]
        with self.assertRaises(ValueError):
            snapshot.last_submitted_state('\n'.join(lines), 1)
        lines += ['gen5w-gpu-job: write offset=0x18e0 value=0x00000001',
                  'gen5w-gpu-job: write offset=0x18c0 value=0xdeadbeef',
                  'gen5w-gpu-as: write offset=0x2400 value=0x10100000',
                  'gen5w-gpu-as: write offset=0x2418 value=0x00000001']
        applied, words = snapshot.last_submitted_state('\n'.join(lines), 1)
        self.assertEqual(applied[0:2], [0xa0100000, 1])
        self.assertEqual(words[0x40], 0xb0000000)

    def test_completed_framebuffer_hash_and_padding(self):
        fb = bytearray(256)
        struct.pack_into('<I', fb, 32, 2 | 1 << 16)
        struct.pack_into('<I', fb, 132, 1 | 19 << 3 | 2 << 8)
        struct.pack_into('<QI', fb, 160, 0x100000000, 20)
        pixels = struct.pack('<3I', 0x12345678, 0x12345678, 0x12345678)
        rows = (pixels + bytes([0xa5]) * 8) * 2
        before = bytes(rows)
        result = snapshot.inspect_framebuffer_output(
            lambda va, n: rows[va - 0x100000000:va - 0x100000000 + n], fb, 1)
        self.assertEqual(result['pixels_sha256'], hashlib.sha256(pixels * 2).hexdigest())
        self.assertEqual(result['pixel_bytes'], 24)
        self.assertEqual(result['colors'], ['0x12345678'])
        self.assertFalse(result['all_zero'])
        self.assertFalse(result['scanout_verified'])
        self.assertEqual(rows, before)

    def test_failed_framebuffer_storage_retains_edge_tiles_and_crc(self):
        fb = bytearray(256)
        struct.pack_into('<I', fb, 32, 16 | 16 << 16)  # 17x17: four padded tiles.
        struct.pack_into('<QI', fb, 128, 0x2000, 24)
        struct.pack_into('<I', fb, 196, 1 | 19 << 3 | 1 << 8)
        struct.pack_into('<QI', fb, 224, 0x1000, 2112)
        reads = []
        def read(address, size):
            reads.append((address, size))
            return bytes([0xa5]) * size
        result = snapshot.inspect_framebuffer_storage(read, fb, 3)
        self.assertTrue(result['captured'])
        self.assertEqual(result['bytes'], 4096)
        self.assertFalse(result['rendering_verified'])
        self.assertEqual(reads, [(0x1000, 2048), (0x1840, 2048),
                                 (0x2000, 16), (0x2018, 16)])
        reads.clear()
        struct.pack_into('<I', fb, 32, 4095 | 4095 << 16)
        self.assertFalse(snapshot.inspect_framebuffer_storage(read, fb, 3)['captured'])
        self.assertEqual(reads, [])

    def test_shader_resources_vertex_and_tiler_layout_and_bounds(self):
        for job_type, draw_offset in ((5, 64), (7, 128)):
            memory = bytearray(0x6000)
            base = 0x100000000
            draw = draw_offset
            struct.pack_into('<Q', memory, draw + 56, base + 0x1000)
            struct.pack_into('<Q', memory, draw + 48, base + 0x2000)
            struct.pack_into('<Q', memory, draw + 72, base + 0x2100)
            struct.pack_into('<QII', memory, 0x1000, base + 0x3ff0, 0, 1)
            struct.pack_into('<I', memory, 0x1030, 2 << 15)
            memory[0x3ff0:0x4000] = bytes(range(16))
            before = bytes(memory)
            reads = []
            def read(va, size):
                reads.append((va, size))
                return bytes(memory[va - base:va - base + size])
            result = snapshot.inspect_shader_resources(read, base, job_type)
            blobs = {r['name']: r for r in result['resources']}
            self.assertEqual(blobs['job_descriptor']['size'], draw_offset + 128)
            self.assertEqual(blobs['shader_prefix']['size'], 16)
            self.assertEqual(blobs['shader_prefix']['data_hex'], bytes(range(16)).hex())
            self.assertEqual(blobs['push_uniforms']['size'], 16)
            self.assertEqual(blobs['attributes']['size'], 8)
            self.assertFalse(result['complete_program'])
            self.assertEqual(result['errors'], [])
            self.assertEqual(memory, before)
            self.assertLess(sum(size for _, size in reads), 65536)
            # Optional failed shader reads must not erase the valid job receipt.
            def failing(va, size):
                if va == base + 0x3ff0:
                    raise ValueError('unmapped shader')
                return read(va, size)
            result = snapshot.inspect_shader_resources(failing, base, job_type)
            self.assertEqual(result['errors'][0]['name'], 'shader_prefix')
            self.assertIn('unmapped', result['errors'][0]['error'])

    def test_texture_resource_prefixes_are_bounded_and_read_only(self):
        base = 0x100000000
        memory = bytearray(0x6000)
        struct.pack_into('<Q', memory, 128 + 56, base + 0x1000)
        struct.pack_into('<Q', memory, 128 + 32, base + 0x2000)
        struct.pack_into('<Q', memory, 128 + 40, base + 0x2100)
        struct.pack_into('<QII', memory, 0x1000, base + 0x3000, 0x10001, 0)
        struct.pack_into('<I', memory, 0x2008, 2 << 12)
        struct.pack_into('<Q', memory, 0x2010, base + 0x2200)
        struct.pack_into('<QII', memory, 0x2200, base + 0x4ff8, 128, 0)
        memory[0x4ff8:0x5000] = b'textures'
        before = bytes(memory)
        result = snapshot.inspect_shader_resources(
            lambda va, size: bytes(memory[va-base:va-base+size]), base, 7)
        blobs = {r['name']: r for r in result['resources']}
        self.assertEqual(blobs['textures[0]']['size'], 32)
        self.assertEqual(blobs['samplers[0]']['size'], 32)
        self.assertEqual(blobs['texture_surfaces[0]']['size'], 16)
        self.assertEqual(blobs['texture_data[0]_prefix']['data_hex'], b'textures'.hex())
        self.assertEqual(memory, before)
        self.assertFalse(result['complete_program'])
        self.assertEqual(result['errors'], [])

    def test_shader_attribute_and_uniform_data_prefixes(self):
        base = 0x100000000
        memory = bytearray(0x6000)
        # Vertex draw +64, renderer state +0x1000.
        for off, value in ((56, base + 0x1000), (64, base + 0x2000),
                           (72, base + 0x2100), (24, base + 0x2200)):
            struct.pack_into('<Q', memory, 64 + off, value)
        struct.pack_into('<QII', memory, 0x1000, base + 0x3000, 0, 1)
        struct.pack_into('<I', memory, 0x1010, 1)  # one UBO
        struct.pack_into('<QII', memory, 0x2000, (base + 0x4000) | 1, 16, 64)
        struct.pack_into('<Q', memory, 0x2200, ((base + 0x5000) << 8) | 1)
        before = bytes(memory)
        def read(va, size):
            return bytes(memory[va - base:va - base + size])
        result = snapshot.inspect_shader_resources(read, base, 5)
        blobs = {item['name']: item for item in result['resources']}
        self.assertEqual(blobs['attribute_data[0]_prefix']['va'], hex(base + 0x4000))
        self.assertEqual(blobs['attribute_data[0]_prefix']['size'], 64)
        self.assertEqual(blobs['uniform_data[0]_prefix']['va'], hex(base + 0x5000))
        self.assertEqual(blobs['uniform_data[0]_prefix']['size'], 32)
        self.assertEqual(result['errors'], [])
        self.assertEqual(bytes(memory), before)

    def test_capture_rejects_mmio_without_reading_it(self):
        lines = [f'gen5w-gpu-as: write offset=0x{reg:x} value=0x{value:08x}'
                 for reg, value in zip(snapshot.AS_REGS, (0x10100000, 0, 0, 0, 6, 0))]
        lines += ['gen5w-gpu-as: write offset=0x2418 value=0x00000001']
        lines += [f'gen5w-gpu-job: write offset=0x{0x1800 + reg:x} value=0x{value:08x}'
                  for reg, value in ((0x40, 0xb0000000), (0x44, 0),
                                     (0x50, 1), (0x54, 0), (0x58, 0))]
        class NoReadQMP:
            def command(self, *args):
                raise AssertionError('observer attempted a device/MMIO read')
        with tempfile.TemporaryDirectory() as output:
            with self.assertRaisesRegex(ValueError, 'outside board RAM'):
                snapshot.capture(NoReadQMP(), output, 0, '\n'.join(lines))

    def test_after_start_observation_distinguishes_execution_from_staging(self):
        pages, applied, words, read, _ = self.fixture()
        page = pages[0x1b0000000]
        page[:64] = bytes(64)
        struct.pack_into('<I', page, 0, 1)
        page[16] = 5 << 1 | 1
        result = snapshot.inspect_job(read, applied, words)
        self.assertFalse(result['gpu_execution'])
        result = snapshot.inspect_job(read, applied, words, after_start=True)
        self.assertTrue(result['gpu_execution'])
        self.assertIn('after START', result['observation'])
        struct.pack_into('<I', page, 0, 0x40)
        self.assertFalse(snapshot.inspect_job(read, applied, words, after_start=True)['gpu_execution'])
        with tempfile.TemporaryDirectory() as output:
            with self.assertRaisesRegex(ValueError, 'completed submission'):
                snapshot.capture(None, output, 1, '', after_start=True)

    def test_varying_output_capture_is_bounded_and_read_only(self):
        base = 0x100000000
        memory = bytearray(0x6000)
        for off, value in ((56, base + 0x1000), (80, base + 0x2000), (88, base + 0x2100)):
            struct.pack_into('<Q', memory, 64 + off, value)
        struct.pack_into('<QII', memory, 0x1000, base + 0x3000, 0, 1 << 16)
        struct.pack_into('<QII', memory, 0x2000, (base + 0x4000) | 1, 16, 64)
        memory[0x4000:0x4040] = bytes(range(64))
        before = bytes(memory)
        result = snapshot.inspect_shader_resources(lambda va, size: bytes(memory[va-base:va-base+size]), base, 5)
        blob = next(item for item in result['resources'] if item['name'] == 'varying_data[0]_prefix')
        self.assertEqual(blob['size'], 64)
        self.assertEqual(blob['data_hex'], bytes(range(64)).hex())
        self.assertEqual(memory, before)


if __name__ == '__main__':
    unittest.main()
