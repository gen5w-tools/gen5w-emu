#!/usr/bin/env python3
"""Exercise production GPU DMA, translation, pixels, faults and IRQs via qtest."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import tempfile
import time
from test_supervisor import QMP, connect


def bifrost_clause(fma, add, regs, flow, message=0, staging=0):
    """Synthetic one-tuple format-0 shader clause; Mesa mesa-24.3.0 ISA."""
    header = flow << 11 | staging << 18 | message << 35
    return struct.pack('<4I', 0x48 | add >> 17 | (regs & 0xffffff) << 8,
        regs >> 24 | (fma & 0x1fffff) << 11,
        fma >> 21 | (add & 0x1ffff) << 2 | (header & 0x1fff) << 19, header >> 13)


def bifrost_regs(r0, r1, r2, r3, ctrl, fau=0):
    return fau | r3 << 8 | r2 << 14 | r0 << 20 | r1 << 25 | ctrl << 31


def raster_scene(va, width=64, height=32, output=0x8000, padding=16):
    """Synthetic independent v7 triangle list and uniform FP16 red export."""
    job, state, viewport, ctx, fb, frag = (bytearray(n) for n in (256, 80, 32, 192, 192, 64))
    struct.pack_into('<I', job, 16, 1 | 7 << 1 | 1 << 16)
    struct.pack_into('<II', job, 32, 5, 0x28000000)
    struct.pack_into('<I', job, 40, 8)
    struct.pack_into('<I', job, 52, 5)
    struct.pack_into('<Q', job, 72, va + 0x4000)
    struct.pack_into('<I', job, 128, 0x23)
    for off, address in ((16, va + 0x5000), (48, va + 0x3000),
                         (56, va + 0x1000), (96, va + 0x3100)):
        struct.pack_into('<Q', job, 128 + off, address)
    struct.pack_into('<Q', state, 0, va + 0x2000)
    struct.pack_into('<I', state, 16, 2 << 8)
    struct.pack_into('<I', state, 32, 0x0700ffff)
    struct.pack_into('<I', state, 48, 0x8080)
    struct.pack_into('<4I', state, 64, 0x200, 0xf0122122, 0x19, 237 << 12)
    program = b''.join((
        bifrost_clause(0x701963, 0x3d96c, bifrost_regs(0, 0, 0, 0, 13, 128), 3),
        bifrost_clause(0x701963, 0x3d96d, bifrost_regs(0, 0, 0, 1, 13, 128), 3),
        bifrost_clause(0x701963, 0xca961, bifrost_regs(3, 60, 0, 48, 13, 8), 0, 9)))
    dims = width - 1 | (height - 1) << 16
    struct.pack_into('<I', viewport, 28, dims)
    struct.pack_into('<I', ctx, 12, dims)
    corners = ((0, 0), (width, 0), (width, height), (0, height))
    positions = b''.join(struct.pack('<4f', *corners[i], 0, 1) for i in (0, 1, 2, 0, 2, 3))
    struct.pack_into('<I', frag, 16, 1 | 9 << 1 | 1 << 16)
    struct.pack_into('<I', frag, 36, (width - 1) // 16 | ((height - 1) // 16) << 16)
    struct.pack_into('<Q', frag, 40, va + 0x6001)
    struct.pack_into('<I', fb, 32, dims)
    struct.pack_into('<I', fb, 40, dims)
    struct.pack_into('<IIQ', fb, 44, 8 << 9, 1 << 29, 0)
    struct.pack_into('<Q', fb, 56, va + 0x4000)
    struct.pack_into('<II', fb, 128, 1 << 26, 1 | 19 << 3 | 2 << 8 | 0x688 << 16)
    struct.pack_into('<QI', fb, 160, va + output, width * 4 + padding)
    return {0: job, 0x100: frag, 0x1000: state, 0x2000: program,
            0x3000: struct.pack('<II', 0x3c00, 0x3c000000),
            0x3100: viewport, 0x4000: ctx, 0x5000: positions, 0x6000: fb}


def point_store_scene(va):
    """A covered point writes blue FP16 uniforms for a later triangle."""
    job, state = bytearray(256), bytearray(64)
    struct.pack_into('<I', job, 16, 1 | 7 << 1 | 2 << 16)
    struct.pack_into('<I', job, 36, 0x28000000)
    struct.pack_into('<I', job, 40, 1)
    struct.pack_into('<f', job, 64, 1.0)
    struct.pack_into('<Q', job, 72, va + 0x4000)
    struct.pack_into('<I', job, 128, 0x803)
    for off, addr in ((16, va + 0x5400), (48, va + 0x3400),
                      (56, va + 0x1200), (96, va + 0x3100)):
        struct.pack_into('<Q', job, 128 + off, addr)
    struct.pack_into('<Q', state, 0, va + 0x2500)
    struct.pack_into('<I', state, 16, 0x08602201)
    struct.pack_into('<I', state, 32, 65535)
    struct.pack_into('<I', state, 48, 3 << 15 | 1 << 7)
    program = b''.join((
        bifrost_clause(0x70f02c, 0x3d964, bifrost_regs(0, 0, 0, 0, 9, 128), 3),
        bifrost_clause(0x701963, 0x7532c, bifrost_regs(0, 0, 0, 1, 13, 129), 3),
        bifrost_clause(0x70e41c, 0x62e6b, bifrost_regs(0, 0, 0, 0, 8, 130), 0, 6)))
    return {0x200: job, 0x1200: state, 0x2500: program,
            0x3400: struct.pack('<4IQ', 0x12340000, 0x56780000,
                                0xabcd3c00, 0xef013c00, va + 0x3000),
            0x5400: struct.pack('<4f', .25, .25, 0, 1)}


def texture_scene(va, width=64, height=32, output=0x8000, padding=16):
    scene = raster_scene(va, width, height, output, padding)
    job, state = scene[0], scene[0x1000]
    for off, addr in ((32, va + 0x5800), (40, va + 0x5900),
                      (80, va + 0x5600), (88, va + 0x5700)):
        struct.pack_into('<Q', job, 128 + off, addr)
    struct.pack_into('<II', state, 8, 0x10001, 0x10000)
    struct.pack_into('<I', state, 60, 0x4202)
    scene[0x2000] = b''.join((
        bifrost_clause(0x701963, 0xc8fc1, bifrost_regs(1, 60, 60, 60, 13, 5), 3, 13, 60),
        bifrost_clause(0x701963, 0xca961, bifrost_regs(3, 60, 0, 48, 13, 8), 0, 9)))
    scene[0x5500] = struct.pack('<6I', 0, 0x3c00, 0x3c003c00, 0, 0x3c003c00, 0x3c000000)
    scene[0x5600] = struct.pack('<QII', va + 0x5501, 4, 24)
    scene[0x5700] = struct.pack('<II', 207 << 22, 0)
    scene[0x5800] = struct.pack('<4IQII', 0x22 | 187 << 22, 1 | 1 << 16,
                               0x2688, 0, va + 0x5a00, 0, 0)
    scene[0x5900] = struct.pack('<8I', 0x5a899901, 0, 0, 0, 0, 0, 0, 0)
    scene[0x5a00] = struct.pack('<QII', va + 0x5b00, 16, 0)
    scene[0x5b00] = struct.pack('<8I', 0xff0000ff, 0xff00ff00, 0, 0, 0xffff0000, 0xffffffff, 0, 0)
    return scene


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--benchmark-iterations', type=int, default=0)
    args = parser.parse_args()
    qemu = args.qemu.resolve()
    args.output.mkdir(exist_ok=False, parents=True)
    with tempfile.TemporaryDirectory(prefix='g5w-gpu-execution-', dir=tempfile.gettempdir()) as tmp:
        root = Path(tmp)
        cmd = [str(qemu), '-M', 'gen5w-tcc803x-v1,diagnostic-psci=on',
               '-nodefaults', '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
               '-qmp', f'unix:{root}/qmp,server=on,wait=off',
               '-qtest', f'unix:{root}/qtest,server=on,wait=off',
               '-d', 'guest_errors,invalid_mem,unimp', '-D', str(args.output.resolve() / 'mmio.log')]
        with (args.output / 'host.log').open('w') as log:
            process = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
            qmp = None
            try:
                qmp = QMP(root / 'qmp')
                with connect(root / 'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)
                    def call(command):
                        peer.sendall(command.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply.split()
                    def write(address, value): call(f'writel {address:#x} {value:#x}')
                    def read(address): return int(call(f'readl {address:#x}')[1], 0)
                    def put(address, data):
                        for offset in range(0, len(data), 256):
                            chunk = data[offset:offset + 256]
                            call(f'write {address + offset:#x} {len(chunk):#x} 0x{chunk.hex()}')
                    def get(address, size):
                        return b''.join(bytes.fromhex(call(
                            f'read {address + offset:#x} {min(256, size - offset):#x}')[1][2:])
                            for offset in range(0, size, 256))
                    base, va, pa = 0x10100000, 0x100000000, 0x1a0010000
                    # Page tables in the high RAM bank; GPU virtual addresses exceed A32.
                    for i in range(4): put(pa + i * 4096, bytes(4096))
                    for address, entry in ((pa, pa + 0x1000 | 3),
                                           (pa + 0x1020, pa + 0x2000 | 3),
                                           (pa + 0x2000, pa + 0x3000 | 3)):
                        put(address, struct.pack('<Q', entry))
                    for i in range(16): put(pa + 0x3000 + i * 8,
                        struct.pack('<Q', pa + 0x10000 + i * 4096 | 0x443))
                    def physical(address): return pa + 0x10000 + address - va
                    def stage(slot, head, config=0):
                        bank = base + 0x1800 + slot * 0x80
                        for off, value in ((0x40, head & 0xffffffff), (0x44, head >> 32),
                                           (0x50, 1), (0x54, 0), (0x58, config)):
                            write(bank + off, value)
                    def start(slot): write(base + 0x1860 + slot * 0x80, 1)
                    for off, value in ((0x2400, pa & 0xffffffff), (0x2404, pa >> 32),
                                       (0x2430, 6), (0x2418, 1)):
                        write(base + off, value)
                    write(base + 0x2400, 0)  # staging changes must wait for UPDATE
                    write(0x17301114, 7)  # enable JOB/MMU/GPU GIC interrupts
                    def pending(): return read(0x17301214) & 7
                    def drain(): write(0x17301294, 7)
                    job = bytearray(64)
                    struct.pack_into('<I', job, 16, 1 | 9 << 1 | 1 << 16)
                    struct.pack_into('<IIQ', job, 32, 0, 1 << 16 | 3, va + 0x2003)
                    fb = bytearray(256)
                    struct.pack_into('<I', fb, 32, 63 | 31 << 16)
                    struct.pack_into('<I', fb, 40, 63 | 31 << 16)
                    struct.pack_into('<I', fb, 44, 8 << 9)
                    struct.pack_into('<I', fb, 48, (1 << 31) | (1 << 29) | (1 << 21))
                    struct.pack_into('<QI', fb, 128, va + 0x9000, 32)
                    struct.pack_into('<Q', fb, 176, 0xc0123456789abcde)
                    struct.pack_into('<II', fb, 192, 1 << 26, 1 | 19 << 3 | 2 << 8 | 0x688 << 16)
                    struct.pack_into('<QI', fb, 224, va + 0x4000, 272)
                    struct.pack_into('<4I', fb, 240, *([0x44332211] * 4))
                    put(physical(va + 0x1000), job)
                    put(physical(va + 0x2000), fb)
                    put(physical(va + 0x4000), bytes([0xaa]) * (32 * 272))
                    stage(0, va + 0x1000)
                    start(0)
                    assert read(base + 0x1000) == 1 and read(base + 0x100c) == 0
                    assert read(base + 0x1824) == 0 and read(base + 0x1800) == 0
                    assert read(base + 0x1840) == read(base + 0x1844) == 0
                    assert pending() == 0  # masked completion still retains RAWSTAT
                    write(base + 0x1008, 0xffffffff)
                    assert pending() == 1 and read(base + 0x100c) == 1
                    assert get(physical(va + 0x1000), 4) == struct.pack('<I', 1)
                    expected = (struct.pack('<I', 0x44332211) * 64 + bytes([0xaa]) * 16) * 32
                    pixels = get(physical(va + 0x4000), len(expected))
                    assert pixels == expected
                    assert get(physical(va + 0x9000), 64) == struct.pack('<Q', 0xc0123456789abcde) * 8
                    # START while this slot's done IRQ is pending must queue,
                    # not execute or consume, the complete NEXT configuration.
                    stage(0, va + 0x1000); start(0)
                    assert read(base + 0x1000) == 1 and read(base + 0x1010) == 0
                    assert read(base + 0x1840) == (va + 0x1000) & 0xffffffff
                    assert read(base + 0x1844) == (va + 0x1000) >> 32
                    assert read(base + 0x1800) == read(base + 0x1804) == 0
                    # An unrelated slot still executes and has independent W1C
                    # and snapshot state while slot 0 remains completion-gated.
                    stage(1, va + 0x1000); start(1)
                    assert read(base + 0x1000) == 3 and read(base + 0x18a4) == 0
                    write(base + 0x1004, 2)
                    assert read(base + 0x1000) == 1 and read(base + 0x1010) == 0
                    # Acknowledging DONE advances NEXT automatically.
                    # KBase still sees one remaining atom in the CLEAR snapshot.
                    assert read(base + 0x1860) == 1
                    write(base + 0x1004, 1)
                    assert read(base + 0x1000) == 1 and pending() == 1
                    assert read(base + 0x1840) == read(base + 0x1860) == 0
                    assert read(base + 0x1824) == 0 and read(base + 0x1010) == 1
                    write(base + 0x1004, 1); drain(); assert pending() == 0
                    assert read(base + 0x1010) == 0
                    # A canceled NEXT must not execute when DONE is cleared.
                    stage(0, va + 0x1000); start(0)
                    stage(0, va + 0x1000); start(0)
                    assert read(base + 0x1860) == 1
                    write(base + 0x1860, 0)
                    assert read(base + 0x1860) == 0
                    write(base + 0x1004, 1); drain(); assert pending() == 0
                    assert read(base + 0x1010) == 0
                    # The real vendor first framebuffer and metadata descriptor.
                    # This is a descriptor replay, not a captured destination-address fixture.
                    captured = json.loads((Path(__file__).resolve().parents[2] /
                        'tests/qemu/fixtures/mali-execution/framebuffer-observation.json').read_text())
                    stock_fb = bytearray.fromhex(captured['framebuffer_hex'])
                    # Keep formats, dimensions, flags, clear values and CRC signature;
                    # relocate only data pointers into this independent test's RAM.
                    struct.pack_into('<Q', stock_fb, 128, va + 0x9000)
                    struct.pack_into('<Q', stock_fb, 224, va + 0x4000)
                    # Test a 64x32 viewport to keep qtest transfer volume small.
                    struct.pack_into('<I', stock_fb, 32, 63 | 31 << 16)
                    struct.pack_into('<I', stock_fb, 40, 63 | 31 << 16)
                    struct.pack_into('<I', stock_fb, 136, 32)
                    struct.pack_into('<I', stock_fb, 232, 272)
                    put(physical(va + 0x2000), stock_fb)
                    put(physical(va + 0x1000), job)
                    stage(0, va + 0x1000); start(0)
                    assert read(base + 0x1824) == 0
                    assert get(physical(va + 0x4000), 256) == bytes(256)
                    assert get(physical(va + 0x9000), 64) == struct.pack('<Q', 0xc000000000000000) * 8
                    write(base + 0x1004, 1); drain()
                    # A valid CRC can coexist with a clear. The backend always
                    # writes color, even when hardware could skip matching tiles.
                    control, = struct.unpack_from('<I', stock_fb, 48)
                    struct.pack_into('<I', stock_fb, 48, control | 1 << 30)
                    put(physical(va + 0x2000), stock_fb)
                    put(physical(va + 0x4000), b'\xa5' * 256)
                    stage(0, va + 0x1000); start(0)
                    assert read(base + 0x1824) == 0
                    assert get(physical(va + 0x4000), 256) == bytes(256)
                    assert get(physical(va + 0x9000), 64) == struct.pack('<Q', 0xc000000000000000) * 8
                    write(base + 0x1004, 1); drain()
                    # Tiled clear: preserve unrelated tiles and tile-row padding.
                    tiled = bytearray(fb[:128] + fb[192:256])
                    struct.pack_into('<I', tiled, 48, 1 << 29)
                    struct.pack_into('<I', tiled, 132, 1 | 19 << 3 | 1 << 8 | 0x688 << 16)
                    struct.pack_into('<I', tiled, 168, 5120)
                    struct.pack_into('<I', tiled, 36, 16 | 16 << 16)
                    struct.pack_into('<I', tiled, 40, 47 | 31 << 16)
                    tiled_job = bytearray(job)
                    struct.pack_into('<Q', tiled_job, 40, va + 0x2001)
                    put(physical(va + 0x2000), tiled)
                    put(physical(va + 0x1000), tiled_job)
                    put(physical(va + 0x4000), bytes([0xaa]) * 10240)
                    stage(0, va + 0x1000); start(0)
                    assert read(base + 0x1824) == 0
                    expected_tiled = bytes([0xaa]) * 6144 + struct.pack('<I', 0x44332211) * 512 + bytes([0xaa]) * 2048
                    assert get(physical(va + 0x4000), 10240) == expected_tiled
                    write(base + 0x1004, 1); drain()
                    # A writable PTE mapping a later output page to MMIO must
                    # fail physical preflight before any pixels or CRC writes.
                    put(physical(va + 0x2000), fb)
                    put(physical(va + 0x1000), job)
                    put(physical(va + 0x4000), bytes([0xaa]) * (32 * 272))
                    put(physical(va + 0x9000), bytes([0xbb]) * 64)
                    put(pa + 0x3000 + 5 * 8, struct.pack('<Q', base | 0x443))
                    stage(0, va + 0x1000); start(0)
                    assert read(base + 0x1824) == 0x43
                    assert read(base + 0x241c) == 0x3d0
                    assert read(base + 0x2420) == 0x5000 and read(base + 0x2424) == 1
                    assert read(base + 0x2438) == base and read(base + 0x243c) == 0
                    assert read(base + 0x2000) == 1 << 16
                    assert get(physical(va + 0x4000), 32 * 272) == bytes([0xaa]) * (32 * 272)
                    assert get(physical(va + 0x9000), 64) == bytes([0xbb]) * 64
                    write(base + 0x1004, 1 << 16); write(base + 0x2004, 1 << 16); drain()
                    put(pa + 0x3000 + 5 * 8, struct.pack('<Q', physical(va + 0x5000) | 0x443))
                    # A real vertex job executes generated instructions and
                    # writes transformed attributes; no captured shader fixture.
                    vertex = bytearray(192)
                    struct.pack_into('<I', vertex, 16, 1 | 5 << 1 | 1 << 16)
                    struct.pack_into('<II', vertex, 32, 3, 0x28000000)
                    struct.pack_into('<I', vertex, 64, 2)
                    for off, address in ((48, va + 0x8080), (56, va + 0x2000),
                        (64, va + 0x8000), (72, va + 0x8020),
                        (80, va + 0x8040), (88, va + 0x8060)):
                        struct.pack_into('<Q', vertex, 64 + off, address)
                    state = bytearray(64)
                    struct.pack_into('<Q', state, 0, va + 0x3000)
                    struct.pack_into('<I', state, 12, 1 | 1 << 16)
                    struct.pack_into('<I', state, 48, 1 << 15 | 1 << 13 | 1 << 14)
                    resources = bytearray(256)
                    struct.pack_into('<QII', resources, 0, va + 0x9001, 16, 64)
                    struct.pack_into('<I', resources, 32, 191 << 22)
                    struct.pack_into('<QII', resources, 64, va + 0xa001, 16, 64)
                    struct.pack_into('<I', resources, 96, 191 << 22)
                    struct.pack_into('<2f', resources, 128, 2, 1)
                    shader = b''.join((
                        bifrost_clause(0x701963, 0x43808, bifrost_regs(2, 1, 0, 0, 8), 3, 2),
                        bifrost_clause(0x160, 0x3d964, bifrost_regs(0, 0, 0, 0, 9, 128), 3),
                        bifrost_clause(0x701963, 0xc0808, bifrost_regs(2, 1, 0, 0, 8), 3, 2, 58),
                        bifrost_clause(0x701963, 0xc9e88, bifrost_regs(5, 4, 60, 0, 12), 0, 6)))
                    inputs = b''.join(struct.pack('<4f', v - 1.25, 2.5 - v, .25, 1) for v in range(4))
                    transformed = b''.join(struct.pack('<4f', (v - 1.25) * 2 + 1, 2.5 - v, .25, 1) for v in range(4))
                    for offset, data in ((0x1000, vertex), (0x2000, state), (0x3000, shader),
                                         (0x8000, resources), (0x9000, inputs), (0xa000, b'\xa5' * 128)):
                        put(physical(va + offset), data)
                    stage(1, va + 0x1000); start(1)
                    assert read(base + 0x18a4) == 0 and read(base + 0x1000) == 2
                    assert get(physical(va + 0x1000), 4) == struct.pack('<I', 1)
                    assert get(physical(va + 0xa000), 128) == transformed + b'\xa5' * 64
                    write(base + 0x1004, 2); drain()
                    # Following unsupported tiler faults the submission while
                    # retaining the genuinely executed vertex's status/output.
                    struct.pack_into('<Q', vertex, 24, va + 0x1200)
                    tiler = bytearray(64)
                    struct.pack_into('<I', tiler, 16, 1 | 7 << 1 | 2 << 16)
                    put(physical(va + 0x1000), vertex); put(physical(va + 0x1200), tiler)
                    stage(1, va + 0x1000); start(1)
                    assert read(base + 0x18a4) == 0x40 and read(base + 0x1000) == 1 << 17
                    assert get(physical(va + 0x1000), 4) == struct.pack('<I', 1)
                    assert get(physical(va + 0x1200), 4) == struct.pack('<I', 0x40)
                    assert get(physical(va + 0xa000), 64) == transformed
                    write(base + 0x1004, 1 << 17); drain()
                    # An MMIO-backed output fails before any vertex writes.
                    struct.pack_into('<Q', vertex, 24, 0)
                    put(physical(va + 0x1000), vertex)
                    put(physical(va + 0xa000), b'\xa5' * 128)
                    put(pa + 0x3000 + 10 * 8, struct.pack('<Q', base | 0x443))
                    stage(1, va + 0x1000); start(1)
                    assert read(base + 0x18a4) == 0x43 and read(base + 0x241c) == 0x3d0
                    assert read(base + 0x2420) == 0xa000 and read(base + 0x2424) == 1
                    assert read(base + 0x2438) == base and read(base + 0x243c) == 0
                    assert read(base + 0x2000) == 1 << 16
                    assert get(physical(va + 0xa000), 128) == b'\xa5' * 128
                    write(base + 0x1004, 1 << 17); write(base + 0x2004, 1 << 16); drain()
                    put(pa + 0x3000 + 10 * 8, struct.pack('<Q', physical(va + 0xa000) | 0x443))
                    vertex_benchmark = None
                    if args.benchmark_iterations > 0:
                        started = time.perf_counter()
                        for _ in range(args.benchmark_iterations):
                            stage(1, va + 0x1000); start(1)
                            assert read(base + 0x18a4) == 0
                            write(base + 0x1004, 2)
                        elapsed = time.perf_counter() - started
                        assert get(physical(va + 0xa000), 64) == transformed
                        drain()
                        vertex_benchmark = dict(iterations=args.benchmark_iterations,
                            milliseconds_per_submission=elapsed * 1000 / args.benchmark_iterations,
                            workload='four-vertex synthetic affine shader, QEMU MMU/RAM adapter and qtest',
                            android_frame_rate=False)
                    # Opaque tiler geometry survives separate STARTs; the fragment
                    # submission writes actual colored pixels through QEMU RAM.
                    scene_with_dcds = raster_scene(va)
                    # Disabled frame shaders may retain a DCD address. It
                    # must neither reject the render nor read that address.
                    struct.pack_into('<Q', scene_with_dcds[0x6000], 24, 1 << 32)
                    for offset, data in scene_with_dcds.items():
                        put(physical(va + offset), data)
                    put(physical(va + 0x8000), b'\xa5' * (32 * 272))
                    stage(1, va); start(1)
                    assert read(base + 0x18a4) == 0
                    assert get(physical(va + 0x8000), 64) == b'\xa5' * 64
                    write(base + 0x1004, 2); drain()
                    stage(0, va + 0x100); start(0)
                    assert read(base + 0x1824) == 0 and read(base + 0x1000) == 1
                    triangle_pixels = get(physical(va + 0x8000), 32 * 272)
                    assert triangle_pixels == (struct.pack('<I', 0xff0000ff) * 64 + b'\xa5' * 16) * 32
                    write(base + 0x1004, 1); drain()
                    put(physical(va + 0x8000), b"\xa5" * (32 * 272))
                    stage(1, va); start(1); write(base + 0x1004, 2); drain()
                    write(base + 0x30, 1)
                    stage(0, va + 0x100); start(0)
                    assert read(base + 0x1824) == 0  # completed tiler RAM survives GPU reset
                    assert get(physical(va + 0x8000), 32 * 272) == triangle_pixels
                    write(base + 0x1004, 1); drain()
                    # One tile in the second row updates only its pixels.
                    partial = raster_scene(va)
                    struct.pack_into('<II', partial[0x100], 32, 1 | 1 << 16, 1 | 1 << 16)
                    for offset, data in partial.items():
                        put(physical(va + offset), data)
                    put(physical(va + 0x8000), b'\xa5' * (32 * 272))
                    stage(1, va); start(1); write(base + 0x1004, 2); drain()
                    stage(0, va + 0x100); start(0)
                    assert read(base + 0x1824) == 0
                    tile_row = b'\xa5' * 64 + struct.pack('<I', 0xff0000ff) * 16 + b'\xa5' * 144
                    assert get(physical(va + 0x8000), 32 * 272) == b'\xa5' * (16 * 272) + tile_row * 16
                    write(base + 0x1004, 1); drain()
                    # Ordered fragment stores remain deferred until fragment START.
                    for offset, data in raster_scene(va).items(): put(physical(va + offset), data)
                    for offset, data in point_store_scene(va).items(): put(physical(va + offset), data)
                    stage(1, va + 0x200); start(1)
                    assert read(base + 0x18a4) == 0
                    write(base + 0x1004, 2); drain()
                    assert get(physical(va + 0x3000), 8) == struct.pack('<II', 0x3c00, 0x3c000000)
                    stage(1, va); start(1)
                    assert read(base + 0x18a4) == 0
                    write(base + 0x1004, 2); drain()
                    stage(0, va + 0x100); start(0)
                    assert read(base + 0x1824) == 0 and read(base + 0x1000) == 1
                    assert get(physical(va + 0x3000), 8) == struct.pack('<II', 0, 0x3c003c00)
                    blue = get(physical(va + 0x8000), 32 * 272)
                    assert all(blue[y * 272:y * 272 + 256] == struct.pack('<I', 0xffff0000) * 64
                               for y in range(32))
                    write(base + 0x1004, 1); drain()
                    # The separate stock store-only pass has no color output.
                    scene = raster_scene(va)
                    struct.pack_into('<I', scene[0x6000], 48, 255)
                    struct.pack_into('<I', scene[0x6000], 132, 0x06880198)
                    struct.pack_into('<QI', scene[0x6000], 160, 0, 0)
                    for offset, data in scene.items(): put(physical(va + offset), data)
                    for offset, data in point_store_scene(va).items(): put(physical(va + offset), data)
                    put(physical(va + 0x8000), b'\xa5' * (32 * 272))
                    stage(1, va + 0x200); start(1)
                    assert read(base + 0x18a4) == 0
                    write(base + 0x1004, 2); drain()
                    stage(0, va + 0x100); start(0)
                    assert read(base + 0x1824) == 0 and read(base + 0x1000) == 1
                    assert get(physical(va + 0x3000), 8) == struct.pack('<II', 0, 0x3c003c00)
                    assert get(physical(va + 0x8000), 32 * 272) == b'\xa5' * (32 * 272)
                    write(base + 0x1004, 1); drain()
                    # A real fixed-function half-alpha blend uses the clear tile
                    # destination and retains FP16 alpha until framebuffer export.
                    blend_scene = raster_scene(va)
                    struct.pack_into('<4I', blend_scene[0x1000], 64,
                                     0xa01, 0xf0503503, 0x1a, 237 << 12)
                    struct.pack_into('<4I', blend_scene[0x6000], 176,
                                     *([0xff332211] * 4))
                    blend_scene[0x3000] = struct.pack('<II', 0x3c00, 0x38000000)
                    for offset, data in blend_scene.items(): put(physical(va + offset), data)
                    put(physical(va + 0x8000), b'\xa5' * (32 * 272))
                    stage(1, va); start(1)
                    assert read(base + 0x18a4) == 0
                    write(base + 0x1004, 2); drain()
                    stage(0, va + 0x100); start(0)
                    assert read(base + 0x1824) == 0
                    blended = get(physical(va + 0x8000), 32 * 272)
                    assert blended == (struct.pack('<I', 0xbf1a1188) * 64 + b'\xa5' * 16) * 32
                    write(base + 0x1004, 1); drain()
                    # A VAR preload in message 0 feeds interpolated FP16 into
                    # r0 even when the renderer has no textures or samplers.
                    scalar = raster_scene(va)
                    struct.pack_into('<I', scalar[0x1000], 12, 1 << 16)
                    struct.pack_into('<I', scalar[0x1000], 60, 0x201)
                    struct.pack_into('<QQ', scalar[0], 128 + 80, va + 0x5600, va + 0x5700)
                    scalar[0x2000] = scalar[0x2000][16:]  # Keep the preloaded red channel.
                    scalar[0x5500] = struct.pack('<6e', 0, 1, 1, 0, 1, 0)
                    scalar[0x5600] = struct.pack('<QII', va + 0x5501, 2, 12)
                    scalar[0x5700] = struct.pack('<II', 199 << 22, 0)
                    for offset, data in scalar.items():
                        put(physical(va + offset), data)
                    stage(1, va); start(1)
                    assert read(base + 0x18a4) == 0
                    write(base + 0x1004, 2); drain()
                    stage(0, va + 0x100); start(0)
                    assert read(base + 0x1824) == 0
                    row = b''.join(bytes((round((x + .5) * 255 / 64), 0, 0, 255))
                                   for x in range(64))
                    assert get(physical(va + 0x8000), 32 * 272) == (row + b'\xa5' * 16) * 32
                    write(base + 0x1004, 1); drain()
                    # Texture preloads interpolate actual vertex UVs and read
                    # sampled RAM through the production QEMU adapter.
                    for offset, data in texture_scene(va).items(): put(physical(va + offset), data)
                    put(physical(va + 0x8000), b'\xa5' * (32 * 272))
                    stage(1, va); start(1)
                    assert read(base + 0x18a4) == 0
                    write(base + 0x1004, 2); drain()
                    stage(0, va + 0x100); start(0)
                    assert read(base + 0x1824) == 0 and read(base + 0x1000) == 1
                    pixels = get(physical(va + 0x8000), 32 * 272)
                    colors = (0xff0000ff, 0xff00ff00, 0xffff0000, 0xffffffff)
                    expected = b''.join(b''.join(struct.pack('<I', colors[(y >= 16) * 2 + (x >= 32)])
                                                 for x in range(64)) + b'\xa5' * 16 for y in range(32))
                    assert pixels == expected
                    write(base + 0x1004, 1); drain()
                    # Explicit varying 5 -> TEXS -> packed half ADD -> export,
                    # with no texture preload and several declared resources.
                    put(physical(va + 0x1008), struct.pack('<II', 0x80008, 6 << 16))
                    put(physical(va + 0x103c), bytes(4))
                    put(physical(va + 0x1030), struct.pack('<I', 0xa080))
                    put(physical(va + 0x5700 + 5 * 8), struct.pack('<II', 207 << 22, 0))
                    explicit = b''.join((
                        bifrost_clause(0x701963, 0x50928, bifrost_regs(2, 1, 0, 48, 8, 0), 3, 1, 2),
                        bifrost_clause(0x701963, 0xda008, bifrost_regs(2, 3, 0, 48, 8, 0), 3, 3, 0),
                        bifrost_clause(0x6d9418, 0x3d964, bifrost_regs(0, 0, 0, 0, 9, 0), 3),
                        bifrost_clause(0x6d9418, 0x3d964, bifrost_regs(1, 1, 0, 1, 9, 0), 3),
                        bifrost_clause(0x701963, 0xc8fc1, bifrost_regs(1, 60, 60, 60, 13, 5), 3, 13, 60),
                        bifrost_clause(0x701963, 0xca961, bifrost_regs(3, 60, 0, 48, 13, 8), 0, 9)))
                    put(physical(va + 0x2000), explicit)
                    put(physical(va + 0x8000), b'\xa5' * (32 * 272))
                    stage(1, va); start(1)
                    assert read(base + 0x18a4) == 0
                    write(base + 0x1004, 2); drain()
                    stage(0, va + 0x100); start(0)
                    assert read(base + 0x1824) == 0
                    assert get(physical(va + 0x8000), 32 * 272) == expected
                    write(base + 0x1004, 1); drain()
                    # Render directly into low-bank display RAM, with the RT's
                    # ordinary BGRA swizzle matching VIOC's ARGB8888 fetch.
                    # No host pixel copy bridges the GPU and display devices.
                    scanout = 0x20010000
                    for page in range(8, 11):
                        put(pa + 0x3000 + page * 8,
                            struct.pack('<Q', scanout + (page - 8) * 4096 | 0x443))
                    put(scanout, b'\xa5' * (32 * 272))
                    put(physical(va + 0x6084), struct.pack('<I', 1 | 19 << 3 | 2 << 8 | 0x60a << 16))
                    stage(1, va); start(1)
                    assert read(base + 0x18a4) == 0
                    write(base + 0x1004, 2); drain()
                    stage(0, va + 0x100); start(0)
                    assert read(base + 0x1824) == 0
                    write(base + 0x1004, 1); drain()
                    for off, value in ((0x408, 64 | 32 << 16), (0x40c, scanout),
                                       (0x41c, 272), (0x400, (1 << 28) | 12)):
                        write(0x12000000 + off, value)
                    display = args.output.resolve() / 'gpu-scanout.ppm'
                    qmp.command('screendump', {'filename': str(display)})
                    rgb = display.read_bytes().split(b'\n255\n', 1)[1]
                    palette = (b'\xff\x00\x00', b'\x00\xff\x00', b'\x00\x00\xff', b'\xff\xff\xff')
                    expected_rgb = b''.join(palette[(y >= 16) * 2 + (x >= 32)]
                                            for y in range(32) for x in range(64))
                    assert rgb == expected_rgb
                    for page in range(8, 11):
                        put(pa + 0x3000 + page * 8,
                            struct.pack('<Q', physical(va + page * 4096) | 0x443))
                    put(physical(va + 0x6084), struct.pack('<I', 1 | 19 << 3 | 2 << 8 | 0x688 << 16))
                    # Reject MMIO texture input and keep every destination byte.
                    put(physical(va + 0x5a00), struct.pack('<QII', va + 0xb000, 16, 0))
                    put(pa + 0x3000 + 11 * 8, struct.pack('<Q', base | 0x443))
                    put(physical(va + 0x8000), b'\xa5' * (32 * 272))
                    stage(1, va); start(1)
                    assert read(base + 0x18a4) == 0
                    write(base + 0x1004, 2); drain()
                    stage(0, va + 0x100); start(0)
                    assert read(base + 0x1824) == 0x42 and read(base + 0x241c) == 0x2d0
                    assert read(base + 0x2420) == 0xb000 and read(base + 0x2424) == 1
                    assert read(base + 0x2438) == base and read(base + 0x243c) == 0
                    assert read(base + 0x2000) == 1 << 16
                    assert get(physical(va + 0x8000), 32 * 272) == b'\xa5' * (32 * 272)
                    write(base + 0x1004, 1 << 16); write(base + 0x2004, 1 << 16); drain()
                    put(pa + 0x3000 + 11 * 8, struct.pack('<Q', physical(va + 0xb000) | 0x443))
                    # Every advertised slot produces a real failed-job interrupt.
                    # Until that failure is acknowledged, even valid subsequent
                    # work stays queued and cannot overwrite the failed result.
                    good_job = bytearray(64)
                    struct.pack_into('<I', good_job, 16, 1 | 1 << 1 | 1 << 16)
                    job[16] = 4 << 1 | 1  # unsupported compute
                    put(physical(va + 0x1000), job)
                    put(physical(va + 0x1400), good_job)
                    # Clearing DONE may immediately expose a failure of the
                    # next atom. The snapshot counts it only once for KBase.
                    stage(0, va + 0x1400); start(0)
                    stage(0, va + 0x1000); start(0)
                    write(base + 0x1004, 1)
                    assert read(base + 0x1000) == 1 << 16
                    assert read(base + 0x1010) == 1
                    assert read(base + 0x1824) == 0x40
                    write(base + 0x1004, 1 << 16); drain()
                    assert pending() == 0 and read(base + 0x1010) == 0
                    for slot in range(3):
                        bank = base + 0x1800 + slot * 0x80
                        stage(slot, va + 0x1000); start(slot)
                        assert read(base + 0x1000) == 1 << (slot + 16)
                        assert read(bank + 0x24) == 0x40
                        assert read(base + 0x2000) == 0  # configuration failure is not MMU activity
                        assert pending() == 1
                        stage(slot, va + 0x1400); start(slot)
                        assert read(base + 0x1000) == 1 << (slot + 16)
                        assert read(bank + 0x24) == 0x40
                        assert read(bank) == (va + 0x1000) & 0xffffffff
                        assert read(bank + 4) == (va + 0x1000) >> 32
                        assert read(bank + 0x40) == (va + 0x1400) & 0xffffffff
                        assert read(bank + 0x44) == (va + 0x1400) >> 32
                        assert read(base + 0x1010) == 0
                        # The failure remains visible until acknowledged.
                        # Afterwards the queued atom starts without a START.
                        write(base + 0x1004, 1 << (slot + 16))
                        assert read(base + 0x1000) == 1 << slot
                        assert read(bank + 0x24) == 0 and read(bank) == 0
                        assert read(bank + 0x40) == read(bank + 0x44) == 0
                        assert read(base + 0x1010) == 1 << (slot + 16)
                        write(base + 0x1004, 1 << slot); drain()
                        assert pending() == 0 and read(base + 0x1010) == 0
                    # Invalid mapping: a genuine translation fault stays MMU
                    # PAGE_FAULT(0), with no secondary physical transaction.
                    put(pa + 0x3000 + 8, bytes(8))
                    write(base + 0x2008, 1)
                    stage(1, va + 0x1000); start(1)
                    assert read(base + 0x18a4) == 0x42
                    assert read(base + 0x241c) == 0x2c3
                    assert read(base + 0x2420) == 0x1000 and read(base + 0x2424) == 1
                    assert read(base + 0x2438) == read(base + 0x243c) == 0
                    assert read(base + 0x2000) == read(base + 0x200c) == 1
                    assert pending() == 3
                    write(base + 0x2004, 1 << 16)  # unrelated W1C preserves PAGE_FAULT(0)
                    assert read(base + 0x2000) == 1 and pending() == 3
                    write(base + 0x2004, 1); drain(); assert pending() == 1
                    write(base + 0x1004, 1 << 17); drain(); assert pending() == 0
                    # A level-one table pointing into GPU MMIO is BUS_ERROR(0).
                    # Preserve the original GPU VA and exact failing table PA;
                    # no recursive device access or framebuffer effect is allowed.
                    put(pa, struct.pack('<Q', base | 3))
                    write(base + 0x2008, 0x10001)
                    stage(2, va + 0x1000); start(2)
                    assert read(base + 0x1924) == 0x42
                    assert read(base + 0x241c) == 0x2d1
                    assert read(base + 0x2420) == 0x1000 and read(base + 0x2424) == 1
                    assert read(base + 0x2438) == base + 4 * 8 and read(base + 0x243c) == 0
                    assert read(base + 0x2000) == read(base + 0x200c) == 1 << 16
                    assert pending() == 3
                    write(base + 0x2004, 1)  # unrelated W1C preserves BUS_ERROR(0)
                    assert read(base + 0x2000) == 1 << 16 and pending() == 3
                    write(base + 0x2004, 1 << 16); drain(); assert pending() == 1
                    write(base + 0x1004, 1 << 18); drain(); assert pending() == 0
                    # A subsequent translation fault replaces all report metadata
                    # and raises PAGE_FAULT(0), without reviving the cleared bus bit.
                    put(pa, struct.pack('<Q', pa + 0x1000 | 3))
                    stage(1, va + 0x1000); start(1)
                    assert read(base + 0x18a4) == 0x42 and read(base + 0x241c) == 0x2c3
                    assert read(base + 0x2420) == 0x1000 and read(base + 0x2424) == 1
                    assert read(base + 0x2438) == read(base + 0x243c) == 0
                    assert read(base + 0x2000) == read(base + 0x200c) == 1
                    write(base + 0x2004, 1); write(base + 0x1004, 1 << 17); drain()
                    assert pending() == 0
                    write(base + 0x30, 1)  # device reset clears terminal execution state
                    assert not read(base + 0x1000) and not read(base + 0x2000)
                    assert all(read(base + 0x1824 + slot * 0x80) == 0 for slot in range(3))
                    assert read(base + 0x2438) == read(base + 0x243c) == 0
                    benchmark = None
                    raster_benchmark = None
                    texture_benchmark = None
                    if args.benchmark_iterations > 0:
                        # Real QEMU adapter, GPU MMU, pixels, CRC and IRQ writes;
                        # includes qtest roundtrips, excludes Android/scanout.
                        for i in range(4):
                            put(pa + 0x2000 + i * 8, struct.pack('<Q', pa + 0x3000 + i * 4096 | 3))
                            table = b''.join(struct.pack('<Q', physical(va + (i * 512 + j) * 4096) | 0x443)
                                             for j in range(512))
                            put(pa + 0x3000 + i * 4096, table)
                        put(pa, struct.pack('<Q', pa + 0x1000 | 3))
                        large_fb = bytearray(fb)
                        struct.pack_into('<I', large_fb, 32, 1919 | 719 << 16)
                        struct.pack_into('<I', large_fb, 40, 1919 | 719 << 16)
                        struct.pack_into('<QI', large_fb, 128, va + 0x700000, 960)
                        struct.pack_into('<QI', large_fb, 224, va + 0x10000, 7680)
                        large_job = bytearray(job)
                        large_job[16] = 9 << 1 | 1
                        struct.pack_into('<I', large_job, 36, 119 | 44 << 16)
                        put(physical(va + 0x2000), large_fb)
                        put(physical(va + 0x1000), large_job)
                        for off, value in ((0x2400, pa & 0xffffffff), (0x2404, pa >> 32),
                                           (0x2430, 6), (0x2418, 1)):
                            write(base + off, value)
                        started = time.perf_counter()
                        for _ in range(args.benchmark_iterations):
                            stage(0, va + 0x1000); start(0)
                            assert read(base + 0x1824) == 0
                            write(base + 0x1004, 1)
                        elapsed = time.perf_counter() - started
                        assert get(physical(va + 0x10000), 4) == struct.pack('<I', 0x44332211)
                        assert get(physical(va + 0x700000), 8) == struct.pack('<Q', 0xc0123456789abcde)
                        benchmark = dict(iterations=args.benchmark_iterations,
                            milliseconds_per_clear=elapsed * 1000 / args.benchmark_iterations,
                            workload='1920x720 RGBA8 + CRC, QEMU MMU/RAM adapter and qtest',
                            android_frame_rate=False)
                        for offset, data in raster_scene(va, 1920, 720, 0x10000, 0).items():
                            put(physical(va + offset), data)
                        started = time.perf_counter()
                        for _ in range(args.benchmark_iterations):
                            stage(1, va); start(1)
                            assert read(base + 0x18a4) == 0
                            write(base + 0x1004, 2)
                            stage(0, va + 0x100); start(0)
                            assert read(base + 0x1824) == 0
                            write(base + 0x1004, 1)
                        elapsed = time.perf_counter() - started
                        assert get(physical(va + 0x10000), 4) == struct.pack('<I', 0xff0000ff)
                        assert get(physical(va + 0x10000 + 1920 * 720 * 4 - 4), 4) == struct.pack('<I', 0xff0000ff)
                        raster_benchmark = dict(iterations=args.benchmark_iterations,
                            milliseconds_per_render=elapsed * 1000 / args.benchmark_iterations,
                            workload='1920x720 two red triangles, uniform shader, MMU/RAM, tiler+fragment IRQ and qtest',
                            android_frame_rate=False)
                        for offset, data in texture_scene(va, 1920, 720, 0x10000, 0).items():
                            put(physical(va + offset), data)
                        started = time.perf_counter()
                        for _ in range(args.benchmark_iterations):
                            stage(1, va); start(1)
                            assert read(base + 0x18a4) == 0
                            write(base + 0x1004, 2)
                            stage(0, va + 0x100); start(0)
                            assert read(base + 0x1824) == 0
                            write(base + 0x1004, 1)
                        elapsed = time.perf_counter() - started
                        for x, y, color in ((0, 0, 0xff0000ff), (1919, 0, 0xff00ff00),
                                             (0, 719, 0xffff0000), (1919, 719, 0xffffffff)):
                            assert get(physical(va + 0x10000 + (y * 1920 + x) * 4), 4) == struct.pack('<I', color)
                        texture_benchmark = dict(iterations=args.benchmark_iterations,
                            milliseconds_per_render=elapsed * 1000 / args.benchmark_iterations,
                            workload='1920x720 textured quad, nearest 2x2 RGBA8 source, QEMU MMU/RAM and qtest',
                            android_frame_rate=False)
                        put(physical(va + 0x1008), struct.pack('<II', 0x80008, 6 << 16))
                        put(physical(va + 0x103c), bytes(4))
                        put(physical(va + 0x1030), struct.pack('<I', 0xa080))
                        put(physical(va + 0x5700 + 5 * 8), struct.pack('<II', 207 << 22, 0))
                        put(physical(va + 0x2000), explicit)
                        started = time.perf_counter()
                        stage(1, va); start(1)
                        assert read(base + 0x18a4) == 0
                        write(base + 0x1004, 2)
                        stage(0, va + 0x100); start(0)
                        assert read(base + 0x1824) == 0
                        write(base + 0x1004, 1)
                        texture_benchmark['explicit_shader_milliseconds_per_render'] = (time.perf_counter() - started) * 1000
                        texture_benchmark['explicit_shader_iterations'] = 1
                        for x, y, color in ((0, 0, 0xff0000ff), (1919, 0, 0xff00ff00),
                                             (0, 719, 0xffff0000), (1919, 719, 0xffffffff)):
                            assert get(physical(va + 0x10000 + (y * 1920 + x) * 4), 4) == struct.pack('<I', color)


                    # Exercise the worker rather than the synchronous paused
                    # MMIO path. A VM stop drains accepted current jobs and
                    # preserves terminal IRQs and any accepted NEXT work.
                    write(base + 0x1004, 0x70007)
                    for i in range(4):
                        put(physical(va + 0x7000 + i * 64), good_job)
                    qmp.command('cont')
                    for slot in range(3):
                        stage(slot, va + 0x7000 + slot * 64)
                        start(slot)
                    stage(0, va + 0x70c0)
                    start(0)
                    qmp.command('stop')
                    assert read(base + 0x1000) == 7
                    assert read(base + 0x1860) == 1
                    assert get(physical(va + 0x70c0), 4) == bytes(4)
                    for i in range(3):
                        assert get(physical(va + 0x7000 + i * 64), 4) == struct.pack('<I', 1)
                    qmp.command('cont')
                    write(base + 0x1004, 1)
                    qmp.command('stop')
                    assert read(base + 0x1000) == 7
                    assert read(base + 0x1860) == 0
                    assert get(physical(va + 0x70c0), 4) == struct.pack('<I', 1)

                    # Capture the same boundary and physical preimages exposed
                    # to the supervisor. The first completion must be ignored.
                    parent = '/machine/unattached'
                    device, = (entry['name'] for entry in qmp.command('qom-list', {'path': parent})
                               if entry['type'] == 'child<gen5w-tcc803x-gpu-identity-status-storage>')
                    path = f'{parent}/{device}'
                    def set_observer(prop, value):
                        qmp.command('qom-set', dict(path=path, property=prop, value=value))
                    def observed(prop):
                        return qmp.command('qom-get', dict(path=path, property=prop))
                    head = va + 0x7300
                    set_observer('observe-job', 'completion:0:2:16')
                    for expected in range(2):
                        write(base + 0x1004, 0x70007)
                        put(physical(head), good_job)
                        stage(0, head)
                        start(0)
                        assert bool(observed('observed-job')) == bool(expected)
                    receipt = json.loads(observed('observed-job'))
                    assert receipt['result'] == 1 and int(receipt['head_va'], 0) == head
                    assert not receipt['truncated'] and receipt['pages'] >= 5
                    assert base64.b64decode(receipt['header']) == good_job[:32]
                    set_observer('observed-pages', '0')
                    pages = {int(item['pa'], 0): base64.b64decode(item['data'])
                             for item in json.loads(observed('observed-pages'))}
                    job_page = physical(head) & ~4095
                    assert pages[job_page][0x300:0x340] == good_job
                    assert get(physical(head), 4) == struct.pack('<I', 1)
                    set_observer('observe-job', 'off')
                    assert observed('observed-job') == ''
                    qmp.command('cont')
                    qmp.command('stop')

                    write(base + 0x1004, 0x70007)
                    set_observer('observe-job', 'fault:0:1:16')
                    stage(0, va + 0x20000)
                    start(0)
                    fault = json.loads(observed('observed-job'))
                    assert fault['submission'] > receipt['submission'] and fault['result'] >= 0x40
                    qmp.command('cont')
                    qmp.command('stop')

                    # The START observer retains the staged descriptor before
                    # the executor is allowed to modify it.
                    write(base + 0x1004, 0x70007)
                    put(physical(head), good_job)
                    set_observer('observe-job', 'start:0:1:16')
                    stage(0, head)
                    start(0)
                    started = json.loads(observed('observed-job'))
                    assert started['submission'] > fault['submission']
                    assert base64.b64decode(started['header']) == good_job[:32]
                    assert get(physical(head), 4) == bytes(4)
                    set_observer('observe-job', 'off')
                    qmp.command('cont')
                    qmp.command('stop')
                    assert get(physical(head), 4) == struct.pack('<I', 1)

                    # A demand-backed stencil target raises an MMU interrupt
                    # while the fragment remains active, including across pause.
                    write(base + 0x1004, 0x70007)
                    write(base + 0x2004, 0xffffffff)
                    write(base + 0x2008, 1)
                    for i in range(16):
                        put(pa + 0x3000 + i * 8, struct.pack('<Q', physical(va + i * 4096) | 0x443))
                    scene = raster_scene(va, width=32, height=16)
                    stencil_fb = bytearray(scene[0x6000][:128] + bytes(64) +
                                           scene[0x6000][128:])
                    struct.pack_into('<I', stencil_fb, 48, 1 << 29 | 1 << 21 | 1 << 8 | 0x81)
                    struct.pack_into('<I', stencil_fb, 140, 0x00140400)
                    struct.pack_into('<QI', stencil_fb, 160, va + 0xb000, 32 * 64)
                    scene[0x6000] = stencil_fb
                    struct.pack_into('<Q', scene[0x100], 40, va + 0x6003)
                    for offset, data in scene.items():
                        put(physical(va + offset), data)
                    stencil_page = physical(va + 0xb000)
                    stencil_pte = pa + 0x3000 + 11 * 8
                    put(stencil_page, b'\xa5' * 2048)
                    put(stencil_pte, struct.pack('<Q', 2))
                    put(physical(va + 0x8000), b'\xa5' * 2304)
                    stage(1, va); start(1)
                    assert read(base + 0x18a4) == 0
                    write(base + 0x1004, 2)
                    qmp.command('cont')
                    stage(0, va + 0x100); start(0)
                    deadline = time.monotonic() + 3
                    while not read(base + 0x200c) and time.monotonic() < deadline:
                        time.sleep(.001)
                    qmp.command('stop')
                    assert read(base + 0x200c) == 1
                    assert read(base + 0x241c) == 0x3c3
                    assert read(base + 0x2420) == 0xb000 and read(base + 0x2424) == 1
                    assert read(base + 0x1000) == 0
                    assert get(physical(va + 0x100), 4) == bytes(4)
                    assert get(physical(va + 0x8000), 2304) == b'\xa5' * 2304
                    put(stencil_pte, struct.pack('<Q', stencil_page | 0x443))
                    write(base + 0x2004, 1)
                    write(base + 0x2418, 4)  # FLUSH_PT resumes the stalled write.
                    qmp.command('cont')
                    qmp.command('stop')
                    assert read(base + 0x2000) == 0
                    assert read(base + 0x1000) == 1
                    assert get(physical(va + 0x100), 4) == struct.pack('<I', 1)
                    assert get(stencil_page, 2048) == bytes.fromhex('a5a5a581') * 512

                qmp.command('quit')
                process.wait(timeout=10)
            finally:
                if qmp: qmp.close()
                if process.poll() is None:
                    process.kill(); process.wait()
    result = dict(schema_version=1, qemu_sha256=hashlib.sha256(qemu.read_bytes()).hexdigest(),
                  passed=['RGBA8 pixels and stride padding', 'v7 clear CRC signature writes',
                          'stock descriptor format replay', 'tiled clears preserve other tiles and padding',
                          'physical preflight reports MMU BUS_ERROR(0) and exact FAULTEXTRA without pixel or CRC effects', 'high-PA tables and 33-bit VA',
                          'Bifrost affine vertex shader writes correct output and completion',
                          'executed vertex followed by truthful unsupported tiler fault',
                          'vertex MMIO output rejected before any varying writes',
                          'masked completion retained and later delivered', 'JOB GIC INTID160',
                          'DONE acknowledgement promotes NEXT exactly once, while canceled NEXT stays idle',
                          'running GPU worker drains on pause and promotes NEXT on acknowledgment',
                          'GPU observers select START, completion and fault and retain memory preimages',
                          'demand-backed stencil write stalls across pause and resumes after MMU flush',
                          'all three slots preserve failure until acknowledgement, then promote queued work',
                          'all three slots fault unsupported compute', 'MMU GIC INTID161',
                          'translation faults use PAGE_FAULT(0); table/data failures use BUS_ERROR(0) with exact VA and FAULTEXTRA',
                          'W1C preserves unrelated sources and subsequent faults replace report metadata', 'RAM-only access rejects MMIO PTE',
                          'GPU reset clears execution results and pending IRQs',
                          'separate tiler and fragment submissions render red triangle pixels',
                          'GPU reset preserves completed tiler output for fragment submission',
                          'deferred point stores feed later fragment uniforms and blue pixels',
                          'interpolated texture preloads produce exact quadrant pixels',
                          'explicit varying and TEXS messages with packed FP16 ADD produce exact quadrant pixels',
                          'fixed-function FP16 alpha blending produces exact pixels and preserves stride padding',
                          'real GPU output scanned by VIOC into exact RGB screenshot',
                          'store-only render pass completes with disabled null color output',
                          'MMIO texture input faults without output'],
                  pixels_sha256=hashlib.sha256(pixels).hexdigest(),
                  benchmark=benchmark, vertex_benchmark=vertex_benchmark, raster_benchmark=raster_benchmark, texture_benchmark=texture_benchmark, full_android_rendering=False)
    (args.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
