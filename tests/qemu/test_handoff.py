#!/usr/bin/env python3
"""Validate the loader action against a supplied DTB without guest execution."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import importlib.util
from handoff import advertise_initrd, advertise_emmc


def dtb_nodes(b):
    h = struct.unpack_from('>10I', b)
    magic, total, off, strings, reserve, version, last, cpu, ss, ds = h
    assert magic == 0xd00dfeed and version == 17 and total <= len(b)
    assert off + ds <= total and strings + ss <= total and reserve < total
    end, stack, nodes = off + ds, [], {}
    while off < end:
        token, = struct.unpack_from('>I', b, off); off += 4
        if token == 1:
            n = b.index(b'\0', off, end)
            stack.append(b[off:n].decode()); off = (n + 4) & ~3
            nodes['/' + '/'.join(stack[1:])] = {}
        elif token == 2:
            stack.pop()
        elif token == 3:
            size, name = struct.unpack_from('>II', b, off); off += 8
            assert off + size <= end and name < ss
            n = b.index(b'\0', strings + name, strings + ss)
            prop = b[strings + name:n].decode()
            nodes['/' + '/'.join(stack[1:])][prop] = b[off:off+size]
            off = (off + size + 3) & ~3
        elif token == 4:
            pass
        elif token == 9:
            assert not stack
            break
        else:
            raise ValueError(f'Unexpected FDT token {token}')
    else:
        raise ValueError('Missing FDT_END')
    return nodes, dict(zip(('magic', 'total_size', 'structure_offset', 'strings_offset', 'reserve_offset', 'version', 'last_compatible_version', 'boot_cpu', 'strings_size', 'structure_size'), h))

ap = argparse.ArgumentParser(description=__doc__)
ap.add_argument('dtb', type=Path)
ap.add_argument('libfdt', type=Path)
ap.add_argument('output', type=Path)
a = ap.parse_args()
out = a.output.resolve()
out.mkdir(exist_ok=False)
before = a.dtb.read_bytes()
record = advertise_initrd(a.dtb, out / 'handoff.dtb', 0x22000000, 0x12345, a.libfdt)
left, _ = dtb_nodes(before)
right, _ = dtb_nodes((out / 'handoff.dtb').read_bytes())
assert right['/chosen'].pop('linux,initrd-start') == struct.pack('>I', 0x22000000)
assert right['/chosen'].pop('linux,initrd-end') == struct.pack('>I', 0x22012345)
left['/chosen'].pop('linux,initrd-start', None)
left['/chosen'].pop('linux,initrd-end', None)
assert left == right, 'unrelated DT properties changed'
assert a.dtb.read_bytes() == before
# libfdt preserves the reservation table: compare entries through terminator.
def reservations(b):
    p = struct.unpack_from('>I', b, 16)[0]
    end = p
    while True:
        address, size = struct.unpack_from('>QQ', b, end)
        end += 16
        if not address and not size:
            return b[p:end]
assert reservations(before) == reservations((out / 'handoff.dtb').read_bytes())
helper = out / 'initrd-handoff'
for start, size in [('0xffffffff', '1'), ('-1', '1'), ('0x22000000', '0'), ('bad', '4')]:
    assert subprocess.run([str(helper), str(a.dtb), str(out / 'invalid.dtb'), start, size]).returncode != 0
    assert not (out / 'invalid.dtb').exists()
(out / 'corrupt.dtb').write_bytes(before[:40])
assert subprocess.run([str(helper), str(out / 'corrupt.dtb'), str(out / 'invalid.dtb'), '0x22000000', '4']).returncode != 0
assert not (out / 'invalid.dtb').exists()
original = (out / 'handoff.dtb').read_bytes()
assert subprocess.run([str(helper), str(a.dtb), str(out / 'handoff.dtb'), '0x22000000', '4']).returncode != 0
assert (out / 'handoff.dtb').read_bytes() == original
emmc = advertise_emmc(a.dtb, out / 'emmc.dtb', 0x22000000, 0x12345, a.libfdt)
emmc_bytes = (out / 'emmc.dtb').read_bytes()
emmc_nodes, _ = dtb_nodes(emmc_bytes)
expected, _ = dtb_nodes(original)
bootargs = expected['/chosen']['bootargs'][:-1]
for selector in [b'androidboot.hardware=tcc803x', b'androidboot.mode=emmc']:
    if selector not in bootargs.split():
        bootargs += (b' ' if bootargs else b'') + selector
expected['/chosen']['bootargs'] = bootargs + b'\0'
assert emmc_nodes == expected, 'eMMC profile changed unrelated DT properties'
assert reservations(before) == reservations(emmc_bytes)
assert a.dtb.read_bytes() == before
# Reapplying a valid profile must neither duplicate selectors nor change tokens.
assert subprocess.run([str(helper), str(out/'emmc.dtb'), str(out/'emmc-again.dtb'),
                       '0x22000000', '0x12345', '--emmc-boot']).returncode == 0
assert dtb_nodes((out/'emmc-again.dtb').read_bytes())[0] == emmc_nodes

def tiny_dtb(bootargs):
    """Independent minimal FDT fixture for malformed/conflicting input tests."""
    def word(x): return struct.pack('>I', x)
    def padded(b): return b + bytes((-len(b)) % 4)
    strings = b'bootargs\0'
    tree = (word(1) + bytes(4) + word(1) + padded(b'chosen\0') +
            word(3) + word(len(bootargs)) + word(0) + padded(bootargs) +
            word(2) + word(2) + word(9))
    return struct.pack('>10I', 0xd00dfeed, 56+len(tree)+len(strings), 56,
                       56+len(tree), 40, 17, 16, 0, len(strings), len(tree)) + bytes(16) + tree + strings

for i, args in enumerate([b'androidboot.mode=nand\0',
                          b'androidboot.hardware=other\0',
                          b'androidboot.mode=emmc androidboot.mode=emmc\0',
                          b'androidboot.mode=emmc\0hidden\0', b'unterminated']):
    source = out/f'conflict-{i}.dtb'
    source.write_bytes(tiny_dtb(args))
    rejected = out/f'rejected-{i}.dtb'
    assert subprocess.run([str(helper), str(source), str(rejected), '0x22000000',
                           '4', '--emmc-boot']).returncode != 0
    assert not rejected.exists()
record['emmc'] = emmc
record['checks'] = ['exclusive-end 32-bit cells', 'all unrelated nodes/properties preserved',
                    'reservation table preserved', 'source bytes unchanged', 'overflow/zero/negative/malformed rejected',
                    'truncated DTB rejected', 'existing output protected',
                    'eMMC selectors only; reservations/source preserved',
                    'eMMC profile idempotent; conflicting/duplicate/malformed selectors rejected']
(out / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
print(json.dumps(record, indent=2))
