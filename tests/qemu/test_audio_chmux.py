#!/usr/bin/env python3
"""Six CHMUX latches, all per-id RMW, strict holes/admission, reset and VMState."""
import argparse,hashlib,json,re,subprocess,tempfile
from pathlib import Path
from test_supervisor import QMP,connect
R=Path(__file__).resolve().parents[2]
OFFSETS=[0x5c,0x60,0x6c,0x70,0x8c,0x90]

def callbacks(out):
    source=(R/'runtime/qemu/hw/arm/gen5w-audio-chmux.c').read_text()
    fs='\n'.join(re.search(r'static (?:int|void|bool) '+n+r'\([\s\S]+?\n\}',source).group() for n in ['chmux_index','chmux_accepts','chmux_reset'])
    code='''#include <assert.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
typedef uint64_t hwaddr;
typedef int MemTxAttrs;
typedef struct {uint32_t registers[6];} Gen5WAudioCHMUX;
typedef Gen5WAudioCHMUX DeviceState;
#define GEN5W_AUDIO_CHMUX(s) (s)
'''+fs+'''
int main(void) {
 Gen5WAudioCHMUX s; memset(&s,0xa5,sizeof(s)); chmux_reset(&s);
 for(unsigned i=0;i<6;i++) assert(s.registers[i]==0);
 for(hwaddr off=0;off<0x200;off++) for(unsigned size=1;size<=16;size++)
 for(int w=0;w<2;w++) assert(chmux_accepts(0,off,size,w,0)==
 (size==4 && (off==0x5c||off==0x60||off==0x6c||off==0x70||off==0x8c||off==0x90)));
 return 0;
}
'''
    c=out/'callbacks.c';c.write_text(code);b=out/'callbacks'
    subprocess.run(['/usr/bin/clang','-Wall','-Werror',str(c),'-o',str(b)],check=True);subprocess.run([str(b)],check=True)

def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('qemu',type=Path);ap.add_argument('output',type=Path);a=ap.parse_args()
    a.qemu=a.qemu.resolve();a.output=a.output.resolve();a.output.mkdir(exist_ok=False);callbacks(a.output)
    protocols=json.loads((R/'tests/qemu/fixtures/audio-chmux/probe-sequence.json').read_text())['protocols']
    holes=[off for off in range(0,0x200,4) if off not in OFFSETS]+[-4]
    with tempfile.TemporaryDirectory(prefix='g5w-chmux-',dir=tempfile.gettempdir()) as tmp:
      root=Path(tmp);cmd=[str(a.qemu),'-M','gen5w-tcc803x-v1','-nodefaults','-display','none','-serial','none','-monitor','none','-S','-d','invalid_mem','-qmp',f'unix:{root}/qmp,server=on,wait=off','-qtest',f'unix:{root}/qtest,server=on,wait=off']
      with (a.output/'host.log').open('w') as log:
       p=subprocess.Popen(cmd,stdout=log,stderr=subprocess.STDOUT);q=None
       try:
        q=QMP(root/'qmp')
        with connect(root/'qtest') as peer:
         stream=peer.makefile('rwb',buffering=0)
         def call(c):
          stream.write(c.encode()+b'\n');v=stream.readline().decode().strip();assert v.startswith('OK'),v;return v
         def read(off):return int(call(f'readl {0x16051000+off:#x}').split()[1],0)
         def write(off,v):call(f'writel {0x16051000+off:#x} {v:#x}')
         assert all(read(o)==0 for o in OFFSETS)
         for o in OFFSETS:write(o,0xa5a50000^o)
         assert all(read(o)==0xa5a50000^o for o in OFFSETS)
         for item in protocols:
          off=int(item['offset'],16);mask=int(item['mask'],16)
          for seed in [0,0xffffffff,0xa5a55a5a]:
           for port in range(item['max_port']+2):
            write(off,seed);old=read(off)
            bits=(1<<port)<<item['pos'] if port<=item['max_port'] else 0
            expected=(seed&~mask)|bits;write(off,(old&~mask)|bits)
            assert read(off)==expected
            assert read(off)&~mask==seed&~mask
         before=[read(o) for o in OFFSETS]
         for o in OFFSETS:
          addr=0x16051000+o
          for op in ['writeb','writew','writeq']:call(f'{op} {addr:#x} 0xffffffffffffffff')
          for d in [1,2,3]:write(o+d,0xffffffff)
          for op,d in [('readb',0),('readw',0),('readq',0),('readl',1),('readl',2),('readl',3)]:assert int(call(f'{op} {addr+d:#x}').split()[1],0)==0
         assert [read(o) for o in OFFSETS]==before
         for o in holes:write(o,0xdeadbeef);assert read(o)==0
         assert [read(o) for o in OFFSETS]==before
         # Exact unchanged-stock probe sequence, predicted before implementation.
         q.command('system_reset')
         for item in json.loads((R/'tests/qemu/fixtures/audio-chmux/preimplementation-trace.json').read_text())['trace']:
          off=int(item['offset'],16);value=int(item['value'],16)
          if item['kind']=='read':assert read(off)==value
          else:write(off,value)
         q.command('system_reset');assert all(read(o)==0 for o in OFFSETS)
        q.command('quit');p.wait(timeout=5)
       finally:
        if q:q.close()
        if p.poll() is None:p.kill();p.wait()
      log=(a.output/'host.log').read_text().lower()
      for o in holes:
       for kind in ['read','write']:assert f'invalid {kind} at addr {o if 0 <= o < 0x98 else 0x16051000+o:#x}, size 4' in log
      dump=root/'vmstate.json';subprocess.run([str(a.qemu),'-M','gen5w-tcc803x-v1','-nodefaults','-display','none','-serial','none','-dump-vmstate',str(dump)],check=True,capture_output=True)
      state=json.loads(dump.read_text())['gen5w-tcc803x-audio-chmux-storage']['Description']
      assert state['version_id']==state['minimum_version_id']==1
      assert [(f['field'],f['size'],f['num']) for f in state['Fields']]==[('registers',4,6)]
      (a.output/'vmstate.json').write_text(json.dumps(state,indent=2)+'\n')
    result={'qemu_sha256':hashlib.sha256(a.qemu.read_bytes()).hexdigest(),'passed':['six independent aligned32 RW latches','all14 DAI/SPDIF id RMW protocols: zero/nonzero seeds, valid/invalid ports, unrelated-bit preservation','exact28-transaction preimplementation stock helper trace','all clock-bank offsets, CDIF0/1, +94, beyond tuple and neighbors reject with log receipts','byte/half/unaligned/wide rejected without mutation','initial zero and actual warm reset','compiled actual admission/reset callbacks exhaustive offset/width/direction','runtime VMState v1/min1 registers[6] schema'],'hole_words_checked':len(holes),'migration':'Runtime schema verified; existing whole-board blockers remain; no full-board transfer claimed'}
    (a.output/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
if __name__=='__main__':main()
