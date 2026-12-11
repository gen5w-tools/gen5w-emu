#!/usr/bin/env python3
"""Empty upstream EHCI/OHCI: capabilities, clipped maps, shared OR IRQ, reset and VMState."""
import argparse
import hashlib
import json
import re
from pathlib import Path
import subprocess
import tempfile
import time
from test_supervisor import QMP, connect

OHCI = 0x11a80000
BASE = 0x11a00000
GIC = 0x17301000
MUX_EHCI = 0x11900000
MUX_OHCI = 0x11940000
MUX_BIT = 1 << 19
BIT = 1 << 14  # INTID174: pending word5 bit14


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    a = ap.parse_args()
    a.qemu = a.qemu.resolve()
    a.output = a.output.resolve()
    a.output.mkdir(exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='g5w-ehci-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        cmd = [str(a.qemu), '-M', 'gen5w-tcc803x-v1,diagnostic-psci=on', '-nodefaults',
               '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
               '-device', 'loader,addr=0x20000000,data=0x14000000,data-len=4',
               '-device', 'loader,addr=0x20000000,cpu-num=0',
               '-d', 'unimp,guest_errors', '-D', str(a.output/'faults.log'),
               '-qmp', f'unix:{root}/qmp,server=on,wait=off',
               '-qtest', f'unix:{root}/qtest,server=on,wait=off']
        with (a.output/'host.log').open('w') as log:
            p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
            q = None
            try:
                q = QMP(root/'qmp')
                with connect(root/'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)
                    def call(command):
                        stream.write(command.encode()+b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), (command, reply)
                        return reply
                    def read(addr):
                        return int(call(f'readl {addr:#x}').split()[1], 0)
                    def write(addr, value):
                        call(f'writel {addr:#x} {value:#x}')
                    def cold(base=BASE):
                        assert [read(base+x) for x in [0, 4, 8]] == [0x01000020, 6, 0x80]
                        assert [read(base+x) for x in [0x20, 0x24, 0x28]] == [0x80000, 0x1000, 0]
                        assert [read(base+x) for x in range(0x64, 0x7c, 4)] == [0x1000]*6
                    def ohci_cold(control=0, base=OHCI):
                        expected = {0:0x10, 4:control, 8:0, 0xc:0,
                                    0x10:0x80000000, 0x14:0x80000000,
                                    0x18:0, 0x34:0x27782edf, 0x40:0, 0x44:0x628,
                                    0x48:0x203, 0x4c:0, 0x50:0,
                                    0x54:0x100, 0x58:0x100, 0x5c:0x100}
                        assert {off:read(base+off) for off in expected} == expected
                    cold()
                    ohci_cold()
                    ohci_caps = [read(OHCI+x) for x in [0,0x48,0x4c]]
                    # Revision and DescriptorB are read-only; DescriptorA's NDP
                    # remains three. Do not exercise power/overcurrent controls.
                    for off in [0,0x4c]:
                        write(OHCI+off, 0xffffffff)
                    assert [read(OHCI+x) for x in [0,0x48,0x4c]] == ohci_caps
                    ohci_holes = [-4] + list(range(0x60,0x1004,4))
                    for off in ohci_holes:
                        write(OHCI+off, 0xdeadbeef)
                        assert read(OHCI+off) == 0
                    caps = [read(BASE+x) for x in [0, 4, 8]]
                    for off in [0, 4, 8]:
                        write(BASE+off, 0xffffffff)
                    assert [read(BASE+x) for x in [0, 4, 8]] == caps
                    holes = list(range(0x108, 0x1000, 4)) + [-4, 0x1000]
                    holes += list(range(0x10, 0x20, 4)) + list(range(0x7c, 0x108, 4))
                    for off in holes:
                        write(BASE+off, 0xdeadbeef)
                        assert read(BASE+off) == 0
                    for base, size in [(0x11a80060, 0xfa0), (0x11da0034, 0x30)]:
                        for off in range(0, size, 4):
                            write(base+off, 0xdeadbeef)
                            assert read(base+off) == 0
                    # Shared tuple still reaches the sole PHY, not EHCI.
                    write(0x11da0014, 0x12345678)
                    assert read(0x11da0014) == 0x12345678
                    cold()
                    write(GIC+0x8ac, 0x01010101)  # target INTIDs172..175 at CPU0
                    write(GIC+0x114, BIT)
                    write(GIC+0x294, BIT)
                    assert read(GIC+0x214) & BIT == 0
                    q.command('cont')
                    time.sleep(1.1)
                    q.command('stop')
                    assert read(GIC+0x214) & BIT == 0
                    write(BASE+0x28, 8)  # FLR only
                    write(BASE+0x20, 0x80001)  # run; periodic/async schedules disabled
                    q.command('cont')
                    deadline = time.monotonic() + 4
                    while not read(BASE+0x24) & 8 and time.monotonic() < deadline:
                        time.sleep(.01)
                    q.command('stop')
                    assert read(BASE+0x24) & 8
                    assert read(GIC+0x214) & BIT == BIT
                    # Neighbor INTIDs173/175 stay clear.
                    assert read(GIC+0x214) & (7 << 13) == BIT
                    write(BASE+0x20, 0x80000)  # halt frames, retain FLR status
                    write(BASE+0x24, 8)  # W1C
                    write(GIC+0x294, BIT)
                    assert read(GIC+0x214) & BIT == 0
                    # OHCI SF generation has no enabled endpoint lists and a RAM
                    # HCCA. Advance virtual time for the first SOF timer.
                    def ohci_raise(base=OHCI):
                        write(base+0x18, 0x20001000)
                        write(base+0x10, 0x80000004)
                        write(base+4, 0x80)
                        q.command('cont')
                        deadline = time.monotonic()+2
                        while not read(base+0xc) & 4 and time.monotonic() < deadline:
                            time.sleep(.001)
                        q.command('stop')
                        assert read(base+0xc) & 4
                    def pending(expected):
                        # Clear GIC latched pending to observe the current level.
                        write(GIC+0x294, BIT)
                        assert read(GIC+0x214) & (7 << 13) == expected
                    def ehci_raise(base=BASE):
                        write(base+0x20, 2)
                        write(base+0x28, 8)
                        write(base+0x20, 0x80001)
                        q.command('cont')
                        deadline = time.monotonic()+4
                        while not read(base+0x24) & 8 and time.monotonic() < deadline:
                            time.sleep(.01)
                        q.command('stop')
                        assert read(base+0x24) & 8
                        write(base+0x20, 0x80000)
                    ohci_raise()
                    pending(BIT)  # OHCI alone
                    ehci_raise()
                    pending(BIT)  # both high
                    write(BASE+0x24, 8)
                    pending(BIT)  # clearing EHCI cannot erase OHCI
                    write(OHCI+0xc, 4)
                    pending(0)
                    # Reverse the order: OHCI clearing cannot erase EHCI.
                    write(OHCI+4, 0xc0)  # suspend, clears SF; no endpoints
                    ehci_raise()
                    ohci_raise()
                    pending(BIT)
                    write(OHCI+0xc, 4)
                    pending(BIT)
                    write(BASE+0x24, 8)
                    pending(0)
                    # Interrupt masking recomputes the OR as well as W1C.
                    write(OHCI+4, 0xc0)
                    ohci_raise()
                    write(OHCI+0x14, 4)
                    pending(0)
                    write(OHCI+0x10, 4)
                    pending(BIT)
                    write(OHCI+0xc, 4)
                    pending(0)
                    write(OHCI+8, 1)  # HCR, soft reset enters suspend
                    ohci_cold(0xc0)
                    # HCRESET and whole-machine reset restore model and silence.
                    write(BASE+0x20, 2)
                    cold()
                    write(BASE+0x28, 8)
                    write(BASE+0x20, 0x80001)
                    q.command('cont')
                    deadline = time.monotonic() + 4
                    while not read(BASE+0x24) & 8 and time.monotonic() < deadline:
                        time.sleep(.01)
                    q.command('stop')
                    assert read(GIC+0x214) & BIT
                    ohci_raise()
                    pending(BIT)
                    q.command('system_reset')
                    cold()
                    ohci_cold()
                    assert read(GIC+0x214) & BIT == 0
                    assert read(0x11da0014) == 0
                    # Mux children share the existing separate two-input OR.
                    ohci_cold(base=MUX_OHCI)
                    mux_caps = [read(MUX_OHCI+x) for x in [0,0x48,0x4c]]
                    for off in [0,0x4c]:
                        write(MUX_OHCI+off, 0xffffffff)
                    assert [read(MUX_OHCI+x) for x in [0,0x48,0x4c]] == mux_caps
                    for off in ohci_holes:
                        write(MUX_OHCI+off, 0xdeadbeef)
                        assert read(MUX_OHCI+off) == 0
                    cold(MUX_EHCI)
                    mux_ehci_caps = [read(MUX_EHCI+x) for x in [0,4,8]]
                    for off in [0,4,8]:
                        write(MUX_EHCI+off, 0xffffffff)
                    assert [read(MUX_EHCI+x) for x in [0,4,8]] == mux_ehci_caps
                    for off in holes:
                        write(MUX_EHCI+off, 0xdeadbeef)
                        assert read(MUX_EHCI+off) == 0
                    write(GIC+0x8b0, 0x01010101)
                    write(GIC+0x114, MUX_BIT | BIT)
                    def mux_pending(expected):
                        write(GIC+0x294, MUX_BIT | BIT)
                        assert read(GIC+0x214) & (BIT | (7 << 18)) == expected
                    mux_pending(0)
                    q.command('cont')
                    time.sleep(.02)
                    q.command('stop')
                    mux_pending(0)
                    ohci_raise(MUX_OHCI)
                    mux_pending(MUX_BIT)
                    assert read(OHCI+0xc) == 0
                    write(MUX_OHCI+0x14, 4)
                    mux_pending(0)
                    write(MUX_OHCI+0x10, 4)
                    mux_pending(MUX_BIT)
                    write(MUX_OHCI+0xc, 4)
                    mux_pending(0)
                    # Each source alone, both active, and W1C in both orders.
                    write(MUX_OHCI+4, 0xc0)
                    ehci_raise(MUX_EHCI)
                    mux_pending(MUX_BIT)
                    ohci_raise(MUX_OHCI)
                    mux_pending(MUX_BIT)
                    write(MUX_EHCI+0x24, 8)
                    mux_pending(MUX_BIT)
                    write(MUX_OHCI+0xc, 4)
                    mux_pending(0)
                    write(MUX_OHCI+4, 0xc0)
                    ohci_raise(MUX_OHCI)
                    ehci_raise(MUX_EHCI)
                    mux_pending(MUX_BIT)
                    write(MUX_OHCI+0xc, 4)
                    mux_pending(MUX_BIT)
                    write(MUX_EHCI+0x24, 8)
                    mux_pending(0)
                    write(MUX_EHCI+0x20, 2)
                    cold(MUX_EHCI)
                    write(MUX_OHCI+8, 1)
                    ohci_cold(0xc0, MUX_OHCI)
                    ohci_raise(MUX_OHCI)
                    mux_pending(MUX_BIT)
                    ehci_raise(MUX_EHCI)
                    mux_pending(MUX_BIT)
                    q.command('system_reset')
                    cold(MUX_EHCI)
                    ohci_cold(base=MUX_OHCI)
                    ohci_cold()
                    cold()
                    mux_pending(0)
                    tree = q.command('human-monitor-command', {'command-line':'info qtree'})
                    (a.output/'qtree.txt').write_text(tree)
                    assert 'platform-ehci-usb' in tree and 'sysbus-ohci' in tree and 'usb-hub' not in tree
                    assert 'num-ports = 3' in tree
                    assert tree.count('type usb-bus') == 5
                    assert tree.count('dev: platform-ehci-usb,') == 2
                    assert tree.count('dev: sysbus-ohci,') == 2
                    unattached = q.command('qom-list', {'path':'/machine/unattached'})
                    ors = [x for x in unattached if x['type'] == 'child<or-irq>']
                    assert len(ors) == 2, unattached
                    for item in ors:
                        assert q.command('qom-get', {'path':'/machine/unattached/'+item['name'],
                                                    'property':'num-lines'}) == 2
                    (a.output/'or-qom.json').write_text(json.dumps(ors, indent=2)+'\n')
                    for bus_tree in re.findall(r'    bus: usb-bus\.\d+\n(.*?)(?=  dev:|$)', tree, re.S):
                        assert bus_tree.strip() == 'type usb-bus', bus_tree
                    usb = tree.split('    bus: usb-bus.0', 1)[1].split('  dev:', 1)[0]
                    assert usb.strip() == 'type usb-bus', usb
                    mtree = q.command('human-monitor-command', {'command-line':'info mtree'})
                    (a.output/'mtree.txt').write_text(mtree)
                    assert re.search(r'11a00000-0*11a00107.*gen5w.ehci-window', mtree)
                    assert re.search(r'11900000-0*11900107.*gen5w.mux-ehci-window', mtree)
                    assert re.search(r'11940000-0*1194005f.*gen5w.mux-ohci-window', mtree)
                    assert re.search(r'11a80000-0*11a8005f.*gen5w.ohci-window', mtree)
                q.command('quit')
                p.wait(timeout=5)
            finally:
                if q:
                    q.close()
                if p.poll() is None:
                    p.kill()
                    p.wait()
        dump = a.output/'vmstate.json'
        subprocess.run([str(a.qemu), '-M', 'gen5w-tcc803x-v1', '-nodefaults',
                        '-display', 'none', '-serial', 'none', '-dump-vmstate', str(dump)],
                       check=True, capture_output=True)
        schema = json.loads(dump.read_text())
        # Pinned upstream sysbus OHCI does not attach dc->vmsd, despite
        # exporting vmstate_ohci_state for other wrappers. Preserve/report gap.
        assert 'sysbus-ohci' not in schema
        or_state = schema['or-irq']['Description']
        assert or_state['name'] == 'or-irq'
        assert or_state['version_id'] == or_state['minimum_version_id'] == 1
        assert any(f['field'] == 'levels' for f in or_state['Fields'])
        state = schema['platform-ehci-usb']['Description']
        assert state['name'] == 'ehci-sysbus'
        assert state['version_id'] == 2 and state['minimum_version_id'] == 1
        nested = next(f for f in state['Fields'] if f['field'] == 'ehci')['Description']
        assert nested['name'] == 'ehci-core'
        assert nested['version_id'] == 2 and nested['minimum_version_id'] == 1
        fields = {f['field'] for f in nested['Fields']}
        assert {'usbcmd','usbsts','usbintr','frindex','configflag','frame_timer'} <= fields
        assert all(f'portsc[{i}]' in fields for i in range(6))
    result = {'schema_version':1, 'qemu_sha256':hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
              'mux_ehci_capabilities':mux_ehci_caps, 'mux_ehci_window_size':0x108,
              'mux_ohci_capabilities':mux_caps, 'mux_ohci_window_size':0x60,
              'mux_irq':{'intid':179,'input0':'mux OHCI','input1':'mux EHCI'},
              'capabilities':caps, 'ohci_capabilities':ohci_caps, 'ohci_outside_window_holes':ohci_holes,
              'ohci_vmstate':'upstream sysbus-ohci has no registered VMState; core schema exists but is unused by this wrapper',
              'shared_irq':'stateful or-irq, two inputs, v1/min1 levels VMState', 'intid':174, 'outside_window_holes':holes,
              'passed':['mux OHCI capabilities, empty ports, RO descriptors, exact clip and holes; mux EHCI matches main capabilities and reset',
                        'mux OHCI SF and EHCI FLR independently assert INTID179; both W1C clear orders, mask, idle, HCR/HCRESET and machine reset',
                        'capability reads and RO', 'six empty reset ports; no attached USB devices',
                        '0x108 bounded window; internal and outside holes; OHCI clipped tail',
                        'shared PHY ownership', 'IRQ silent until commanded frame rollover; INTID174 only; W1C',
                        'EHCI FLR and OHCI SF independently assert INTID174; both clear orders retain other source; masking and W1C',
                        'OHCI revision/descriptor reads, three empty ports, 0x60 clip hides upstream PXA extensions',
                        'OHCI HCR while quiet; machine reset from both IRQs asserted', 'HCRESET and machine reset', 'upstream nested VMState v2/min1 register/port/timer schema'],
              'migration':'EHCI schema checked'}
    (a.output/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
