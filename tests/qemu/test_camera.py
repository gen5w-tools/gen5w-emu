#!/usr/bin/env python3
"""Exercise the stock TW9990 bus and VIN0 to WDMA5 camera path."""
import argparse
from pathlib import Path
import struct
import tempfile
import zlib

from test_vioc_timing import Instance


I2C3 = 0x16330000
WDMA = 0x2d00
VIN = 0x4000
FRAME = 0x20010000


def camera_i2c(vm):
    def command(cmd, tx=None, ack=True):
        if tx is not None:
            vm.call(f'writel {I2C3 + 8:#x} {tx:#x}')
        vm.call(f'writel {I2C3 + 12:#x} {cmd:#x}')
        assert int(vm.call(f'readl {I2C3 + 20:#x}').split()[1], 0) == (1 if ack else 0x81)
        vm.call(f'writel {I2C3 + 12:#x} 1')
        assert int(vm.call(f'readl {I2C3 + 20:#x}').split()[1], 0) == (0 if ack else 0x80)

    def read():
        command(0x28)
        return int(vm.call(f'readl {I2C3 + 16:#x}').split()[1], 0)

    command(0x90, 0x8a, ack=False)
    command(0x90, 0x88)
    command(0x10, 0)
    command(0x90, 0x89)  # Repeated START.
    assert read() == 0
    assert read() == 0x68
    command(0x40)
    command(0x90, 0x88)
    command(0x10, 0x10)
    command(0x10, 0x71)
    command(0x10, 0x72)
    command(0x40)
    command(0x90, 0x88)
    command(0x10, 0x10)
    command(0x40)  # Separate write and read messages also keep the pointer.
    command(0x90, 0x89)
    assert (read(), read()) == (0x71, 0x72)
    command(0x40)


def image(path):
    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data))

    path.write_bytes(b'\x89PNG\r\n\x1a\n' +
                     chunk(b'IHDR', struct.pack('>IIBBBBB', 2, 2, 8, 2, 0, 0, 0)) +
                     chunk(b'IDAT', zlib.compress(b'\0\xff\0\0\xff\0\0' * 2)) +
                     chunk(b'IEND', b''))


def pixel(vm, address):
    return int(vm.call(f'readl {address:#x}').split()[1], 0)


def camera_dma(vm, custom):
    vm.write(WDMA + 8, 70 | (4 << 16))
    vm.write(WDMA + 0x0c, FRAME)
    vm.write(WDMA + 0x1c, 288)  # 280 image bytes and 8 padding bytes per row.
    assert vm.read(WDMA + 0x44) == 0x1ff
    vm.write(0xa424, 1 << 5)  # Unmask WDMA5 in VIOC group 0.
    vm.write(WDMA, (1 << 28) | (1 << 23) | 12)  # Continuous 32-bit RGB.
    vm.pause(.06)
    assert not vm.read(WDMA + 0x40) and not pixel(vm, FRAME)

    vm.call(f'writel {FRAME + 280:#x} 0x5aa55aa5')
    vm.write(VIN, 1)
    vm.pause(.09)
    assert vm.read(WDMA + 0x40) & 0x20
    assert not vm.read(0xa004) & (1 << 5)
    vm.write(WDMA + 0x44, 0x1df)  # A driver unmasks EOFR locally.
    assert vm.read(0xa004) & (1 << 5)
    assert vm.read(WDMA + 0x10) == FRAME
    assert pixel(vm, FRAME) == (0xffff0000 if custom else 0xffbfbfbf)
    assert pixel(vm, FRAME + 260) == (0xffff0000 if custom else 0xff0000bf)
    assert pixel(vm, FRAME + 280) == 0x5aa55aa5
    assert pixel(vm, FRAME + 288) == pixel(vm, FRAME)
    vm.write(WDMA + 0x40, 0x1ff)
    assert not vm.read(0xa004) & (1 << 5)

    # A new guest buffer receives the next frame without another IEN.
    vm.write(WDMA + 0x0c, FRAME + 0x1000)
    vm.pause(.08)
    assert pixel(vm, FRAME + 0x1000) == pixel(vm, FRAME)
    assert vm.read(WDMA + 0x40) & 0x20

    # Stopping capture retires the frame timer and does not fill a new buffer.
    vm.write(WDMA, 12)
    vm.write(WDMA + 0x40, 0x1ff)
    vm.write(WDMA + 0x0c, FRAME + 0x2000)
    vm.pause(.08)
    assert vm.read(WDMA + 0x40) == 0x40
    assert not pixel(vm, FRAME + 0x2000)

    # Reuse one converted image for several DMA destinations. VYUY's
    # chroma swap must happen once, including after changing format.
    packed = FRAME + 0x3000
    vm.write(WDMA + 0x1c, 144)
    vm.write(WDMA + 0x0c, packed)
    vm.write(WDMA, (1 << 28) | (1 << 23) | 22)  # UYVY.
    vm.pause(.08)
    uyvy = pixel(vm, packed + 132)
    expected = (uyvy & 0xff00ff00) | ((uyvy & 255) << 16) | ((uyvy >> 16) & 255)
    assert expected != uyvy, hex(uyvy)
    vm.write(WDMA, (1 << 28) | (1 << 23) | 23)  # VYUY.
    vm.pause(.08)
    assert pixel(vm, packed + 132) == expected
    vm.write(WDMA + 0x0c, packed + 0x1000)
    vm.pause(.08)
    assert pixel(vm, packed + 0x1000 + 132) == expected
    assert not pixel(vm, packed + 0x1000 + 140)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--fast-mode', action='store_true')
    args = parser.parse_args()
    args.output.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix='g5w-cam-') as directory:
        root = Path(directory)
        spin = root / 'spin.bin'
        spin.write_bytes(struct.pack('<I', 0x14000000))  # AArch64 b .
        photo = root / 'image,red.png'
        image(photo)
        sources = {
            'default': 'rear-camera=on',
            'custom': f"rear-camera-image={str(photo).replace(',', ',,')}",
        }
        for name, option in sources.items():
            options = (option, 'fast-mode=on') if args.fast_mode else (option,)
            vm = Instance(args.qemu.resolve(), args.output, root, spin, name,
                          diagnostic_psci=True, machine_options=options)
            try:
                camera_i2c(vm)
                camera_dma(vm, name == 'custom')
            finally:
                vm.close()
    print('TW9990 register transactions, default and custom image DMA, and WDMA IRQs passed.')


if __name__ == '__main__':
    main()
