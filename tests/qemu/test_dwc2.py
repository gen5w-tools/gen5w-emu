#!/usr/bin/env python3
"""Unchanged DWC2 probe registers, reset handshake, clipped map, IRQ177 and VMState."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
from test_supervisor import QMP, connect

BASE = 0x11980000
GIC = 0x17301000
IRQ = 1 << 17  # INTID177, pending word5; mux INTID179 is bit19
MUX = 1 << 19
COLD = {0:0xd0000, 8:0, 12:0x1400, 16:0x80000000,
        20:0x14000021, 24:0, 36:1024, 40:0x04000000,
        64:0x4f54294a, 68:0, 72:0x250dc016, 76:0x10000044,
        80:0, 256:0x01f40000}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    a = ap.parse_args()
    a.qemu = a.qemu.resolve()
    a.output = a.output.resolve()
    a.output.mkdir(exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='g5w-dwc2-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        cmd = [str(a.qemu), '-M', 'gen5w-tcc803x-v1,diagnostic-psci=on', '-nodefaults',
               '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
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
                        return int(call(f'readl {addr:#x}').split()[1],0)
                    def write(addr,value):
                        call(f'writel {addr:#x} {value:#x}')
                    def cold():
                        actual = {off:read(BASE+off) for off in COLD}
                        assert actual == COLD, actual
                    cold()
                    # CIL probe: GHWCFG1..4, force-host HPTXFSIZ sampling,
                    # HCFG/DCFG reads, identity print decode, params sizes.
                    assert [read(BASE+x) for x in [68,72,76,80]] == [0,0x250dc016,0x10000044,0]
                    write(BASE+12, read(BASE+12) | (1 << 29))
                    assert read(BASE+256) == 500 << 16
                    write(BASE+12, read(BASE+12) & ~(1 << 29))
                    assert read(BASE+0x800) == 0  # upstream gadget stub, not device execution
                    version = read(BASE+64)
                    assert version & 0xfffff000 in [0x4f542000,0x4f543000]
                    release = f'{version>>12&15:x}.{version>>8&15:x}{version>>4&15:x}{version&15:x}'
                    assert release == '2.94a'
                    # Same AHB-idle / CSFTRST poll as core_init. Read-side
                    # completion does not implement a full core soft reset.
                    assert read(BASE+16) == 0x80000000
                    write(BASE+16, read(BASE+16) | 1)
                    assert read(BASE+16) == 0x80000000
                    assert read(BASE+16) == 0x80000000
                    # GOTGCTL RMW preserves defaults. Force-host yields CURMODE
                    # host, already the unchanged model default; no ID injection.
                    write(BASE,read(BASE))
                    write(BASE+12, read(BASE+12) | (1 << 29))
                    assert read(BASE+20) & 1 == 1
                    assert read(BASE) == 0xd0000
                    write(BASE,0)
                    assert read(BASE) == 0xd0000
                    # No frame clock or channel enable needed: gate the model's
                    # reset CONIDSTSCHNG status through its normal IRQ output.
                    write(GIC+0x8b0,0x01010101)  # target INTIDs176..179 at CPU0
                    write(GIC+0x114, IRQ | MUX)
                    write(GIC+0x294, IRQ | MUX)
                    assert read(GIC+0x214) & (IRQ | MUX) == 0
                    write(BASE+24,1 << 28)
                    assert read(GIC+0x214) & (IRQ | MUX) == 0
                    write(BASE+8,1)
                    assert read(GIC+0x214) & (IRQ | MUX) == IRQ, [hex(read(x)) for x in [BASE+8,BASE+20,BASE+24,GIC+0x114,GIC+0x214,GIC+0x8b0]]
                    write(BASE+20,1 << 28)
                    write(GIC+0x294,IRQ | MUX)
                    assert read(GIC+0x214) & (IRQ | MUX) == 0
                    # Masking also deasserts. PTXFEMP is a reset RO status bit;
                    # this is interrupt routing only, with no FIFO operations.
                    write(BASE+24,1 << 26)
                    assert read(GIC+0x214) & (IRQ | MUX) == IRQ, [hex(read(x)) for x in [BASE+8,BASE+20,BASE+24,GIC+0x114,GIC+0x214,GIC+0x8b0]]
                    write(BASE+24,0)
                    write(GIC+0x294,IRQ | MUX)
                    assert read(GIC+0x214) & (IRQ | MUX) == 0
                    # Upstream register holes and clipped mux child tails.
                    holes = [BASE-4, BASE+0x70, BASE+0xfc,
                             BASE+0xd000,BASE+0x10000,BASE+0x11000,
                             0x11900108,0x11940060]
                    for addr in holes:
                        write(addr,0xdeadbeef)
                        assert read(addr) == 0, hex(addr)
                    assert int(call(f'readb {BASE+0xcfff:#x}').split()[1],0) == 0
                    write(BASE+36,0x123)
                    write(BASE+40,0x4560000)
                    write(BASE+256,0x7890000)
                    write(BASE+24,1 << 26)
                    assert read(GIC+0x214) & IRQ
                    q.command('system_reset')
                    cold()
                    assert read(GIC+0x214) & (IRQ | MUX) == 0
                    tree = q.command('human-monitor-command',{'command-line':'info qtree'})
                    (a.output/'qtree.txt').write_text(tree)
                    assert 'dwc2-usb' in tree and tree.count('type usb-bus') == 5
                    for branch in re.findall(r'    bus: usb-bus\.\d+\n(.*?)(?=  dev:|$)',tree,re.S):
                        assert branch.strip() == 'type usb-bus',branch
                    mtree = q.command('human-monitor-command',{'command-line':'info mtree'})
                    (a.output/'mtree.txt').write_text(mtree)
                    assert re.search(r'11980000-0*1198cffe.*gen5w.dwc2-window',mtree)
                q.command('quit')
                p.wait(timeout=5)
            finally:
                if q:
                    q.close()
                if p.poll() is None:
                    p.kill()
                    p.wait()
        dump = a.output/'vmstate.json'
        subprocess.run([str(a.qemu),'-M','gen5w-tcc803x-v1',
                        '-nodefaults','-display','none','-serial','none',
                        '-dump-vmstate',str(dump)],check=True,capture_output=True)
        schema = json.loads(dump.read_text())['dwc2-usb']['Description']
        assert schema['name'] == 'dwc2'
        assert schema['version_id'] == schema['minimum_version_id'] == 1
        fields = {f['field']:f for f in schema['Fields']}
        assert fields['glbreg']['num'] == 28 and fields['glbreg']['size'] == 4
        assert fields['packet']['num'] == 8
        assert {'fszreg','hreg0','hreg1','pcgreg','eof_timer','frame_timer',
                'usb_buf','working'} <= fields.keys()
    result = {'schema_version':1,'qemu_sha256':hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
              'classification':'diagnostic policy','cold':COLD,'release':release,
              'intid':177,'silent_intid':179,'holes':holes,'window_size':0xcfff,
              'passed':['model GHWCFG1-4, identity, FIFO-depth parameter reads',
                        'AHBIDLE and first-read CSFTRST completion',
                        'host CURMODE and unchanged protected session defaults',
                        'normal model IRQ routes to177 with179 silent; W1C and mask deassert',
                        'exact clipped map, holes and excluded mux windows',
                        'system reset restores profile and IRQ silence; no USB devices',
                        'upstream VMState v1/min1 register arrays, timers and channel schema'],
              'migration':'schema only; existing full-board migration blockers retained',
              'limits':'no transfers, endpoints, FIFO data, device mode or cable emulation tested'}
    (a.output/'result.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))


if __name__ == '__main__':
    main()
