#!/usr/bin/env python3
"""GPU register ownership, synchronous power/reset behavior and VMState."""
import argparse
import hashlib
import json
import re
from pathlib import Path
import subprocess
import tempfile
from test_supervisor import QMP, connect


def check_owned_state(root):
    """Exercise actual device callbacks with private pending seeds, no guest backdoor.

    Full-board migration is unavailable (SDHCI); exercise the pre-load defaults
    and inspect the versioned schema separately below.
    """
    source = (Path(__file__).resolve().parents[2] /
              'runtime/qemu/hw/arm/gen5w-gpu-identity.c').read_text()
    def function(name):
        return re.search(r'static [^\n]+ ' + name + r'\([\s\S]+?\n\}', source).group()
    constants = re.search(r'enum \{.*?\n\};', source, re.S).group()
    fields = '\n'.join('uint32_t ' + f + ';' for f in
                       ['irq_rawstat', 'irq_mask', 'job_irq_mask', 'job_irq_pending',
                        'mmu_irq_mask', 'mmu_irq_pending', 'quirk_config[4]', 'coherency_enable', 'gpu_status', 'power_ready[6]', 'as_config[8]', 'as_applied[6]', 'js_next[21]', 'js_current[24]', 'js_status[3]', 'as_fault[3]',
                         'as_fault_extra[2]', 'as_fault_type', 'js_next_busy',
                         'job_irq_js_state'])
    code = r'''
#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <inttypes.h>
#include <stdlib.h>
typedef uint64_t hwaddr;
typedef int MemTxResult;
typedef int MemTxAttrs;
#define MEMTX_OK 0
#define MEMTX_ERROR 1
#define HWADDR_PRIx PRIx64
#define qemu_log_mask(...) ((void)0)
static unsigned debug_requests, cpu_exits;
#define qemu_system_debug_request() (++debug_requests)
#define current_cpu ((void *)1)
#define cpu_exit(...) (++cpu_exits)
#define g_assert_not_reached() abort()
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
''' + '#include "' + str(Path(__file__).resolve().parents[2] / 'runtime/qemu/hw/arm/gen5w-gpu-exec.h') + '"\n' + constants + '\ntypedef struct { uint32_t words[42];\n' + fields + r'''
uint32_t debug_fault_slot;
bool as_locked;
GPUPipeline pipeline;
} Gen5WGPUIdentity;
typedef Gen5WGPUIdentity DeviceState;
#define GEN5W_GPU_IDENTITY(x) (x)
static bool gpu_irq_level, job_irq_level, mmu_irq_level;
static void identity_update_irq(Gen5WGPUIdentity *s) {
    gpu_irq_level = !!(s->irq_rawstat & s->irq_mask);
    job_irq_level = !!(s->job_irq_pending & s->job_irq_mask);
    mmu_irq_level = !!(s->mmu_irq_pending & s->mmu_irq_mask);
}
''' + '''
static void *gpu_physical_begin(void) { return NULL; }
static void gpu_physical_end(void *p) {}
static bool gpu_physical_check(void *o, uint64_t pa, size_t n, bool w) { return false; }
static bool gpu_physical_io(void *o, uint64_t pa, void *p, size_t n, bool w) { return false; }
''' + re.search(r'static const uint16_t identity_offsets\[\].*?\n\};', source, re.S).group() + '\n'
    code += '\n'.join(function(n) for n in
                      ['identity_index', 'power_index', 'as_config_index', 'js_config_index', 'js_command_next', 'gpu_start', 'identity_job_irq_clear', 'js_current_register', 'identity_accepts', 'identity_read', 'identity_write',
                       'identity_reset', 'identity_pre_load', 'identity_post_load', 'identity_pre_save'])
    code += r'''
int main(void) {
    Gen5WGPUIdentity s = {0};
    const hwaddr offsets[] = { JOB_IRQ_MASK, JOB_IRQ_CLEAR, MMU_IRQ_MASK, MMU_IRQ_CLEAR,
        JM_CONFIG, SHADER_CONFIG, TILER_CONFIG, L2_MMU_CONFIG, COHERENCY_ENABLE };
    for (unsigned i = 0; i < ARRAY_SIZE(offsets); i++) {
        for (unsigned size = 1; size <= 8; size *= 2) {
            assert(identity_accepts(&s, offsets[i], size, true, 0) == (size == 4));
            for (unsigned delta = 1; delta < 4; delta++) {
                assert(!identity_accepts(&s, offsets[i] + delta, size, true, 0));
                assert(!identity_accepts(&s, offsets[i] + delta, size, false, 0));
            }
        }
        assert(!identity_accepts(&s, offsets[i], 8, false, 0));
    }
    s.irq_rawstat = 0x100;
    s.irq_mask = 0x100;
    s.job_irq_pending = 0xa5;
    s.mmu_irq_pending = 0x5a;
    s.job_irq_mask = 0x12345678;
    s.mmu_irq_mask = 0x87654321;
    assert(identity_write(&s, JOB_IRQ_CLEAR, 0x81, 4, 0) == MEMTX_OK);
    assert(s.job_irq_pending == 0x24 && s.mmu_irq_pending == 0x5a);
    assert(identity_write(&s, MMU_IRQ_CLEAR, 0x42, 4, 0) == MEMTX_OK);
    assert(s.mmu_irq_pending == 0x18 && s.job_irq_pending == 0x24);
    identity_write(&s, JOB_IRQ_CLEAR, 0, 4, 0);
    identity_write(&s, MMU_IRQ_CLEAR, 0x80000000, 4, 0);
    assert(s.job_irq_pending == 0x24 && s.mmu_irq_pending == 0x18);
    assert(s.job_irq_mask == 0x12345678 && s.mmu_irq_mask == 0x87654321);
    assert(s.irq_rawstat == 0x100 && s.irq_mask == 0x100);
    identity_write(&s, JOB_IRQ_CLEAR, 0xffffffff, 4, 0);
    identity_write(&s, MMU_IRQ_CLEAR, 0xffffffff, 4, 0);
    assert(s.job_irq_pending == 0 && s.mmu_irq_pending == 0);
    /* Independent quirk words preserve arbitrary bits and do not affect IRQ. */
    for (unsigned i = 0; i < 4; i++) {
        hwaddr off = JM_CONFIG + i * 4;
        uint32_t value = 0xa5a50000 | (1u << i);
        identity_write(&s, off, value, 4, 0);
        assert(identity_read(&s, off, 4) == value);
        identity_write(&s, off, value | 0x100, 4, 0);
        assert(identity_read(&s, off, 4) == (value | 0x100));
        assert(s.irq_rawstat == 0x100 && s.irq_mask == 0x100);
    }
    for (unsigned i = 0; i < 4; i++)
        assert(s.quirk_config[i] == (0xa5a50100 | (1u << i)));
    assert(!identity_accepts(&s, GPU_STATUS, 4, true, 0));
    assert(identity_accepts(&s, GPU_STATUS, 4, false, 0));
    for (unsigned size = 1; size <= 8; size *= 2) {
        assert(identity_accepts(&s, GPU_STATUS, size, false, 0) == (size == 4));
        for (unsigned delta = 1; delta < 4; delta++)
            assert(!identity_accepts(&s, GPU_STATUS + delta, size, false, 0));
    }
    s.gpu_status = 0x80;
    identity_write(&s, COHERENCY_ENABLE, 0x1f, 4, 0);
    assert(identity_read(&s, COHERENCY_ENABLE, 4) == 0x1f);
    assert(identity_read(&s, GPU_STATUS, 4) == 0x80); /* storage, no decoding */
    assert(s.irq_rawstat == 0x100 && s.irq_mask == 0x100);
    for (hwaddr off = 0x140; off <= 0x264; off += 4) {
        unsigned word = off & 0x3f;
        bool owned = word <= 0x24 && (word & 0xf) <= 4;
        unsigned bank = off & ~0x3f;
        for (unsigned size = 1; size <= 8; size *= 2) {
            assert(identity_accepts(&s, off, size, false, 0) ==
                   (owned && size == 4 && (bank == 0x140 || bank >= 0x200)));
            assert(identity_accepts(&s, off, size, true, 0) ==
                   (owned && size == 4 && bank <= 0x1c0));
            for (unsigned delta = 1; delta < 4; delta++) {
                assert(!identity_accepts(&s, off + delta, size, false, 0));
                assert(!identity_accepts(&s, off + delta, size, true, 0));
            }
        }
    }
    /* Exercise the same callbacks after state seeding, including reset retention. */
    for (unsigned i = 0; i < 6; i++) {
        hwaddr off = 0x140 + (i / 2) * 0x10 + (i % 2) * 4;
        identity_write(&s, off, 0x80000001u << (i % 2), 4, 0);
        uint32_t before = s.power_ready[i];
        identity_write(&s, GPU_COMMAND, SOFT_RESET, 4, 0);
        assert(identity_read(&s, off, 4) == before);
    }
    /* Driver-shaped single-L2 bring-up/down, without an explicit L2 on
     * or tiler off write. Other bits and the HI words remain independent.
     */
    identity_reset(&s);
    identity_write(&s, 0x190, 1, 4, 0);
    assert(identity_read(&s, 0x150, 4) == 1);
    assert(identity_read(&s, 0x160, 4) == 1);
    identity_write(&s, 0x1e0, 1, 4, 0);
    assert(!identity_read(&s, 0x150, 4));
    assert(!identity_read(&s, 0x160, 4));
    identity_write(&s, 0x194, 1, 4, 0);
    assert(identity_read(&s, 0x154, 4) == 1);
    assert(!identity_read(&s, 0x164, 4));
    identity_write(&s, 0x190, 2, 4, 0);
    assert(identity_read(&s, 0x150, 4) == 2);
    assert(!identity_read(&s, 0x160, 4));
    identity_write(&s, 0x190, 1, 4, 0);
    identity_write(&s, 0x1e0, 2, 4, 0);
    assert(identity_read(&s, 0x150, 4) == 3);
    identity_write(&s, 0x1e0, 1, 4, 0);
    assert(identity_read(&s, 0x150, 4) == 2);
    assert(identity_read(&s, 0x154, 4) == 1);
    assert(s.irq_rawstat == POWER_CHANGED_ALL);
    assert(!s.job_irq_pending && !s.mmu_irq_pending);
    identity_write(&s, GPU_IRQ_CLEAR, POWER_CHANGED_ALL, 4, 0);
    identity_write(&s, GPU_IRQ_MASK, POWER_CHANGED_ALL, 4, 0);
    assert(!gpu_irq_level);
    identity_write(&s, 0x180, 1, 4, 0);
    assert(gpu_irq_level && s.irq_rawstat == POWER_CHANGED_ALL);
    identity_write(&s, GPU_IRQ_CLEAR, POWER_CHANGED_ALL, 4, 0);
    assert(!gpu_irq_level);
    identity_write(&s, 0x180, 1, 4, 0); /* Already ready: no new transition. */
    assert(!gpu_irq_level && !s.irq_rawstat);
    identity_write(&s, 0x1c0, 1, 4, 0);
    assert(gpu_irq_level && s.irq_rawstat == POWER_CHANGED_ALL);
    identity_write(&s, GPU_IRQ_MASK, 0, 4, 0);
    assert(!gpu_irq_level && s.irq_rawstat == POWER_CHANGED_ALL);
    identity_write(&s, GPU_IRQ_MASK, POWER_CHANGED_ALL, 4, 0);
    assert(gpu_irq_level); /* Pending completion survives masking. */
    identity_write(&s, GPU_IRQ_CLEAR, POWER_CHANGED_ALL, 4, 0);
    assert(!gpu_irq_level);
    for (hwaddr off = 0x2400; off < 0x2800; off++) {
        for (unsigned size = 1; size <= 8; size *= 2) {
            bool config = off == 0x2400 || off == 0x2404 || off == 0x2408 ||
                off == 0x240c || off == 0x2410 || off == 0x2414 ||
                off == 0x2430 || off == 0x2434;
            assert(identity_accepts(&s, off, size, true, 0) ==
                   (size == 4 && (config || off == 0x2418)));
            assert(identity_accepts(&s, off, size, false, 0) ==
                   (size == 4 && (config || off == 0x2428 || off == 0x241c || off == 0x2420 ||
                                  off == 0x2424 || off == 0x2438 || off == 0x243c)));
        }
    }
    /* AS UPDATE must publish a snapshot; staging changes wait for UPDATE. */
    for (unsigned i = 0; i < 8; i++) {
        hwaddr off = AS0_BASE + (i < 6 ? i * 4 : 0x30 + (i - 6) * 4);
        identity_write(&s, off, 0x12340000 + i, 4, 0);
        assert(identity_read(&s, off, 4) == 0x12340000 + i);
    }
    assert(identity_write(&s, AS0_BASE + AS_COMMAND, 1, 4, 0) == MEMTX_OK);
    for (unsigned i = 0; i < 6; i++)
        assert(s.as_applied[i] == 0x12340000 + (i < 4 ? i : i + 2));
    identity_write(&s, AS0_BASE, 0xdeadbeef, 4, 0);
    assert(s.as_applied[0] == 0x12340000);
    identity_write(&s, AS0_BASE + AS_COMMAND, 0, 4, 0);
    assert(s.as_applied[0] == 0x12340000);
    for (unsigned cmd = 3; cmd <= 5; cmd++) {
        identity_write(&s, AS0_BASE + AS_COMMAND, 2, 4, 0);
        assert(s.as_locked);
        assert(identity_write(&s, AS0_BASE + AS_COMMAND, 6, 4, 0) == MEMTX_ERROR);
        assert(s.as_locked && s.as_applied[0] == 0x12340000);
        identity_write(&s, AS0_BASE + AS_COMMAND, cmd, 4, 0);
        assert(!s.as_locked && identity_read(&s, AS0_BASE + AS_STATUS, 4) == 0);
    }
    /* Full three-slot staging, strict holes/directions and rejected invalid commands.
     * Rejected commands must preserve all state and never raise an IRQ.
     */
    identity_reset(&s);
    for (hwaddr off = 0x1800; off < 0x2000; off++) {
        unsigned slot = (off - 0x1800) / 0x80;
        unsigned reg = (off - 0x1800) % 0x80;
        bool owned = slot < 3 && (reg == 0x40 || reg == 0x44 ||
            reg == 0x50 || reg == 0x54 || reg == 0x58 || reg == 0x5c ||
            reg == 0x60 || reg == 0x70);
        for (unsigned size = 1; size <= 8; size *= 2) {
            bool current = slot < 3 && reg <= 0x24 && !(reg % 4);
            assert(identity_accepts(&s, off, size, false, 0) ==
                   ((owned || (current && reg != 0x20)) && size == 4));
            assert(identity_accepts(&s, off, size, true, 0) ==
                   ((owned || (current && reg == 0x20)) && size == 4));
        }
    }
    const unsigned js_regs[] = {0x40, 0x44, 0x50, 0x54, 0x58, 0x5c, 0x70};
    for (unsigned slot = 0; slot < 3; slot++) {
        for (unsigned i = 0; i < 7; i++) {
            hwaddr off = JS0_BASE + slot * JS_STRIDE + js_regs[i];
            assert(identity_write(&s, off, 0xa5000000 | (slot << 8) | i, 4, 0) == MEMTX_OK);
            assert(identity_read(&s, off, 4) == (0xa5000000 | (slot << 8) | i));
        }
        Gen5WGPUIdentity before = s;
        hwaddr command = JS0_BASE + slot * JS_STRIDE + JS_COMMAND_NEXT;
        assert(identity_write(&s, command, 0, 4, 0) == MEMTX_OK);
        assert(!identity_read(&s, command, 4));
        for (unsigned value = 2; value <= 8; value++) {
            assert(identity_write(&s, command, value, 4, 0) == MEMTX_ERROR);
            assert(!memcmp(&s, &before, sizeof(s)));
        }
    }
    for (unsigned slot = 0; slot < 3; slot++)
        for (unsigned i = 0; i < 7; i++)
            assert(s.js_next[slot * 7 + i] == (0xa5000000 | (slot << 8) | i));
    assert(identity_pre_save(&s) == 0);
    s.pipeline.frames[0].context = 64;
    assert(identity_pre_save(&s) == -EINVAL);
    identity_write(&s, GPU_COMMAND, SOFT_RESET, 4, 0);
    assert(gpu_pipeline_pending(&s.pipeline) && identity_pre_save(&s) == -EINVAL);
    identity_reset((DeviceState *)&s);
    assert(!gpu_pipeline_pending(&s.pipeline) && identity_pre_save(&s) == 0);

    /* START queues NEXT before gating on either terminal IRQ. The previous
     * current result and every NEXT word survive until CLEAR. */
    s.debug_fault_slot = 3;
    s.js_next[0] = 0x11223344;
    s.js_next[6] = 0x55667788;
    s.js_current[0] = 0x99aabbcc;
    s.job_irq_pending = 1;
    assert(identity_write(&s, JS0_BASE + JS_COMMAND_NEXT, 1, 4, 0) == MEMTX_OK);
    assert(s.js_next_busy == 1 && s.job_irq_pending == 1);
    assert(s.js_next[0] == 0x11223344 && s.js_next[6] == 0x55667788);
    assert(s.js_current[0] == 0x99aabbcc && !s.js_status[0]);
    assert(identity_read(&s, JOB_IRQ_JS_STATE, 4) == 0);
    identity_write(&s, JOB_IRQ_CLEAR, 2, 4, 0); /* unrelated slot is unchanged */
    assert(s.job_irq_pending == 1 && identity_read(&s, JOB_IRQ_JS_STATE, 4) == 0);
    identity_write(&s, JOB_IRQ_CLEAR, 1, 4, 0);
    /* No AS is configured, so the promoted atom faults on its own. */
    assert(s.job_irq_pending == (1u << 16) && !s.js_next_busy);
    assert(s.js_status[0] == 0x40);
    assert(identity_read(&s, JOB_IRQ_JS_STATE, 4) == 1);
    assert(!s.js_next[0] && s.js_current[0] == 0x11223344);
    identity_write(&s, JOB_IRQ_CLEAR, 1u << 16, 4, 0);
    assert(!s.job_irq_pending && !s.js_status[0]);

    /* An unrelated failed slot also promotes its queued job on CLEAR. */
    s.js_next[7] = 0x12345678;
    s.js_current[8] = 0x87654321;
    s.js_status[1] = 0x40;
    s.job_irq_pending = 1u << 17;
    identity_write(&s, JS0_BASE + JS_STRIDE + JS_COMMAND_NEXT, 1, 4, 0);
    assert(s.js_next_busy == 2 && s.js_status[1] == 0x40);
    assert(s.js_next[7] == 0x12345678 && s.js_current[8] == 0x87654321);
    identity_write(&s, JOB_IRQ_CLEAR, 1u << 17, 4, 0);
    assert(s.job_irq_pending == (1u << 17) && s.js_status[1] == 0x40);
    assert(identity_read(&s, JOB_IRQ_JS_STATE, 4) == (1u << 17));
    assert(!s.js_next[7] && s.js_current[8] == 0x12345678);

    /* KBase race: NEXT became active and failed after the IRQ handler read a
     * successful done bit but before CLEAR. Clearing only done must retain the
     * failure/status and report neither an active current nor a queued NEXT. */
    s.js_next[14] = 0xa5a55a5a;
    s.js_current[16] = 0x5a5aa5a5;
    s.js_status[2] = 0x42;
    s.job_irq_pending = (1u << 2) | (1u << 18);
    identity_write(&s, JOB_IRQ_CLEAR, 1u << 2, 4, 0);
    assert(s.job_irq_pending == (1u << 18) && s.js_status[2] == 0x42);
    assert(identity_read(&s, JOB_IRQ_JS_STATE, 4) == (1u << 17));
    assert(s.js_next[14] == 0xa5a55a5a && s.js_current[16] == 0x5a5aa5a5);
    identity_write(&s, JOB_IRQ_CLEAR, 1u << 18, 4, 0);
    assert(!s.job_irq_pending && !s.js_status[2]);
    assert(identity_read(&s, JOB_IRQ_JS_STATE, 4) == (1u << 17));
    identity_write(&s, GPU_COMMAND, SOFT_RESET, 4, 0);
    assert(!s.js_next_busy && !identity_read(&s, JOB_IRQ_JS_STATE, 4));
    assert(s.js_next[6] == 0x55667788); /* GPU reset retains staging storage */

    /* Opt-in host stopping preserves real fault publication and filters slots. */
    memset(&s, 0, sizeof(s));
    s.debug_fault_slot = 3;
    gpu_start(&s, 0);
    assert(s.js_status[0] == 0x40 && debug_requests == 0 && cpu_exits == 0);
    s.debug_fault_slot = 1;
    gpu_start(&s, 0);
    assert(debug_requests == 0 && cpu_exits == 0);
    gpu_start(&s, 1);
    assert(s.js_status[1] == 0x40 && (s.job_irq_pending & (1u << 17)));
    assert(debug_requests == 1 && cpu_exits == 1);
    s.debug_fault_slot = 4;
    gpu_start(&s, 2);
    assert(debug_requests == 2 && cpu_exits == 2);

    /* Older streams omit fields: pre_load must remove stale state. */
    for (int version = 1; version <= 11; version++) {
        memset(&s, 0xff, sizeof(s));
        memset(&s.pipeline, 0, sizeof(s.pipeline));
        identity_pre_load(&s);
        for (unsigned i = 0; i < 8; i++) assert(!s.as_config[i]);
        for (unsigned i = 0; i < 6; i++) assert(!s.as_applied[i]);
        assert(!s.as_locked);
        for (unsigned i = 0; i < 24; i++) assert(!s.js_current[i]);
        for (unsigned i = 0; i < 3; i++) assert(!s.js_status[i] && !s.as_fault[i]);
        assert(!s.as_fault_extra[0] && !s.as_fault_extra[1] && !s.as_fault_type);
        for (unsigned i = 0; i < 21; i++) assert(!s.js_next[i]);
        assert(!s.js_next_busy && !s.job_irq_js_state);
        assert(!s.job_irq_pending && !s.job_irq_mask);
        assert(!s.mmu_irq_pending && !s.mmu_irq_mask);
        assert(!s.irq_rawstat && !s.irq_mask);
        assert(!s.coherency_enable && !s.gpu_status);
        for (unsigned i = 0; i < 6; i++) assert(!s.power_ready[i]);
        for (unsigned i = 0; i < 4; i++) assert(!s.quirk_config[i]);
        assert(s.words[0] == 0xffffffff); /* incoming words remain loader-owned */
    }
    memset(&s, 0xff, sizeof(s));
        memset(&s.pipeline, 0, sizeof(s.pipeline));
    identity_reset(&s);
    for (unsigned i = 0; i < 8; i++) assert(!s.as_config[i]);
    for (unsigned i = 0; i < 6; i++) assert(!s.as_applied[i]);
    assert(!s.as_locked);
    assert(!s.as_fault_extra[0] && !s.as_fault_extra[1] && !s.as_fault_type);
    for (unsigned i = 0; i < 21; i++) assert(!s.js_next[i]);
    assert(!s.js_next_busy && !s.job_irq_js_state);
    assert(!s.job_irq_pending && !s.job_irq_mask);
    assert(!s.mmu_irq_pending && !s.mmu_irq_mask);
    assert(!s.irq_rawstat && !s.irq_mask);
    assert(s.words[0] == 0x70901010);
    assert(!s.coherency_enable && !s.gpu_status);
    for (unsigned i = 0; i < 6; i++) assert(!s.power_ready[i]);
    for (unsigned i = 0; i < 4; i++) assert(!s.quirk_config[i]);
    /* Restored pending sources and masks, including an AS0 bus error, must
     * recompute every output level instead of relying on pre-load defaults. */
    s.irq_rawstat = s.irq_mask = RESET_COMPLETED;
    s.job_irq_pending = s.job_irq_mask = 2;
    s.mmu_irq_pending = s.mmu_irq_mask = MMU_BUS_ERROR_AS0;
    s.js_next_busy = 0xffffffff;
    s.job_irq_js_state = 0xffffffff;
    identity_post_load(&s, 11);
    assert(gpu_irq_level && job_irq_level && mmu_irq_level);
    assert(s.js_next_busy == 7 && s.job_irq_js_state == ((7u << 16) | 7u));
    s.mmu_irq_mask = 0;
    identity_post_load(&s, 11);
    assert(gpu_irq_level && job_irq_level && !mmu_irq_level);
}
'''
    path = root / 'owned-state.c'
    path.write_text(code)
    subprocess.run(['cc', '-std=c11', '-Wall', '-Werror', str(path), '-o',
                    str(root / 'owned-state'), '-lm'], check=True)
    subprocess.run([str(root / 'owned-state')], check=True)
    assert 'VMSTATE_UINT32_ARRAY_V(as_config, Gen5WGPUIdentity, 8, 7)' in source
    assert 'VMSTATE_UINT32_ARRAY_V(as_applied, Gen5WGPUIdentity, 6, 7)' in source
    assert 'VMSTATE_BOOL_V(as_locked, Gen5WGPUIdentity, 7)' in source
    assert 'VMSTATE_UINT32_ARRAY_V(js_next, Gen5WGPUIdentity, 21, 8)' in source
    for name, count in [('js_current', 24), ('js_status', 3), ('as_fault', 3)]:
        assert f'VMSTATE_UINT32_ARRAY_V({name}, Gen5WGPUIdentity, {count}, 9)' in source
    assert 'VMSTATE_UINT32_ARRAY_V(as_fault_extra, Gen5WGPUIdentity, 2, 10)' in source
    assert 'VMSTATE_UINT32_V(as_fault_type, Gen5WGPUIdentity, 10)' in source
    assert 'VMSTATE_UINT32_V(js_next_busy, Gen5WGPUIdentity, 11)' in source
    assert 'VMSTATE_UINT32_V(job_irq_js_state, Gen5WGPUIdentity, 11)' in source
    assert 'VMSTATE_UINT32_ARRAY_V(power_ready, Gen5WGPUIdentity, 6, 6)' in source
    assert 'VMSTATE_UINT32_ARRAY_V(quirk_config, Gen5WGPUIdentity, 4, 4)' in source
    for name in ['coherency_enable', 'gpu_status']:
        assert f'VMSTATE_UINT32_V({name}, Gen5WGPUIdentity, 5)' in source
    # Version gates are not exposed in dump-vmstate JSON.
    for name in ['job_irq_mask', 'job_irq_pending', 'mmu_irq_mask', 'mmu_irq_pending']:
        assert f'VMSTATE_UINT32_V({name}, Gen5WGPUIdentity, 3)' in source
    for name in ['irq_mask', 'irq_rawstat']:
        assert f'VMSTATE_UINT32_V({name}, Gen5WGPUIdentity, 2)' in source

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    a = ap.parse_args()
    a.qemu = a.qemu.resolve()
    a.output = a.output.resolve()
    a.output.mkdir(exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='g5w-gpu-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        check_owned_state(root)
        # Match serial suite: diagnostic handoff makes GIC Group1 observable
        # to qtest's nonsecure accesses without changing the device contract.
        cmd = [str(a.qemu), '-M', 'gen5w-tcc803x-v1,diagnostic-psci=on', '-nodefaults',
               '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
               '-d', 'guest_errors,invalid_mem,unimp', '-D', str(a.output / 'rejections.log'),
               '-qmp', f'unix:{root}/qmp,server=on,wait=off',
               '-qtest', f'unix:{root}/qtest,server=on,wait=off']
        with (a.output / 'host.log').open('w') as log:
            p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
            q = None
            try:
                q = QMP(root / 'qmp')
                tree = q.command('human-monitor-command', {'command-line': 'info mtree'})
                owned = [line for line in tree.splitlines()
                         if 'gen5w.gpu-identity-status-storage' in line]
                assert len(owned) == 1 and '10100000-' in owned[0] and '10103fff' in owned[0], owned
                with connect(root / 'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)
                    def call(command):
                        stream.write(command.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply
                    def read(addr):
                        return int(call(f'readl {addr:#x}').split()[1], 0)
                    def write(addr, value):
                        call(f'writel {addr:#x} {value:#x}')
                    base = 0x10100000
                    offsets = (list(range(0, 0x20, 4)) +
                               list(range(0xc0, 0x100, 4)) +
                               list(range(0xb0, 0xc0, 4)) +
                               [0xa0, 0xa4, 0xa8, 0xac, 0x310,
                                0x100, 0x104, 0x110, 0x114,
                                0x120, 0x124, 0xe00, 0xe04, 0x300])
                    nonzero = {0: 0x70901010, 0x14: 0x2821, 0x18: 1,
                               0x1c: 7, 0xac: 0xc0000000, 0x100: 1,
                               0x110: 1, 0x120: 1, 0x300: 0x80000000}
                    expected = [nonzero.get(off, 0) for off in offsets]
                    assert len(offsets) == len(set(offsets)) == 42
                    assert [read(base+off) for off in offsets] == expected
                    # Physical printed decode, independent of profile manifest.
                    assert read(base) == (7 << 28) | (9 << 20) | (1 << 12) | (1 << 4)
                    assert read(base) == 0x70901010
                    # A32 clients need a custom GPU VA zone above 4 GiB.
                    mmu = read(base + 0x14)
                    assert mmu & 0xff == 33 and (mmu >> 8) & 0xff == 40
                    assert (1 << (mmu & 0xff)) > 0x100000000
                    readable = set(offsets) | {0x38, 0x34, 0x304, 0x20, 0x28, 0x2c, 0x1000, 0x100c, 0x1010, 0x2000, 0x200c, 0x1008, 0x2008, 0xf00, 0xf04, 0xf08, 0xf0c}
                    writable = {0x304, 0x24, 0x28, 0x30, 0x1004, 0x1008, 0x2004, 0x2008, 0xf00, 0xf04, 0xf08, 0xf0c}
                    ready = [0x140 + core * 0x10 + word * 4
                             for core in range(3) for word in range(2)]
                    poweron = [off + 0x40 for off in ready]
                    poweroff = [off + 0x80 for off in ready]
                    trans = [off + 0xc0 for off in ready]
                    active = [off + 0x100 for off in ready]
                    readable |= set(ready + trans + active)
                    writable |= set(ready + poweron + poweroff)
                    as_config = [0x2400 + off for off in (0, 4, 8, 12, 16, 20, 48, 52)]
                    readable |= set(as_config + [0x241c, 0x2420, 0x2424, 0x2428, 0x2438, 0x243c])
                    writable |= set(as_config + [0x2418])
                    js_config = [0x1800 + slot * 0x80 + reg for slot in range(3)
                                 for reg in (0x40, 0x44, 0x50, 0x54, 0x58, 0x5c, 0x70)]
                    js_commands = [0x1860 + slot * 0x80 for slot in range(3)]
                    readable |= set(js_config + js_commands)
                    readable |= {0x1800 + slot * 0x80 + reg for slot in range(3)
                                 for reg in (*range(0, 0x20, 4), 0x24)}
                    writable |= {0x1820 + slot * 0x80 for slot in range(3)}
                    writable |= set(js_config + js_commands)
                    # Only the pinned controls and two v5 words extend the property profile.
                    for off in range(0x4000):
                        if off not in writable:
                            write(base+off, 0xdeadbeef)
                        if off not in readable:
                            assert read(base+off) == 0
                    for off in sorted(readable | writable):
                        for op, value in [('writeb', 0xff), ('writew', 0xffff)]:
                            call(f'{op} {base+off:#x} {value:#x}')
                        for delta in range(4):
                            for op in ['readb', 'readw']:
                                assert int(call(f'{op} {base+off+delta:#x}').split()[1], 0) == 0
                    assert [read(base+off) for off in offsets] == expected
                    assert [read(base+off) for off in (0x20, 0x28, 0x2c)] == [0, 0, 0]
                    # GIC distributor pending word5: JOB/MMU/GPU INTID160..162.
                    # Enable all three so silence of the two absent producers
                    # is tested alongside the one routed output.
                    pending_addr, clear_pending = 0x17301214, 0x17301294
                    write(0x17301114, 7)
                    def pending():
                        return read(pending_addr) & 7
                    def drained():
                        # Clear GIC's latched pending after level deassertion;
                        # a still-high level would continue to read pending.
                        write(clear_pending, 7)
                        assert pending() == 0
                    drained()
                    for i, off in enumerate(js_config):
                        write(base+off, 0xa5000000 | i)
                    assert [read(base+off) for off in js_config] == [0xa5000000 | i for i in range(21)]
                    for off in js_commands:
                        for value in (0, 2, 0xffffffff):
                            write(base+off, value)
                            assert read(base+off) == 0
                            drained()
                    assert [read(base+off) for off in js_config] == [0xa5000000 | i for i in range(21)]
                    # Configure, UPDATE, LOCK and flush the single advertised AS.
                    for i, off in enumerate(as_config):
                        write(base+off, 0x12340000 | i)
                    assert [read(base+off) for off in as_config] == [0x12340000 | i for i in range(8)]
                    for command in (0, 1, 2, 3, 2, 4, 2, 5):
                        write(base+0x2418, command)
                        assert read(base+0x2428) == 0
                        drained()
                    write(base+0x2418, 0xffffffff)
                    assert [read(base+off) for off in as_config] == [0x12340000 | i for i in range(8)]
                    assert read(base+0x2428) == 0
                    assert read(base+0x38) == 0
                    write(base+0x38, 0xffffffff)
                    assert read(base+0x38) == 0
                    drained()
                    for off in (0x1008, 0x2008):
                        assert read(base+off) == 0
                        for value in (0xffffffff, 0xa5a55a5a, 0):
                            write(base+off, value)
                            assert read(base+off) == value
                            drained()
                    assert read(base+0x34) == read(base+0x304) == 0
                    for value in (0xffffffff, 0xa5a55a5a, 0x1f):
                        write(base+0x304, value)
                        assert read(base+0x304) == value
                        assert read(base+0x34) == 0
                        drained()
                    write(base+0x34, 0x80)  # RO: protected-mode bit cannot be written
                    assert read(base+0x34) == 0
                    configs = (0xf00, 0xf04, 0xf08, 0xf0c)
                    assert [read(base+off) for off in configs] == [0]*4
                    for i, off in enumerate(configs):
                        for value in (0xffffffff, 0xa5a55a5a ^ i, 0):
                            write(base+off, value)
                            assert read(base+off) == value
                            drained()
                        write(base+off, 1 << i)
                    assert [read(base+off) for off in configs] == [1, 2, 4, 8]
                    # Every LO/HI word is independent; completion is synchronous.
                    assert [read(base+off) for off in ready] == [0]*6
                    model = [0]*6
                    for i, off in enumerate(ready):
                        write(base+off, 0x80000000 | (1 << i))
                        model[i] = 0x80000000 | (1 << i)
                        write(base+poweron[i], 0xa5000000 | (0x100 << i))
                        model[i] |= 0xa5000000 | (0x100 << i)
                        assert [read(base+x) for x in ready] == model
                        write(base+poweroff[i], 0x80000000 | (1 << i))
                        model[i] &= ~(0x80000000 | (1 << i))
                        assert [read(base+x) for x in ready] == model
                        assert [read(base+x) for x in trans + active] == [0]*12
                        drained()
                    # Actual update-state order: L2, tiler, shader TRANS/READY LO/HI.
                    pattern = [0x220, 0x224, 0x160, 0x164,
                               0x210, 0x214, 0x150, 0x154,
                               0x200, 0x204, 0x140, 0x144]
                    expected_pattern = [0, 0, model[4], model[5],
                                        0, 0, model[2], model[3],
                                        0, 0, model[0], model[1]]
                    for _ in range(3):
                        assert [read(base+x) for x in pattern] == expected_pattern
                    # Single-L2 driver path: tiler on implies L2 on;
                    # L2 off implies tiler off. Repeated writes are idempotent.
                    for off in ready:
                        write(base+off, 0)
                    for _ in range(2):
                        write(base+0x190, 1)
                        assert [read(base+x) for x in ready] == [0, 0, 1, 0, 1, 0]
                    for _ in range(2):
                        write(base+0x1e0, 1)
                        assert [read(base+x) for x in ready] == [0]*6
                    model = [0]*6
                    drained()
                    # PRESENT remains identity-owned despite READY writes.
                    assert [read(base+x) for x in (0x100, 0x104, 0x110, 0x114,
                                                   0x120, 0x124)] == [1, 0]*3
                    # Exact disable-all prologue from pm_driver.c:1239-1245.
                    prologue = [(0x28, 0), (0x24, 0x10581), (0x1008, 0),
                                (0x1004, 0xffffffff), (0x2008, 0),
                                (0x2004, 0xffffffff)]
                    for off, value in prologue:
                        write(base+off, value)
                    assert read(base+0x1008) == read(base+0x2008) == 0
                    drained()
                    # Power completion must wake the real GPU GIC route.
                    write(0x17301114, 7)
                    write(base+0x180, 1)
                    assert read(base+0x20) == 0x400 and pending() == 0
                    write(base+0x28, 0x400)
                    assert pending() == 4 and read(base+0x2c) == 0x400
                    write(base+0x24, 0x400)
                    drained()
                    write(base+0x180, 1)  # No READY change, no new event.
                    assert read(base+0x20) == 0
                    drained()
                    write(base+0x1c0, 1)
                    assert pending() == 4 and read(base+0x2c) == 0x400
                    write(base+0x24, 0x400)
                    drained()
                    write(base+0x28, 0xffffffff)
                    assert read(base+0x28) == 0xffffffff
                    write(base+0x28, 0)
                    for command in (1, 2):  # pinned SOFT_RESET, HARD_RESET
                        # Reset first, masked: raw bit latches without IRQ.
                        write(base+0x30, command)
                        assert read(base+0x20) == 0x100
                        assert read(base+0x2c) == 0
                        drained()
                        write(base+0x28, 0x100)
                        assert read(base+0x28) == 0x100
                        assert read(base+0x2c) == 0x100 and pending() == 4
                        # Reads and writes of unrelated W1C bits cannot clear.
                        write(base+0x24, 1)
                        assert read(base+0x20) == read(base+0x2c) == 0x100
                        write(base+0x20, 0)  # RAWSTAT writes remain rejected
                        assert read(base+0x20) == 0x100
                        # Mask suppresses output but preserves pending source.
                        write(base+0x28, 0)
                        drained()
                        assert read(base+0x20) == 0x100 and read(base+0x2c) == 0
                        write(base+0x28, 0x100)
                        assert pending() == 4
                        # Handler shape: STATUS read then CLEAR with same val.
                        status = read(base+0x2c)
                        write(base+0x24, status)
                        assert read(base+0x20) == read(base+0x2c) == 0
                        drained()
                        # Trigger while already unmasked asserts synchronously.
                        write(base+0x30, command)
                        assert pending() == 4 and read(base+0x20) == 0x100
                        write(base+0x24, 0xffffffff)
                        drained()
                        write(base+0x28, 0)
                    for command in (0, 3, 4, 5, 6, 7, 8, 9, 0xdeadbeef):
                        write(base+0x30, command)
                        assert read(base+0x20) == 0 and read(base+0x2c) == 0
                        drained()
                    # Reset pending state and mask, not just property words.
                    write(base+0x28, 0x100)
                    write(base+0x30, 1)
                    assert pending() == 4 and read(base+0x20) == 0x100
                    # No accidental second device at the disabled DT node.
                    assert read(0x10200000) == 0
                    write(base+0x1008, 0xffffffff)
                    write(base+0x2008, 0xa5a55a5a)
                    # GPU commands keep storage intact; board reset owns defaults.
                    assert [read(base+off) for off in configs] == [1, 2, 4, 8]
                    assert read(base+0x304) == 0x1f and read(base+0x34) == 0
                    assert [read(base+x) for x in ready] == model
                    assert [read(base+off) for off in js_config] == [0xa5000000 | i for i in range(21)]
                    q.command('system_reset')
                    assert [read(base+off) for off in js_config + js_commands] == [0]*24
                    assert [read(base+off) for off in as_config + [0x2428]] == [0]*9
                    assert [read(base+x) for x in ready + trans + active] == [0]*18
                    assert read(base+0x304) == read(base+0x34) == 0
                    assert [read(base+off) for off in configs] == [0]*4
                    assert [read(base+off) for off in offsets] == expected
                    assert [read(base+off) for off in (0x20, 0x28, 0x2c)] == [0, 0, 0]
                    assert read(base+0x1008) == read(base+0x2008) == 0
                    drained()
                    # Power completion must wake the real GPU GIC route.
                    write(0x17301114, 7)
                    write(base+0x180, 1)
                    assert read(base+0x20) == 0x400 and pending() == 0
                    write(base+0x28, 0x400)
                    assert pending() == 4 and read(base+0x2c) == 0x400
                    write(base+0x24, 0x400)
                    drained()
                    write(base+0x180, 1)  # No READY change, no new event.
                    assert read(base+0x20) == 0
                    drained()
                    write(base+0x1c0, 1)
                    assert pending() == 4 and read(base+0x2c) == 0x400
                    write(base+0x24, 0x400)
                    drained()
                q.command('quit')
                p.wait(timeout=5)
            finally:
                if q:
                    q.close()
                if p.poll() is None:
                    p.kill()
                    p.wait()
        rejections = (a.output / 'rejections.log').read_text()
        assert 'Invalid read' in rejections and 'Invalid write' in rejections
        rejected_reads = {int(off, 16) for off in re.findall(
            r"Invalid read at addr 0x([0-9A-Fa-f]+),.*region 'gen5w.gpu-identity-status-storage'", rejections)}
        assert set(range(0x4000)) - readable <= rejected_reads
        assert "Invalid write at addr 0x0," in rejections
        assert "Invalid write at addr 0x100C, size 4," in rejections
        writes = re.findall(r'gen5w-gpu-reset: write offset=0x([0-9a-f]+) value=0x([0-9a-f]+)', rejections)
        prologue_trace = [(int(off, 16), int(value, 16)) for off, value in writes]
        assert any(prologue_trace[i:i+6] == prologue
                   for i in range(len(prologue_trace)-5))
        assert 'gen5w-gpu-reset: rejected command 0x00000003' in rejections
        dump = root / 'vmstate.json'
        subprocess.run([str(a.qemu), '-M', 'gen5w-tcc803x-v1',
                        '-nodefaults', '-display', 'none', '-serial', 'none',
                        '-dump-vmstate', str(dump)], check=True, capture_output=True)
        state = json.loads(dump.read_text())['gen5w-tcc803x-gpu-identity-status-storage']['Description']
        assert state['version_id'] == 11 and state['minimum_version_id'] == 1
        fields = {f['field']: f for f in state['Fields']}
        assert fields['words']['num'] == 42 and fields['words']['size'] == 4
        assert fields['irq_rawstat']['size'] == fields['irq_mask']['size'] == 4
        for name in ['job_irq_mask', 'job_irq_pending', 'mmu_irq_mask', 'mmu_irq_pending']:
            assert fields[name]['size'] == 4
        assert fields['quirk_config']['num'] == 4 and fields['quirk_config']['size'] == 4
        assert fields['coherency_enable']['size'] == fields['gpu_status']['size'] == 4
        assert fields['as_config']['num'] == 8 and fields['as_applied']['num'] == 6
        assert fields['as_locked']['size'] == 1
        assert fields['js_next']['num'] == 21 and fields['js_next']['size'] == 4
        for name, count in [('js_current', 24), ('js_status', 3), ('as_fault', 3)]:
            assert fields[name]['num'] == count and fields[name]['size'] == 4
        assert fields['as_fault_extra']['num'] == 2 and fields['as_fault_extra']['size'] == 4
        assert fields['as_fault_type']['size'] == 4
        assert fields['js_next_busy']['size'] == 4
        assert fields['job_irq_js_state']['size'] == 4
        assert fields['power_ready']['num'] == 6 and fields['power_ready']['size'] == 4
        assert set(fields) - {'parent_obj'} == {'words', 'irq_rawstat', 'irq_mask',
                                                  'job_irq_mask', 'job_irq_pending',
                                                  'mmu_irq_mask', 'mmu_irq_pending', 'quirk_config',
                                                  'coherency_enable', 'gpu_status', 'power_ready',
                                                  'as_config', 'as_applied', 'as_locked', 'js_next',
                                                  'js_current', 'js_status', 'as_fault',
                                                  'as_fault_extra', 'as_fault_type',
                                                  'js_next_busy', 'job_irq_js_state'}
    result = {'schema_version': 1,
              'qemu_sha256': hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
              'passed': ['GPU_ID exact printed decode 0x70901010',
                         '42 pinned property reads in source order',
                         'exhaustive holes; pinned controls, v5 words and strict v6 power banks',
                         'width/alignment rejection and disabled node isolation',
                         'full-word MASK RW; masked/unmasked SOFT/HARD reset lifecycles',
                         'GPU INTID162 reset delivery; untriggered JOB/MMU sources silent',
                         'handler-shaped STATUS/CLEAR W1C sequence deasserts output',
                         'JOB/MMU MASK RW, W1C private-state unrelated-bit preservation',
                         'exact six-write disable-all prologue; unadvertised AS/slot holes',
                         'RAWSTAT writes and unsupported commands reject',
                         'warm reset restores properties and clears pending source/mask',
                         'four independent full-word quirk config words, RMW, reset and IRQ silence',
                         'COHERENCY_ENABLE full-word RW, GPU_STATUS RO zero, no IRQ/status effects; reset owned',
                         'PWRON OR / PWROFF clear READY synchronously; tiler0 on brings L2_0 on, L2_0 off clears tiler0',
                         'POWER_CHANGED_ALL on READY transitions; mask, W1C, redundant writes and real GPU GIC delivery',
                         'TRANS/ACTIVE zero; repeated L2/tiler/shader update-state read order',
                         'AS0 strict registers, UPDATE snapshot, LOCK/UNLOCK/flush, synchronous idle, invalid command rejection',
                         'VMState v10 additively owns bus/page type and FAULTEXTRA; restored state recomputes IRQ levels',
                         'JOB NEXT promotes after terminal IRQ acknowledgement and preserves unrelated snapshots',
                         'failed status survives until acknowledgement; done/fail race and GPU-reset queue semantics',
                         'VMState v11 additively owns NEXT busy and JS_STATE snapshot; post-load masks state and recomputes IRQs',
                         'VMState v7 owns AS0; v1-v6 pre-load zero defaults; GPU-reset retention'],
              'migration': 'schema verified; full-board transfer not claimed (existing SDHCI limitation)'}
    (a.output / 'result.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
