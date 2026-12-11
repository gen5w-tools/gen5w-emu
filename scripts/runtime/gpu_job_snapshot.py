#!/usr/bin/env python3
"""Read-only observer of a staged or completed Mali job at a stopped guest boundary.

This is a host diagnostic, not the GPU's MMU or execution engine. It reconstructs
AS0's last UPDATE from the MMIO trace and walks AArch64 4K tables in guest RAM.
No guest registers, RAM, page-table access bits or job status are modified.
"""
import hashlib
import json
from pathlib import Path
import re
import struct

PA_MASK = (1 << 40) - 1
PAGE_MASK = PA_MASK & ~0xfff
NEXT_REGS = (0x40, 0x44, 0x50, 0x54, 0x58, 0x5c, 0x70)
AS_REGS = (0x2400, 0x2404, 0x2408, 0x240c, 0x2430, 0x2434)


def decode_header(data):
    """Vendor job_descriptor_header and fragment_job, without payload execution."""
    if len(data) != 64:
        raise ValueError('expected a 64-byte job observation')
    status, incomplete, fault = struct.unpack_from('<IIQ', data)
    size64 = bool(data[16] & 1)
    job_type = data[16] >> 1
    index, dep1, dep2 = struct.unpack_from('<HHH', data, 18)
    next_job, = struct.unpack_from('<Q' if size64 else '<I', data, 24)
    decoded = dict(exception_status=hex(status), first_incomplete_task=incomplete,
                   fault_pointer=hex(fault), descriptor_64bit=size64, type=job_type,
                   type_name={1: 'null', 2: 'write_value', 3: 'cache_flush', 4: 'compute', 5: 'vertex', 7: 'tiler', 8: 'fused',
                              9: 'fragment'}.get(job_type, 'unknown'),
                   barrier=bool(data[17] & 1), index=index,
                   dependencies=[dep1, dep2], next_job=hex(next_job))
    if job_type == 9:
        minimum, maximum = struct.unpack_from('<II', data, 32)
        framebuffer, = struct.unpack_from('<Q' if size64 else '<I', data, 40)
        decoded['fragment'] = dict(
            tile_min=[minimum & 0xfff, (minimum >> 16) & 0xfff],
            tile_max=[maximum & 0xfff, (maximum >> 16) & 0xfff],
            framebuffer_tagged=hex(framebuffer), framebuffer_va=hex(framebuffer & ~0x3f),
            multiple_framebuffer=bool(framebuffer & 1))
    return decoded


def staged_state(trace, slot):
    if slot not in range(3):
        raise ValueError('only advertised slots 0..2 can be inspected')
    staging = [0] * 6
    applied = None
    words = {}
    for kind, offset, value in re.findall(
            r'gen5w-gpu-(as|job): write offset=0x([0-9a-f]+) value=0x([0-9a-f]+)', trace):
        offset, value = int(offset, 16), int(value, 16)
        if kind == 'as':
            if offset in AS_REGS:
                staging[AS_REGS.index(offset)] = value
            elif offset == 0x2418 and value == 1:
                applied = staging.copy()
        elif offset - 0x1800 - slot * 0x80 in NEXT_REGS:
            words[offset - 0x1800 - slot * 0x80] = value
    if applied is None or not all(reg in words for reg in (0x40, 0x44, 0x50, 0x54, 0x58)):
        raise ValueError('missing applied AS0 or incomplete job staging trace')
    return applied, words


def inspect_job(read_physical, applied, words, include_framebuffer=False,
                include_shader_resources=False, after_start=False):
    """Inspect one 64-byte header; reject unimplemented translation forms.

    kbase_mmu_mode_aarch64.c uses type 3 for tables and level-3 leaves.
    Blocks are deliberately outside this observer's initial 4K-page scope.
    The receipt is an address walk, not a GPU permission/execute validation.
    """
    tt = applied[0] | applied[1] << 32
    transcfg = applied[4] | applied[5] << 32
    if transcfg & 0xf != 6:
        raise ValueError('observer requires AArch64 4K translation mode (6)')
    head = words[0x40] | words[0x44] << 32
    if words[0x58] & 0xf:
        raise ValueError('only advertised AS0 can be inspected')
    if head == 0 or head + 63 >= 1 << 33 or head % 8:
        raise ValueError('job head is null, unaligned or outside the 33-bit GPU VA profile')
    if tt & ~PA_MASK:
        raise ValueError('translation table outside the 40-bit PA profile')
    walks = []

    def translate(va):
        table = tt & PAGE_MASK
        walk = []
        for level, shift in enumerate((39, 30, 21, 12)):
            address = table + ((va >> shift) & 0x1ff) * 8
            data = read_physical(address, 8)
            if len(data) != 8:
                raise ValueError('short page-table read')
            entry, = struct.unpack('<Q', data)
            walk.append(dict(level=level, pte_pa=hex(address), entry=hex(entry)))
            if entry & 3 != 3:
                raise ValueError(f'unsupported or invalid PTE at level {level}: {entry:#x}')
            table = entry & PAGE_MASK
        pa = table | (va & 0xfff)
        walks.append(dict(va=hex(va), pa=hex(pa), entries=walk))
        return pa

    def read_virtual(va, size):
        if va < 0 or va >= 1 << 33 or size > (1 << 33) - va:
            raise ValueError('resource outside the 33-bit GPU VA profile')
        data = bytearray()
        while len(data) < size:
            current = va + len(data)
            count = min(size - len(data), 4096 - (current & 0xfff))
            chunk = read_physical(translate(current), count)
            if len(chunk) != count:
                raise ValueError('short GPU resource read')
            data.extend(chunk)
        return bytes(data)

    header = read_virtual(head, 64)
    framebuffer = {}
    decoded = decode_header(header)
    if include_framebuffer and decoded["type"] == 9:
        va = int(decoded["fragment"]["framebuffer_va"], 16)
        if va + 255 >= 1 << 33:
            raise ValueError("framebuffer outside the 33-bit GPU VA profile")
        data = bytearray()
        while len(data) < 256:
            current = va + len(data)
            size = min(256 - len(data), 4096 - (current & 0xfff))
            chunk = read_physical(translate(current), size)
            if len(chunk) != size:
                raise ValueError("short framebuffer read")
            data.extend(chunk)
        framebuffer = dict(framebuffer_hex=data.hex())
        if struct.unpack_from('<I', header, 36)[0] & (1 << 31):
            map_address, map_stride = struct.unpack_from('<QI', header, 48)
            x1, y1 = decoded['fragment']['tile_max']
            y0 = decoded['fragment']['tile_min'][1]
            # Fragment bounds use 16x16 tiles, with one map bit per 32x32 block.
            row_size = x1 // 16 + 1
            tile_map = dict(va=hex(map_address), stride=map_stride)
            framebuffer['tile_enable_map'] = tile_map
            try:
                if (not 0 < map_address < 1 << 33 or not row_size <= map_stride <= 255
                        or x1 >= 256 or not y0 <= y1 < 256):
                    raise ValueError('invalid tile enable map bounds')
                tile_map['rows_hex'] = [
                    read_virtual(map_address + y * map_stride, row_size).hex()
                    for y in range(y0 // 2, y1 // 2 + 1)
                ]
            except ValueError as error:
                tile_map['error'] = str(error)
        if include_shader_resources:
            modes, = struct.unpack_from('<I', data)
            dcd, = struct.unpack_from('<Q', data, 24)
            framebuffer['pre_frame_shaders'] = {
                str(index): inspect_shader_resources(read_virtual, dcd + index * 128, None)
                for index in range(2)
                if dcd and ((modes >> (index * 3)) & 7) in (1, 2)
            }
        if after_start:
            framebuffer['framebuffer_storage'] = inspect_framebuffer_storage(
                read_virtual, bytes(data), int(decoded['fragment']['framebuffer_tagged'], 16))
        if after_start and decoded['exception_status'] == '0x1':
            framebuffer['framebuffer_output'] = inspect_framebuffer_output(read_virtual, bytes(data),
                int(decoded['fragment']['framebuffer_tagged'], 16))
    resources = {}
    if include_shader_resources and decoded['type'] in (4, 5, 7):
        resources['shader_resources'] = inspect_shader_resources(read_virtual, head, decoded['type'])
    if include_shader_resources or include_framebuffer:
        following = int(decoded['next_job'], 16)
        if following and following != head:
            try:
                next_header = decode_header(read_virtual(following, 64))
                resources['following_job'] = dict(head_va=hex(following), **next_header)
                if include_framebuffer and next_header['type'] == 9:
                    following_fb = read_virtual(int(next_header['fragment']['framebuffer_va'], 16), 256)
                    resources['following_framebuffer_hex'] = following_fb.hex()
                    if after_start and next_header['exception_status'] == '0x1':
                        resources['following_framebuffer_output'] = inspect_framebuffer_output(
                            read_virtual, following_fb, int(next_header['fragment']['framebuffer_tagged'], 16))
                if include_shader_resources and next_header['type'] in (4, 5, 7):
                    resources['following_shader_resources'] = inspect_shader_resources(
                        read_virtual, following, next_header['type'])
            except (ValueError, KeyError) as error:
                resources['following_job_error'] = str(error)
    rendered = bool(framebuffer.get('framebuffer_output', {}).get('supported_observation') and
                    int.from_bytes(bytes.fromhex(framebuffer['framebuffer_hex'])[56:64], 'little'))
    rendered |= bool(resources.get('following_framebuffer_output', {}).get('supported_observation') and
                     int.from_bytes(bytes.fromhex(resources['following_framebuffer_hex'])[56:64], 'little'))
    return dict(**framebuffer, **resources, schema_version=1,
                observation='submitted job, after START returned' if after_start else 'staged job, before START',
                address_space=0, head_va=hex(head),
                affinity=hex(words[0x50] | words[0x54] << 32),
                config=hex(words[0x58]), applied_as0=[hex(v) for v in applied],
                walks=walks, header_hex=header.hex(),
                header_sha256=hashlib.sha256(header).hexdigest(),
                decoded_header=decode_header(header),
                guest_memory_modified=False,
                gpu_execution=after_start and decoded['exception_status'] == '0x1',
                rendering=rendered,
                full_android_rendering=False)


def inspect_framebuffer_storage(read_virtual, fb, tagged):
    """Retain bounded destination/CRC pages for replay, without a render claim."""
    dims, = struct.unpack_from('<I', fb, 32)
    width, height = (dims & 65535) + 1, (dims >> 16) + 1
    rt_offset = 128 + (64 if tagged & 2 else 0)
    format_word, = struct.unpack_from('<I', fb, rt_offset + 4)
    output, stride = struct.unpack_from('<QI', fb, rt_offset + 32)
    block = (format_word >> 8) & 15
    if width > 4096 or height > 4096 or block not in (1, 2) or (format_word >> 3) & 31 != 19:
        return dict(captured=False, reason='requires bounded RGBA8 storage')
    rows = height if block == 2 else (height + 15) // 16
    row_bytes = width * 4 if block == 2 else ((width + 15) // 16) * 1024
    if stride < row_bytes or rows * row_bytes > 8 * 1024 * 1024:
        return dict(captured=False, reason='invalid stride or 8 MiB storage budget exceeded')
    try:
        digest = hashlib.sha256()
        for y in range(rows):
            data = read_virtual(output + y * stride, row_bytes)
            if len(data) != row_bytes:
                raise ValueError('short framebuffer storage read')
            digest.update(data)
        if tagged & 2:
            crc, crc_stride = struct.unpack_from('<QI', fb, 128)
            crc_bytes = ((width + 15) // 16) * 8
            if crc and crc_stride >= crc_bytes:
                for y in range((height + 15) // 16):
                    if len(read_virtual(crc + y * crc_stride, crc_bytes)) != crc_bytes:
                        raise ValueError('short CRC storage read')
        return dict(captured=True, bytes=rows * row_bytes, sha256=digest.hexdigest(),
                    rendering_verified=False)
    except (ValueError, KeyError) as error:
        return dict(captured=False, error=str(error))


def inspect_framebuffer_output(read_virtual, fb, tagged):
    """Hash completed linear RGBA8 framebuffer RAM; this does not prove scanout."""
    dims, = struct.unpack_from('<I', fb, 32)
    width, height = (dims & 65535) + 1, (dims >> 16) + 1
    rt_offset = 128 + (64 if tagged & 2 else 0)
    rt = fb[rt_offset:rt_offset + 64]
    format_word, = struct.unpack_from('<I', rt, 4)
    output, stride = struct.unpack_from('<QI', rt, 32)
    if width > 4096 or height > 4096 or (format_word >> 8) & 15 != 2 or stride < width * 4 or (format_word >> 3) & 31 != 19:
        return dict(supported_observation=False, reason='requires bounded linear RGBA8')
    digest = hashlib.sha256()
    colors, all_zero, color_count_bounded = set(), True, True
    for y in range(height):
        row = read_virtual(output + y * stride, width * 4)
        if len(row) != width * 4:
            raise ValueError('short framebuffer row')
        digest.update(row)
        all_zero = all_zero and not any(row)
        if color_count_bounded:
            colors.update(pixel[0] for pixel in struct.iter_unpack('<I', row))
            color_count_bounded = len(colors) <= 256
            if not color_count_bounded:
                colors.clear()
    return dict(supported_observation=True, width=width, height=height,
                output_va=hex(output), stride=stride, storage='linear four-byte color', format_word=hex(format_word),
                pixel_bytes=width * height * 4, pixels_sha256=digest.hexdigest(),
                all_zero=all_zero, colors=sorted(hex(c) for c in colors),
                color_count_bounded=color_count_bounded, scanout_verified=False)


def inspect_shader_resources(read_virtual, head, job_type):
    """Bounded read-only v7 draw/shader observation, never an execution result.

    For a pre-frame draw, head is the Draw address and job_type is None.
    Otherwise the Draw follows the job header at the offset defined by v7.xml.
    Shader has no length field, so retain only its first page fragment.
    """
    result = dict(layout='Mesa mesa-24.3.0 v7', complete_program=False,
                  guest_memory_modified=False, resources=[], errors=[])
    budget = 8 * 1024 * 1024

    def observe(name, address, size):
        nonlocal budget
        if not address or not size:
            return None
        if size > budget:
            result['errors'].append(dict(name=name, error='8 MiB capture budget exceeded'))
            return None
        budget -= size
        try:
            data = read_virtual(address, size)
            if len(data) != size:
                raise ValueError('short resource read')
        except (ValueError, KeyError) as error:
            result['errors'].append(dict(name=name, va=hex(address), error=str(error)))
            return None
        result['resources'].append(dict(name=name, va=hex(address), size=size,
            sha256=hashlib.sha256(data).hexdigest(), data_hex=data.hex()))
        return data

    if job_type is None:
        draw = observe('pre_frame_draw', head, 128)
        if draw is None:
            return result
    else:
        draw_offset = 128 if job_type == 7 else 64
        job = observe('job_descriptor', head, draw_offset + 128)
        if job is None:
            return result
        draw = job[draw_offset:draw_offset + 128]
        result['invocation_words'] = [hex(v) for v in struct.unpack_from('<II', job, 32)]
    if job_type is None or job_type == 7:
        observe('blend_descriptor[0]', struct.unpack_from('<Q', draw, 56)[0] + 64, 16)
    if job_type == 7:
        tiler_va = struct.unpack_from('<Q', job, 72)[0]
        tiler = observe('tiler_context', tiler_va, 192)
        if tiler:
            heap_va = struct.unpack_from('<Q', tiler, 24)[0]
            observe('tiler_heap', heap_va, 32)
        primitive = struct.unpack_from('<I', job, 40)[0]
        index_type = (primitive >> 8) & 7
        count = struct.unpack_from('<I', job, 52)[0] + 1
        if index_type in (1, 2, 3) and count <= 12288:
            observe('primitive_indices', struct.unpack_from('<Q', job, 56)[0],
                    count * (1 << (index_type - 1)))
        vertices = struct.unpack_from('<I', job, 32)[0] + 1
        if vertices <= 4096:
            observe('position_data_prefix', struct.unpack_from('<Q', draw, 16)[0],
                    min(vertices * 16, 4096))
    pointers = {name: struct.unpack_from('<Q', draw, offset)[0] for name, offset in (
        ('position', 16), ('uniform_buffers', 24), ('textures', 32), ('samplers', 40),
        ('push_uniforms', 48), ('state', 56), ('attribute_buffers', 64),
        ('attributes', 72), ('varying_buffers', 80), ('varyings', 88),
        ('viewport', 96), ('thread_storage', 112))}
    result['draw_pointers'] = {name: hex(va) for name, va in pointers.items()}
    state = observe('renderer_state', pointers['state'], 64)
    if state is None:
        return result
    shader, counts, io_counts = struct.unpack_from('<QII', state)
    result['shader_va'] = hex(shader)
    result['counts'] = dict(samplers=counts & 65535, textures=counts >> 16,
                            attributes=io_counts & 65535, varyings=io_counts >> 16)
    # Bifrost code is 16-byte aligned; reserved pointer bits are not silently
    # treated as code addresses. Every blob is named as a bounded prefix.
    if shader & 15:
        result['errors'].append(dict(name='shader_prefix', error='unaligned shader address'))
    else:
        observe('shader_prefix', shader, min(4096, 4096 - (shader & 4095)))
    uniforms = (struct.unpack_from('<I', state, 48)[0] >> 15) & 127
    observe('push_uniforms', pointers['push_uniforms'], uniforms * 8)
    # v7 texture/sampler descriptors are inline 32-byte records. Capture
    # bounded surface metadata and a prefix, never infer a complete texture.
    for index in range(min(counts >> 16, 16)):
        tex = observe(f'textures[{index}]', pointers['textures'] + index * 32, 32) if pointers['textures'] else None
        if tex:
            surface_va = struct.unpack_from('<Q', tex, 16)[0]
            surface = observe(f'texture_surfaces[{index}]', surface_va, 16)
            if surface:
                address, stride, surface_stride = struct.unpack('<QII', surface)
                layout = (struct.unpack_from('<I', tex, 8)[0] >> 12) & 15
                # Compressed/multiplanar layouts need their own extent rules.
                # A single-row surface never advances stride, so the driver may
                # leave it zero as don't-care; capture that one row at base.
                format_word, dims = struct.unpack_from('<II', tex)
                if job_type is None and (format_word & 0x3ff) == 0x42 and layout == 1 and stride == 1:
                    stride = surface_stride
                width, height = (dims & 65535) + 1, (dims >> 16) + 1
                rows = height if layout == 2 else (height + 15) // 16
                pixel_bytes = 1 if format_word >> 22 == 26 else 4
                row_bytes = width * pixel_bytes if layout == 2 else ((width + 15) // 16) * 256 * pixel_bytes
                stride_ok = stride >= row_bytes or (rows == 1 and stride == 0)
                if layout in (1, 2) and address and (stride or rows == 1):
                    observe(f'texture_data[{index}]_prefix', address,
                            min(stride or row_bytes, 4096 - (address & 4095)))
                    texture_kind = format_word & ~0x003ffc00
                    if (texture_kind in (0x22 | (187 << 22), 0x42 | (187 << 22),
                                         0x22 | (26 << 22), 0x42 | (26 << 22))
                            and width <= 4096 and height <= 4096
                            and stride_ok and rows * row_bytes <= budget):
                        for row in range(rows):
                            observe(f'texture_data[{index}]_row[{row}]',
                                    address + row * (stride or row_bytes), row_bytes)
    for index in range(min(counts & 65535, 16)):
        if pointers['samplers']:
            observe(f'samplers[{index}]', pointers['samplers'] + index * 32, 32)
    if (counts >> 16) > 16 or (counts & 65535) > 16:
        result['errors'].append(dict(name='texture_resources', error='descriptor count capped at 16'))
    # The attribute count is not the number of buffer descriptors. Capture only
    # the counted attribute metadata, leaving buffer extent discovery explicit.
    for name, buffers_name, count in (
            ('attributes', 'attribute_buffers', io_counts & 65535),
            ('varyings', 'varying_buffers', io_counts >> 16)):
        metadata = observe(name, pointers[name], min(count, 64) * 8)
        if count > 64:
            result['errors'].append(dict(name=name, error='descriptor count capped at 64'))
        indices = set()
        if metadata:
            indices = {struct.unpack_from('<I', metadata, off)[0] & 511
                       for off in range(0, len(metadata), 8)}
        for index in sorted(indices):
            descriptor = observe(f'{buffers_name}[{index}]', pointers[buffers_name] + index * 16,
                                 16) if pointers[buffers_name] else None
            if descriptor:
                encoded, stride, extent = struct.unpack('<QII', descriptor)
                address = encoded & ((1 << 56) - 1) & ~63
                # Only ordinary 1D attributes have this straightforward bound;
                # divisor/3D/special-ID descriptors need additional semantics.
                if encoded & 63 == 1 and address:
                    prefix = 'attribute_data' if name == 'attributes' else 'varying_data'
                    observe(f'{prefix}[{index}]_prefix', address,
                            min(extent, 4096 - (address & 4095)))
    ubo_count = struct.unpack_from('<I', state, 16)[0] & 255
    ubos = observe('uniform_buffer_descriptors', pointers['uniform_buffers'], min(ubo_count, 64) * 8)
    if ubos:
        for index in range(len(ubos) // 8):
            encoded, = struct.unpack_from('<Q', ubos, index * 8)
            address = (encoded >> 8) & ~15
            extent = ((encoded & 4095) + 1) * 16
            observe(f'uniform_data[{index}]_prefix', address,
                    min(extent, 4096 - (address & 4095)))
    if ubo_count > 64:
        result['errors'].append(dict(name='uniform_buffers', error='descriptor count capped at 64'))
    observe('viewport', pointers['viewport'], 32)
    observe('thread_storage', pointers['thread_storage'], 32)
    return result


def last_submitted_state(trace, slot):
    if slot not in range(3):
        raise ValueError('only advertised slots can be inspected')
    register = 0x1860 + slot * 0x80
    starts = list(re.finditer(
        rf'gen5w-gpu-job: write offset=0x{register:x} value=0x0*1\b', trace))
    if not starts:
        raise ValueError('no START for the requested producer slot')
    return staged_state(trace[:starts[-1].end()], slot)


def select_submission(trace, slot, after_start=False, on_fault=False):
    """Select the latest boundary event, never a stale failure in another slot."""
    if after_start:
        events = re.findall(r'gen5w-gpu-exec: slot=(\d+) result=0x([0-9a-f]+) ', trace)
        if not events:
            return False
        event_slot, result = events[-1]
        return int(event_slot) == slot and (not on_fault or int(result, 16) != 1)
    if on_fault:
        raise ValueError('fault selection requires after-START observation')
    return False


def capture(qmp, output, slot, trace, after_start=False):
    """Called only after the LK runner has stopped the guest."""
    submission = None
    if after_start:
        completed = re.findall(r'gen5w-gpu-exec: slot=(\d+) result=0x([0-9a-f]+) '
                               r'head=0x([0-9a-f]+) bytes-written=(\d+)', trace)
        if not completed or int(completed[-1][0]) != slot:
            raise ValueError('after-START observation requires a completed submission for the selected slot')
        event = completed[-1]
        submission = dict(slot=int(event[0]), result=hex(int(event[1], 16)),
                          terminal_head=hex(int(event[2], 16)), bytes_written=int(event[3]))
    output = Path(output)
    applied, words = staged_state(trace, slot)
    directory = output / 'gpu-job-memory'
    directory.mkdir()
    pages = {}

    def read_physical(address, size):
        # Avoid MMIO reads and side effects even for malformed guest tables.
        ranges = ((0x20000000, 0xc0000000), (0x1a0000000, 0x200000000))
        if not any(low <= address and address + size <= high for low, high in ranges):
            raise ValueError(f'GPU observer read outside board RAM: {address:#x}')
        page = address & ~0xfff
        if page not in pages:
            path = directory / f'{page:010x}.bin'
            result = qmp.command('human-monitor-command', {'command-line':
                f'pmemsave {page:#x} 4096 "{path}"'})
            if not path.exists() or path.stat().st_size != 4096:
                raise ValueError(f'GPU observer RAM capture failed: {result}')
            pages[page] = path.read_bytes()
        start = address - page
        return pages[page][start:start + size]

    def inspect_chain(chain_as, chain_words):
        nodes = []
        current = dict(chain_words)
        seen = set()
        for _ in range(256):
            head = current[0x40] | current[0x44] << 32
            if head in seen:
                raise ValueError('cycle in captured GPU submission chain')
            seen.add(head)
            node = inspect_job(read_physical, chain_as, current,
                               include_framebuffer=True, include_shader_resources=True,
                               after_start=True)
            nodes.append(node)
            following = int(node['decoded_header']['next_job'], 16)
            if not following:
                return nodes
            current[0x40], current[0x44] = following & 0xffffffff, following >> 32
        raise ValueError('captured GPU chain exceeds executor limit')

    receipt = inspect_job(read_physical, applied, words, include_framebuffer=True,
                          include_shader_resources=True, after_start=after_start)
    if after_start:
        try:
            receipt['submission_chain'] = inspect_chain(applied, words)
        except (ValueError, KeyError) as error:
            receipt['submission_chain_error'] = str(error)
    # A fragment can depend on point-store shaders staged by the most
    # recent tiler submission. Observe its bounded resources at the same stop,
    # but never walk it through a different address space's tables.
    if after_start and slot == 0:
        producer_key = 'latest_tiler_at_completion' if submission['result'] == '0x1' else 'latest_tiler_at_fault'
        try:
            tiler_as, tiler_words = last_submitted_state(trace, 1)
            if tiler_as != applied:
                raise ValueError('latest tiler used a different applied address space')
            receipt[producer_key + '_chain'] = inspect_chain(tiler_as, tiler_words)
            receipt[producer_key] = inspect_job(read_physical, tiler_as, tiler_words,
                include_shader_resources=True, after_start=True)
        except (ValueError, KeyError) as error:
            receipt[producer_key + '_error'] = str(error)
    receipt['slot'] = slot
    if submission is not None:
        receipt['submission'] = submission
    receipt['memory_pages'] = [dict(pa=hex(pa), file=f'gpu-job-memory/{pa:010x}.bin',
        sha256=hashlib.sha256(data).hexdigest()) for pa, data in sorted(pages.items())]
    (output / 'gpu-job.json').write_text(json.dumps(receipt, indent=2) + '\n')
    return receipt
