"""Check the native Windows GPU model with synthetic scenes and no guest firmware.

Run from the repository root: python tests/qemu/test_windows_gpu.py [QEMU_EXE]
"""

import argparse
from pathlib import Path
import struct
import sys
import tempfile

# The NAV fixture uses package imports; the GPU fixtures use sibling imports.
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1])]

from test_gpu_execution import raster_scene, texture_scene
from tests.qemu.test_windows_nav import instance


GPU = 0x10100000
JOB_CONFIG_FAULT = 0x40


def check_gpu(vm):
    va, tables = 0x100000000, 0x1a0010000
    scene_ram = tables + 0x10000
    width, height, padding = 64, 32, 16
    output = 0x8000
    stride = width * 4 + padding
    destination = scene_ram + output

    def put(address, data):
        vm.call(f"write {address:#x} {len(data):#x} 0x{data.hex()}")

    def read(address):
        return int(vm.call(f"readl {address:#x}").split()[1], 0)

    def write(address, value):
        vm.call(f"writel {address:#x} {value:#x}")

    def submit(pattern, slot, head, status):
        bank = GPU + 0x1800 + slot * 0x80
        for offset, value in ((0x40, head & 0xffffffff), (0x44, head >> 32),
                              (0x50, 1), (0x54, 0), (0x58, 0), (0x60, 1)):
            write(bank + offset, value)
        actual = read(bank + 0x24)
        assert actual == status, ("job status", pattern, slot, hex(actual), hex(status))
        irq = 1 << (slot + (16 if status else 0))
        raw, masked = read(GPU + 0x1000), read(GPU + 0x100c)
        assert raw == masked == irq, ("job IRQ", pattern, slot, hex(raw), hex(masked))
        assert read(0x17301214) & 7 == 1, ("GIC pending", pattern, slot)
        write(GPU + 0x1004, irq)
        write(0x17301294, 1)

    # The fresh VM's RAM starts zeroed. Both descriptors and page tables live above 4 GiB.
    for address, entry in ((tables, (tables + 0x1000) | 3),
                           (tables + 0x1020, (tables + 0x2000) | 3),
                           (tables + 0x2000, (tables + 0x3000) | 3)):
        put(address, struct.pack("<Q", entry))
    for page in range(16):
        put(tables + 0x3000 + page * 8, struct.pack("<Q", (scene_ram + page * 4096) | 0x443))
    for offset, value in ((0x2400, tables & 0xffffffff), (0x2404, tables >> 32),
                          (0x2430, 6), (0x2418, 1), (0x1008, 0x00030003)):
        write(GPU + offset, value)
    write(0x17301114, 1)  # Enable the GPU job IRQ at the GIC.

    def check_scene(scene, cases):
        for offset, data in scene.items():
            put(scene_ram + offset, data)
        for pattern, status, rows in cases:
            # Sample pattern is bits 13–15 of tiler context word 2.
            write(scene_ram + 0x4008, pattern << 13)
            vm.call(f"memset {destination:#x} {height * stride:#x} 0xa5")
            submit(pattern, 1, va, status)
            submit(pattern, 0, va + 0x100, status)
            for row, expected in enumerate(rows):
                reply = vm.call(f"read {destination + row * stride:#x} {stride:#x}")
                actual = bytes.fromhex(reply.split()[1][2:])
                assert actual == expected, ("destination row or padding", pattern, row)

    pad = b"\xa5" * padding
    untouched = [b"\xa5" * stride] * height
    red = [struct.pack("<I", 0xff0000ff) * width + pad] * height
    check_scene(raster_scene(va, width, height, output, padding),
                ((0, 0, red), (5, JOB_CONFIG_FAULT, untouched), (4, 0, red)))

    # The textured draw is eligible for Vulkan, unlike the small solid scene.
    colors = [struct.pack("<I", color) for color in (0xff0000ff, 0xff00ff00, 0xffff0000, 0xffffffff)]
    top = colors[0] * (width // 2) + colors[1] * (width // 2) + pad
    bottom = colors[2] * (width // 2) + colors[3] * (width // 2) + pad
    textured = [top] * (height // 2) + [bottom] * (height // 2)
    check_scene(texture_scene(va, width, height, output, padding), ((0, 0, textured),))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("qemu", nargs="?", type=Path,
                        default=Path(".build/windows-runtime/qemu-system-aarch64.exe"))
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("requires native Windows")
    qemu = args.qemu.resolve()
    if not qemu.is_file():
        parser.error(f"missing QEMU binary: {qemu}")
    with tempfile.TemporaryDirectory(prefix="gen5w-windows-gpu-") as directory:
        root = Path(directory)
        (root / "spin.bin").write_bytes(struct.pack("<I", 0x14000000))
        # Diagnostic PSCI configures the GIC for non-secure qtest accesses.
        with instance(qemu, root, "gpu", micom=False) as vm:
            check_gpu(vm)
    print("Windows GPU: solid and textured 64x32 pixels, stride padding, job IRQs and sample patterns passed.")


if __name__ == "__main__":
    main()
