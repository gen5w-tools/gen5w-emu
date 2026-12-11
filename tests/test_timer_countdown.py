"""Compile actual device callbacks against a deterministic virtual-clock shim."""
from pathlib import Path
import subprocess
import tempfile

source = Path('runtime/qemu/hw/arm/gen5w-timer-channels.c').read_text()
callbacks = source[source.index('static const uint16_t timer_dividers'):source.index('#define TIMER_OPS')]
harness = r'''
#include <stdint.h>
#include <stdbool.h>
#include <assert.h>
typedef uint64_t hwaddr;
typedef bool *qemu_irq;
static void qemu_set_irq(qemu_irq line, bool level) { *line = level; }
typedef struct { bool pending; int64_t deadline; } QEMUTimer;
static int64_t now;
#define QEMU_CLOCK_VIRTUAL 0
#define NANOSECONDS_PER_SECOND 1000000000ULL
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define MIN(a, b) ((a) < (b) ? (a) : (b))
static int64_t qemu_clock_get_ns(int c) { return now; }
static void timer_del(QEMUTimer *t) { t->pending = false; }
static void timer_mod(QEMUTimer *t, int64_t d) { t->pending=true; t->deadline=d; }
static bool timer_pending(QEMUTimer *t) { return t->pending; }
static int64_t timer_expire_time_ns(QEMUTimer *t) { return t->deadline; }
static uint64_t muldiv64(uint64_t a, uint64_t b, uint64_t c) {
 return (uint64_t)(((__uint128_t)a * b) / c);
}
typedef struct Gen5WTimerChannels Gen5WTimerChannels;
struct Gen5WTimerChannels {
 uint32_t channels[24], tireq, watchdog[3];
 QEMUTimer *expiry[6];
 QEMUTimer *watchdog_expiry;
 qemu_irq irq[6];
 qemu_irq watchdog_irq;
 struct { Gen5WTimerChannels *owner; unsigned id; } context[6];
};
'''
main = r'''
int main(void) {
 Gen5WTimerChannels s = {0}; QEMUTimer timers[7] = {0};
 bool lines[7] = {0};
 for (unsigned i=0;i<6;i++) {
     s.expiry[i]=&timers[i]; s.context[i].owner=&s; s.context[i].id=i;
     s.irq[i] = &lines[i];
 }
 s.watchdog_expiry=&timers[6]; s.watchdog_irq=&lines[6];
 channels_write(&s,0x40,0x42,4);
 channels_write(&s,0x44,0,4); channels_write(&s,0x48,375,4);
 assert(!timers[4].pending);
 channels_write(&s,0x40,0x43,4);
 assert(timers[4].pending && timers[4].deadline==1000000);
 now=999999; assert(tireq_read(&s,0,4)==0);
 now=1000000; timers[4].pending=false; expire(&s.context[4]);
 assert(tireq_read(&s,0,4)==0x1010);
 assert(!timers[4].pending && !lines[4]);
 assert(channels_read(&s,0x48,4)==375);
 tireq_write(&s,0,0x1010,4); assert(s.tireq==0);
 now=1100000; channels_write(&s,0x48,120,4);
 assert(timers[4].deadline==1420000);
 channels_write(&s,0x40,0x42,4); assert(!timers[4].pending);
 channels_write(&s,0x18,6000,4);
 channels_write(&s,0x10,9,4);
 assert(timers[1].pending && timers[1].deadline==2100000);
 now=2100000; timers[1].pending=false; expire(&s.context[1]);
 assert(tireq_read(&s,0,4)==0x0202 && lines[1]);
 assert(timers[1].pending && timers[1].deadline==3100000);
 tireq_write(&s,0,0x0202,4); assert(!s.tireq && !lines[1]);
 now=3100000; timers[1].pending=false; expire(&s.context[1]);
 assert(lines[1]);
 channels_write(&s,0x10,0,4);
 assert(!timers[1].pending && !lines[1]);

 /* AP watchdog: channel 6, 12 MHz, TIREQ 6/14 and a separate IRQ. */
 now=4000000;
 watchdog_write(&s,4,0,4);
 assert(s.watchdog[2]==0xffff && !timers[6].pending);
 watchdog_write(&s,8,120,4);
 watchdog_write(&s,0,9,4); /* divide by 2, EN|IEN */
 assert(timers[6].pending && timers[6].deadline==4020000);
 now=4010000;
 assert(watchdog_read(&s,8,4)==60);
 watchdog_write(&s,4,1,4); /* Nonzero clear writes do not kick. */
 assert(s.watchdog[2]==60 && timers[6].deadline==4020000);
 watchdog_write(&s,4,0,4);
 assert(s.watchdog[2]==0xffff && timers[6].deadline==4010000+10922500);
 watchdog_write(&s,8,120,4);
 assert(timers[6].deadline==4030000);
 now=4030000; timers[6].pending=false; watchdog_expire(&s);
 assert(s.watchdog[2]==0 && (s.tireq&0x4040)==0x4040 && lines[6]);
 tireq_write(&s,0,0x4040,4);
 assert(!(s.tireq&0x4040) && !lines[6]);
 watchdog_write(&s,0,0,4);
 assert(!timers[6].pending && !lines[6]);
 watchdog_write(&s,0,9,4); /* A zero count does not arm by itself. */
 assert(s.watchdog[2]==0 && !timers[6].pending);
 watchdog_write(&s,4,0,4);
 assert(s.watchdog[2]==0xffff && timers[6].pending);
 watchdog_write(&s,0,0x49,4); /* Selector 4: divide by 32. */
 assert(timers[6].deadline==4030000+174760000);
 watchdog_write(&s,0,0x70,4); /* Invalid selector and disabled: stopped. */
 assert(!timers[6].pending && !lines[6]);
 return 0;
}
'''
with tempfile.TemporaryDirectory() as tmp:
    c = Path(tmp)/'check.c'
    c.write_text(harness+callbacks+main)
    exe = Path(tmp)/'check'
    subprocess.run(['cc','-std=gnu11',str(c),'-o',str(exe)],check=True)
    subprocess.run([str(exe)],check=True,timeout=5)
print('PASS: timer dividers, periodic IRQ/W1C, watchdog countdown/kick/INTID path, disable')
