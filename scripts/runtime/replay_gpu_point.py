#!/usr/bin/env python3
"""Replay a captured point's store shader against sparse captured RAM.

This executes the production shader backend, not a stock fragment job or scanout.
Raw firmware/RAM stays in the capture directory; the receipt contains hashes.
"""
import argparse
import ctypes as C
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
WRAPPER = r'''
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include "gen5w-gpu-exec.h"
uint32_t replay(GPUPhysicalIO io, GPUPhysicalCheck check, uint64_t tt,
                uint64_t head, uint64_t *bytes, uint32_t *tuples) {
    GPUExec e = {0}; e.io=io; e.check=check; e.tt=tt;
    uint8_t job[256]; GPUDraw d={0}; BIProgram journal={0};
    uint32_t result=0x42;
    if (!gpu_memory(&e,head,job,256,false)) return result;
    if ((gpu_u32(job+40)&255)!=1) return 0x40;
    memcpy(d.draw,job+128,128);
    if (!gpu_memory(&e,gpu_u64(d.draw+56),d.state,64,false)) return result;
    journal.stores=calloc(BI_MAX_STORES,sizeof(BIStore));
    if (!journal.stores) return 0x40;
    result=gpu_point_fragment(&e,&d,&journal);
    if (result==1 && !bi_commit_stores(&e,&journal)) result=0x43;
    *bytes=e.bytes_written; *tuples=e.shader_tuples;
    free(journal.stores); return result;
}
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    job = json.loads((args.capture / 'gpu-job.json').read_text())
    producer = job.get('latest_tiler_at_fault', job)
    resources = producer['following_shader_resources']['resources']
    head = int(producer['following_job']['head_va'], 16)
    pages = {}
    for item in job['memory_pages']:
        data = (args.capture / item['file']).read_bytes()
        assert len(data) == 4096 and hashlib.sha256(data).hexdigest() == item['sha256']
        pages[int(item['pa'], 16)] = bytearray(data)
    effects = []
    callback_errors = []
    io_type = C.CFUNCTYPE(C.c_bool, C.c_void_p, C.c_uint64, C.c_void_p, C.c_size_t, C.c_bool)
    check_type = C.CFUNCTYPE(C.c_bool, C.c_void_p, C.c_uint64, C.c_size_t, C.c_bool)

    def check(_, pa, size, write):
        return size <= 4096 - (pa & 4095) and (pa & ~4095) in pages

    def io(_, pa, ptr, size, write):
        if not check(None, pa, size, write):
            callback_errors.append(dict(pa=hex(pa), size=size, write=write))
            return False
        page, off = pages[pa & ~4095], pa & 4095
        if write:
            data = C.string_at(ptr, size)
            page[off:off + size] = data
            effects.append(dict(pa=hex(pa), size=size,
                                sha256=hashlib.sha256(data).hexdigest(), all_zero=not any(data)))
        else:
            C.memmove(ptr, bytes(page[off:off + size]), size)
        return True

    with tempfile.TemporaryDirectory(prefix='gen5w-point-replay-') as tmp:
        source, binary = Path(tmp) / 'replay.c', Path(tmp) / 'replay.dylib'
        source.write_text(WRAPPER)
        subprocess.run(['cc', '-std=c11', '-O2', '-shared', '-fPIC', '-I',
                        str(ROOT / 'runtime/qemu/hw/arm'), str(source), '-o', str(binary), '-lm'], check=True)
        lib = C.CDLL(str(binary))
        lib.replay.argtypes = [io_type, check_type, C.c_uint64, C.c_uint64,
                               C.POINTER(C.c_uint64), C.POINTER(C.c_uint32)]
        lib.replay.restype = C.c_uint32
        count, tuples = C.c_uint64(), C.c_uint32()
        tt = int(job['applied_as0'][0], 16) | int(job['applied_as0'][1], 16) << 32
        status = lib.replay(io_type(io), check_type(check), tt, head, C.byref(count), C.byref(tuples))
    receipt = dict(observation='isolated captured store-shader replay; no stock fragment job or scanout',
                   status=hex(status), bytes_written=count.value, shader_tuples=tuples.value,
                   writes=effects, callback_errors=callback_errors, full_android_rendering=False,
                   shader_sha256=next(r['sha256'] for r in resources if r['name'] == 'shader_prefix'),
                   capture_sha256=hashlib.sha256((args.capture / 'gpu-job.json').read_bytes()).hexdigest(),
                   source_sha256={name: hashlib.sha256((ROOT / 'runtime/qemu/hw/arm' / name).read_bytes()).hexdigest()
                                  for name in ('gen5w-bifrost.h', 'gen5w-raster.h', 'gen5w-gpu-exec.h')})
    args.output.write_text(json.dumps(receipt, indent=2) + '\n')
    assert status == 1 and not callback_errors, receipt
    print(json.dumps(receipt, indent=2))


if __name__ == '__main__':
    main()
