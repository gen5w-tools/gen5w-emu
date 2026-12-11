"""Explicit loader action; input DTB and guest executable bytes stay immutable."""
import hashlib
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[2]


def advertise_initrd(dtb, output, start, size, libfdt):
    return _advertise(dtb, output, start, size, libfdt, emmc_boot=False)


def advertise_emmc(dtb, output, start, size, libfdt):
    """Supply stock init's measured hardware/mode selectors and initrd cells.

    No unit identity is copied. The boot mode selects the vendor rc action
    that creates /dev/block/platform/bdm before mount_all.
    """
    return _advertise(dtb, output, start, size, libfdt, emmc_boot=True)


def _advertise(dtb, output, start, size, libfdt, *, emmc_boot):
    libfdt = Path(libfdt).resolve()
    sources = ['fdt.c', 'fdt_ro.c', 'fdt_rw.c', 'fdt_wip.c', 'fdt_sw.c',
               'fdt_strerror.c', 'fdt_empty_tree.c', 'fdt_addresses.c', 'fdt_check.c']
    helper = output.parent / 'initrd-handoff'
    subprocess.run(['/usr/bin/clang', '-O2', '-Wall', '-Wextra', '-Werror', '-I', str(libfdt),
                    str(ROOT / 'tests/qemu/initrd_handoff.c'),
                    *[str(libfdt / s) for s in sources], '-o', str(helper)], check=True)
    subprocess.run([str(helper), str(dtb), str(output), hex(start), hex(size),
                    *(['--emmc-boot'] if emmc_boot else [])], check=True)
    receipt = {'action': 'LK-compatible /chosen initrd advertisement only',
            'basis': 'platform/tcc_shared/dev_tree.c:update_device_tree lines 338-347',
            'start': hex(start), 'end_exclusive': hex(start + size), 'cell_bits': 32,
            'input_sha256': hashlib.sha256(dtb.read_bytes()).hexdigest(),
            'output_sha256': hashlib.sha256(output.read_bytes()).hexdigest(),
            'libfdt_sha256': {s: hashlib.sha256((libfdt / s).read_bytes()).hexdigest() for s in sources}}
    if emmc_boot:
        receipt.update(action='eMMC platform boot selectors and LK-compatible initrd advertisement',
                       boot_selectors={'androidboot.hardware': 'tcc803x', 'androidboot.mode': 'emmc'},
                       boot_selectors_classification='measured',
                       boot_selectors_basis='stock init.tcc803x.rc and init.tcc803x.emmc.rc')
    return receipt
