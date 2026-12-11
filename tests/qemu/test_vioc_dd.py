#!/usr/bin/env python3
"""QEMU integration: per-display VIOC Disable Done phases, IRQs and migration."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from test_vioc_timing import (ALT, EDGES, Instance, clear_status, program,
                              statuses, wait_migration)

DD = 0x10
VIOC_IRQ_BITS = 0xf << 23  # DT SPI119..122 => INTID151..154.
GICD_ISENABLER0 = 0x17301110
GICD_ICPENDR0 = 0x17301290
GICD_ISPENDR0 = 0x17301210


def gic_read(instance, address):
    return int(instance.call(f'readl {address:#x}').split()[1], 0)


def gic_write(instance, address, value):
    instance.call(f'writel {address:#x} {value:#x}')


def disable_and_wait(instance, display, control=0):
    instance.write(0x100 * display, control)
    assert instance.read(0x100 * display) == control
    value, elapsed = instance.wait_status(display, DD)
    assert value & DD, (display, value)
    return value, elapsed


def run_legacy_migration(qemu, legacy_qemu, output, root, spin):
    """A pre-DD v14 disabled stream must not acquire a completion on load."""
    source = Instance(legacy_qemu, output, root, spin, 'legacy-source')
    destination = None
    try:
        program(source, 0, ALT, 0)
        source.write(0, 0x101)
        value, _ = source.wait_status(0, 2)
        assert value & 2
        clear_status(source, 0)
        source.write(0, 0)
        assert source.read(0x50) == 0
        uri = f'file:{output}/legacy-v14.vmstate'
        source.qmp.command('migrate', {'uri': uri})
        assert wait_migration(source.qmp)['status'] == 'completed'
        destination = Instance(qemu, output, root, spin, 'legacy-destination',
                               incoming=True)
        destination.qmp.command('migrate-incoming', {'uri': uri})
        assert wait_migration(destination.qmp)['status'] == 'completed'
        assert destination.read(0) == 0
        destination.pause(.04)
        assert statuses(destination) == [0, 0, 0]
        return 'pre-DD v14 disabled stream loads without stale DD'
    finally:
        if destination is not None:
            destination.close()
        source.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    ap.add_argument('--legacy-qemu', type=Path,
                    help='optional pre-change v14 binary for old-stream load')
    args = ap.parse_args()
    args.qemu = args.qemu.resolve()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    legacy_qemu = args.legacy_qemu.resolve() if args.legacy_qemu else None

    with tempfile.TemporaryDirectory(prefix='g5w-vioc-dd-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        spin = root / 'spin.bin'
        spin.write_bytes(bytes.fromhex('00000014'))
        source = Instance(args.qemu, args.output, root, spin, 'source',
                          diagnostic_psci=True)
        destination = None
        try:
            # Disabled writes and enable/unrelated enabled writes never request DD.
            program(source, 0, ALT, 0)
            source.write(0, 0)
            source.write(0, 0x100)
            source.pause(.02)
            assert source.read(0x50) == 0
            source.write(0x400, (1 << 28) | 12)
            source.write(0, 0x101)
            value, _ = source.wait_status(0, 2)
            assert value & 2 and not (value & DD)
            clear_status(source, 0)
            source.write(0, 0x101)  # unrelated enabled rewrite, LEN stays one
            value, _ = source.wait_status(0, 2)
            assert value & 2 and not (value & DD)
            clear_status(source, 0)

            # DD remains locally visible while globally masked. Exercise every
            # CFG output group and both selector modes before local mask/W1C.
            source.write(0x428, 0x7f)
            gic_write(source, GICD_ISENABLER0, VIOC_IRQ_BITS)
            source.write(0x54, 0x2f)  # only DD unmasked locally
            value, disable_elapsed = disable_and_wait(source, 0, 0x100)
            assert value == DD
            assert source.read(0x428) == 0  # no VSF/RU or scanout EOF on shutdown
            assert source.read(0xa000) == 1 and source.read(0xa010) == 1
            assert gic_read(source, GICD_ISPENDR0) & VIOC_IRQ_BITS == 0
            for group in range(4):
                cfg = 0xa400 + group * 0x30
                irq_bit = 1 << (23 + group)
                for select in (0, 1):
                    source.write(cfg, select)
                    gic_write(source, GICD_ICPENDR0, VIOC_IRQ_BITS)
                    source.write(cfg + 0x20, 1)
                    pending = gic_read(source, GICD_ISPENDR0) & VIOC_IRQ_BITS
                    assert pending == irq_bit, (group, select, pending)
                    assert source.read(0x50) == DD
                    source.write(cfg + 0x10, 1)
                    gic_write(source, GICD_ICPENDR0, VIOC_IRQ_BITS)
                    assert gic_read(source, GICD_ISPENDR0) & VIOC_IRQ_BITS == 0
            source.write(0xa420, 1)  # group 0, bank 0 MASKCLR
            assert gic_read(source, GICD_ISPENDR0) & (1 << 23)
            source.write(0x54, 0x3f)
            gic_write(source, GICD_ICPENDR0, VIOC_IRQ_BITS)
            assert source.read(0x50) == DD
            assert source.read(0xa000) == 0
            assert gic_read(source, GICD_ISPENDR0) & VIOC_IRQ_BITS == 0
            source.write(0x54, 0x2f)
            assert gic_read(source, GICD_ISPENDR0) & (1 << 23)
            source.write(0x50, DD)
            gic_write(source, GICD_ICPENDR0, VIOC_IRQ_BITS)
            source.write(0x50, 0)
            assert source.read(0x50) == 0 and source.read(0xa000) == 0
            assert gic_read(source, GICD_ISPENDR0) & VIOC_IRQ_BITS == 0
            source.pause(.03)
            assert source.read(0x50) == 0  # exactly once, no periodic DD
            source.write(0, 0)
            source.write(0, 0x100)
            source.pause(.02)
            assert source.read(0x50) == 0

            # Diagnostic PSCI initializes the GIC for qtest but is deliberately
            # non-migratable. Use a fresh ordinary machine for migration below.
            source.close()
            source = None
            source = Instance(args.qemu, args.output, root, spin, 'source-migration')

            # Displays own independent shutdown phases. Enabled displays retain
            # ordinary VSF/RU and per-display scanout RDMA EOF behavior.
            source.qmp.command('system_reset')
            for i in range(3):
                program(source, i, ALT, i)
                source.write(0x400 + i * 0x400, (1 << 28) | 12)
                source.write(0x100 * i, 0x101)
            value, _ = source.wait_status(0, 2)
            assert value & 2 and not (value & DD)
            for i in range(3):
                clear_status(source, i)
                source.write(0x428 + i * 0x400, 0x7f)
            value, _ = disable_and_wait(source, 0)
            assert value == DD
            assert not (source.read(0x150) & DD or source.read(0x250) & DD)
            value, _ = source.wait_status(1, 8)
            assert value & 0x0c == 0x0c and source.read(0x828) == 0x06
            value, _ = source.wait_status(2, 8)
            assert value & 0x0c == 0x0c and source.read(0xc28) == 0x06
            assert source.read(0x50) == DD and source.read(0x428) == 0
            source.write(0x50, DD)
            source.pause(.03)
            assert not (source.read(0x50) & DD)
            assert not (statuses(source)[1] & DD or statuses(source)[2] & DD)

            # Re-enable cancels an outstanding DD. A later real disable creates
            # exactly one new phase; disabled timing rewrites retain its original
            # shutdown deadline instead of duplicating or restarting the event.
            source.qmp.command('system_reset')
            program(source, 0, EDGES, 0)
            source.write(0x400, (1 << 28) | 12)
            source.write(0, 0x101)
            value, _ = source.wait_status(0, 2)
            assert value == 2
            clear_status(source, 0)
            source.write(0, 0x100)  # pending DD at the long VSF boundary
            source.write(0, 0x101)  # cancel by re-enable before virtual time runs
            value, _ = source.wait_status(0, 2)
            assert value == 2 and source.read(0x428) == 0
            clear_status(source, 0)
            value, _ = disable_and_wait(source, 0, 0x100)
            assert value == DD and source.read(0x428) == 0
            source.write(0x50, DD)
            source.pause(.04)
            assert source.read(0x50) == 0

            source.qmp.command('system_reset')
            program(source, 0, ALT, 0)
            source.write(0, 0x101)
            source.write(0, 0x100)
            source.write(0x08, 1)
            program(source, 0, ALT, 1)
            value, _ = source.wait_status(0, DD)
            assert value == DD
            source.write(0x50, DD)
            source.pause(.03)
            assert source.read(0x50) == 0

            # Reset cancels an in-flight shutdown and never manufactures DD.
            source.qmp.command('system_reset')
            program(source, 0, EDGES, 0)
            source.write(0, 0x101)
            source.write(0, 0x100)
            source.qmp.command('system_reset')
            source.pause(.05)
            assert statuses(source) == [0, 0, 0]
            assert source.read(0) == 0

            # Migrate a stopped source with DD pending before its first VSR.
            # The destination resumes that one deadline and emits no sync event.
            program(source, 0, EDGES, 0)
            source.write(0, 0x101)
            source.write(0, 0x100)
            assert source.read(0x50) == 0
            uri = f'file:{args.output}/dd.vmstate'
            source.qmp.command('migrate', {'uri': uri})
            source_migration = wait_migration(source.qmp)
            destination = Instance(args.qemu, args.output, root, spin,
                                   'destination', incoming=True)
            destination.qmp.command('migrate-incoming', {'uri': uri})
            destination_migration = wait_migration(destination.qmp)
            assert destination.read(0) == 0x100
            assert destination.read(0x50) == 0
            value, _ = destination.wait_status(0, DD)
            assert value == DD
            destination.write(0x50, DD)
            destination.pause(.05)
            assert destination.read(0x50) == 0
            destination.qmp.command('system_reset')
            destination.pause(.03)
            assert statuses(destination) == [0, 0, 0]
        finally:
            if destination is not None:
                destination.close()
            if source is not None:
                source.close()

        legacy_result = None
        if legacy_qemu:
            legacy_result = run_legacy_migration(args.qemu, legacy_qemu,
                                                 args.output, root, spin)

    dump = args.output / 'vmstate.json'
    subprocess.run([str(args.qemu), '-M', 'gen5w-tcc803x-v1',
                    '-nodefaults', '-display', 'none', '-serial', 'none',
                    '-dump-vmstate', str(dump)], check=True, capture_output=True)
    state = json.loads(dump.read_text())['gen5w-tcc803x-vioc-intr']['Description']
    assert state['version_id'] >= 15 and state['minimum_version_id'] == 2
    fields = {field['field']: field for field in state['Fields']}
    assert fields['display_next_event']['version_id'] == 14
    assert fields['display_next_event']['num'] == 3
    assert fields['display_next_event']['size'] == 1
    assert fields['display_deadline']['version_id'] == 14
    assert fields['display_deadline']['num'] == 3
    assert fields['display_deadline']['size'] == 8
    result = {
        'schema_version': 1,
        'scope': 'owned QEMU TCG bounded polling and v14/v15 migration; no host-ns timing claim',
        'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
        'legacy_qemu_sha256': (hashlib.sha256(legacy_qemu.read_bytes()).hexdigest()
                               if legacy_qemu else None),
        'observed_first_dd_seconds': disable_elapsed,
        'migration': {'source': source_migration['status'],
                      'destination': destination_migration['status']},
        'legacy_migration': legacy_result,
        'passed': [
            'no DD on enable, already-disabled or unrelated enabled DCTRL writes',
            'real LEN 1->0 preserves DCTRL and emits DD without VSR/VSF/RU/RDMA EOF',
            'DD local mask, all four CFG groups/selectors, GIC pending-unmask and W1C',
            'DD is exactly once and independent across three displays',
            'enabled displays retain VSF/RU and scanout RDMA EOF',
            're-enable cancels outstanding DD; later disable creates one new phase',
            'disabled timing rewrites retain one outstanding DD deadline',
            'reset cancels pending DD and creates no event',
            'same-v15 migration preserves one outstanding DD phase without duplication',
            'VMState reuses versioned per-display phase/deadline arrays from v14',
            *([legacy_result] if legacy_result else []),
        ],
    }
    (args.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
