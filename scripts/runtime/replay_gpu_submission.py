#!/usr/bin/env python3
"""Replay a stopped GPU capture with production code and private sparse RAM.

Guest instructions are interpreted by the GPU backend, never executed natively.
Missing capture pages fail closed; no unknown RAM is synthesized. A fragment
capture first replays its captured tiler producer in the same address space.
"""
import argparse
import ctypes as C
import hashlib
import json
from pathlib import Path
import statistics
import struct
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
WRAPPER = r'''
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include "gen5w-gpu-exec.h"
typedef struct ReplayResult {
    uint64_t head, bytes;
    uint32_t status, vertices, tuples, triangles, pixels, fault;
    uint32_t metal_pixels, metal_render_pixels, metal_clears;
    char stage[96];
} ReplayResult;
static GPUPipeline pipeline;
#ifdef GEN5W_GPU_METAL
static GPUMetal *metal;
bool replay_enable_metal(void) {
    metal = gpu_metal_create();
    return metal != NULL;
}
void replay_disable_metal(void) {
    gpu_metal_destroy(metal);
    metal = NULL;
}
#endif
void replay_clear(void) { gpu_pipeline_clear(&pipeline); }
void replay(GPUPhysicalIO io, GPUPhysicalCheck check, uint64_t tt,
            uint64_t head, uint32_t config, ReplayResult *out) {
    GPUExec e = {0}; e.pipeline=&pipeline; e.io=io; e.check=check; e.tt=tt;
#ifdef GEN5W_GPU_METAL
    e.metal = metal;
#endif
    out->status=gpu_execute(&e,&head,config);
    out->head=head;out->bytes=e.bytes_written;out->vertices=e.vertex_invocations;
    out->tuples=e.shader_tuples;out->triangles=e.tiler_triangles;
    out->pixels=e.raster_pixels;out->fault=e.fault_status;
#ifdef GEN5W_GPU_METAL
    out->metal_pixels = e.metal_pixels;
    out->metal_render_pixels = e.metal_render_pixels;
    out->metal_clears = e.metal_clears;
#endif
    snprintf(out->stage,sizeof(out->stage),"%s",e.unsupported_stage?e.unsupported_stage:"");
}
'''


class ReplayResult(C.Structure):
    _fields_ = [('head', C.c_uint64), ('bytes', C.c_uint64)] + [
        (name, C.c_uint32) for name in
        ('status', 'vertices', 'tuples', 'triangles', 'pixels', 'fault', 'metal_pixels',
         'metal_render_pixels', 'metal_clears')
    ] + [('stage', C.c_char * 96)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--metal', action='store_true', help='enable and report Metal activity')
    parser.add_argument('--repeat', type=int, default=1,
                        help='replay from the capture repeatedly and report median timings')
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error('--repeat must be positive')
    capture = args.capture.resolve()
    receipt = json.loads((capture / 'gpu-job.json').read_text())
    native_capture = receipt.get('schema_version') == 2
    if native_capture and receipt.get('coverage') != 'submission_accesses':
        raise ValueError('Replay requires completion/fault coverage of the submission memory accesses')
    pages = {}
    for item in receipt['memory_pages']:
        path = (capture / item['file']).resolve()
        if not path.is_relative_to(capture):
            raise ValueError('capture page escapes capture directory')
        data = path.read_bytes()
        if len(data) != 4096 or hashlib.sha256(data).hexdigest() != item['sha256']:
            raise ValueError(f'capture page integrity failure: {path}')
        pages[int(item['pa'], 16)] = bytearray(data)
    missing = set()
    effects = hashlib.sha256()
    write_count = 0

    def check(_, address, size, write):
        if size <= 0 or address + size > 1 << 64:
            return False
        valid = True
        for page in range(address & ~4095, address + size, 4096):
            if page not in pages:
                missing.add(page)
                valid = False
        return valid

    def io(_, address, pointer, size, write):
        nonlocal write_count
        if not check(None, address, size, write):
            return False
        done = 0
        while done < size:
            current = address + done
            offset = current & 4095
            count = min(size - done, 4096 - offset)
            page = pages[current & ~4095]
            if write:
                data = C.string_at(pointer + done, count)
                page[offset:offset + count] = data
                effects.update(struct.pack('<QI', current, count) + data)
                write_count += 1
            else:
                C.memmove(pointer + done, bytes(page[offset:offset + count]), count)
            done += count
        return True

    io_type = C.CFUNCTYPE(C.c_bool, C.c_void_p, C.c_uint64, C.c_void_p, C.c_size_t, C.c_bool)
    check_type = C.CFUNCTYPE(C.c_bool, C.c_void_p, C.c_uint64, C.c_size_t, C.c_bool)
    callback, validator = io_type(io), check_type(check)
    submissions = []
    if native_capture:
        # The model captures one job's memory preimages, not a prior submission's
        # host-resident tiler pipeline. The executor reports missing prerequisites.
        if not receipt.get('decoded_header'):
            raise ValueError('Captured submission has no readable job header')
    elif (receipt['decoded_header']['type'] == 9 and
            any(bytes.fromhex(receipt['framebuffer_hex'])[56:64])):
        producer = receipt.get('latest_tiler_at_fault', receipt.get('latest_tiler_at_completion'))
        if producer is None or producer['applied_as0'] != receipt['applied_as0']:
            raise ValueError('fragment replay requires its captured same-AS tiler producer')
        submissions.append(producer)
    submissions.append(receipt)
    results = []
    with tempfile.TemporaryDirectory(prefix='gen5w-gpu-replay-') as directory:
        tmp = Path(directory)
        source, library = tmp / 'replay.c', tmp / 'replay.dylib'
        source.write_text(WRAPPER)
        overlay = ROOT / 'runtime/qemu/hw/arm'
        metal_flags = ['-DGEN5W_GPU_METAL', str(overlay / 'gen5w-gpu-metal.m'),
                       '-framework', 'Metal', '-framework', 'Foundation'] if args.metal else []
        subprocess.run(['cc', '-shared', '-fPIC', '-O2', '-I', str(overlay),
                        str(source), '-o', str(library), '-lm', *metal_flags], check=True)
        lib = C.CDLL(str(library))
        lib.replay.argtypes = [io_type, check_type, C.c_uint64, C.c_uint64,
                               C.c_uint32, C.POINTER(ReplayResult)]
        lib.replay.restype = None
        if args.metal:
            lib.replay_enable_metal.restype = C.c_bool
            if not lib.replay_enable_metal():
                raise SystemExit('Metal backend unavailable')
        baseline = {address: bytes(page) for address, page in pages.items()}
        timings = [[] for _ in submissions]
        try:
            for _ in range(args.repeat):
                results.clear()
                missing.clear()
                effects = hashlib.sha256()
                write_count = 0
                lib.replay_clear()
                for address, data in baseline.items():
                    pages[address][:] = data
                for i, submission in enumerate(submissions):
                    applied = [int(v, 16) for v in submission['applied_as0']]
                    result = ReplayResult()
                    start = time.perf_counter_ns()
                    lib.replay(callback, validator, applied[0] | applied[1] << 32,
                               int(submission['head_va'], 16), int(submission['config'], 16),
                               C.byref(result))
                    timings[i].append(time.perf_counter_ns() - start)
                    results.append({name: getattr(result, name) for name, _ in result._fields_
                                    if name != 'stage'} | {'stage': result.stage.decode()})
                    if result.status != 1:
                        break
                if missing or len(results) != len(submissions) or result.status != 1:
                    break
            for result, times in zip(results, timings):
                result['median_ns'] = int(statistics.median(times))
        finally:
            lib.replay_clear()
            if args.metal:
                lib.replay_disable_metal()
    output = dict(scope='production GPU submission replay; no Android boot or scanout claim',
                  capture=str(capture), results=results,
                  missing_pages=[hex(p) for p in sorted(missing)],
                  write_count=write_count, write_sequence_sha256=effects.hexdigest())
    args.output.write_text(json.dumps(output, indent=2) + '\n')
    print(json.dumps(output, indent=2))
    if missing or len(results) != len(submissions) or any(r['status'] != 1 for r in results):
        raise SystemExit('GPU replay did not complete; inspect coverage and result')


if __name__ == '__main__':
    main()
