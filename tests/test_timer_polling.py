"""Compile production timer callbacks against a deterministic clock/IRQ shim.

CC may select a GCC- or Clang-compatible compiler.
"""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TIMER = ROOT / 'runtime/qemu/hw/arm/gen5w-timer.c'

PREAMBLE = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <inttypes.h>
#include <stdio.h>
#include <string.h>

/* First virtual nanosecond with MCNT == 500000 at 24 MHz / 32768. */
#define R5_WAIT_MCNT 500000
#define R5_WAIT_NS 682666666667LL

typedef uint64_t hwaddr;
typedef int SysBusDevice, MemoryRegion, MemTxAttrs, MemTxResult;
typedef struct Gen5WTimer DeviceState;
typedef bool *qemu_irq;
typedef struct { bool pending; int64_t deadline; } QEMUTimer;
typedef struct { QEMUTimer *wfxt_timer; } ARMCPU;
typedef unsigned QemuSeqLock;
#define CPU(cpu) (cpu)
#define CPU_INTERRUPT_EXITTB 1
#define SCALE_MS 1000000
#define SCALE_US 1000
#define MAX(a,b) ((a) > (b) ? (a) : (b))
static void cpu_interrupt(ARMCPU *cpu, int irq) { (void)cpu; (void)irq; }
#define GEN5W_TIMER(s) ((struct Gen5WTimer *)(s))
#define QEMU_CLOCK_VIRTUAL 0
#define NANOSECONDS_PER_SECOND 1000000000LL
#define MIN(a,b) ((a) < (b) ? (a) : (b))
#define MEMTX_OK 0
#define MEMTX_ERROR 1
#define LOG_UNIMP 0
#define LOG_GUEST_ERROR 0
#define HWADDR_PRIx PRIx64
#define qemu_log_mask(...) ((void)0)
#define qatomic_read(p) __atomic_load_n((p), __ATOMIC_RELAXED)
#define qatomic_set(p,v) __atomic_store_n((p), (v), __ATOMIC_RELAXED)
static int64_t now;
static bool retry;
static unsigned wakeups;
static int64_t qemu_clock_get_ns(int clock) { return now; }
static uint64_t muldiv64(uint64_t a, uint32_t b, uint32_t c) {
    return (__int128_t)a * b / c;
}
static void qemu_set_irq(qemu_irq line, bool level) {
    if (level && !*line) { wakeups++; }
    *line = level;
}
static void seqlock_write_begin(QemuSeqLock *s) { ++*s; }
static void seqlock_write_end(QemuSeqLock *s) { ++*s; }
static unsigned seqlock_read_begin(QemuSeqLock *s) {
    return __atomic_load_n(s, __ATOMIC_ACQUIRE);
}
static bool seqlock_read_retry(QemuSeqLock *s, unsigned seq) {
    return retry || (seq & 1) || seq != __atomic_load_n(s, __ATOMIC_ACQUIRE);
}
static void timer_del(QEMUTimer *t) { t->pending = false; }
static void timer_mod(QEMUTimer *t, int64_t deadline) {
    t->pending = true; t->deadline = deadline;
}
static bool timer_pending(QEMUTimer *t) { return t->pending; }
static uint64_t timer_expire_time_ns(QEMUTimer *t) {
    return t->pending ? (uint64_t)t->deadline : UINT64_MAX;
}
static bool timer_expired(QEMUTimer *t, int64_t time) { return time >= t->deadline; }
static uint32_t gen5w_r5_ccu_source_rate(DeviceState *ccu, unsigned source) {
    return 24000000;
}
'''

CHECK = r'''
static void check(void) {
    QEMUTimer events[3] = {0};
    bool irq = false;
    Gen5WTimer s = {.irq = &irq, .event = {&events[0], &events[1]},
                   .periodic_event = &events[2]};
    gen5w_timer_reset(&s);
    uint32_t value;
    assert(!timer_try_read_u32(&s, 8, &value));
    retry = true;
    assert(!timer_try_read_u32(&s, 20, &value));
    retry = false;
    now = 0; gen5w_timer_reset(&s);
    assert(clock_write(&s, 0, 0x65000017, 4, 0) == MEMTX_OK);
    timer_write(&s, 8, 10, 4, 0); timer_write(&s, 12, 100, 4, 0);
    timer_write(&s, 24, 1 << 16, 4, 0);
    timer_write(&s, 0, 1 << 24, 4, 0);
    assert(events[0].deadline == 10000);
    now = 9999;
    assert(timer_try_read_u32(&s, 20, &value) && value == 9 && !irq);
    assert(timer_try_read_u32(&s, 24, &value) && !(value & 0x300));
    now = 10000;
    assert(!timer_try_read_u32(&s, 20, &value) && !irq);
    uint64_t slow;
    timer_read(&s, 24, &slow, 4, 0);
    assert((slow & 0x100) && irq && wakeups == 1);
    timer_write(&s, 24, 0x10100, 4, 0);
    assert(!irq);
    /* Reprogram the next match; the old deadline must not wake the CPU. */
    timer_write(&s, 8, 30, 4, 0);
    timer_write(&s, 8, 40, 4, 0);
    now = 30000;
    assert(timer_try_read_u32(&s, 20, &value) && value == 30 && !irq);
    now = 40000; timer_read(&s, 24, &slow, 4, 0);
    assert(irq && wakeups == 2);
    timer_write(&s, 24, 0x10100, 4, 0);
    timer_write(&s, 8, 50, 4, 0);
    timer_write(&s, 0, 0, 4, 0);
    now = 60000; timer_read(&s, 20, &slow, 4, 0);
    assert(slow == 40 && !irq && !events[0].pending);
    /* Periodic latch, W1C rearm, reset cancellation, restored snapshot. */
    now = 0; gen5w_timer_reset(&s);
    clock_write(&s, 0, 0x65000017, 4, 0);
    timer_write(&s, 24, 1 << 19, 4, 0);
    timer_write(&s, 0, (1 << 24) | 10, 4, 0);
    now = 10000; timer_read(&s, 24, &slow, 4, 0);
    assert(irq && (slow >> 31) && !events[2].pending);
    timer_write(&s, 24, 0x80000000, 4, 0);
    assert(!irq && events[2].deadline == 20000);
    reset_write(&s, 0, 0, 4, 0);
    now = 20000; timer_read(&s, 24, &slow, 4, 0);
    assert(!irq && !events[2].pending && slow == 0);
    s.count = 123; s.epoch = now;
    timer_post_load(&s, 2);
    assert(timer_try_read_u32(&s, 20, &value) && value == 123);
    /* Fractional ticks cannot assert a compare IRQ one nanosecond early. */
    now = 0; gen5w_timer_reset(&s);
    clock_write(&s, 0, 0x65000000, 4, 0);
    timer_write(&s, 8, 1, 4, 0);
    timer_write(&s, 24, 1 << 16, 4, 0);
    timer_write(&s, 0, 1 << 24, 4, 0);
    assert(events[0].deadline == 42);
    now = 41;
    assert(timer_try_read_u32(&s, 20, &value) && value == 0 && !irq);
    now = 42; timer_read(&s, 24, &slow, 4, 0);
    assert(irq && (slow & 0x100));
    /* MICOM's load+1 divider and a rate change preserve accumulated ticks. */
    now = 0; s.micom = true; gen5w_timer_reset(&s);
    timer_write(&s, 0, (1 << 24) | 0x7fff, 4, 0);
    now = 1365334;
    timer_read(&s, 20, &slow, 4, 0);
    assert(slow == 1);
    clock_write(&s, 0, 0x65000017, 4, 0);
    now += 1000;
    assert(timer_try_read_u32(&s, 16, &value) && value == 1);
    assert(timer_try_read_u32(&s, 20, &value) && value == 1);
}
static int64_t ticks_ns(uint64_t ticks, uint32_t rate) {
    return ticks / rate * NANOSECONDS_PER_SECOND +
           ((ticks % rate) * NANOSECONDS_PER_SECOND + rate - 1) / rate;
}
static void expect_counts(Gen5WTimer *s, uint32_t main, uint32_t prescale) {
    uint64_t value;
    uint32_t fast;
    timer_read(s, 20, &value, 4, 0);
    assert(value == main);
    assert(timer_try_read_u32(s, 20, &fast) && fast == main);
    timer_read(s, 16, &value, 4, 0);
    assert(value == prescale);
    assert(timer_try_read_u32(s, 16, &fast) && fast == prescale);
}
static void check_width(void) {
    QEMUTimer events[3] = {0};
    bool irq = false;
    Gen5WTimer s = {.irq = &irq, .event = {&events[0], &events[1]},
                   .periodic_event = &events[2], .micom = true};
    now = 0; gen5w_timer_reset(&s);
    timer_write(&s, 0, (1 << 24) | 32767, 4, 0);
    now = ticks_ns((1ULL << 32) - 1, 24000000);
    expect_counts(&s, 131071, 32767);
    now = ticks_ns(1ULL << 32, 24000000);
    expect_counts(&s, 131072, 0);
    now = ticks_ns((1ULL << 32) + 1, 24000000);
    expect_counts(&s, 131072, 1);
    /* The guest's unsigned wait continues before this edge and exits at it. */
    now = R5_WAIT_NS - 1;
    expect_counts(&s, R5_WAIT_MCNT - 1, 32767);
    now++;
    expect_counts(&s, R5_WAIT_MCNT, 0);
    /* Disable and rate changes must retain both words, not just raw low32. */
    timer_write(&s, 0, 32767, 4, 0);
    now += NANOSECONDS_PER_SECOND;
    expect_counts(&s, 500000, 0);
    timer_write(&s, 0, (1 << 24) | 32767, 4, 0);
    now += ticks_ns(32768, 24000000);
    expect_counts(&s, 500001, 0);
    now += ticks_ns(5, 24000000);
    clock_write(&s, 0, 0x65000017, 4, 0);
    now += 1000;
    expect_counts(&s, 500001, 6);
    uint64_t raw = 500001ULL * 32768 + 6;
    timer_write(&s, 0, (1 << 24) | 2, 4, 0);
    expect_counts(&s, (uint32_t)(raw / 3), raw % 3);
    /* Preserve the existing undivided AP compare-mode contract. */
    s.micom = false;
    timer_write(&s, 0, 1 << 24, 4, 0);
    expect_counts(&s, (uint32_t)raw, 0);
    timer_write(&s, 4, UINT32_MAX, 4, 0);
    now += 2000;
    expect_counts(&s, 1, 0);
    /* A true main-counter wrap must not reset the non-power-of-two phase. */
    s.micom = true; gen5w_timer_reset(&s);
    timer_write(&s, 0, (1 << 24) | 2, 4, 0);
    int64_t origin = now;
    now = origin + ticks_ns((3ULL << 32) - 1, 24000000);
    expect_counts(&s, UINT32_MAX, 2);
    now = origin + ticks_ns(3ULL << 32, 24000000);
    expect_counts(&s, 0, 0);
    now = origin + ticks_ns((3ULL << 32) + 1, 24000000);
    expect_counts(&s, 0, 1);
    clock_write(&s, 0, 0x65000017, 4, 0);
    now += 1000;
    expect_counts(&s, 0, 2);
    now += 1000;
    expect_counts(&s, 1, 0);
    /* The model treats TC32LDV as loading MCNT with a fresh prescaler phase. */
    timer_write(&s, 4, 0x89abcdef, 4, 0);
    expect_counts(&s, 0x89abcdef, 0);
    uint64_t load;
    timer_read(&s, 4, &load, 4, 0);
    assert(load == 0x89abcdef);
    now += 2000;
    expect_counts(&s, 0x89abcdef, 2);
    now += 1000;
    expect_counts(&s, 0x89abcdf0, 0);
    gen5w_timer_reset(&s);
    expect_counts(&s, 0, 0);
    assert(s.count_hi == 0);
    /* Restoring v3 retains high ticks; v2 must discard stale target high bits. */
    timer_write(&s, 4, 500000, 4, 0);
    assert(s.count_hi != 0);
    s.read_count = 0;
    timer_post_load(&s, 3);
    expect_counts(&s, 500000, 0);
    s.count = 1234;
    timer_post_load(&s, 2);
    assert(s.count_hi == 0);
    expect_counts(&s, 0, 1234);
    /* A migrated running snapshot preserves elapsed time and fractional phase. */
    timer_write(&s, 0, (1 << 24) | 32767, 4, 0);
    timer_write(&s, 4, 500000, 4, 0);
    now += ticks_ns(32768 + 7, 24000000);
    timer_post_load(&s, 3);
    expect_counts(&s, 500001, 7);
    reset_write(&s, 0, 0, 4, 0);
    expect_counts(&s, 0, 0);
    assert(s.count_hi == 0 && !irq);
    s.micom = false; gen5w_timer_reset(&s);
    clock_write(&s, 0, 0x65000000, 4, 0);
    timer_write(&s, 0, 3, 4, 0);
    timer_write(&s, 4, 500000, 4, 0);
    expect_counts(&s, 500000, 0);
    timer_write(&s, 0, (1 << 24) | 3, 4, 0);
    now += ticks_ns(4, 24000000);
    expect_counts(&s, 500001, 1);
    /* IRQ rearm uses the real prescaler phase after raw ticks exceed 32 bits. */
    now = 0; s.micom = true; gen5w_timer_reset(&s);
    timer_write(&s, 0, (1 << 24) | 2, 4, 0);
    now = ticks_ns((1ULL << 32) + 7, 24000000);
    expect_counts(&s, 1431655767, 2);
    timer_write(&s, 24, 0x80080000, 4, 0);
    assert(!irq && events[2].deadline == now + 42);
    now = events[2].deadline - 1;
    uint32_t fast;
    assert(timer_try_read_u32(&s, 24, &fast) && !(fast >> 31) && !irq);
    now++;
    assert(!timer_try_read_u32(&s, 24, &fast));
    uint64_t status;
    timer_read(&s, 24, &status, 4, 0);
    assert(irq && (status >> 31));
    expect_counts(&s, 1431655768, 0);
    reset_write(&s, 0, 0, 4, 0);
    assert(!irq && !events[2].pending);
}
int main(void) { check(); check_width(); return 0; }
'''


PROBE = r'''
int main(void) {
    QEMUTimer events[3] = {0};
    bool irq = false;
    Gen5WTimer s = {.irq = &irq, .event = {&events[0], &events[1]},
                   .periodic_event = &events[2], .micom = true};
    now = 0; gen5w_timer_reset(&s);
    timer_write(&s, 0, (1 << 24) | 32767, 4, 0);
    for (now = R5_WAIT_NS - 1; now <= R5_WAIT_NS; now++) {
        uint64_t slow;
        uint32_t fast;
        assert(timer_read(&s, 20, &slow, 4, 0) == MEMTX_OK);
        assert(timer_try_read_u32(&s, 20, &fast));
        printf("virtual_ns=%" PRId64 " MCNT_slow=%" PRIu64 " MCNT_fast=%" PRIu32
               " target=%d\n", now, slow, fast, R5_WAIT_MCNT);
    }
    gen5w_timer_reset(&s);
    timer_write(&s, 4, 500000, 4, 0);
    uint64_t loaded;
    timer_read(&s, 20, &loaded, 4, 0);
    printf("modeled_disabled_LOAD_500000_MCNT=%" PRIu64 "\n", loaded);
    return 0;
}
'''


def run(source=TIMER, probe=False):
    source = Path(source).read_text()
    state = source[source.index('struct Gen5WTimer {'):source.index('#define REG_OPS')]
    restore = source[source.index('static void gen5w_timer_reset'):source.index('static const VMStateDescription')]
    compiler = os.environ.get('CC') or shutil.which('cc') or shutil.which('clang')
    if not compiler:
        raise RuntimeError('Set CC to a GCC- or Clang-compatible C compiler')
    with tempfile.TemporaryDirectory(prefix='gen5w-timer-') as directory:
        root = Path(directory)
        c = root / 'timer.c'
        exe = root / ('timer.exe' if os.name == 'nt' else 'timer')
        c.write_text(PREAMBLE + '\ntypedef struct Gen5WTimer Gen5WTimer;\n' + state + restore +
                     (PROBE if probe else CHECK))
        flags = ['-std=gnu11', '-O2', '-UNDEBUG', '-fwrapv', '-fno-strict-aliasing']
        if os.name == 'nt':
            flags += ['-ftrivial-auto-var-init=zero', '-fzero-call-used-regs=used-gpr', '-msse2']
        subprocess.run([compiler, *flags, str(c), '-o', str(exe)], check=True, timeout=30)
        result = subprocess.run([str(exe)], check=True, capture_output=True,
                                text=True, timeout=10)
        return result.stdout


class TimerPollingTests(unittest.TestCase):
    def test_counter_deadlines_irq_and_cancellation(self):
        run()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compare', type=Path, help='compare MCNT reads with an older timer.c')
    args = parser.parse_args()
    if args.compare:
        for label, path in [('baseline', args.compare), ('current', TIMER)]:
            print(label + ':')
            print(run(path, probe=True), end='')
    else:
        unittest.main(argv=[__file__])
