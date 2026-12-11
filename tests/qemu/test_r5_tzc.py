#!/usr/bin/env python3
"""Owned A32 instructions verify TZC-400 TEE/REE filtering and debug stops."""
import argparse
from pathlib import Path
import struct
import subprocess
import tempfile
import time
from guest_build import assembly
from test_supervisor import QMP, connect

ROOT = Path(__file__).resolve().parents[2]
TZC = 0xe8330000
SECURE = 0x20000000
ALLOWED = SECURE + 0x1000
MARKER = 0xc1000100


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='g5w-tzc-') as directory:
        root = Path(directory)
        payload = root / 'tzc400.bin'
        ns_payload = root / 'tzc400-ns.bin'
        assembly(ROOT / 'tests/diagnostics/tzc400.S', 'aarch64-none-elf', payload)
        assembly(ROOT / 'tests/diagnostics/tzc400-ns.S', 'armv7-none-eabi', ns_payload)
        rom = root / 'owned-wfi-rom.bin'
        rom.write_bytes(struct.pack('<II', 0xe320f003, 0xeafffffd).ljust(131072, b'\0'))

        def scenario(action, pause, expected_status):
            machine = f'gen5w-tcc803x-v1,r5-rom={rom},pause-tzc-violation={"on" if pause else "off"}'
            command = [str(args.qemu.resolve()), '-M', machine, '-m', '4G', '-smp', '3',
                       '-display', 'none', '-serial', 'null', '-monitor', 'none', '-S',
                       '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                       '-qtest', f'unix:{root}/qtest,server=on,wait=off',
                       '-D', str(root / f'qemu-{action}-{pause}.log'), '-d', 'guest_errors']
            with (root / f'host-{action}-{pause}.log').open('w') as log:
                process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
                qmp = None
                try:
                    qmp = QMP(root / 'qmp')
                    with connect(root / 'qtest') as peer:
                        stream = peer.makefile('rwb', buffering=0)

                        def call(text):
                            stream.write(text.encode() + b'\n')
                            reply = stream.readline().decode().strip()
                            assert reply.startswith('OK'), reply
                            return reply

                        def read(address, width='l'):
                            return int(call(f'read{width} {address:#x}').split()[1], 0)

                        def write(address, value, width='l'):
                            call(f'write{width} {address:#x} {value:#x}')

                        def dram_mappings():
                            tree = qmp.command('human-monitor-command',
                                               {'command-line': 'info mtree'})
                            return [line.strip() for line in tree.splitlines()
                                    if 'gen5w.tzc400-dram-' in line]

                        def has_mapping(start, end, view):
                            prefix = f'{start:016x}-{end:016x}'
                            return any(line.startswith(prefix) and
                                       f'-dram-bypass-{view}-' in line
                                       for line in dram_mappings())

                        def wait_migration(peer):
                            deadline = time.monotonic() + 20
                            while time.monotonic() < deadline:
                                state = peer.command('query-migrate')
                                if state.get('status') == 'completed':
                                    return
                                assert state.get('status') not in ('failed', 'cancelled'), state
                                time.sleep(.02)
                            raise AssertionError('TZC migration timeout')

                        def check_migration():
                            uri = f'file:{root}/tzc-filter.vmstate'
                            qmp.command('migrate', {'uri': uri})
                            wait_migration(qmp)
                            destination_command = [
                                str(args.qemu.resolve()), '-M', machine, '-m', '4G', '-smp', '3',
                                '-display', 'none', '-serial', 'null', '-monitor', 'none', '-S',
                                '-incoming', 'defer',
                                '-qmp', f'unix:{root}/destination-qmp,server=on,wait=off']
                            destination = subprocess.Popen(destination_command, stdout=log,
                                                           stderr=subprocess.STDOUT)
                            destination_qmp = None
                            try:
                                destination_qmp = QMP(root / 'destination-qmp')
                                destination_qmp.command('migrate-incoming', {'uri': uri})
                                wait_migration(destination_qmp)
                                tree = destination_qmp.command(
                                    'human-monitor-command', {'command-line': 'info mtree'})
                                lines = [line.strip() for line in tree.splitlines()
                                         if 'gen5w.tzc400-dram-' in line]
                                assert sum('-dram-filter' in line for line in lines) == 1
                                assert any(line.startswith(f'{ALLOWED:016x}-{0xbfffffff:016x}') and
                                           '-dram-bypass-0-' in line for line in lines)
                                assert not any('-dram-bypass-1-' in line for line in lines)
                            finally:
                                if destination_qmp:
                                    destination_qmp.close()
                                if destination.poll() is None:
                                    destination.terminate()
                                    destination.wait(timeout=5)

                        def wait_for(predicate):
                            deadline = time.monotonic() + 0.25
                            while not predicate():
                                if time.monotonic() >= deadline:
                                    print(qmp.command('human-monitor-command', {'command-line': 'info registers', 'cpu-index': 0}))
                                    print('marker', hex(read(MARKER)), 'secure', hex(read(SECURE)),
                                          'gate', hex(read(TZC + 8)), 'attr0', hex(read(TZC + 0x110)),
                                          'attr1', hex(read(TZC + 0x130)),
                                          'status', qmp.command('query-status'))
                                    for trace in root.glob('qemu-*.log'):
                                        print(trace.name, trace.read_text(errors='replace'))
                                    raise AssertionError('owned A53 diagnostic timed out')
                                time.sleep(.005)

                        image = payload.read_bytes()
                        for offset in range(0, len(image), 4):
                            write(0xf1000000 + offset, int.from_bytes(image[offset:offset + 4], 'little'))
                        image = ns_payload.read_bytes()
                        for offset in range(0, len(image), 4):
                            write(0xf1000200 + offset, int.from_bytes(image[offset:offset + 4], 'little'))
                        write(0xf1000010, 0xea00009a)  # A32 data abort -> 0x280

                        # OP-TEE's byte-wise component-ID reads and the complete
                        # 4 KiB programming aperture must be present.
                        component = [read(TZC + offset, 'b') for offset in range(0xff0, 0x1000)]
                        assert component == [0x0d, 0, 0, 0, 0xf0, 0, 0, 0,
                                             0x05, 0, 0, 0, 0xb1, 0, 0, 0]
                        assert read(TZC) == 0x1f08
                        assert read(TZC + 0xfe0) == 0x60
                        assert read(TZC + 0xfe4) == 0xb4
                        assert read(TZC + 0xfe8) == 0x2b
                        assert read(TZC + 0xfec) == 0
                        for bank in (0xe8330000, 0xe8350000):
                            assert read(bank) == 0x1f08
                            assert read(bank + 0xff0) == 0x0d
                            assert read(bank + 0xff4) == 0xf0
                            assert read(bank + 0xff8) == 0x05
                            assert read(bank + 0xffc) == 0xb1

                        # The permissive reset policy uses direct RAM without
                        # any derived filter/bypass regions.
                        assert not dram_mappings()
                        # Region zero: secure and all NSAIDs read/write. Region
                        # one: 4 KiB secure-only DRAM at SECURE.
                        write(TZC + 0x110, 0xc0000000)
                        write(TZC + 0x114, 0xffffffff)
                        write(TZC + 0x120, 0)
                        write(TZC + 0x128, 0xfff)
                        write(TZC + 0x130, 0xc0000001)
                        write(TZC + 0x134, 0)
                        mappings = dram_mappings()
                        assert sum('-dram-filter' in line for line in mappings) == 1
                        assert has_mapping(ALLOWED, 0xbfffffff, 0)
                        assert not any('-dram-bypass-1-' in line for line in mappings)
                        if action == 0 and not pause:
                            check_migration()
                        write(TZC + 4, action)
                        write(TZC + 8, 1)
                        write(SECURE, 0)
                        assert read(TZC + 8) == 0x10001
                        assert read(TZC + 0x110) == 0xc0000001
                        assert read(TZC + 0x120) == 0
                        assert read(TZC + 0x128) == 0xfff
                        write(0x14400014, 0x10000005)
                        write(0x17100018, 1 << 24)
                        write(0x1710001c, 0)
                        write(0x17100020, 0xf1000000)
                        write(0x17000004, 0xffffffff)
                        qmp.command('cont')

                        if expected_status == 'debug':
                            wait_for(lambda: qmp.command('query-status')['status'] == 'debug')
                        else:
                            wait_for(lambda: read(MARKER) == 0x12345678)
                            if action & 1:
                                wait_for(lambda: read(MARKER + 0x14) == 0xa5)
                            else:
                                wait_for(lambda: read(MARKER + 0x10) == 0x5a)
                            assert qmp.command('query-status')['status'] == 'running'

                        assert read(SECURE) == 0x12345678
                        assert read(ALLOWED) == 0xcafebabe
                        assert read(MARKER + 0x18) == 0xcafebabe
                        assert read(TZC + 0x20) == 0
                        assert read(TZC + 0x24) == 0
                        assert read(TZC + 0x28) == (1 << 21) | (1 << 20)
                        assert read(TZC + 0x2c) == 0
                        status = read(TZC + 0x10)
                        if expected_status == 'debug' or action & 1:
                            assert status & 1
                        else:
                            # Two reads and one write after the first failure
                            # set overrun without replacing the first address.
                            assert status & 0x101 == 0x101
                        assert read(MARKER) == 0x12345678
                        if not (action & 1) and expected_status != 'debug':
                            assert read(MARKER + 4) == 0
                            assert read(MARKER + 8) == 0
                        write(TZC + 0x14, 1)
                        assert read(TZC + 0x10) == 0

                        # Moving a region immediately moves its enforcement hole;
                        # these locations are derived from registers, not baked in.
                        write(TZC + 0x120, 0x1000)
                        write(TZC + 0x128, 0x1fff)
                        assert has_mapping(SECURE, SECURE + 0xfff, 0)
                        assert has_mapping(SECURE + 0x2000, 0xbfffffff, 0)

                        # A second, different policy is resolved independently in
                        # each view. Adjacent permitted intervals coalesce again.
                        write(TZC + 0x140, 0x3000)
                        write(TZC + 0x148, 0x3fff)
                        write(TZC + 0x150, 0x40000001)  # secure read-only
                        write(TZC + 0x154, 0x10001)     # non-secure read/write
                        assert sum('-dram-filter' in line
                                   for line in dram_mappings()) == 2
                        assert has_mapping(SECURE, SECURE + 0xfff, 0)
                        assert has_mapping(SECURE + 0x2000, 0xbfffffff, 0)
                        assert has_mapping(SECURE, SECURE + 0x2fff, 1)
                        assert has_mapping(SECURE + 0x4000, 0xbfffffff, 1)

                        # Restoring the all-access policy removes the derived map;
                        # closing and reopening the gate follows the same path.
                        write(TZC + 0x130, 0)
                        write(TZC + 0x150, 0)
                        assert not dram_mappings()
                        write(TZC + 8, 0)
                        mappings = dram_mappings()
                        assert sum('-dram-filter' in line for line in mappings) == 2
                        assert not any('-dram-bypass-' in line for line in mappings)
                        write(TZC + 8, 1)
                        assert not dram_mappings()
                finally:
                    if qmp:
                        qmp.close()
                    if process.poll() is None:
                        process.terminate()
                        process.wait(timeout=5)

        scenario(0, False, 'running')  # OKAY, zero reads, dropped writes.
        scenario(1, False, 'running')  # DECERR reaches the owned abort vector.
        scenario(2, True, 'debug')     # TZCINT stops before secure handling.
        scenario(1, True, 'running')   # DECERR alone does not request a stop.
        print('TZC-400 secure/non-secure filtering, failure capture and pause tests passed')


if __name__ == '__main__':
    main()
