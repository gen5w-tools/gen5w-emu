#!/usr/bin/env python3
"""IOBUS A64 SMC ABI, per-CPU slots, reset and isolated VMState round trip."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time
from guest_build import assembly
from test_supervisor import QMP

ROOT = Path(__file__).resolve().parents[2]


def migration(qemu, output):
    with tempfile.TemporaryDirectory(prefix='g5w-io-', dir=tempfile.gettempdir()) as directory:
        tmp = Path(directory)
        def launch(label, incoming=False):
            cmd = [str(qemu), '-M', 'none', '-nodefaults', '-display', 'none',
                   '-monitor', 'none', '-serial', 'none', '-S',
                   '-device', 'gen5w-iobus-state,id=io',
                   '-qmp', f'unix:{tmp}/{label},server=on,wait=off']
            if incoming:
                cmd += ['-incoming', 'defer']
            log = (output / f'{label}.log').open('w')
            p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
            try:
                q = QMP(tmp / label)
            except Exception:
                p.kill(); p.wait(); log.close(); raise
            return p, q, log
        def wait(q):
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                state = q.command('query-migrate')
                if state.get('status') == 'completed':
                    return state
                assert state.get('status') not in ('failed', 'cancelled'), state
                time.sleep(.02)
            raise AssertionError('migration timeout')
        handles = []
        try:
            p, q, log = launch('source'); handles.append((p,q,log))
            expected = {**{f'pwdn{i}': (0x12345678 ^ (0x11111111*i)) for i in range(5)},
                        **{f'reset{i}': (0xfedcba98 ^ (0x10101010*i)) for i in range(5)},
                        **{f'context{i}': v for i,v in enumerate([0xffffffffffffffff,0xfffffffffffffffe,3200000000,0x123456789abcdef0])}}
            def get(q, name):
                return q.command('qom-get', {'path':'/machine/peripheral/io','property':name})
            for name,value in expected.items():
                assert get(q,name) == 0
                q.command('qom-set', {'path':'/machine/peripheral/io','property':name,'value':value})
            uri = f'file:{output}/iobus.vmstate'
            q.command('migrate', {'uri':uri})
            source_status = wait(q)
            p2,q2,log2 = launch('destination',True); handles.append((p2,q2,log2))
            q2.command('migrate-incoming', {'uri':uri})
            destination_status = wait(q2)
            assert {name:get(q2,name) for name in expected} == expected
            q2.command('system_reset')
            assert all(get(q2,name) == 0 for name in expected)
            return {'source':source_status,'destination':destination_status,
                    'restored':expected,'reset':'all fourteen properties zero',
                    'scope':'isolated owned state device'}
        finally:
            for p,q,log in reversed(handles):
                try:
                    if p.poll() is None:
                        q.command('quit'); p.wait(timeout=5)
                finally:
                    q.close()
                    if p.poll() is None:
                        p.kill();p.wait()
                    log.close()


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu',type=Path)
    ap.add_argument('output',type=Path)
    a=ap.parse_args()
    a.output=a.output.resolve();a.qemu=a.qemu.resolve()
    a.output.mkdir(parents=True,exist_ok=False)
    assembly(ROOT/'tests/diagnostics/iobus64.S','aarch64-none-elf',a.output/'iobus64.bin')
    cmd=[str(a.qemu),'-M','gen5w-tcc803x-v1,diagnostic-psci=on,oss-secure-clock=on',
         '-accel','tcg,thread=single','-smp','4','-m','4G','-nodefaults','-nic','none',
         '-display','none','-monitor','none','-serial','stdio','-d','unimp,guest_errors',
         '-D',str(a.output/'calls.log'),'-semihosting-config','enable=on,target=native',
         '-device',f'loader,file={a.output}/iobus64.bin,addr=0x20200000,cpu-num=0,force-raw=on']
    r=subprocess.run(cmd,capture_output=True,text=True,timeout=15)
    case={'argv':cmd,'returncode':r.returncode,'stdout':r.stdout,'stderr':r.stderr}
    (a.output/'guest.json').write_text(json.dumps(case,indent=2)+'\n')
    assert r.returncode==0 and r.stdout=='I',case
    result={'schema_version':1,'qemu_sha256':hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
            'a64_smc':case,'migration':migration(a.qemu,a.output)}
    (a.output/'result.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))


if __name__=='__main__':
    main()
