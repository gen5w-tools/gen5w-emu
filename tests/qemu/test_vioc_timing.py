#!/usr/bin/env python3
"""QEMU integration: independent programmed VIOC display timing and migration."""
import argparse
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import time
from test_supervisor import QMP

HZ = 88_200_000
BASE = 0x12000000
STOCK = (1920, 4, 30, 30, 720, 2, 10, 9)  # Exact BOE SDK profile: 1984x741.
ALT = (800, 80, 40, 80, 480, 7, 3, 10)  # Materially different: 1000x500.
EDGES = (3200, 80, 40, 80, 480, 64, 3, 10)  # Valid maximum-width sync pulse.


def timing_ns(profile, divider, lines=None):
    ha, hs, hf, hb, va, vs, vf, vb = profile
    htotal = ha + hs + hf + hb
    if lines is None:
        lines = va + vs + vf + vb
    divisor = 2 * divider if divider else 1
    clocks = htotal * lines * divisor
    return (clocks * 1_000_000_000 + HZ // 2) // HZ


class Instance:
    def __init__(self, qemu, output, root, spin, label, incoming=False,
                 diagnostic_psci=False, machine_options=()):
        self.label = label
        machine = 'gen5w-tcc803x-v1'
        if diagnostic_psci:
            machine += ',diagnostic-psci=on'
        machine = ','.join((machine, *machine_options))
        command = [str(qemu), '-M', machine,
                   '-accel', 'tcg,thread=single', '-m', '4G', '-nodefaults',
                   '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
                   '-device', f'loader,file={spin},addr=0x20000000,cpu-num=0,force-raw=on',
                   '-qmp', f'unix:{root}/{label}.qmp,server=on,wait=off',
                   '-qtest', f'unix:{root}/{label}.qtest,server=on,wait=off']
        if incoming:
            command += ['-incoming', 'defer']
        self.log = (output / f'{label}.log').open('w')
        self.process = subprocess.Popen(command, stdout=self.log,
                                        stderr=subprocess.STDOUT)
        try:
            self.qmp = QMP(root / f'{label}.qmp')
            self.peer = socket.socket(socket.AF_UNIX)
            self.peer.settimeout(5)
            self.peer.connect(str(root / f'{label}.qtest'))
            self.stream = self.peer.makefile('rwb', buffering=0)
        except Exception:
            self.process.kill()
            self.process.wait()
            self.log.close()
            raise

    def call(self, command):
        self.stream.write(command.encode() + b'\n')
        response = self.stream.readline().decode().strip()
        assert response.startswith('OK'), (self.label, command, response)
        return response

    def read(self, offset):
        return int(self.call(f'readl {BASE + offset:#x}').split()[1], 0)

    def write(self, offset, value):
        self.call(f'writel {BASE + offset:#x} {value:#x}')

    def pause(self, seconds):
        self.qmp.command('cont')
        time.sleep(seconds)
        self.qmp.command('stop')

    def wait_status(self, display, mask, timeout=1):
        started = time.monotonic()
        self.qmp.command('cont')
        try:
            while True:
                value = self.read(0x50 + 0x100 * display)
                if value & mask:
                    elapsed = time.monotonic() - started
                    self.qmp.command('stop')
                    return value, elapsed
                assert time.monotonic() - started < timeout, (
                    self.label, display, mask, value)
                time.sleep(.0001)
        finally:
            if self.qmp.command('query-status').get('status') == 'running':
                self.qmp.command('stop')

    def close(self):
        try:
            if self.process.poll() is None:
                self.qmp.command('quit')
                self.process.wait(timeout=5)
        finally:
            self.qmp.close()
            self.peer.close()
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait()
            self.log.close()


def program(instance, display, profile, divider):
    ha, hs, hf, hb, va, vs, vf, vb = profile
    base = display * 0x100
    for offset, value in ((0x0c, ((hs - 1) << 16) | (ha - 1)),
                          (0x10, ((hb - 1) << 16) | (hf - 1)),
                          (0x14, ((vs - 1) << 16) | (va - 1)),
                          (0x18, ((vb - 1) << 16) | (vf - 1)),
                          (0x08, divider)):
        instance.write(base + offset, value)


def statuses(instance):
    return [instance.read(0x50 + 0x100 * i) for i in range(3)]


def clear_status(instance, display):
    instance.write(0x50 + 0x100 * display, 0x3f)


def disable_and_ack(instance, display):
    instance.write(0x100 * display, 0)
    value, _ = instance.wait_status(display, 0x10)
    assert value & 0x10
    instance.write(0x50 + 0x100 * display, 0x10)


def wait_migration(qmp):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        state = qmp.command('query-migrate')
        if state.get('status') == 'completed':
            return state
        assert state.get('status') not in ('failed', 'cancelled'), state
        time.sleep(.02)
    raise AssertionError('migration timeout')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    args = ap.parse_args()
    args.qemu = args.qemu.resolve()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    stock_period = timing_ns(STOCK, 0)
    stock_sync = timing_ns(STOCK, 0, STOCK[5])
    alt_period = timing_ns(ALT, 0)
    alt_sync = timing_ns(ALT, 0, ALT[5])
    edge_period = timing_ns(EDGES, 0)
    edge_sync = timing_ns(EDGES, 0, EDGES[5])
    assert (stock_period, stock_sync) == (16668299, 44989)
    assert (alt_period, alt_sync) == (5668934, 79365)
    assert edge_sync > 1_000_000

    with tempfile.TemporaryDirectory(prefix='g5w-vioc-timing-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        spin = root / 'spin.bin'
        spin.write_bytes(bytes.fromhex('00000014'))
        source = Instance(args.qemu, args.output, root, spin, 'source')
        destination = None
        try:
            # Disabled timing storage never manufactures events.
            for i in range(3):
                program(source, i, STOCK, 0)
            source.pause(.04)
            assert statuses(source) == [0, 0, 0]

            # Stock cadence reaches RU in the programmed, not fixed-60 Hz, model.
            program(source, 0, STOCK, 0)
            source.write(0x400, (1 << 28) | 12)
            source.write(0, 0x101)
            value, stock_elapsed = source.wait_status(0, 8)
            assert value == 0x0e
            assert .008 < stock_elapsed < .10, stock_elapsed
            assert source.read(0x428) == 0x06
            clear_status(source, 0)
            source.write(0x428, 0x7f)
            disable_and_ack(source, 0)
            source.pause(.04)
            assert source.read(0x50) == 0
            assert source.read(0x428) == 0

            # A long programmed sync makes the two edges unambiguous to polling.
            source.qmp.command('system_reset')
            program(source, 0, EDGES, 0)
            assert (source.read(0x14) >> 16) & 0x3f == 63
            source.write(0x400, (1 << 28) | 12)
            source.write(0, 0x101)
            value, _ = source.wait_status(0, 2)
            assert value == 2, value  # VSR alone, never the old coalesced 0xe.
            clear_status(source, 0)
            value, sync_elapsed = source.wait_status(0, 4)
            assert value & 0x0c == 0x0c, value
            assert source.read(0x428) == 0x06
            assert 0 < sync_elapsed < .05, sync_elapsed

            # Three independent timers with DCLKDIV periods alt, 2*alt, 4*alt.
            source.qmp.command('system_reset')
            for i in range(3):
                program(source, i, ALT, i)
                source.write(0x100 * i, 0x101)
            value, alt_elapsed = source.wait_status(0, 2)
            assert value & 2
            assert statuses(source)[1:] == [0, 0]
            assert alt_elapsed < stock_elapsed * .75, (alt_elapsed, stock_elapsed)
            for i in range(3):
                clear_status(source, i)
            # DD completes display 0 without disturbing divided displays 1/2.
            divided_started = time.monotonic()
            disable_and_ack(source, 0)
            value, _ = source.wait_status(1, 2)
            divided_elapsed = time.monotonic() - divided_started
            assert value & 2
            assert source.read(0x50) == 0 and source.read(0x250) == 0
            assert divided_elapsed > alt_elapsed * .25
            for i in range(3):
                clear_status(source, i)
            disable_and_ack(source, 1)
            value, _ = source.wait_status(2, 2)
            assert value & 2
            assert source.read(0x50) == 0 and source.read(0x150) == 0
            source.write(0x200, 0)

            # Repeated framebuffer commits must leave the active scanout
            # running while rewriting DCTRL and the current timing values.
            source.qmp.command('system_reset')
            program(source, 0, STOCK, 1)
            source.write(0, 0x101)
            for _ in range(18):
                source.pause(.003)
                source.write(0, 0x101)
                source.write(0x08, 1)
            assert source.read(0x50) & 0x08, 'frame rewrites starved RU'

            # Changed timings replace old deadlines.
            source.qmp.command('system_reset')
            program(source, 0, ALT, 0)
            source.write(0, 0x101)
            source.pause(.002)
            source.write(0x08, 1)
            source.pause(.004)  # Beyond the old undivided remaining deadline.
            assert source.read(0x50) == 0
            value, _ = source.wait_status(0, 2)
            assert value & 2
            clear_status(source, 0)
            program(source, 0, STOCK, 0)
            source.pause(.008)  # Beyond the alternative period, before stock.
            assert source.read(0x50) == 0
            value, _ = source.wait_status(0, 2)
            assert value & 2
            clear_status(source, 0)
            source.write(0, 0)

            # Migrate display 0 between edges and display 1 before its first VSR.
            source.qmp.command('system_reset')
            program(source, 0, EDGES, 0)
            program(source, 1, STOCK, 1)
            source.write(0, 0x101)
            source.write(0x100, 0x101)
            value, _ = source.wait_status(0, 2)
            assert value == 2
            assert statuses(source) == [2, 0, 0]
            uri = f'file:{args.output}/timing.vmstate'
            source.qmp.command('migrate', {'uri': uri})
            source_migration = wait_migration(source.qmp)
            destination = Instance(args.qemu, args.output, root, spin,
                                   'destination', incoming=True)
            destination.qmp.command('migrate-incoming', {'uri': uri})
            destination_migration = wait_migration(destination.qmp)
            assert destination.read(0x108) == 1
            assert statuses(destination) == [2, 0, 0]
            clear_status(destination, 0)
            value, _ = destination.wait_status(0, 4)
            assert value & 0x0c == 0x0c
            disable_and_ack(destination, 0)
            clear_status(destination, 0)
            value, _ = destination.wait_status(1, 2)
            assert value & 2
            assert destination.read(0x50) == 0
            destination.qmp.command('system_reset')
            destination.pause(.05)
            assert statuses(destination) == [0, 0, 0]
            assert destination.read(0) == 0 and destination.read(0x100) == 0
        finally:
            if destination is not None:
                destination.close()
            source.close()

    dump = args.output / 'vmstate.json'
    subprocess.run([str(args.qemu), '-M', 'gen5w-tcc803x-v1',
                    '-nodefaults', '-display', 'none', '-serial', 'none',
                    '-dump-vmstate', str(dump)], check=True, capture_output=True)
    state = json.loads(dump.read_text())['gen5w-tcc803x-vioc-intr']['Description']
    assert state['version_id'] >= 15 and state['minimum_version_id'] == 2
    fields = {field['field']: field for field in state['Fields']}
    assert fields['frame_timer']['version_id'] == 4
    for name in ('frame_timer_12[0]', 'frame_timer_12[1]',
                 'display_next_event', 'display_deadline'):
        assert fields[name]['version_id'] == 14
    assert fields['display_next_event']['num'] == 3
    assert fields['display_next_event']['size'] == 1
    assert fields['display_deadline']['num'] == 3
    assert fields['display_deadline']['size'] == 8
    result = {
        'schema_version': 1,
        'scope': 'owned QEMU TCG timing observations and same-version migration',
        'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
        'stock': {'htotal': 1984, 'vtotal': 741, 'period_ns': stock_period,
                  'vsync_ns': stock_sync, 'observed_ru_seconds': stock_elapsed},
        'alternative': {'htotal': 1000, 'vtotal': 500, 'period_ns': alt_period,
                        'vsync_ns': alt_sync, 'observed_vsr_seconds': alt_elapsed},
        'edge_profile': {'period_ns': edge_period, 'vsync_ns': edge_sync,
                         'observed_vsr_to_vsf_seconds': sync_elapsed},
        'migration': {'source': source_migration['status'],
                      'destination': destination_migration['status']},
        'passed': [
            'disabled displays stay quiet',
            'stock 1984x741 programmed profile reaches RU',
            'alternative 1000x500 profile runs materially faster',
            'DCLKDIV zero and nonzero 2*n ordering',
            'three independent enable/disable schedules',
            'timing and divider writes replace pending deadlines without duplicates',
            'VSR precedes distinct VSF/RU and scanout RDMA EOF',
            'migration restores VSR-to-VSF phase and an independent display deadline',
            'destination reset cancels every display timer',
            'VMState preserves legacy display-0 timer and versions new state',
        ],
    }
    (args.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
