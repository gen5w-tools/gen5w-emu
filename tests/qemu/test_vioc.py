#!/usr/bin/env python3
"""QEMU integration: VIOC MMIO, reset, display cadence and GIC delivery."""
import argparse
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import time
from test_supervisor import QMP


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    args = ap.parse_args()
    args.output.mkdir(exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='g5w-vioc-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        (root / "spin.bin").write_bytes(bytes.fromhex("00000014"))  # A64 B .
        command = [str(args.qemu.resolve()), '-M', 'gen5w-tcc803x-v1,diagnostic-psci=on',
                   '-accel', 'tcg,thread=single', '-m', '4G', '-nodefaults',
                   '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
                   '-device', f'loader,file={root}/spin.bin,addr=0x20000000,cpu-num=0,force-raw=on',
                   '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                   '-qtest', f'unix:{root}/qtest,server=on,wait=off']
        with (args.output / 'host.log').open('w') as log:
            process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
            try:
                qmp = QMP(root / 'qmp')
                with socket.socket(socket.AF_UNIX) as peer:
                    peer.settimeout(5)
                    peer.connect(str(root / 'qtest'))
                    stream = peer.makefile('rwb', buffering=0)
                    def call(command):
                        stream.write(command.encode() + b'\n')
                        response = stream.readline().decode().strip()
                        assert response.startswith('OK'), response
                        return response
                    def read(addr):
                        return int(call(f'readl {addr:#x}').split()[1], 0)
                    def write(addr, value):
                        call(f'writel {addr:#x} {value:#x}')
                    base = 0x12000000
                    # DT vioc_intr: SPI119..122 => INTID151..154.
                    vioc_irq_bits = 0xf << 23
                    # SDK vioc_wmix.h places 24-bit ROP patterns at 0x4c/0x5c/0x6c.
                    # Check every bank, including masking and zero reset state.
                    mpat_offsets = (0x4c, 0x5c, 0x6c)
                    for bank in range(7):
                        wmix = base + 0x1800 + bank * 0x100
                        for pattern, offset in enumerate(mpat_offsets):
                            assert read(wmix + offset) == 0
                            value = (0xff000000 | (bank + 1) << 16 |
                                     (pattern + 1) << 8 | (0x40 + bank))
                            write(wmix + offset, value)
                            assert read(wmix + offset) == (value & 0x00ffffff)
                        write(wmix + 0x38, 0xffffffff)  # MSTS is W1C
                        assert read(wmix + 0x38) == 0
                        write(wmix + 0x3c, 0xffffffff)  # MIRQMSK is five bits
                        assert read(wmix + 0x3c) == 0x1f
                    # Stock test_registers probes WMIX offset 0x0c as RW.
                    write(base + 0x1d0c, 0x5a5aa5a5)
                    assert read(base + 0x1d0c) == 0x5a5aa5a5
                    # The first word beyond MPAT2 remains unmapped.
                    write(base + 0x1870, 0xffffffff)
                    assert read(base + 0x1870) == 0
                    survivor = read(base + 0x1d5c)
                    write(base + 0xa0dc, 1 << 15)  # soft-reset WMIX6 only
                    for offset in mpat_offsets:
                        assert read(base + 0x1e00 + offset) == 0
                    assert read(base + 0x1d5c) == survivor
                    for offset in (0xa000, 0xa004, 0xa008, 0x50, 0x150, 0x250,
                                   *[0x2840 + i*0x100 for i in range(9)],
                                   *[0x4060 + i*0x1000 for i in range(4)]):
                        assert read(base + offset) == 0
                    # Four independent output groups, each with three select
                    # words and shared MASKSET/MASKCLR latch aliases.
                    select_values = {}
                    mask_values = {}
                    for group in range(4):
                        cfg = base + 0xa400 + group * 0x30
                        for i in range(3):
                            select_values[group, i] = 0x10203040 + 0x100 * group + i
                            mask_values[group, i] = 0xffffffff & ~(0x55 + group + i)
                            write(cfg + 4*i, select_values[group, i])
                            write(cfg + 0x10 + 4*i, 0xffffffff)
                            write(cfg + 0x20 + 4*i, 0x55 + group + i)
                    for group in range(4):
                        cfg = base + 0xa400 + group * 0x30
                        for i in range(3):
                            assert read(cfg + 4*i) == select_values[group, i]
                            assert read(cfg + 0x10 + 4*i) == mask_values[group, i]
                            assert read(cfg + 0x20 + 4*i) == mask_values[group, i]
                            write(cfg + 0x20 + 4*i, 0xffffffff)
                    for i in range(3):
                        write(base + 0x54 + i*0x100, 0x3f)
                        write(base + 0x50 + i*0x100, 0x3f)
                        assert read(base + 0x50 + i*0x100) == 0
                    for offset, value in ((0xb4, 0x11223344), (0xb8, 0xaabbccdd),
                                          (0x118, 0x3f), (0x11c, 0x3f),
                                          (0x42c, 0x7f), (0x490, 0x7f), (0x52c, 0x23),
                                          (0x28ac, 0x3ff), (0x28a8, 0x3ff),
                                          (0x4448, 0xf), (0x4830, 0xf), (0x4c18, 0xf)):
                        write(base + offset, value)
                        assert read(base + offset) == value
                    write(base + 0x283c, 0x20030000)  # SBASE
                    write(base + 0x2844, 0x3ff)  # real mask
                    assert read(base + 0x283c) == 0x20030000
                    assert read(base + 0x2844) == 0x1ff
                    write(base + 0x2840, 0xffffffff)
                    assert read(base + 0x2840) == 0
                    # WDMA9-11 have independent high windows, not aliases of
                    # WDMA0-2. Exercise the common field masks and local W1C
                    # status without manufacturing high-channel completion.
                    high_values = (0x21000000, 0x21010000, 0x21020000)
                    low_values = (0x22000000, 0x22010000, 0x22020000)
                    for i in range(3):
                        high = base + 0x14000 + i * 0x100
                        low = base + 0x2800 + i * 0x100
                        assert read(high) == 0
                        assert read(high + 0x40) == 0
                        assert read(high + 0x44) == 0
                        write(high, 0xffffffff)
                        assert read(high) == 0xb9cf779f
                        write(high + 0x3c, high_values[i])
                        write(high + 0x44, 0xffffffff)
                        assert read(high + 0x3c) == high_values[i]
                        assert read(high + 0x44) == 0x1ff
                        write(high + 0x40, 0xffffffff)
                        assert read(high + 0x40) == 0
                        write(low + 0x3c, low_values[i])
                        write(low + 0x44, 0x55 + i)
                        assert read(high + 0x3c) == high_values[i]
                        assert read(high + 0x44) == 0x1ff
                    # Keep the gap after WDMA8 and both sides of the high
                    # windows strict; only the three 0x100-byte windows exist.
                    for offset in (0x3100, 0x13ffc, 0x14300):
                        write(base + offset, 0xffffffff)
                        assert read(base + offset) == 0
                    # PWDN3 is storage only. SWR4 resets selected high WDMA
                    # channels without touching low channels or PWDN3.
                    assert read(base + 0xa1a4) == 0
                    write(base + 0xa1a0, 0xa5a50707)
                    assert read(base + 0xa1a0) == 0xa5a50707
                    for i in range(3):
                        assert read(base + 0x1403c + i * 0x100) == high_values[i]
                    write(base + 0xa1a4, 1 << 1)
                    assert read(base + 0xa1a4) == 1 << 1
                    for i in range(3):
                        high = base + 0x14000 + i * 0x100
                        low = base + 0x2800 + i * 0x100
                        expected = 0 if i == 1 else high_values[i]
                        assert read(high) == (0 if i == 1 else 0xb9cf779f)
                        assert read(high + 0x3c) == expected
                        assert read(high + 0x44) == (0 if i == 1 else 0x1ff)
                        assert read(low + 0x3c) == low_values[i]
                        assert read(low + 0x44) == 0x55 + i
                    assert read(base + 0xa1a0) == 0xa5a50707
                    write(base + 0xa1a4, 0)
                    # SWR1 retains its low-only behavior.
                    write(base + 0xa0dc, 1)
                    assert read(base + 0x283c) == 0
                    assert read(base + 0x2844) == 0
                    assert read(base + 0x1403c) == high_values[0]
                    assert read(base + 0x1423c) == high_values[2]
                    # Refill high state, then prove that all high channels and
                    # both config registers return to zero on system reset.
                    for i in range(3):
                        high = base + 0x14000 + i * 0x100
                        write(high, 0xffffffff)
                        write(high + 0x3c, high_values[i])
                        write(high + 0x44, 0x1ff)
                    write(base + 0xa1a4, 1 << 2)
                    assert read(base + 0x1423c) == 0
                    assert read(base + 0x1403c) == high_values[0]
                    write(base + 0x1423c, high_values[2])
                    write(base + 0x14244, 0x1ff)
                    # Scaler control/geometry/path storage used by the HWC
                    # overlay path, including W1C status and per-channel reset.
                    for off, value in ((0x2100, 0xc0010001),
                                       (0x2108, 0x02d00780),
                                       (0x210c, 0x02d00780),
                                       (0x2110, 0x00000000),
                                       (0x2114, 0x02d00780),
                                       (0x211c, 0x0f),
                                       (0xa040, 0x00010000),
                                       (0xa048, 0x8002001c)):
                        write(base + off, value)
                        assert read(base + off) == value
                    write(base + 0xa048, 0x1c)
                    assert read(base + 0xa048) == 0x1c
                    write(base + 0x2118, 0x0f)
                    assert read(base + 0x2118) == 0
                    write(base + 0x2000, 1)
                    write(base + 0xa12c, 1 << 17)
                    assert read(base + 0x2100) == 0
                    assert read(base + 0x2000) == 1
                    write(base + 0xa12c, 1 << 16)
                    assert read(base + 0x2000) == 0
                    # Enable all four DT routes, then verify masked silence.
                    write(0x17301110, vioc_irq_bits)
                    assert read(0x17301210) & vioc_irq_bits == 0
                    write(base + 0xa410, 0x12345678)
                    qmp.command('system_reset')
                    for group in range(4):
                        cfg = base + 0xa400 + group * 0x30
                        for i in range(3):
                            assert read(cfg + 4*i) == 0
                            assert read(cfg + 0x10 + 4*i) == 0xffffffff
                            assert read(cfg + 0x20 + 4*i) == 0xffffffff
                    assert read(0x17301210) & vioc_irq_bits == 0
                    assert read(base + 0x54) == 0
                    assert read(base + 0x50) == 0
                    assert read(base + 0xa1a0) == 0
                    assert read(base + 0xa1a4) == 0
                    for i in range(3):
                        high = base + 0x14000 + i * 0x100
                        for offset in (0, 0x3c, 0x40, 0x44):
                            assert read(high + offset) == 0
                    for bank in range(7):
                        wmix = base + 0x1800 + bank * 0x100
                        for offset in mpat_offsets:
                            assert read(wmix + offset) == 0
                        assert read(wmix + 0x38) == 0
                        assert read(wmix + 0x3c) == 0
                    for offset in (0xb4, 0xb8, 0x118, 0x11c, 0x490, 0x28ac, 0x4448, 0x4830):
                        assert read(base + offset) == 0
                    for offset in (0x42c, 0x52c, 0x72c, 0x132c):
                        assert read(base + offset) == 0x7f
                    # The owned A64 loop advances QEMU virtual time without
                    # vendor software. Mask globally before enabling scan timing.
                    write(0x17301110, vioc_irq_bits)
                    write(base + 0x54, 0x37)  # only RU unmasked
                    write(base, 0x101)
                    qmp.command('cont')
                    deadline = time.monotonic() + 3
                    while not (read(base + 0x50) & 8):
                        assert time.monotonic() < deadline, 'display timer never fired'
                        time.sleep(.01)
                    qmp.command('stop')
                    assert read(base + 0xa000) == 1
                    assert read(base + 0xa010) == 1
                    assert read(0x17301210) & vioc_irq_bits == 0
                    # The same persistent display source reaches exactly one
                    # DT route at a time in both raw and synchronized modes.
                    for group in range(4):
                        cfg = base + 0xa400 + group * 0x30
                        irq_bit = 1 << (23 + group)
                        for select in (0, 1):
                            write(cfg, select)
                            write(0x17301290, vioc_irq_bits)
                            write(cfg + 0x20, 1)
                            pending = read(0x17301210) & vioc_irq_bits
                            assert pending & irq_bit
                            assert pending & (vioc_irq_bits ^ irq_bit) == 0
                            write(cfg + 0x10, 1)
                            assert read(base + 0x50) & 8  # masked status persists
                            write(0x17301290, vioc_irq_bits)
                            assert read(0x17301210) & vioc_irq_bits == 0
                    # Group 0 retains pending-unmask delivery on SPI119.
                    write(base + 0xa420, 1)
                    assert read(0x17301210) & (1 << 23)
                    # Local masking deasserts the source while status persists.
                    write(base + 0x54, 0x3f)
                    write(0x17301290, 1 << 23)  # clear GIC latched pending
                    assert read(base + 0xa000) == 0
                    assert read(0x17301210) & (1 << 23) == 0
                    write(base + 0x54, 0x37)
                    assert read(0x17301210) & (1 << 23)
                    write(base + 0x50, 8)
                    write(0x17301290, 1 << 23)
                    assert read(base + 0x50) == 6
                    assert read(base + 0xa000) == 0
                    assert read(0x17301210) & (1 << 23) == 0
                    write(base, 0)  # LEN 1->0 requests one DD at the next edge
                    qmp.command('cont')
                    deadline = time.monotonic() + 3
                    while not (read(base + 0x50) & 0x10):
                        assert time.monotonic() < deadline, 'disable done never fired'
                        time.sleep(.001)
                    qmp.command('stop')
                    write(base + 0x50, 0x3f)
                    qmp.command('cont')
                    time.sleep(.08)
                    qmp.command('stop')
                    assert read(base + 0x50) == 0
                    # Actual display readback from an owned 4x2 RGB fixture,
                    # including row padding and later source rejection.
                    for off, value in ((0, 0xffff0000), (4, 0xff00ff00),
                                       (8, 0xff0000ff), (12, 0xffffffff),
                                       (32, 0xffffffff), (36, 0xff0000ff),
                                       (40, 0xff00ff00), (44, 0xffff0000)):
                        write(0x20010000 + off, value)
                    for off, value in ((0x408, 4 | 2 << 16), (0x40c, 0x20010000),
                                       (0x41c, 32), (0x400, (1 << 28) | 12)):
                        write(base + off, value)
                    frame = args.output.resolve() / 'scanout.ppm'
                    qmp.command('screendump', {'filename': str(frame)})
                    pixels = frame.read_bytes().split(b'\n255\n', 1)[1]
                    assert pixels == bytes.fromhex('ff0000 00ff00 0000ff ffffff ffffff 0000ff 00ff00 ff0000')
                    # With display timing active, changing BASE is staged
                    # until RDMA UPD commits it at a VSF/RU boundary.
                    alternate = args.output.resolve() / 'scanout-flip.ppm'
                    for off in (0, 4, 8, 12, 32, 36, 40, 44):
                        write(0x20011000 + off, 0xff000000)

                    def next_scanout():
                        write(base + 0x50, 0x3f)
                        qmp.command('cont')
                        deadline = time.monotonic() + 3
                        while not read(base + 0x50) & 8:
                            assert time.monotonic() < deadline, 'scanout update never fired'
                            time.sleep(.001)
                        qmp.command('stop')
                        qmp.command('screendump', {'filename': str(alternate)})
                        return alternate.read_bytes().split(b'\n255\n', 1)[1]

                    write(base, 1)
                    write(base + 0x400, (1 << 28) | (1 << 16) | 12)
                    assert next_scanout() == pixels
                    write(base + 0x40c, 0x20011000)
                    assert next_scanout() == pixels
                    write(base + 0x400, (1 << 28) | (1 << 16) | 12)
                    assert next_scanout() == bytes(4 * 2 * 3)
                    write(base, 0)
                    qmp.command('cont')
                    deadline = time.monotonic() + 3
                    while not read(base + 0x50) & 0x10:
                        assert time.monotonic() < deadline, 'display shutdown never fired'
                        time.sleep(.001)
                    qmp.command('stop')
                    write(base + 0x50, 0x3f)
                    write(0x17301290, 1 << 23)
                    write(base + 0x40c, 0x20010000)
                    write(base + 0x400, (1 << 28) | 12)
                    qmp.command('screendump', {'filename': str(alternate)})
                    write(base + 0x40c, base)  # MMIO must not become pixels
                    rejected = args.output.resolve() / 'rejected.ppm'
                    qmp.command('screendump', {'filename': str(rejected)})
                    assert rejected.read_bytes() == frame.read_bytes()
                    write(base + 0x40c, 0xbffffff0)  # span crosses end of low RAM
                    qmp.command('screendump', {'filename': str(rejected)})
                    assert rejected.read_bytes() == frame.read_bytes()
                    # Multi-layer UI overlay through VIOC scanout. RDMA0 is a
                    # 4x2 background, RDMA1 a same-size foreground with
                    # inverted colors; OVP=24 (Image0-Image1-Image2-Image3
                    # bottom to top) must show RDMA1, not RDMA0. A flipped
                    # OVP decode would show the background (wrong layer).
                    for off in (0, 4, 8, 12, 32, 36, 40, 44):
                        write(0x20011000 + off, 0xff000000)
                    for off, value in ((0x508, 4 | 2 << 16), (0x50c, 0x20011000),
                                        (0x51c, 32), (0x500, (1 << 28) | 12)):
                        write(base + off, value)
                    write(base + 0x1800, 24)
                    overlay = args.output.resolve() / 'overlay.ppm'
                    qmp.command('screendump', {'filename': str(overlay)})
                    pixels = overlay.read_bytes().split(b'\n255\n', 1)[1]
                    assert pixels == bytes(4 * 2 * 3)
                    # Largest-area wins so a small overlay does not shrink the
                    # console away from fullscreen UI. RDMA0 becomes 64x32 red,
                    # RDMA1 stays 4x2 black on top; scanout must stay 64x32 red.
                    # Fill 64x32 red via word writes.
                    for off in range(0, 64 * 32 * 4, 4):
                        write(0x20020000 + off, 0xffff0000)
                    for off, value in ((0x408, 64 | 32 << 16), (0x40c, 0x20020000),
                                        (0x41c, 256), (0x400, (1 << 28) | 12)):
                        write(base + off, value)
                    large = args.output.resolve() / 'overlay-large.ppm'
                    qmp.command('screendump', {'filename': str(large)})
                    data = large.read_bytes().split(b'\n255\n', 1)
                    assert data[0] == b'P6\n64 32'
                    assert data[1] == bytes.fromhex('ff0000') * (64 * 32)
                    # Invalid top layer falls through to lower valid UI instead
                    # of preserving a stale black frame. RDMA1 points at MMIO.
                    write(base + 0x50c, base)
                    fallback = args.output.resolve() / 'overlay-fallback.ppm'
                    qmp.command('screendump', {'filename': str(fallback)})
                    assert fallback.read_bytes() == large.read_bytes()
                    # Offline RDMA13 -> WMIX3 -> WDMA3 conversion. NV12
                    # (format 28) is one Y plane plus one interleaved CbCr
                    # plane, not three full-resolution planes. All four
                    # pixels share the same chroma pair but have distinct Y.
                    for off, value in ((0, 0x1080), (2, 0xeb51),
                                       (0x100, 0xff00), (0x102, 0x8080)):
                        write(0x20030000 + off, value)
                    for off, value in ((0x1108, 2 | 2 << 16),
                                       (0x110c, 0x20030000),
                                       (0x1114, 0x20030100),
                                       (0x111c, 2 | 2 << 16),
                                       (0x1100, (1 << 28) | 28),
                                       (0x2b08, 2 | 2 << 16),
                                       (0x2b0c, 0x20040000),
                                       (0x2b1c, 8),
                                       (0x2b40, 0x20),
                                       (0x2b00, (1 << 28) | (1 << 17) | 12)):
                        write(base + off, value)
                    # vioc_wdma_set_image clears IRQSTS after WDMACTRL;
                    # completion must be published only after this clear.
                    write(base + 0x2b40, 0x1ff)
                    qmp.command('cont')
                    time.sleep(.03)
                    qmp.command('stop')
                    assert read(base + 0x2b40) & 0x20  # EOF only after DMA
                    assert read(base + 0x2b00) & (1 << 28) == 0  # one-shot done
                    # Unmask WDMA3 EOF locally and in CFG bank 1. The
                    # completed conversion must assert both CFG source and
                    # the SPI119 GIC pending latch.
                    write(0x17301110, 1 << 23)
                    write(base + 0x2b44, 0)
                    assert read(base + 0xa004) & (1 << 3)
                    assert read(0x17301210) & (1 << 23) == 0
                    write(base + 0xa424, 1 << 3)
                    write(base + 0x2b00, (1 << 28) | (1 << 17) | 12)
                    qmp.command('cont')
                    time.sleep(.03)
                    qmp.command('stop')
                    assert read(base + 0xa004) & 8
                    assert read(0x17301210) & (1 << 23)
                    write(base + 0x2b00, 0x3ff)
                    assert read(base + 0x2b44) == 0x1ff
                    assert read(base + 0x2b40) & 0x20
                    assert read(base + 0xa004) & (1 << 3) == 0
                    write(base + 0x2b44, 0)
                    write(base + 0x2b40, 0x20)
                    write(0x17301290, 1 << 23)
                    for off, expected in ((0, 0xffff5200), (4, 0xffc20000),
                                          (8, 0xffff2300), (12, 0xffffbd08)):
                        assert read(0x20040000 + off) == expected
                    # NV21 (format 29) swaps chroma order: the same UV
                    # bytes produce the opposite red/blue tint.
                    for off, value in ((0x1100, (1 << 28) | 29),
                                       (0x2b0c, 0x20041000),
                                       (0x2b00, (1 << 28) | (1 << 17) | 12)):
                        write(base + off, value)
                    for off, expected in ((0x1000, 0xff00b0ff),
                                          (0x1004, 0xff0040f1),
                                          (0x1008, 0xff0081ff),
                                          (0x100c, 0xff37ffff)):
                        assert read(0x20040000 + off) == expected
                    # Direct NV12 -> NV12 writeback (no Y2R): copy the
                    # packed Y and CbCr rows without changing chroma order.
                    for off, value in ((0x1100, (1 << 28) | 28),
                                       (0x2b0c, 0x20050000),
                                       (0x2b14, 0x20050100),
                                       (0x2b1c, 2 | 2 << 16),
                                       (0x2b00, (1 << 28) | 28)):
                        write(base + off, value)
                    assert read(0x20050000) == 0xeb511080
                    assert read(0x20050100) == 0x0000ff00  # one UV row
                    qmp.command('cont')
                    time.sleep(.03)
                    qmp.command('stop')
                    assert read(base + 0x2b40) & 0x20
                    # A reset between IEN and completion must cancel EOF.
                    write(base + 0x2b00, (1 << 28) | 28)
                    write(base + 0xa0dc, 1 << 3)
                    write(base + 0xa0dc, 0)
                    qmp.command('cont')
                    time.sleep(.03)
                    qmp.command('stop')
                    assert read(base + 0x2b40) == 0
                    assert read(base + 0xa004) & 8 == 0
                    # RDMA15 -> SC1 -> WDMA4 converts scaled NV12 to
                    # packed YUYV. Both rows share the source chroma pair.
                    for off, value in ((0x1308, 2 | 2 << 16),
                                       (0x130c, 0x20030000),
                                       (0x1314, 0x20030100),
                                       (0x131c, 2 | 2 << 16),
                                       (0x1300, (1 << 28) | 28),
                                       (0x210c, 4 | 2 << 16),
                                       (0x2114, 4 | 2 << 16),
                                       (0xa048, (1 << 31) | 15),
                                       (0x2c08, 4 | 2 << 16),
                                       (0x2c0c, 0x20051000),
                                       (0x2c1c, 8),
                                       (0x2c00, (1 << 28) | 26)):
                        write(base + off, value)
                    write(base + 0x2c40, 0x1ff)
                    qmp.command('cont')
                    time.sleep(.03)
                    qmp.command('stop')
                    assert read(base + 0xa004) & 0x10
                    assert read(base + 0x2c40) == 0x20
                    assert read(base + 0x2c00) & (1 << 28) == 0
                    for off, expected in ((0, 0xff800080), (4, 0xff100010),
                                          (8, 0xff510051), (12, 0xffeb00eb)):
                        assert read(0x20051000 + off) == expected
                    write(base + 0x2c40, 0x20)
                    assert read(base + 0xa004) & 0x10 == 0
                    for off, value in ((0x408, 4 | 2 << 16),
                                       (0x40c, 0x20051000),
                                       (0x41c, 8),
                                       (0x400, (1 << 28) | 26)):
                        write(base + off, value)
                    packed = args.output.resolve() / 'scaler-scanout.ppm'
                    qmp.command('screendump', {'filename': str(packed)})
                    assert packed.read_bytes().split(b'\n255\n', 1)[1] == bytes.fromhex(
                        'ff5200 ff5200 c20000 c20000 ff2300 ff2300 ffbd08 ffbd08'
                    )
                    # Offline RDMA13 must not manufacture periodic scanout EOF:
                    # wmixer consumes WDMA3 EOF and never clears that RDMA.
                    # RDMA0 still produces ordinary display EOF in the same frame.
                    write(base + 0x428, 0x7f)
                    write(base + 0x42c, 0)
                    write(base + 0x1128, 0x7f)
                    write(base + 0x112c, 0)
                    write(base + 0x700, (1 << 28) | 26)
                    write(base, 0x101)
                    qmp.command('cont')
                    time.sleep(.08)
                    qmp.command('stop')
                    assert read(base + 0x428) == 0x06
                    assert read(base + 0x728) == 0x06
                    assert read(base + 0x1128) == 0
                    assert read(base + 0xa000) & (1 << 4)
                    assert not (read(base + 0xa000) & (1 << 7))
                    assert not (read(base + 0xa000) & (1 << 17))
                    qmp.command('system_reset')
                    assert read(base) == 0
                    assert read(base + 0x50) == 0
                qmp.command('quit')
                process.wait(timeout=5)
                qmp.close()
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
    dump = args.output / 'vmstate.json'
    subprocess.run([str(args.qemu.resolve()), '-M', 'gen5w-tcc803x-v1',
                    '-nodefaults', '-display', 'none', '-serial', 'none',
                    '-dump-vmstate', str(dump)], check=True, capture_output=True)
    state = json.loads(dump.read_text())['gen5w-tcc803x-vioc-intr']['Description']
    assert state['version_id'] >= 15 and state['minimum_version_id'] == 2
    fields = {field['field']: field for field in state['Fields']}
    assert fields['r.mask']['version_id'] == 0
    assert fields['r.select']['version_id'] == 0
    for name in ('r.mask_123', 'r.select_123'):
        assert fields[name]['version_id'] == 13
        assert fields[name]['num'] == 9 and fields[name]['size'] == 4
    result = {'schema_version': 1,
              'scope': 'owned QEMU MMIO test; no vendor payload or physical capture',
              'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
              'passed': ['zero status',
                         'four independent three-bank select/mask maps and SET/CLR aliases',
                         'four raw/synchronized output routes: SPI119..122 / INTID151..154',
                         'all output masks reset to ones and all outputs reset silent',
                         'VMState retains group-0 fields and versions groups 1-3',
                         'mask set/clear aliases and read-back',
                         'W1C does not manufacture status',
                         'all WMIX ROP patterns, field masks, holes and resets',
                         'decimal-stride storage and reset',
                         'independent WDMA9-11 storage, masks, W1C and strict holes',
                         'PWDN3 storage, selective SWR4/high-only and SWR1/low-only resets',
                         'WDMA9-11 and PWDN3/SWR4 system reset',
                         'scaler geometry/path storage, status W1C and per-channel reset',
                         'disabled SPI119 quiet', 'system reset',
                         'virtual display frame and raw/synchronized CFG status',
                         'global/local masking, pending unmask and W1C',
                         'display disable emits one DD then cancels frame timer',
                         'exact RGB scanout with padded stride',
                         'scanout retains current buffer until RDMA UPD at VSF',
                         'MMIO and RAM-boundary scanout rejection preserves frame',
                         'multi-layer overlay shows topmost same-area UI',
                         'largest-area UI wins over small overlay without console shrink',
                         'invalid top overlay falls through to lower valid UI',
                         'NV12/NV21 RDMA13->WDMA3 conversion and EOF completion',
                         'WDMA3 EOF reaches CFG bank 1 and GIC pending',
                         'WDMA3 reset cancels a pending completion',
                         'SC1 scales NV12 into packed WDMA4 pixels and raises EOF',
                         'packed WDMA4 YUYV scans out as exact RGB pixels',
                         'direct NV12 writeback preserves packed Y and CbCr',
                         'offline RDMA13 stays silent while scanout RDMA0 emits EOF',
                         'unconfigured RDMA3 IRQ stays masked during scanout']}
    (args.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
