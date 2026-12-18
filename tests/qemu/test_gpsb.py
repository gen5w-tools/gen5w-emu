#!/usr/bin/env python3
"""GPSB loopback PIO/dedicated DMA, IRQs, strict access, reset and migration."""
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
    with tempfile.TemporaryDirectory(prefix='g5w-gpsb-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        # The diagnostic handoff exposes GIC Group 1 to qtest NS accesses.
        cmd = [str(a.qemu), '-M', 'gen5w-tcc803x-v1,diagnostic-psci=on', '-nodefaults',
               '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
               '-qmp', f'unix:{root}/qmp,server=on,wait=off',
               '-qtest', f'unix:{root}/qtest,server=on,wait=off']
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

                    def write_ram(addr, data):
                        for index, value in enumerate(data):
                            call(f'writeb {addr + index:#x} {value:#x}')

                    def read_ram(addr, size):
                        return bytes(int(call(f'readb {addr + index:#x}').split()[1], 0)
                                     for index in range(size))

                    bases = [0x16900000, 0x16910000, 0x16920000]
                    addresses = [base + off for base, size in
                                 [(0x16900000, 0x38), (0x16910000, 0x38), (0x16920000, 0x38),
                                  (0x16960000, 0x20), (0x16970000, 0x84)]
                                 for off in range(0, size, 4)]
                    storage_addresses = [addr for addr in addresses
                                         if not any(addr in (base, base + 4, base + 0xc,
                                                             base + 0x30, base + 0x34)
                                                    for base in bases)
                                         and addr not in (0x1696000c, 0x1697001c)]
                    pending_addr = 0x17301208
                    pending_mask = 7 << 23
                    enable_addr, clear_addr = 0x17301108, 0x17301288
                    port, stat, inten, mode = 0, 4, 8, 0xc
                    crf, cwf, lb, en = 1 << 15, 1 << 14, 1 << 6, 1 << 3
                    rth, wth, rne, we, rf = 1, 2, 4, 8, 16
                    cnt_mask = 0x1f1f0000
                    txbase, rxbase, packet, dmactr, dmastr, dmaicr = range(0x20, 0x38, 4)
                    dte, dre, end, pclr, dma_en = 1 << 31, 1 << 30, 1 << 28, 4, 1
                    dw, dr = 1 << 31, 1 << 30
                    isp, isd, iep, ied = 1 << 28, 1 << 29, 1 << 16, 1 << 17
                    port_cirqst = 0x1696000c
                    cirqst = 0x1697001c
                    ram_tx, ram_rx = 0x20400000, 0x20401000

                    def configure_dma(base, width, size, requests=dte | dre,
                                      extra=0, inten_requests=None):
                        if inten_requests is None:
                            inten_requests = ((dw if requests & dte else 0) |
                                              (dr if requests & dre else 0))
                        write(base + mode, ((width - 1) << 8) | lb | en)
                        write(base + inten, inten_requests)
                        write(base + txbase, ram_tx)
                        write(base + rxbase, ram_rx)
                        write(base + packet, size)
                        write(base + dmaicr, 0)
                        write(base + dmactr, pclr)
                        write(base + dmactr, 0)
                        assert read(base + dmastr) == 0
                        return requests | extra | (end if width < 32 else 0)

                    def run_dma(base, expect_completion=True):
                        q.command('cont')
                        deadline = time.monotonic() + 2
                        try:
                            if expect_completion:
                                while not read(base + dmaicr) & isd:
                                    assert time.monotonic() < deadline, 'DMA completion timeout'
                                    time.sleep(.001)
                            else:
                                # Run well past the 10 ms virtual-time deadline and
                                # reject any unexpected early/late completion.
                                until = time.monotonic() + .1
                                while time.monotonic() < until:
                                    assert not read(base + dmaicr) & (isd | isp)
                                    time.sleep(.001)
                        finally:
                            q.command('stop')

                    def assert_no_dma_completion(base, rx_size=8):
                        run_dma(base, expect_completion=False)
                        assert read(base + dmastr) == 0
                        assert not read(base + dmaicr) & (isd | isp)
                        assert read(cirqst) == 0
                        assert read_ram(ram_rx, rx_size) == b'\xcc' * rx_size

                    def assert_reset():
                        assert all(read(addr) == 0 for addr in storage_addresses)
                        assert read(cirqst) == 0
                        for base in bases:
                            assert read(base + port) == 0
                            assert read(base + stat) == we
                            assert read(base + mode) == 0
                            assert read(base + dmastr) == 0
                            assert read(base + dmaicr) == 0

                    # Genuine enabled master-loopback transfers at every SDK PIO width.
                    for width, raw, expected in [
                            (8, 0xa600005a, 0xa6000000),
                            (16, 0xbe4200a5, 0xbe420000),
                            (32, 0xd35a69c1, 0xd35a69c1)]:
                        q.command('system_reset')
                        base = bases[0]
                        bws = (width - 1) << 8
                        write(base + mode, bws | lb)
                        write(base + port, raw)
                        assert read(base + stat) & (cnt_mask | rne) == 0
                        write(base + mode, bws | lb | en)
                        write(base + port, raw)
                        status = read(base + stat)
                        assert (status >> 16) & 0x1f == 1, hex(status)
                        assert (status >> 24) & 0x1f == 1, hex(status)
                        assert status & rne and status & rth, hex(status)
                        assert read(base + port) == expected
                        status = read(base + stat)
                        assert (status >> 16) & 0x1f == 0, hex(status)
                        assert (status >> 24) & 0x1f == 1, hex(status)
                        assert not status & (rne | rth), hex(status)
                        assert read(base + port) == 0

                        # CWF clears only TX; CRF independently discards queued RX.
                        current = read(base + mode)
                        write(base + mode, current | cwf)
                        status = read(base + stat)
                        assert (status >> 24) & 0x1f == 0 and status & we
                        write(base + mode, current)
                        write(base + port, raw)
                        assert (read(base + stat) >> 16) & 0x1f == 1
                        write(base + mode, current | crf)
                        status = read(base + stat)
                        assert (status >> 16) & 0x1f == 0
                        assert (status >> 24) & 0x1f == 1
                        assert read(base + port) == 0
                        write(base + mode, current & ~en)
                        write(base + port, raw)
                        assert read(base + stat) & (cnt_mask | rne) == 0x01000000

                        # Only the three SDK PIO widths are in this bounded slice.
                        write(base + mode, lb | en)
                        write(base + port, raw)
                        assert read(base + stat) & (cnt_mask | rne) == 0x01000000

                    # DT binding: 16 entries at 8/16-bit, 8 at 32-bit.
                    # Fill, reject overflow, then drain/refill across the ring boundary.
                    def width_value(width, index):
                        if width == 8:
                            value = 0x40 + index
                            return (value << 24) | 0x5a, value << 24
                        if width == 16:
                            value = 0x5000 + index
                            return (value << 16) | 0xa5, value << 16
                        value = 0x91000000 + index
                        return value, value

                    for width, depth in [(8, 16), (16, 16), (32, 8)]:
                        q.command('system_reset')
                        base = bases[0]
                        write(base + mode, ((width - 1) << 8) | lb | en)
                        expected = []
                        for index in range(depth):
                            raw, aligned = width_value(width, index)
                            expected.append(aligned)
                            write(base + port, raw)
                            status = read(base + stat)
                            assert (status >> 16) & 0x1f == index + 1
                            assert (status >> 24) & 0x1f == index + 1
                            assert bool(status & rf) == (index + 1 == depth)
                        write(base + port, width_value(width, depth)[0])
                        status = read(base + stat)
                        assert (status >> 16) & 0x1f == depth
                        assert (status >> 24) & 0x1f == depth
                        assert status & rf

                        for value in expected[:3]:
                            assert read(base + port) == value
                        assert not read(base + stat) & rf
                        current = read(base + mode)
                        write(base + mode, current | cwf)
                        write(base + mode, current)

                        appended = []
                        for index in range(depth, depth + 3):
                            raw, aligned = width_value(width, index)
                            appended.append(aligned)
                            write(base + port, raw)
                        status = read(base + stat)
                        assert (status >> 16) & 0x1f == depth
                        assert (status >> 24) & 0x1f == 3
                        assert status & rf
                        write(base + port, width_value(width, depth + 3)[0])
                        status = read(base + stat)
                        assert (status >> 16) & 0x1f == depth
                        assert (status >> 24) & 0x1f == 3
                        for value in expected[3:] + appended:
                            assert read(base + port) == value
                        assert read(base + port) == 0
                        status = read(base + stat)
                        assert (status >> 16) & 0x1f == 0
                        assert (status >> 24) & 0x1f == 3
                        assert not status & rf

                    # RX threshold and non-empty levels route independently per controller.
                    for channel, base in enumerate(bases):
                        irq = 1 << (23 + channel)
                        q.command('system_reset')
                        write(enable_addr, irq)
                        write(clear_addr, irq)
                        assert read(pending_addr) & pending_mask == 0
                        write(base + inten, rth | (1 << 16))
                        write(base + mode, (7 << 8) | lb | en)
                        write(base + port, 0x11000000)
                        assert read(base + stat) & rne
                        assert not read(base + stat) & rth
                        assert read(pending_addr) & pending_mask == 0
                        write(base + port, 0x22000000)
                        assert read(base + stat) & rth
                        assert read(pending_addr) & pending_mask == irq
                        assert read(base + port) == 0x11000000
                        assert read(pending_addr) & pending_mask == 0
                        assert read(base + port) == 0x22000000

                        q.command('system_reset')
                        write(enable_addr, irq)
                        write(base + inten, rne)
                        write(base + mode, (7 << 8) | lb | en)
                        write(base + port, 0x33000000)
                        assert read(pending_addr) & pending_mask == irq
                        write(base + inten, 0)
                        assert read(pending_addr) & pending_mask == 0
                        write(base + inten, rne)
                        assert read(pending_addr) & pending_mask == irq
                        current = read(base + mode)
                        write(base + mode, current | crf)
                        assert read(pending_addr) & pending_mask == 0
                        write(base + mode, current)
                        write(base + port, 0x44000000)
                        assert read(pending_addr) & pending_mask == irq
                        q.command('system_reset')
                        assert read(pending_addr) & pending_mask == 0
                        assert_reset()

                    # TX threshold is also level-sensitive and clears as FIFO state changes.
                    q.command('system_reset')
                    write(enable_addr, 1 << 23)
                    write(bases[0] + inten, wth | (1 << 20))
                    assert read(bases[0] + stat) & wth
                    assert read(pending_addr) & pending_mask == 1 << 23
                    write(bases[0] + mode, (7 << 8) | lb | en)
                    write(bases[0] + port, 0x55000000)
                    assert not read(bases[0] + stat) & wth
                    assert read(pending_addr) & pending_mask == 0
                    current = read(bases[0] + mode)
                    write(bases[0] + mode, current | cwf)
                    assert read(pending_addr) & pending_mask == 1 << 23
                    q.command('system_reset')
                    assert_reset()

                    # Normal one-packet dedicated DMA: real RAM on every channel,
                    # with packets larger than the applicable PIO FIFO depth.
                    # A persistent A64 spin lets virtual time advance without
                    # changing test buffers; system_reset does not clear guest RAM.
                    write(0x20000000, 0x14000000)
                    for channel, width in enumerate([8, 16, 32]):
                        q.command('system_reset')
                        base = bases[channel]
                        irq = 1 << (23 + channel)
                        payload = bytes((0x31 + index * 7 + channel) & 0xff
                                        for index in range(40))
                        write_ram(ram_tx, payload)
                        write_ram(ram_rx - 4, b'\xcc' * (len(payload) + 8))
                        control = configure_dma(base, width, len(payload))
                        write(enable_addr, irq)
                        write(clear_addr, irq)
                        write(base + dmaicr, ied)
                        write(base + dmactr, control | dma_en)
                        assert read(base + dmastr) == 0
                        assert not read(base + dmaicr) & (isd | isp)
                        assert read_ram(ram_rx, len(payload)) == b'\xcc' * len(payload)
                        run_dma(base)
                        assert read_ram(ram_tx, len(payload)) == payload
                        assert read_ram(ram_rx, len(payload)) == payload
                        assert read_ram(ram_rx - 4, 4) == b'\xcc' * 4
                        assert read_ram(ram_rx + len(payload), 4) == b'\xcc' * 4
                        assert read(base + dmastr) == 1 | (1 << 17)
                        assert read(base + dmaicr) & (isd | isp | ied) == isd | isp | ied
                        assert read(cirqst) == 1 << (2 * channel + 1)
                        assert read(pending_addr) & pending_mask == irq

                        # ISD and ISP are independent W1C sources on the same line.
                        write(base + dmaicr, isd)
                        assert read(base + dmaicr) & (isd | isp) == isp
                        assert read(cirqst) == 0
                        assert read(pending_addr) & pending_mask == 0
                        write(base + dmaicr, iep)
                        assert read(cirqst) == 1 << (2 * channel + 1)
                        assert read(pending_addr) & pending_mask == irq
                        write(base + dmaicr, iep | isp)
                        assert not read(base + dmaicr) & (isd | isp)
                        assert read(cirqst) == 0
                        assert read(pending_addr) & pending_mask == 0
                        write(base + dmactr, control | dma_en | pclr)
                        assert read(base + dmastr) == 0
                        write(base + dmactr, control)

                    # Directional checks independently pin memory byte order and
                    # high-aligned 8/16-bit FIFO frames (DMACTR.END is SDK-style).
                    for width in [8, 16, 32]:
                        frame_size = width // 8
                        payload = bytes((0x80 + index * 13 + width) & 0xff
                                        for index in range(frame_size * 2))
                        byteorder = 'big' if width < 32 else 'little'
                        frames = [int.from_bytes(payload[index:index + frame_size], byteorder)
                                  << (32 - width)
                                  for index in range(0, len(payload), frame_size)]

                        q.command('system_reset')
                        base = bases[0]
                        write_ram(ram_tx, payload)
                        control = configure_dma(base, width, len(payload), requests=dte)
                        write(base + dmactr, control | dma_en)
                        run_dma(base)
                        assert read(base + dmastr) == 1
                        assert read(base + dmaicr) & isd
                        assert [read(base + port) for _ in frames] == frames
                        assert read_ram(ram_tx, len(payload)) == payload

                        q.command('system_reset')
                        base = bases[0]
                        write(base + mode, ((width - 1) << 8) | lb | en)
                        for value in frames:
                            write(base + port, value)
                        write_ram(ram_rx, b'\xcc' * len(payload))
                        control = configure_dma(base, width, len(payload), requests=dre)
                        write(base + dmactr, control | dma_en)
                        run_dma(base)
                        assert read(base + dmastr) == 1 << 17
                        assert read(base + dmaicr) & isd
                        assert read_ram(ram_rx, len(payload)) == payload

                    # Fixed TX/RX addressing repeats one memory frame for the packet.
                    q.command('system_reset')
                    write_ram(ram_tx, b'\xab\xcd')
                    write_ram(ram_rx, b'\xcc' * 8)
                    control = configure_dma(bases[1], 16, 8,
                                            extra=(1 << 16) | (1 << 14))
                    write(bases[1] + dmactr, control | dma_en)
                    run_dma(bases[1])
                    assert read_ram(ram_rx, 8) == b'\xab\xcd' + b'\xcc' * 6
                    assert read(bases[1] + dmastr) == 1 | (1 << 17)

                    # Stock GPSB1 uses full-duplex dedicated DMA without loopback.
                    # An unconnected peripheral leaves idle-high bits on MISO.
                    q.command('system_reset')
                    base = bases[1]
                    payload = bytes(range(16))
                    write_ram(ram_tx, payload)
                    write_ram(ram_rx - 4, b'\xcc' * (len(payload) + 8))
                    control = configure_dma(base, 8, len(payload))
                    write(base + mode, (7 << 8) | en)
                    write(enable_addr, 1 << 24)
                    write(base + dmaicr, ied)
                    write(base + dmactr, control | dma_en)
                    # Even with the VM clock stopped, an idle-bus packet
                    # completes at START and makes its level IRQ visible.
                    assert read(base + dmaicr) & isd
                    assert read_ram(ram_tx, len(payload)) == payload
                    assert read_ram(ram_rx - 4, len(payload) + 8) == (
                        b'\xcc' * 4 + b'\xff' * len(payload) + b'\xcc' * 4)
                    assert read(base + dmastr) == 1 | (1 << 17)
                    assert read(cirqst) == 1 << 3
                    assert read(port_cirqst) == 1 << 3
                    assert read(pending_addr) & pending_mask == 1 << 24
                    write(port_cirqst, 0xffffffff)
                    assert read(port_cirqst) == 1 << 3
                    write(base + dmaicr, ied | isd | isp)
                    assert read(cirqst) == 0
                    assert read(port_cirqst) == 0
                    assert read(pending_addr) & pending_mask == 0

                    # Invalid sizes, multi-packet/continuous/addressing modes,
                    # and missing request setup never publish completion.
                    for bad_packet, extra in [(0, 0), (3, 0), (1 << 16, 0),
                                              (0x2000, 0), (4, 1 << 29),
                                              (4, 2 << 16), (4, 1 << 4)]:
                        q.command('system_reset')
                        base = bases[0]
                        write_ram(ram_tx, b'\x12\x34\x56\x78')
                        write_ram(ram_rx, b'\xcc' * 8)
                        control = configure_dma(base, 16, 4, extra=extra)
                        write(base + packet, bad_packet)
                        write(base + dmactr, control | dma_en)
                        assert_no_dma_completion(base)

                    for mutate in ['requests', 'slave', 'tx-address', 'rx-address']:
                        q.command('system_reset')
                        base = bases[0]
                        write_ram(ram_tx, b'\x12\x34\x56\x78')
                        write_ram(ram_rx, b'\xcc' * 8)
                        control = configure_dma(base, 16, 4)
                        if mutate == 'requests':
                            write(base + inten, 0)
                        elif mutate == 'slave':
                            write(base + mode, (15 << 8) | en | (1 << 2))
                        elif mutate == 'tx-address':
                            write(base + txbase, 0)
                        else:
                            write(base + rxbase, 0)
                        write(base + dmactr, control | dma_en)
                        assert_no_dma_completion(base)

                    # Disabling DMA or reset while armed cancels without late RAM
                    # writes, packet-counter progress, ISD/ISP or IRQ delivery.
                    for cancel in ['disable', 'reset']:
                        q.command('system_reset')
                        base = bases[0]
                        write_ram(ram_tx, b'\x12\x34\x56\x78')
                        write_ram(ram_rx, b'\xcc' * 8)
                        control = configure_dma(base, 16, 4)
                        write(base + dmactr, control | dma_en)
                        if cancel == 'disable':
                            write(base + dmactr, control)
                        else:
                            q.command('system_reset')
                        assert_no_dma_completion(base)
                        if cancel == 'reset':
                            assert_reset()

                    # Retained storage excludes source-backed PORT/STAT/MODE semantics.
                    q.command('system_reset')
                    assert_reset()
                    values = {addr: (0xa5a50000 ^ addr) for addr in storage_addresses}
                    for addr, value in values.items():
                        write(addr, value)
                    assert all(read(addr) == value for addr, value in values.items())
                    q.command('system_reset')
                    assert_reset()
                    # spi-tcc.c:1724-1728: two independent CONTM support RMWs.
                    for base in [0x16910000, 0x16920000]:
                        for _ in range(3):
                            write(base + 0x14, read(base + 0x14) | 0xc00000)
                            assert read(base + 0x14) == 0xc00000
                    # Both probes use the same PCFG0 (channels 1/2, ports 14/22).
                    shared_port = 0x16960000
                    for channel, mux in [(1, 14), (2, 22)]:
                        mask = 0xff << (channel * 8)
                        value = (read(shared_port) & ~mask) | (mux << (channel * 8))
                        write(shared_port, value)
                        assert read(shared_port) == value
                    assert read(shared_port) == 0x160e00
                    # Shared access storage is coherent for either probe's view;
                    # CIRQST is excluded because it is read-only and source-backed.
                    for channel in [1, 2]:
                        for off in range(0, 0x84, 4):
                            if off == 0x1c:
                                continue
                            value = read(0x16970000 + off) | (1 << channel)
                            write(0x16970000 + off, value)
                    assert all(read(0x16970000 + off) == 6
                               for off in range(0, 0x84, 4) if off != 0x1c)
                    assert read(cirqst) == 0
                    # Disabled DMA controls retain writes; status cannot be fabricated.
                    for base in bases:
                        write(base + dmactr, 0xfffffffe)
                        assert read(base + dmactr) == 0xfffffffe
                        write(base + dmastr, 0xffffffff)
                        assert read(base + dmastr) == 0
                        write(base + dmaicr, 0xffffffff)
                        assert read(base + dmaicr) == 0xcfffffff
                        assert read(cirqst) == 0
                        write(base + stat, 0x3e0)
                        assert read(base + stat) & 0x3e0 == 0x3e0
                        write(base + stat, 0)
                    assert read(pending_addr) & pending_mask == 0
                    before = [read(addr) for addr in addresses]
                    for base in addresses:
                        for command in [f'writeb {base:#x} 0xff',
                                        f'writew {base:#x} 0xffff',
                                        f'writel {base+1:#x} 0xffffffff',
                                        f'writel {base+2:#x} 0xffffffff',
                                        f'writel {base+3:#x} 0xffffffff']:
                            call(command)
                        for command in [f'readb {base:#x}', f'readw {base:#x}',
                                        f'readl {base+1:#x}', f'readl {base+2:#x}',
                                        f'readl {base+3:#x}']:
                            assert int(call(command).split()[1], 0) == 0, command
                    assert [read(addr) for addr in addresses] == before
                    for addr in [0x16930000 + off for off in range(0, 0x38, 4)] + [
                                 b + off for b, size in
                                 [(0x16900000, 0x38), (0x16910000, 0x38), (0x16920000, 0x38),
                                  (0x16960000, 0x20), (0x16970000, 0x84)]
                                 for off in [-4, size, size + 4]]:
                        write(addr, 0xdeadbeef)
                        assert read(addr) == 0
                    q.command('system_reset')
                    assert_reset()
                    # The acceptance callback rejects wide qtest transactions
                    # before the memory core can split them into valid words.
                    for base in [0x16900000, 0x16910000, 0x16920000, 0x16960000, 0x16970000]:
                        call(f'writeq {base:#x} 0xffffffffffffffff')
                        assert int(call(f'readq {base:#x}').split()[1], 0) == 0
                    assert_reset()
                    # A real CPU wide load/store raises an external data abort.
                    for base in [0x16900000, 0x16910000, 0x16920000, 0x16960000, 0x16970000]:
                        for instruction in ['str x1, [x0]', 'ldr x1, [x0]']:
                            q.command('system_reset')
                            source = root / 'wide.S'
                            source.write_text('.text\nldr x4, =0x20000000\n'
                                              'msr vbar_el3, x4\nisb\n'
                                              f'ldr x0, ={base:#x}\nmov x1, #-1\n'
                                              + instruction + '\nb .\n.org 0x200\nb .\n')
                            assembly(source, 'aarch64-none-elf', root / 'wide.bin')
                            for off, (word,) in enumerate(struct.iter_unpack('<I', (root / 'wide.bin').read_bytes())):
                                write(0x20000000 + off * 4, word)
                            q.command('cont')
                            time.sleep(.02)
                            q.command('stop')
                            registers = q.command('human-monitor-command', {'command-line': 'info registers'})
                            assert 'PC=0000000020000200' in registers, registers
                            assert_reset()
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
        state = json.loads(dump.read_text())['gen5w-tcc803x-gpsb']['Description']
        assert state['version_id'] == 4 and state['minimum_version_id'] == 1
        fields = {field['field']: field for field in state['Fields']}
        for name, count in [('gpsb0', 14), ('gpsb1', 14), ('gpsb2', 14),
                            ('port', 8), ('access', 33), ('rx_fifo', 48), ('tx_fifo', 48)]:
            assert fields[name]['num'] == count and fields[name]['size'] == 4
        for name in ['rx_head', 'tx_head', 'rx_count', 'tx_count']:
            assert fields[name]['num'] == 3 and fields[name]['size'] == 1
        for name in ['tx_packet_count', 'rx_packet_count']:
            assert fields[name]['num'] == 3 and fields[name]['size'] == 2
            assert fields[name]['version_id'] == 4
        assert fields['dma_offset']['num'] == 3 and fields['dma_offset']['size'] == 4
        assert fields['dma_offset']['version_id'] == 4
        assert fields['dma_active']['num'] == 3 and fields['dma_active']['size'] == 1
        assert fields['dma_active']['version_id'] == 4
        assert fields['gpsb0']['version_id'] == 2
        for name in ['rx_fifo', 'tx_fifo', 'rx_head', 'tx_head', 'rx_count', 'tx_count']:
            assert fields[name]['version_id'] == 3
    result = {'schema_version': 1,
              'qemu_sha256': hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
              'passed': ['8/16/32-bit enabled master-loopback alignment and FIFO drain',
                         '16-entry 8/16-bit and 8-entry 32-bit RF/full rejection and ordered wraparound',
                         'RBVCNT/WBVCNT/RNE plus independent CRF/CWF and enable/width behavior',
                         'RX threshold/non-empty and TX threshold level IRQ delivery/deassertion',
                         'GPSB0/1/2 route only to INTIDs 87/88/89; clear and reset deassert',
                         'zero register profile, empty FIFO status and retained independent storage',
                         'EVTCTRL RMW converges to 0xc00000 on both controllers',
                         'both probe channels preserve common port/access storage',
                         'normal one-packet 8/16/32-bit DMA copies real RAM beyond FIFO depth',
                         'stock GPSB1 non-loopback DMA returns idle data and signals both CIRQST views',
                         'directional TX/RX byte order, fixed addressing and packet-counter PCLR',
                         'ISD/ISP W1C, CIRQST and per-controller IRQ enable/delivery/deassertion',
                         'invalid address/size/mode and disabled/reset cancellation never complete',
                         'disabled DMA/error fields retain storage; status cannot be fabricated',
                         'byte/halfword and misaligned writes rejected; invalid narrow/unaligned reads zero',
                         'CPU 64-bit reads/writes rejected across all five windows',
                         'window holes; gpsb3 unmapped', 'all five windows reset',
                         'VMState v4 retains v1-v3 arrays and adds versioned DMA state'],
              'migration': 'VMState schema and post-load validation/IRQ reconstruction verified by schema/code review; in-flight saves rejected; full-board transfer unclaimed (existing SDHCI limitation)'}
    (a.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
