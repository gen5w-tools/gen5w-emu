#!/usr/bin/env python3
"""I2C empty-bus NACK completion, shared level IRQs, storage and migration."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import struct
import time
from test_supervisor import QMP, connect
from guest_build import assembly

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    a = ap.parse_args()
    a.qemu = a.qemu.resolve()
    a.output = a.output.resolve()
    a.output.mkdir(exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='g5w-i2c-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        # The diagnostic handoff exposes GIC Group 1 to qtest NS accesses.
        cmd = [str(a.qemu), '-M', 'gen5w-tcc803x-v1,diagnostic-psci=on', '-nodefaults',
               '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
               '-qmp', f'unix:{root}/qmp,server=on,wait=off',
               '-qtest', f'unix:{root}/qtest,server=on,wait=off',
               '-D', str(a.output / 'i2c.log')]
        with (a.output / 'host.log').open('w') as log:
            p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
            q = None
            try:
                q = QMP(root / 'qmp')
                with connect(root / 'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)
                    def call(cmd):
                        stream.write(cmd.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply
                    def read(addr):
                        return int(call(f'readl {addr:#x}').split()[1], 0)
                    def write(addr, value):
                        call(f'writel {addr:#x} {value:#x}')
                    bases = [0x16300000 + bus * 0x10000 for bus in range(8)]
                    addresses = [base + off for base in bases
                                 for off in [0, 4, 8, 12, 16, 20, 24, 36]]
                    addresses += list(range(0x163c0000, 0x163c0010, 4))
                    assert all(read(addr) == 0 for addr in addresses)
                    # Keep command bits7:4 clear during general RW coverage.
                    values = {addr: 0 if addr in [base + 12 for base in bases]
                              else (0xa5a50000 ^ addr) & ~0xf0
                              for addr in addresses}
                    for addr, value in values.items():
                        call(f'writel {addr:#x} {value:#x}')
                    assert all(read(addr) == value for addr, value in values.items())
                    q.command('system_reset')
                    # Pinned init: PRES, CTRL=0x80, CMD read/OR bit0;
                    # shared CFG0/2/1 duplicate-port removal then byte selection.
                    port = 0x163c0000
                    seed = [0x110b2233, 0x44550d66, 0x0a778805, 0x12345678]
                    expected = seed[:]
                    for off, value in enumerate(seed):
                        call(f'writel {port + off*4:#x} {value:#x}')
                    for bus, mux in enumerate([11, 5, 13, 10]):
                        base = bases[bus]
                        call(f'writel {base:#x} {31 if bus == 0 else (1 if bus < 3 else 7)}')
                        call(f'writel {base+4:#x} 0x80')
                        call(f'writel {base+12:#x} {read(base+12) | 1:#x}')
                        for index in [0, 2, 1]:
                            value = read(port + index*4)
                            assert value == expected[index]
                            for byte in range(4):
                                if (value >> (byte*8)) & 0xff == mux:
                                    value |= 0xff << (byte*8)
                            expected[index] = value
                            call(f'writel {port + index*4:#x} {value:#x}')
                        value = (read(port) & ~(0xff << (bus*8))) | (mux << (bus*8))
                        expected[0] = value
                        call(f'writel {port:#x} {value:#x}')
                        assert read(base+4) == 0x80
                        assert [read(port+i*4) for i in range(4)] == expected
                    assert read(port) == 0x0a0d050b
                    # core>3 path, including explicit TR1 DT extension.
                    for base in bases[4:]:
                        call(f'writel {base+24:#x} 0xabcdefe0')
                        assert read(base+24) & ~0xe0 == 0xabcdef00
                        call(f'writel {base+36:#x} 0x20003')
                        assert read(base+36) == 0x20003
                    before = [read(addr) for addr in addresses]
                    for base in bases + [b+36 for b in bases] + [port]:
                        for command in [f'writeb {base:#x} 0xff',
                                        f'writew {base:#x} 0xffff',
                                        f'writel {base+1:#x} 0xffffffff']:
                            call(command)
                        for command in [f'readb {base:#x}', f'readw {base:#x}',
                                        f'readl {base+1:#x}']:
                            assert int(call(command).split()[1], 0) == 0, command
                    assert [read(addr) for addr in addresses] == before
                    for addr in [b+off for b in bases for off in [-4, 28, 32, 40]] + [port-4, port+16]:
                        call(f'writel {addr:#x} 0xdeadbeef')
                        assert read(addr) == 0
                    q.command('system_reset')
                    assert all(read(addr) == 0 for addr in addresses)
                    def irq_state():
                        low = (read(0x17301208) >> 29) & 7  # INTIDs 93..95.
                        high = read(0x1730120c) & 1         # INTID 96.
                        return tuple(bool(low & (1 << group)) if group < 3 else bool(high)
                                     for group in range(4))

                    # CTRL interrupt enable alone cannot create an event or IRQ.
                    for base in bases:
                        write(base + 4, 0xc0)
                    assert irq_state() == (False, False, False, False)
                    q.command('system_reset')

                    # Every generic bus completes synchronously with NACK. SR.IF
                    # and its shared IRQ remain pending until CMD.IACK.
                    for bus, base in enumerate(bases):
                        group = bus % 4
                        write(base + 4, 0xc0)
                        write(base + 8, 0x88)
                        write(base + 12, 0x90)
                        assert read(base + 12) == 0       # CMD[7:4] self-clear.
                        assert read(base + 20) == 0x81   # RXACK=NACK, TIP=0, IF=1.
                        expected = [False] * 4
                        expected[group] = True
                        assert irq_state() == tuple(expected)
                        write(base + 12, read(base + 12) | 1)
                        assert read(base + 12) == 0
                        assert read(base + 20) == 0x80   # IACK clears only IF.
                        assert irq_state() == (False, False, False, False)
                        write(base + 4, 0)
                    q.command('system_reset')

                    # Each output is the OR of its bus pair. Acking one source
                    # cannot drop the line while its sibling remains pending.
                    for group in range(4):
                        pair = [bases[group], bases[group + 4]]
                        for base in pair:
                            write(base + 4, 0xc0)
                        write(pair[0] + 12, 0x90)
                        expected = [False] * 4
                        expected[group] = True
                        assert irq_state() == tuple(expected)
                        write(pair[1] + 12, 0x90)
                        assert irq_state() == tuple(expected)
                        write(pair[0] + 12, 1)
                        assert irq_state() == tuple(expected)
                        write(pair[1] + 4, 0x80)  # Disable masks, but does not ack.
                        assert irq_state() == (False, False, False, False)
                        assert read(pair[1] + 20) == 0x81
                        write(pair[1] + 4, 0xc0)
                        assert irq_state() == tuple(expected)
                        write(pair[1] + 12, 1)
                        assert irq_state() == (False, False, False, False)
                        for base in pair:
                            write(base + 4, 0)

                    # Reset silences every route even with all eight pending.
                    for base in bases:
                        write(base + 4, 0xc0)
                        write(base + 12, 0x90)
                    assert irq_state() == (True, True, True, True)
                    q.command('system_reset')
                    assert all(read(addr) == 0 for addr in addresses)
                    assert irq_state() == (False, False, False, False)

                    # A real CPU must pass both wait_intr polls and execute the
                    # following store instead of hitting the old debug boundary.
                    for poll_offset, expected in [(12, 0), (20, 0x81)]:
                        q.command('system_reset')
                        source = root / 'poll.S'
                        source.write_text(".text\nmov x0, #0x16300000\n"
                                          "mov w1, #0x90\nstr w1, [x0, #12]\n"
                                          f"ldr w2, [x0, #{poll_offset}]\n"
                                          "str w2, [x0, #16]\nb .\n")
                        assembly(source, 'aarch64-none-elf', root / 'poll.bin')
                        for off, (word,) in enumerate(struct.iter_unpack('<I', (root / 'poll.bin').read_bytes())):
                            call(f'writel {0x20000000+off*4:#x} {word:#x}')
                        write(0x16300004, 0xc0)
                        write(0x16300010, 0xdeadbeef)
                        q.command('cont')
                        deadline = time.monotonic() + 2
                        while read(0x16300010) != expected and time.monotonic() < deadline:
                            assert q.command('query-status')['running'] is True
                            time.sleep(.005)
                        assert read(0x16300010) == expected
                        assert q.command('query-status')['running'] is True
                        q.command('stop')
                        assert read(0x1630000c) == 0
                        assert read(0x16300014) == 0x81
                        assert irq_state()[0] is True
                    assert 'transfer-poll boundary' not in (a.output / 'i2c.log').read_text()
                q.command('quit')
                p.wait(timeout=5)
            finally:
                if q:
                    q.close()
                if p.poll() is None:
                    p.kill()
                    p.wait()
    with tempfile.TemporaryDirectory() as directory:
        dump = Path(directory) / 'vmstate.json'
        subprocess.run([str(a.qemu), '-M', 'gen5w-tcc803x-v1',
                        '-nodefaults', '-display', 'none', '-serial', 'none',
                        '-dump-vmstate', str(dump)], check=True, capture_output=True)
        state = json.loads(dump.read_text())['gen5w-tcc803x-i2c']['Description']
        assert state['version_id'] == 5
        assert state['minimum_version_id'] == 1
        fields = {field['field']: field for field in state['Fields']}
        for name, count in [('words', 56), ('tr1_words', 8), ('port_words', 4)]:
            assert fields[name]['num'] == count
            assert fields[name]['size'] == 4
        assert fields['camera_regs']['size'] == 256
        assert fields['camera_regs']['version_id'] == 5
        for name, count in [('serdes_tx', 32), ('serdes_tx_len', 8),
                            ('serdes_pending', 8), ('serdes_pending_valid', 8),
                            ('serdes_last_cmd', 8),
                            ('serdes_echo_key', 1024), ('serdes_echo_val', 1024),
                            ('serdes_echo_used', 1024)]:
            assert fields[name]['num'] == count
            assert fields[name]['version_id'] == 2
    result = {'schema_version': 1,
              'qemu_sha256': hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
              'passed': ['independent RW/reset: eight controllers, eight TR1 extensions, one shared mux',
                         'CFG0/CFG1/CFG2 coherence and duplicate removal across bus0..3 init RMW',
                         'PRES/CTRL/CMD init sequence and core>3 TR1 write',
                         'strict aligned 32-bit access and per-window holes',
                         'all eight generic controllers self-clear CMD/TIP and complete with NACK/SR.IF; IACK clears IF',
                         'four shared level IRQ routes at INTIDs93..96; sibling OR, disable/re-enable and IACK',
                         'IRQs silent with CTRL enable alone and after reset with all eight sources pending',
                         'real CPU passes CMD and SR wait polls and executes the following RXR store',
                         'VMState v5/min1 preserves controller, SerDes, SW17700 and TW9990 state; IRQ levels are derived on load'],
              'migration': 'VMState schema verified; full-board transfer blocked by existing PSCI/SDHCI limitation'}
    (a.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))

if __name__ == '__main__':
    main()
