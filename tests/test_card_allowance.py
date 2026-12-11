"""Compile the generated predicate and actual rejection body, without QEMU."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from test_sys_utils import load_runtime

hook = load_runtime('apply_card_enumeration')


class CardAllowance(unittest.TestCase):
    def test_compiled_guard(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        d = Path(temporary.name)
        manifest = {
            'logical_bytes': 127305515008,
            'partitions': [{'name': 'system', 'first_lba': 235554}],
        }
        windows = hook.declared_windows(manifest)
        start = windows[2]['offset']
        source_root = d / 'source'
        source_file = source_root / 'hw/sd/sd.c'
        source_file.parent.mkdir(parents=True)
        source_file.write_text('''#include "qemu/units.h"
struct SDState {
    DeviceState parent_obj;
};
void read(void) {
    trace_sdcard_read_block(addr, len);
}
void realize(void) {
        if (!blk_supports_write_perm(sd->blk)) {
        }
        if (blk_size > 0 && !is_power_of_2(blk_size)) {
        }
blk_set_perm(sd->blk, BLK_PERM_CONSISTENT_READ | BLK_PERM_WRITE,
}
static const Property emmc_properties[] = {
};
''')
        hook.apply(source_root, windows)
        patched = source_file.read_text()
        begin = patched.index('    if (sd->gen5w_enumeration &&')
        end = patched.index('    trace_sdcard_read_block(addr, len);', begin)
        body = patched[begin:end]
        cases = [(0,512,1),(20480-512,512,1),(20480,512,0),
                 (start,512,1),(start+512,512,1),(start,1024,1),
                 (start-1,512,0),(start+1024,512,0),(start+512,513,0),
                 (manifest['logical_bytes']-20480,512,1),
                 (manifest['logical_bytes']-20481,512,0),
                 (manifest['logical_bytes'],1,0),(2**64-1,512,0)]
        source = '''#include <stdint.h>
#include <string.h>
#include <assert.h>
#include <inttypes.h>
#define RUN_STATE_PAUSED 1
#define error_report(...) ((void)0)
static int paused, passed;
#define vm_stop(x) (paused = (x))
struct State { int gen5w_enumeration, gen5w_partition_reads; uint64_t size; unsigned char data[2048]; };
static void read_guard(struct State *sd, uint64_t addr, unsigned len) {
''' + body + '''passed = 1;
}
int main(void) {
struct State state = {0}, *sd = &state;
sd->gen5w_enumeration=1;
''' + f'sd->size={manifest["logical_bytes"]}ULL;\n'
        for addr,length,allowed in cases:
            source += f'''memset(sd->data, 0xa5, sizeof(sd->data)); paused=passed=0;
read_guard(sd,{addr}ULL,{length}); assert(passed=={allowed}); assert(paused=={1-allowed});
for(unsigned j=0;j<{length};j++) assert(sd->data[j]=={165 if allowed else 0});
'''
        source += 'return 0;}\n'
        (d/'condition-proof.c').write_text(source)
        # GCC warns about the generated primary-window `addr >= 0` check;
        # this harness verifies runtime bounds semantics, not QEMU's warnings.
        subprocess.run(['cc','-Wall','-Wextra','-Werror','-Wno-type-limits',
                        str(d/'condition-proof.c'),'-o',str(d/'condition-proof')],check=True)
        subprocess.run([str(d/'condition-proof')],check=True)
        with self.assertRaises(RuntimeError):
            hook.apply(source_root, windows)

    def test_invalid_windows(self):
        with self.assertRaises(ValueError):
            hook.condition([])
