#!/usr/bin/env python3
"""QEMU integration: scanout RDMA update-done timing, IRQs and migration."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from test_vioc_sdeof import gic_read, gic_write, migrate
from test_vioc_timing import ALT, EDGES, STOCK, Instance, clear_status, program

IEN = 1 << 28
UPD = 1 << 16
UPDD = 1 << 3
SDEOF = 1 << 19
RDMA_IRQ_BITS = 0x7f
VIOC_IRQ_BITS = 0xf << 23  # DT SPI119..122 => INTID151..154.
GICD_ISENABLER0 = 0x17301110
GICD_ICPENDR0 = 0x17301290
GICD_ISPENDR0 = 0x17301210


def ctrl(channel):
    return 0x400 + channel * 0x100


def stat(channel):
    return ctrl(channel) + 0x28


def functional_tests(qemu, output, root, spin):
    source = Instance(qemu, output, root, spin, 'functional',
                      diagnostic_psci=True)
    try:
        # Initial disabled and enable-without-UPD writes are silent. UPD is not
        # consumed synchronously or at VSR; repeated writes coalesce at VSF.
        program(source, 0, EDGES, 0)
        source.write(ctrl(0), 0)
        source.write(ctrl(0), IEN | 12)
        source.write(ctrl(0), IEN | 12)
        source.write(0, 0x101)
        value, _ = source.wait_status(0, 2)
        assert value == 2 and source.read(stat(0)) == 0
        clear_status(source, 0)
        value, _ = source.wait_status(0, 4)
        assert value & 0x0c == 0x0c
        assert source.read(stat(0)) == 0x06
        source.write(stat(0), RDMA_IRQ_BITS)
        clear_status(source, 0)
        source.write(ctrl(0), IEN | UPD | 12)
        source.write(ctrl(0), IEN | UPD | 12)
        assert source.read(ctrl(0)) & UPD
        assert source.read(stat(0)) == 0
        value, _ = source.wait_status(0, 2)
        assert value == 2 and source.read(stat(0)) == 0
        source.write(ctrl(0), IEN | UPD | 12)
        clear_status(source, 0)
        value, _ = source.wait_status(0, 4)
        assert value & 0x0c == 0x0c
        assert source.read(stat(0)) == (UPDD | 0x06)
        assert not (source.read(ctrl(0)) & UPD)
        source.write(stat(0), RDMA_IRQ_BITS)
        clear_status(source, 0)
        value, _ = source.wait_status(0, 4)
        assert value & 0x0c == 0x0c
        assert source.read(stat(0)) == 0x06  # no queued duplicate

        # Clearing UPD before VSF cancels only that update, not ordinary EOF.
        source.write(stat(0), RDMA_IRQ_BITS)
        clear_status(source, 0)
        value, _ = source.wait_status(0, 2)
        assert value == 2
        source.write(ctrl(0), IEN | UPD | 12)
        source.write(ctrl(0), IEN | 12)
        clear_status(source, 0)
        value, _ = source.wait_status(0, 4)
        assert value & 0x0c == 0x0c
        assert source.read(stat(0)) == 0x06

        # A disabled update emits UPDD and SDEOF without EOFR/EOFF. Test
        # pending-unmask delivery through every CFG group and selector.
        source.qmp.command('system_reset')
        program(source, 0, EDGES, 0)
        source.write(ctrl(0), UPD | 12)
        source.write(ctrl(0) + 0x2c, RDMA_IRQ_BITS)
        source.write(0x54, 0x3f)
        source.write(0, 0x101)
        gic_write(source, GICD_ISENABLER0, VIOC_IRQ_BITS)
        value, _ = source.wait_status(0, 4)
        assert value & 0x0c == 0x0c
        assert source.read(stat(0)) == (UPDD | SDEOF)
        assert not (source.read(0xa000) & (1 << 4))
        source.write(ctrl(0) + 0x2c, RDMA_IRQ_BITS & ~UPDD)
        assert source.read(0xa000) & (1 << 4)
        assert not (gic_read(source, GICD_ISPENDR0) & VIOC_IRQ_BITS)
        for group in range(4):
            cfg = 0xa400 + group * 0x30
            irq_bit = 1 << (23 + group)
            for select in (0, 1):
                source.write(cfg, select)
                gic_write(source, GICD_ICPENDR0, VIOC_IRQ_BITS)
                source.write(cfg + 0x20, 1 << 4)
                pending = gic_read(source, GICD_ISPENDR0) & VIOC_IRQ_BITS
                assert pending == irq_bit, (group, select, pending)
                source.write(cfg + 0x10, 1 << 4)
                gic_write(source, GICD_ICPENDR0, VIOC_IRQ_BITS)
                assert not (gic_read(source, GICD_ISPENDR0) & VIOC_IRQ_BITS)
                assert source.read(stat(0)) == (UPDD | SDEOF)
        source.write(stat(0), UPDD)
        gic_write(source, GICD_ICPENDR0, VIOC_IRQ_BITS)
        assert source.read(stat(0)) == SDEOF
        assert not (source.read(0xa000) & (1 << 4))
        assert not (gic_read(source, GICD_ISPENDR0) & VIOC_IRQ_BITS)

        # Stock CM4 leaves IEN clear and writes UPD on RDMA1 after reset.
        # A repeat must keep the completed device EOF visible while pending.
        source.qmp.command('system_reset')
        program(source, 0, EDGES, 0)
        source.write(0, 0x101)
        for expected in (0, SDEOF):
            source.wait_status(0, 2)
            clear_status(source, 0)
            source.write(ctrl(1), UPD | 12)
            assert source.read(stat(1)) == expected
            source.wait_status(0, 4)
            assert source.read(ctrl(1)) == 12
            assert source.read(stat(1)) == (UPDD | SDEOF)
            source.write(stat(1), UPDD)
            clear_status(source, 0)

        # The driver's disable sequence receives UPDD together with SDEOF,
        # never ordinary EOF. Re-enabling with UPD retained requests a new update.
        source.qmp.command('system_reset')
        program(source, 0, EDGES, 0)
        source.write(ctrl(0), IEN | 12)
        source.write(0, 0x101)
        source.wait_status(0, 2)
        clear_status(source, 0)
        source.write(ctrl(0), UPD | 12)
        value, _ = source.wait_status(0, 4)
        assert value & 0x0c == 0x0c
        assert source.read(stat(0)) == (SDEOF | UPDD)
        assert source.read(ctrl(0)) == 12
        source.write(stat(0), RDMA_IRQ_BITS)
        assert source.read(stat(0)) == SDEOF
        clear_status(source, 0)
        source.write(ctrl(0), IEN | UPD | 12)
        assert source.read(stat(0)) == 0
        value, _ = source.wait_status(0, 4)
        assert value & 0x0c == 0x0c
        assert source.read(stat(0)) == (UPDD | 0x06)

        # Channels complete only on their associated display. Offline UPD is
        # storage only, and disabled display 2 cannot manufacture completion.
        source.qmp.command('system_reset')
        program(source, 0, ALT, 0)
        program(source, 1, STOCK, 0)
        program(source, 2, ALT, 0)
        source.write(ctrl(0), IEN | UPD | 12)
        source.write(ctrl(1), IEN | 12)
        source.write(ctrl(4), IEN | UPD | 12)
        source.write(ctrl(8), UPD | 12)
        source.write(ctrl(12), UPD | 12)
        source.write(ctrl(17), UPD | 21)
        source.write(0, 0x101)
        source.write(0x100, 0x101)
        value, _ = source.wait_status(0, 4)
        assert value & 0x0c == 0x0c
        assert source.read(stat(0)) == (UPDD | 0x06)
        assert source.read(stat(1)) == 0x06
        assert source.read(stat(4)) == 0
        value, _ = source.wait_status(1, 4)
        assert value & 0x0c == 0x0c
        assert source.read(stat(4)) == (UPDD | 0x06)
        source.pause(.03)
        assert source.read(ctrl(8)) & UPD and source.read(stat(8)) == 0
        assert source.read(ctrl(12)) == (UPD | 12)
        assert source.read(ctrl(17)) == (UPD | 21)
        assert source.read(stat(12)) == 0 and source.read(stat(17)) == 0

        # Soft reset cancels an unpublished request and clears a latched UPDD.
        source.qmp.command('system_reset')
        program(source, 0, EDGES, 0)
        source.write(ctrl(0), IEN | UPD | 12)
        source.write(0, 0x101)
        source.wait_status(0, 2)
        clear_status(source, 0)
        source.write(0xa0d8, 1)
        source.write(0xa0d8, 0)
        assert source.read(ctrl(0)) == 0 and source.read(stat(0)) == 0
        source.wait_status(0, 4)
        assert source.read(stat(0)) == 0
        source.write(ctrl(0), IEN | UPD | 12)
        clear_status(source, 0)
        source.wait_status(0, 4)
        assert source.read(stat(0)) == (UPDD | 0x06)
        source.write(0xa0d8, 1)
        source.write(0xa0d8, 0)
        assert source.read(ctrl(0)) == 0 and source.read(stat(0)) == 0

        # System reset also clears a pending request and current completion.
        source.write(ctrl(0), IEN | UPD | 12)
        source.qmp.command('system_reset')
        source.pause(.03)
        assert source.read(ctrl(0)) == 0 and source.read(stat(0)) == 0
        program(source, 0, ALT, 0)
        source.write(ctrl(0), IEN | UPD | 12)
        source.write(0, 0x101)
        source.wait_status(0, 4)
        assert source.read(stat(0)) & UPDD
        source.qmp.command('system_reset')
        source.pause(.03)
        assert source.read(ctrl(0)) == 0 and source.read(stat(0)) == 0
    finally:
        source.close()


def migration_tests(qemu, legacy_qemu, output, root, spin):
    source = Instance(qemu, output, root, spin, 'migration-source')
    pending_destination = None
    status_destination = None
    legacy_source = None
    legacy_destination = None
    states = {}
    legacy_result = None
    try:
        # RDMACTRL/RDMASTAT already carry all state. Migrate between VSR and
        # VSF, then consume exactly one pending UPD on the destination.
        program(source, 0, EDGES, 0)
        source.write(ctrl(0), IEN | UPD | 12)
        source.write(0, 0x101)
        source.wait_status(0, 2)
        clear_status(source, 0)
        pending_destination = Instance(qemu, output, root, spin,
                                       'migration-pending', incoming=True)
        states['pending'] = migrate(source, pending_destination,
                                    output, 'updd-pending')
        assert pending_destination.read(ctrl(0)) & UPD
        assert pending_destination.read(stat(0)) == 0
        value, _ = pending_destination.wait_status(0, 4)
        assert value & 0x0c == 0x0c
        assert pending_destination.read(stat(0)) == (UPDD | 0x06)
        assert not (pending_destination.read(ctrl(0)) & UPD)

        # A second same-version migration retains latched UPDD without a new
        # pending request or duplicate publication at later VSF boundaries.
        status_destination = Instance(qemu, output, root, spin,
                                      'migration-status', incoming=True)
        states['status'] = migrate(pending_destination, status_destination,
                                   output, 'updd-status')
        assert status_destination.read(stat(0)) == (UPDD | 0x06)
        status_destination.pause(.05)
        assert status_destination.read(stat(0)) == (UPDD | 0x06)
        status_destination.write(stat(0), RDMA_IRQ_BITS)
        clear_status(status_destination, 0)
        status_destination.wait_status(0, 4)
        assert status_destination.read(stat(0)) == 0x06

        if legacy_qemu:
            # A pre-feature disabled channel with UPD clear must not acquire
            # UPDD merely because IEN=0 when loaded into the new model.
            legacy_source = Instance(legacy_qemu, output, root, spin,
                                     'legacy-source')
            program(legacy_source, 0, EDGES, 0)
            legacy_source.write(ctrl(0), IEN | 12)
            legacy_source.write(0, 0x101)
            legacy_source.wait_status(0, 2)
            clear_status(legacy_source, 0)
            legacy_source.write(ctrl(0), 12)
            legacy_destination = Instance(qemu, output, root, spin,
                                          'legacy-destination', incoming=True)
            states['legacy'] = migrate(legacy_source, legacy_destination,
                                       output, 'updd-legacy')
            assert not (legacy_destination.read(ctrl(0)) & UPD)
            legacy_destination.wait_status(0, 4)
            assert not (legacy_destination.read(stat(0)) & UPDD)
            legacy_destination.pause(.05)
            assert not (legacy_destination.read(stat(0)) & UPDD)
            legacy_result = 'pre-feature IEN=0/UPD=0 stream loads without phantom UPDD'
    finally:
        for instance in (legacy_destination, legacy_source, status_destination,
                         pending_destination, source):
            if instance is not None:
                instance.close()
    return states, legacy_result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    ap.add_argument('--legacy-qemu', type=Path,
                    help='optional pre-feature binary for old-stream migration')
    args = ap.parse_args()
    args.qemu = args.qemu.resolve()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    legacy_qemu = args.legacy_qemu.resolve() if args.legacy_qemu else None

    with tempfile.TemporaryDirectory(prefix='g5w-vioc-updd-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        spin = root / 'spin.bin'
        spin.write_bytes(bytes.fromhex('00000014'))
        functional_tests(args.qemu, args.output, root, spin)
        migration_states, legacy_result = migration_tests(
            args.qemu, legacy_qemu, args.output, root, spin)

    dump = args.output / 'vmstate.json'
    subprocess.run([str(args.qemu), '-M', 'gen5w-tcc803x-v1',
                    '-nodefaults', '-display', 'none', '-serial', 'none',
                    '-dump-vmstate', str(dump)], check=True, capture_output=True)
    state = json.loads(dump.read_text())['gen5w-tcc803x-vioc-intr']['Description']
    assert state['version_id'] >= 15 and state['minimum_version_id'] == 2
    fields = {field['field']: field for field in state['Fields']}
    assert fields['r.rdma_words']['version_id'] == 0
    assert fields['r.rdma_words']['num'] == 0x1200 // 4
    assert fields['r.rdma_words']['size'] == 4
    result = {
        'schema_version': 1,
        'scope': 'owned QEMU TCG bounded polling and v15 migration; no host-ns timing claim',
        'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
        'legacy_qemu_sha256': (hashlib.sha256(legacy_qemu.read_bytes()).hexdigest()
                               if legacy_qemu else None),
        'migration': {name: {'source': value[0]['status'],
                             'destination': value[1]['status']}
                      for name, value in migration_states.items()},
        'legacy_migration': legacy_result,
        'passed': [
            'no UPDD on initial/enable-without-UPD writes or VSR',
            'repeated UPD writes coalesce and complete once at VSF',
            'UPD clear cancels an unpublished request without suppressing enabled EOF',
            'UPDD W1C and local/global pending-unmask across all CFG groups/selectors/GIC',
            'enabled UPDD coexists with EOFR/EOFF; disabled UPD completes with SDEOF',
            'stock CM4 RDMA1 disable and repeat complete with IEN clear',
            'independent channels/displays, disabled-display and offline silence',
            'soft/system reset clear pending UPD and latched UPDD',
            'same-v15 migration preserves pending UPD and latched UPDD without duplication',
            'VMState reuses RDMACTRL/RDMASTAT storage with no schema change',
            *([legacy_result] if legacy_result else []),
        ],
    }
    (args.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
