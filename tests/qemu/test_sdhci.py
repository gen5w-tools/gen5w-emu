#!/usr/bin/env python3
"""SDHCI channel storage, probe order, capability collision, holes and lifecycle."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
from test_supervisor import QMP, connect


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    a = ap.parse_args()
    a.qemu = a.qemu.resolve()
    a.output.mkdir(exist_ok=False)
    common = [0, 0x28, 0x2c, 0x30, 0x34, 0x38, 0x4c, 0x100, 0x104, 0x108]
    channels = {ch: [0x10c+(ch//2)*4, 0x128+ch*8,
                     *[0x12c+ch*0x24+i*4 for i in range(9)]] for ch in range(3)}
    common_relative = sorted(common + [4, 8])
    common_by_channel = {ch: [ch*0x50+off for off in common_relative] for ch in range(3)}
    offsets = sorted(set(sum(common_by_channel.values(), []) + sum(channels.values(), [])) - {4, 8})
    sc, sd, sd2 = 0x16470000, 0x16440000, 0x16460000
    with tempfile.TemporaryDirectory(prefix='g5w-sd-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        argv = [str(a.qemu), '-M', 'gen5w-tcc803x-v1,diagnostic-psci=on', '-nodefaults',
                '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
                '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                '-qtest', f'unix:{root}/qtest,server=on,wait=off']
        with (a.output/'host.log').open('w') as log:
            p = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
            q = None
            try:
                q = QMP(root/'qmp')
                try:
                    q.command('migrate', {'uri': f'file:{root}/diagnostic-state'})
                except RuntimeError as error:
                    assert 'gen5w-diagnostic-psci02' in str(error), error
                else:
                    raise AssertionError('diagnostic PSCI must still block migration')
                with connect(root/'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)
                    def call(cmd):
                        stream.write(cmd.encode()+b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply
                    def read(addr):
                        return int(call(f'readl {addr:#x}').split()[1], 0)
                    def write(addr, value):
                        call(f'writel {addr:#x} {value:#x}')
                    cold = [read(sd+0x40), read(sd+0x44)]
                    assert [read(sc+4), read(sc+8)] == cold
                    assert all(read(sc+off) == 0 for off in offsets)
                    assert channels[0] == [0x10c, 0x128, 0x12c, 0x130, 0x134,
                                           0x138, 0x13c, 0x140, 0x144, 0x148, 0x14c]
                    # Complete supplied-binary probe: common caps precede branch.
                    # v1 branch itself starts TAPDLY, then CMD, DATA0..7, TX RMW, CD/WP.
                    branch = [(0, 0x106f00), (0x12c, 0xf0f0f),
                              *[(0x130+i*4, 0xf0f0f) for i in range(8)]]
                    for full_probe in [True, False]:
                        q.command('system_reset')
                        if full_probe:
                            write(sc+4, 0xedfe9970)
                            write(sc+8, 7)
                        for off, value in branch:
                            write(sc+off, value)
                            assert read(sc+off) == value
                        write(sc+0x10c, (read(sc+0x10c) & ~31) | 15)
                        write(sc+0x4c, 0)
                        assert read(sc+0x10c) == 15
                    # SDHC2 common prefix precedes v1 macros, exactly as the probe.
                    q.command('system_reset')
                    ch2_probe = [(0xa4, 0xedfe9970), (0xa8, 7), (0xa0, 0x106f00),
                                 (0x174, 0xf0f0f),
                                 *[(0x178+i*4, 0xf0f0f) for i in range(8)],
                                 (0x110, 0xe0001), (0xec, 0)]
                    for off, value in ch2_probe:
                        write(sc+off, value)
                        assert read(sc+off) == value
                    assert [read(sd+0x40), read(sd+0x44)] == cold
                    # All same-relative common words are independent by channel,
                    # including CAPREGs with distinct ownership, not just TAPDLY.
                    for rel in common_relative:
                        for ch in range(3):
                            value = ([0xedfe9970, 0xedfc9970, 0xedfd9970][ch]
                                     if rel == 4 else ch if rel == 8 else 0x12340000+ch)
                            write(sc+ch*0x50+rel, value)
                        for ch in range(3):
                            expected = ([0xedfe9970, 0xedfc9970, 0xedfd9970][ch]
                                        if rel == 4 else ch if rel == 8 else 0x12340000+ch)
                            assert read(sc+ch*0x50+rel) == expected
                    # Ch1/2 CAPREG storage accepts arbitrary RW bits without host guards.
                    for ch in [1, 2]:
                        for rel in [4, 8]:
                            write(sc+ch*0x50+rel, 0xffffffff)
                            assert read(sc+ch*0x50+rel) == 0xffffffff
                    assert [read(sd+0x40), read(sd+0x44)] == [0xedfe9970, 0]
                    # Collision decision: guard arithmetic and actual host/FIFO effects.
                    assert (0xedfe9970 >> 16) & 3 == 2
                    assert 7 & ~7 == 0
                    write(sc+4, 0xedfe9970)
                    write(sc+8, 7)
                    assert [read(sd+0x40), read(sd+0x44)] == [0xedfe9970, 7]
                    write(sd+4, 0xfff)
                    assert read(sd+4) & 0xfff == 2048
                    write(sc+4, 0xedfc9970)  # reject unsafe shrink
                    write(sc+4, 0xedff9970)  # reject reserved encoding
                    write(sc+8, 8)           # reject unsupported capability bits
                    assert [read(sc+4), read(sc+8)] == [0xedfe9970, 7]
                    write(sd+4, 0)
                    # v0 sequence is covered too; storage has no tap behavior.
                    for off, value in [(0, 0x106800), (0x28, 0x7770000),
                                       *[(off, 0x777777) for off in range(0x2c,0x3c,4)], (0x4c,0)]:
                        write(sc+off, value)
                        assert read(sc+off) == value
                    # All macro words including aliases; full-word RW, no readiness bits.
                    values = {off: 0xa5a50000 ^ off for off in offsets}
                    for off, value in values.items():
                        write(sc+off, value)
                    assert all(read(sc+off) == value for off,value in values.items())
                    for off in offsets+[4,8]:
                        for op,width,value in [('writeb',1,0xff),('writew',2,0xffff),('writeq',8,0xffffffffffffffff)]:
                            call(f'{op} {sc+off:#x} {value:#x}')
                        for shift in [1,2,3]:
                            write(sc+off+shift, 0xffffffff)
                    assert all(read(sc+off) == value for off,value in values.items())
                    assert [read(sc+4),read(sc+8)] == [0xedfe9970,7]
                    holes = sorted(set(range(0,0x200,4))-set(offsets)-{4,8})
                    assert 0xfc in holes  # shared DT tuple is not a common word
                    for off in holes+[-4,0x200]:
                        write(sc+off, 0xdeadbeef)
                        assert read(sc+off) == 0
                    # Disabled sdhc1 and bytes outside the two 0x100 windows stay holes.
                    for base in [0x16450000, sd-0x100, sd+0x100, sd2-0x100, sd2+0x100]:
                        for off in range(0,0x100,4):
                            write(base+off,0xdeadbeef)
                            assert read(base+off) == 0
                    # Independent generic hosts; no card present or spontaneous IRQ.
                    assert [read(sd2+0x40), read(sd2+0x44)] == cold
                    assert read(sd2+0x24) & 0x10000 == 0
                    # SPI74/75/76 map to INTID106/107/108, pending word3 bits10..12.
                    irq_mask = 7 << 10
                    # Diagnostic handoff exposes Group1 to nonsecure qtest accesses.
                    # Route the tested SPIs to CPU0 after prior system resets.
                    write(0x17301868, 0x01010101)
                    write(0x1730186c, 0x01010101)
                    write(0x1730110c, irq_mask)
                    write(0x1730128c, irq_mask)
                    assert read(0x1730120c) & irq_mask == 0
                    write(sd+8, 0x11223344)
                    write(sd2+8, 0x55667788)
                    assert read(sd+8) == 0x11223344 and read(sd2+8) == 0x55667788
                    call(f'writeb {sd2+0x2f:#x} 1')  # exact stock RESET_ALL strb
                    assert int(call(f'readb {sd2+0x2f:#x}').split()[1], 0) == 0
                    assert read(sd2+8) == 0 and read(sd+8) == 0x11223344
                    assert read(0x1730120c) & irq_mask == 0
                    # Force-event command timeout: explicit model stimulus, no card command.
                    for host, bit in [(sd2, 1 << 12), (sd, 1 << 10)]:
                        write(host+0x34, 0x00018000)
                        write(host+0x38, 0x00018000)
                        assert read(0x1730120c) & irq_mask == 0
                        write(host+0x50, 0x00010000)
                        assert read(host+0x30) == 0x00018000
                        assert read(0x1730120c) & irq_mask == bit, (hex(read(0x1730120c)), hex(bit), hex(read(host+0x38)))
                        write(host+0x30, 0x00018000)
                        write(0x1730128c, irq_mask)
                        assert read(0x1730120c) & irq_mask == 0
                    write(sd2+8, 0xabcdef01)
                    # Leave a commanded IRQ and state to test whole-machine reset.
                    write(sd2+0x50, 0x00010000)
                    assert read(0x1730120c) & irq_mask == 1 << 12
                    assert read(sd+0x24) & 0x10000 == 0  # card absent
                    call(f'writeb {sd+0x2f:#x} 1')
                    assert all(read(sc+off) == value for off,value in values.items())
                    q.command('system_reset')
                    assert all(read(sc+off) == 0 for off in offsets)
                    assert read(sd2+8) == read(sd+8) == 0
                    assert read(sd2+0x30) == read(sd2+0x34) == read(sd2+0x38) == 0
                    assert read(0x1730120c) & irq_mask == 0
                    assert [read(sd2+0x40), read(sd2+0x44)] == cold
                    assert [read(sc+4),read(sc+8)] == cold
                q.command('quit')
                p.wait(timeout=5)
            finally:
                if q: q.close()
                if p.poll() is None:
                    p.kill(); p.wait()
        dump = root/'vmstate.json'
        subprocess.run([str(a.qemu),'-M','gen5w-tcc803x-v1','-nodefaults',
                        '-display','none','-serial','none','-dump-vmstate',str(dump)],
                       check=True,capture_output=True)
        schemas = json.loads(dump.read_text())
        host_schema = schemas['generic-sdhci']['Description']
        assert host_schema['version_id'] == 1
        host_fields = {f['field'] for f in host_schema['Fields']}
        assert {'argument', 'norintsts', 'errintsts', 'norintsigen', 'errintsigen', 'fifo_buffer', 'transfer_timer'} <= host_fields
        state = schemas['gen5w-tcc803x-sdhci-control']['Description']
        assert state['version_id'] == 2 and state['minimum_version_id'] == 1
        source = (Path(__file__).resolve().parents[2]/'runtime/qemu/hw/arm/gen5w-sdhci.c').read_text()
        assert '.post_load = control_post_load' in source
        assert 'channel_word(addr) && !channel_word_v1(addr)' in source
        assert 's->channel[addr / 4] = 0;' in source
        # Execute the owned post-load callback with synthetic old-hole bytes.
        lifecycle = source[source.index('static bool channel_word_v1'):source.index('static void control_trace')]
        lifecycle += source[source.index('/* v1 serialized'):source.index('static MemTxResult control_read')]
        harness = root/'post-load.c'
        harness.write_text('#include <stdbool.h>\n#include <stdint.h>\n#include <assert.h>\n#include <errno.h>\ntypedef uint64_t hwaddr;\ntypedef struct { uint64_t cold_caps, reset_caps, caps; bool vendor_capabilities; uint32_t channel[128]; } Gen5WSDHCIControl;\nstatic void set_caps(Gen5WSDHCIControl *s, uint64_t caps) { s->caps = caps; }\n' + lifecycle + 'int main(void) {\n Gen5WSDHCIControl s = {0};\n for (unsigned i=0; i<128; i++) s.channel[i]=0x12340000+i;\n assert(control_post_load(&s, 1)==0);\n for (unsigned i=0; i<128; i++) {\n unsigned a=i*4;\n assert(s.channel[i] == ((channel_word(a) && !channel_word_v1(a)) ? 0 : 0x12340000+i));\n }\n for (unsigned i=0; i<128; i++) s.channel[i]=0x56780000+i;\n assert(control_post_load(&s, 2)==0);\n for (unsigned i=0; i<128; i++) assert(s.channel[i]==0x56780000+i);\n return 0;\n}\n')
        subprocess.run(['cc', '-std=c11', '-Wall', '-Werror', str(harness), '-o', str(root/'post-load')], check=True)
        subprocess.run([str(root/'post-load')], check=True)
        fields = {f['field']:f for f in state['Fields']}
        assert fields['channel']['num'] == 128 and fields['channel']['size'] == 4
        assert all(fields[n]['size'] == 8 for n in ['caps','cold_caps'])
    result = {'schema_version':1,'qemu_sha256':hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
              'common_by_channel':common_by_channel,'ch2_probe':ch2_probe,'storage_offsets':offsets,'holes':holes,'ch0_macro_offsets':channels[0],
              'passed':['complete common-CAPREG then v1 TAPDLY-first branch sequence',
                        'v1 branch entry with TAPDLY before CAPREG programming',
                        'v0 delay sequence; all channel macro words and aliases',
                        'CAPREG collision retains actual capability and 2048-byte FIFO effects and guards',
                        'width/alignment rejection and all holes; disabled sdhc1 and adjacent standard-window holes',
                        'SDHC2 RESET_ALL byte handshake; host state isolation; SPI76 +32 = INTID108, SPI74 = INTID106; silence until force event; standard VMState schema',
                        'card absent; host software reset retains control; whole reset restores profile',
                        'owned VMState v2 schema, executed v1 new-hole zero defaults and v2 retention',
                        'full SDHC2 common prefix then macros; all-channel common independence and inert CAPREGs'],
              'migration':'owned host/control schemas and compatibility callback verified'}
    (a.output/'result.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))

if __name__ == '__main__':
    main()
