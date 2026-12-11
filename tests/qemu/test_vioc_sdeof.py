#!/usr/bin/env python3
"""QEMU integration: scanout RDMA SDEOF disable completion and migration."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from test_vioc_timing import (ALT, EDGES, Instance, clear_status, program,
                              statuses, wait_migration)

IEN = 1 << 28
SDEOF = 1 << 19
RDMA_IRQ_BITS = 0x7f
VIOC_IRQ0 = 1 << 23  # DT SPI119 => INTID151.
GICD_ISENABLER0 = 0x17301110
GICD_ICPENDR0 = 0x17301290
GICD_ISPENDR0 = 0x17301210


def gic_read(instance, address):
    return int(instance.call(f'readl {address:#x}').split()[1], 0)


def gic_write(instance, address, value):
    instance.call(f'writel {address:#x} {value:#x}')


def migrate(source, destination, output, name):
    uri = f'file:{output}/{name}.vmstate'
    source.qmp.command('migrate', {'uri': uri})
    source_state = wait_migration(source.qmp)
    destination.qmp.command('migrate-incoming', {'uri': uri})
    destination_state = wait_migration(destination.qmp)
    return source_state, destination_state


def functional_tests(qemu, output, root, spin):
    source = Instance(qemu, output, root, spin, 'functional',
                      diagnostic_psci=True)
    try:
        # Enable and already-disabled writes are silent. A real disable at VSR
        # completes only at the following VSF, without an RDMA CFG/GIC source.
        program(source, 0, EDGES, 0)
        source.write(0x400, 12)
        source.write(0x400, IEN | 12)
        source.write(0x400, IEN | 12)
        source.write(0x800, 0)
        source.write(0x800, 0x10000)
        assert source.read(0x428) == 0 and source.read(0x828) == 0
        source.write(0x54, 0x3f)  # Display status cannot account for IRQ delivery.
        source.write(0x42c, 0)
        source.write(0xa420, 1 << 4)  # CFG group 0: unmask RDMA0.
        gic_write(source, GICD_ISENABLER0, VIOC_IRQ0)
        gic_write(source, GICD_ICPENDR0, VIOC_IRQ0)
        source.write(0, 0x101)
        value, _ = source.wait_status(0, 2)
        assert value == 2
        clear_status(source, 0)
        source.write(0x400, 12)
        assert source.read(0x428) == 0
        value, _ = source.wait_status(0, 4)
        assert value & 0x0c == 0x0c
        assert source.read(0x428) == SDEOF
        assert not (source.read(0xa000) & (1 << 4))
        assert not (source.read(0xa010) & (1 << 4))
        assert not (gic_read(source, GICD_ISPENDR0) & VIOC_IRQ0)

        # The read-only indication is retained, is not W1C, and disabled rewrites
        # do not arm another request. Re-enable clears it immediately.
        source.write(0x428, 0xffffffff)
        source.write(0x400, 0)  # Disabled rewrite without a new UPD request.
        assert source.read(0x428) == SDEOF
        source.pause(.05)
        assert source.read(0x428) == SDEOF
        assert not (source.read(0xa000) & (1 << 4))
        assert not (gic_read(source, GICD_ISPENDR0) & VIOC_IRQ0)
        source.write(0x400, IEN | 12)
        assert source.read(0x428) == 0

        # Re-enable between VSR and VSF cancels the pending completion. Ordinary
        # enabled EOFR/EOFF still occur at that same boundary.
        clear_status(source, 0)
        value, _ = source.wait_status(0, 2)
        assert value == 2
        source.write(0x400, 12)
        source.write(0x400, IEN | 12)
        clear_status(source, 0)
        value, _ = source.wait_status(0, 4)
        assert value & 0x0c == 0x0c
        assert source.read(0x428) == 0x06
        source.write(0x42c, RDMA_IRQ_BITS)
        source.write(0x428, RDMA_IRQ_BITS)
        gic_write(source, GICD_ICPENDR0, VIOC_IRQ0)

        # Independent displays/channels retain their own ordinary completions;
        # offline IEN transitions never enter a display completion schedule.
        source.qmp.command('system_reset')
        for display in range(3):
            program(source, display, ALT, display)
            source.write(0x400 + display * 0x400, IEN | 12)
            source.write(0x100 * display, 0x101)
        source.write(0x500, IEN | 12)
        for channel in (12, 17):
            base = 0x400 + channel * 0x100
            source.write(base, IEN | 12)
            source.write(base, 12)
        value, _ = source.wait_status(0, 2)
        assert value & 2
        for display in range(3):
            clear_status(source, display)
        for channel in (0, 1, 4, 8, 12, 17):
            source.write(0x428 + channel * 0x100, RDMA_IRQ_BITS)
        source.write(0x400, 12)
        source.write(0x800, 12)
        value, _ = source.wait_status(0, 4)
        assert value & 0x0c == 0x0c
        actual = source.read(0x428)
        assert actual == SDEOF, hex(actual)
        assert source.read(0x528) == 0x06
        assert source.read(0x1028) == 0 and source.read(0x1528) == 0
        value, _ = source.wait_status(1, 4)
        assert value & 0x0c == 0x0c
        assert source.read(0x828) == SDEOF
        value, _ = source.wait_status(2, 4)
        assert value & 0x0c == 0x0c
        assert source.read(0xc28) == 0x06
        assert source.read(0x428) == SDEOF
        assert source.read(0x1028) == 0 and source.read(0x1528) == 0

        # Display DD is not an RDMA EOF boundary, even with an RDMA request armed.
        source.qmp.command('system_reset')
        program(source, 0, EDGES, 0)
        source.write(0x400, IEN | 12)
        source.write(0, 0x101)
        value, _ = source.wait_status(0, 2)
        assert value == 2
        clear_status(source, 0)
        source.write(0x400, 12)
        source.write(0, 0)
        value, _ = source.wait_status(0, 0x10)
        assert value == 0x10
        assert source.read(0x428) == 0
        source.pause(.03)
        assert source.read(0x428) == 0

        # Both RDMA soft reset and system reset cancel a pending request and
        # clear an already-published indication without a later stale event.
        source.qmp.command('system_reset')
        program(source, 0, EDGES, 0)
        source.write(0x400, IEN | 12)
        source.write(0, 0x101)
        source.wait_status(0, 2)
        clear_status(source, 0)
        source.write(0x400, 12)
        source.write(0xa0d8, 1)
        source.write(0xa0d8, 0)
        assert source.read(0x400) == 0 and source.read(0x428) == 0
        source.wait_status(0, 4)
        assert source.read(0x428) == 0

        source.write(0x400, IEN | 12)
        clear_status(source, 0)
        source.wait_status(0, 2)
        source.write(0x400, 12)
        clear_status(source, 0)
        source.wait_status(0, 4)
        assert source.read(0x428) == SDEOF
        source.write(0xa0d8, 1)
        source.write(0xa0d8, 0)
        assert source.read(0x428) == 0

        source.write(0x400, IEN | 12)
        clear_status(source, 0)
        source.wait_status(0, 2)
        source.write(0x400, 12)
        source.qmp.command('system_reset')
        source.pause(.05)
        assert source.read(0x428) == 0 and statuses(source) == [0, 0, 0]
    finally:
        source.close()


def migration_tests(qemu, legacy_qemu, output, root, spin):
    source = Instance(qemu, output, root, spin, 'migration-source')
    pending_destination = None
    status_destination = None
    legacy_source = None
    legacy_destination = None
    migration_states = {}
    legacy_result = None
    try:
        # Migrate an armed request between VSR and VSF. It must complete once on
        # the destination's existing VSF, not during post-load reconstruction.
        program(source, 0, EDGES, 0)
        source.write(0x400, IEN | 12)
        source.write(0, 0x101)
        source.wait_status(0, 2)
        clear_status(source, 0)
        source.write(0x400, 12)
        assert source.read(0x428) == 0
        pending_destination = Instance(qemu, output, root, spin,
                                       'migration-pending', incoming=True)
        migration_states['pending'] = migrate(source, pending_destination,
                                              output, 'sdeof-pending')
        assert pending_destination.read(0x428) == 0
        value, _ = pending_destination.wait_status(0, 4)
        assert value & 0x0c == 0x0c
        assert pending_destination.read(0x428) == SDEOF
        pending_destination.write(0x428, 0xffffffff)
        pending_destination.pause(.05)
        assert pending_destination.read(0x428) == SDEOF

        # A second same-version migration carries current read-only status but no
        # completed request that could publish a duplicate on a later VSF.
        status_destination = Instance(qemu, output, root, spin,
                                      'migration-status', incoming=True)
        migration_states['status'] = migrate(pending_destination,
                                             status_destination, output,
                                             'sdeof-status')
        assert status_destination.read(0x428) == SDEOF
        status_destination.pause(.05)
        assert status_destination.read(0x428) == SDEOF
        status_destination.write(0x400, IEN | 12)
        assert status_destination.read(0x428) == 0
        clear_status(status_destination, 0)
        status_destination.wait_status(0, 4)
        assert status_destination.read(0x428) == 0x06

        if legacy_qemu:
            # v14 has no pending mask. A migrated disabled RDMA must not infer a
            # request merely from IEN=0, including across subsequent VSFs.
            legacy_source = Instance(legacy_qemu, output, root, spin,
                                     'legacy-source')
            program(legacy_source, 0, EDGES, 0)
            legacy_source.write(0x400, IEN | 12)
            legacy_source.write(0, 0x101)
            legacy_source.wait_status(0, 2)
            clear_status(legacy_source, 0)
            legacy_source.write(0x400, 12)
            legacy_destination = Instance(qemu, output, root, spin,
                                          'legacy-destination', incoming=True)
            migration_states['legacy'] = migrate(legacy_source,
                                                 legacy_destination, output,
                                                 'legacy-v14')
            assert legacy_destination.read(0x400) == 12
            assert legacy_destination.read(0x428) == 0
            legacy_destination.wait_status(0, 4)
            assert legacy_destination.read(0x428) == 0
            legacy_destination.pause(.05)
            assert legacy_destination.read(0x428) == 0
            legacy_result = 'v14 disabled RDMA loads without pending or stale SDEOF'
    finally:
        for instance in (legacy_destination, legacy_source, status_destination,
                         pending_destination, source):
            if instance is not None:
                instance.close()
    return migration_states, legacy_result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    ap.add_argument('--legacy-qemu', type=Path,
                    help='optional pre-v15 binary for old-stream migration')
    args = ap.parse_args()
    args.qemu = args.qemu.resolve()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    legacy_qemu = args.legacy_qemu.resolve() if args.legacy_qemu else None

    with tempfile.TemporaryDirectory(prefix='g5w-vioc-sdeof-', dir=tempfile.gettempdir()) as directory:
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
    pending = fields['r.rdma_disable_pending']
    assert pending['version_id'] == 15 and pending.get('num', 1) == 1
    assert pending['size'] == 4
    for name in ('frame_timer_12[0]', 'frame_timer_12[1]',
                 'display_next_event', 'display_deadline'):
        assert fields[name]['version_id'] == 14
    result = {
        'schema_version': 1,
        'scope': 'owned QEMU TCG bounded polling and v14/v15 migration; no host-ns timing claim',
        'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
        'legacy_qemu_sha256': (hashlib.sha256(legacy_qemu.read_bytes()).hexdigest()
                               if legacy_qemu else None),
        'migration': {name: {'source': states[0]['status'],
                             'destination': states[1]['status']}
                      for name, states in migration_states.items()},
        'legacy_migration': legacy_result,
        'passed': [
            'no SDEOF on enable, enabled rewrite or already-disabled RDMACTRL writes',
            'real scanout IEN disable completes at next VSF, never at VSR',
            'SDEOF is read-only, retained, non-W1C and absent from CFG/GIC sources',
            'exactly-once request with re-enable cancellation and ordinary EOF retention',
            'independent channels/displays and offline RDMA12-17 silence',
            'display DD does not manufacture RDMA SDEOF',
            'soft/system reset clear pending requests and current SDEOF',
            'same-v15 migration preserves one pending request and current SDEOF',
            'VMState v15 adds one 32-bit pending mask without resizing v14 arrays',
            *([legacy_result] if legacy_result else []),
        ],
    }
    (args.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
