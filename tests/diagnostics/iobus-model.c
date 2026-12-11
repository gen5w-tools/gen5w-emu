/* Owned portable checks against monitor-decoded IOBUS semantics. */
#include <assert.h>
#include <string.h>
#include "gen5w-clock.h"
static unsigned writes, kind[4], bank_seen[4];
static uint32_t pwdn_seen[4], reset_seen[4];
void gen5w_iobus_observe(Gen5WIOBus *io, bool reset, unsigned bank)
{
    assert(writes < 4);
    kind[writes] = reset;
    bank_seen[writes] = bank;
    pwdn_seen[writes] = io->pwdn[bank];
    reset_seen[writes++] = io->reset[bank];
}
static uint64_t call(Gen5WClock *s, unsigned cpu, unsigned fn, unsigned id, uint64_t a2)
{
    uint64_t result = 123;
    writes = 0;
    assert(gen5w_clock_smc(s, cpu, fn, id, a2, 0, &result));
    return result;
}
int main(void)
{
    Gen5WClock s, before, fresh;
    uint64_t result;
    unsigned ids[] = {0,31,32,63,64,80,81,95,96,127,128,159};
    unsigned i;
    gen5w_clock_reset(&fresh);
    assert(fresh.bus[11].gate); /* measured-post-boot-derived parent */
    for (i = 0; i < sizeof(ids)/sizeof(ids[0]); i++) {
        unsigned id = ids[i], b = id/32;
        uint32_t mask = 1U << (id%32);
        s = fresh;
        assert(call(&s, 0, 0x82000011, id, 0) == 0); /* fresh context */
        assert(writes == 2 && kind[0] == 0 && kind[1] == 1);
        assert(bank_seen[0] == b && bank_seen[1] == b);
        assert(pwdn_seen[0] == mask && reset_seen[0] == 0);
        assert(pwdn_seen[1] == mask && reset_seen[1] == mask);
        assert(call(&s, 0, 0x82000013, id, 0) == 0 && writes == 0);
        assert(call(&s, 1, 0x82000013, id+160, 0) == UINT64_MAX);
        assert(call(&s, 0, 0x82000012, id, 0) == 0);
        assert(writes == 2 && kind[0] == 1 && kind[1] == 0);
        assert(pwdn_seen[0] == mask && reset_seen[0] == 0);
        assert(pwdn_seen[1] == 0 && reset_seen[1] == 0);
        assert(call(&s, 0, 0x82000013, id, 0) == 1);
        assert(call(&s, 0, 0x82000011, id, 0) == 1); /* stale query */
        assert(call(&s, 0, 0x82000014, id, 1) == 1);
        assert(writes == 1 && s.iobus.reset[b] == 0 && s.iobus.pwdn[b] == mask);
        for (unsigned a = 0; a < 4; a++) {
            unsigned arg = (unsigned[]){0,2,0x100,0xffffffff}[a];
            assert(call(&s, 0, 0x82000014, id, arg) == 1);
            assert(writes == 1 && s.iobus.reset[b] == mask);
        }
        assert(call(&s, 0, 0x82000014, id, 0x100000001ULL) == 1);
        assert(s.iobus.reset[b] == mask); /* full x6 is not exactly one */
        /* Existing GET is unsigned and sets ONLY the caller's saved slot. */
        assert(call(&s, 0, 0x82000004, 16, 0) == 3200000000ULL);
        assert(call(&s, 0, 0x82000014, id, 1) == 3200000000ULL);
        assert(s.iobus.context_x0[1] == UINT64_MAX && s.iobus.context_x0[2] == 0);
        before = s;
        for (unsigned fn = 0x82000000; fn <= 0x8200003f; fn++) {
            if (fn >= 0x82000003 && fn <= 0x8200000c) continue;
            if (fn >= 0x82000011 && fn <= 0x82000014) continue;
            result = 123;
            assert(!gen5w_clock_smc(&s, 0, fn, id, 1, 0, &result));
            assert(result == 123 && !memcmp(&s, &before, sizeof(s)));
        }
    }
    s = fresh;
    /* Positive boundary errors write IS context, mutations preserve all words. */
    for (i = 0; i < 3; i++) {
        unsigned id = (unsigned[]){160,161,0x7fffffff}[i];
        assert(call(&s, 0, 0x82000013, id, 0) == UINT64_MAX);
        before = s;
        for (unsigned fn = 0x82000011; fn <= 0x82000014; fn++) {
            assert(call(&s, 0, fn, id, 1) == UINT64_MAX && writes == 0);
            assert(!memcmp(&s, &before, sizeof(s)));
        }
    }
    /* Negative signed remainder followed by masked W shift. */
    for (i = 0; i < 6; i++) {
        unsigned id = (unsigned[]){0xffffffff,0xfffffffe,0xffffffe1,0xffffffe0,0xffffffdf,0x80000000}[i];
        unsigned bit = (unsigned[]){31,30,1,0,31,0}[i];
        s = fresh;
        assert(call(&s, 0, 0x82000011, id, 0) == 0);
        assert(s.iobus.pwdn[0] == (1U << bit) && s.iobus.reset[0] == (1U << bit));
        assert(call(&s, 0, 0x82000013, id, 0) == 0);
        assert(call(&s, 0, 0x82000012, id, 0) == 0);
        assert(call(&s, 0, 0x82000013, id, 0) == 1);
    }
    s = fresh;
    s.iobus.pwdn[2] = s.iobus.reset[2] = 0x12345678;
    s.bus[11].gate = false;
    before = s;
    for (unsigned fn = 0x82000011; fn <= 0x82000014; fn++) {
        if (fn == 0x82000013) continue;
        assert(call(&s, 0, fn, 80, 1) == 0 && writes == 0);
        assert(!memcmp(&s, &before, sizeof(s)));
    }
    assert(call(&s, 0, 0x82000013, 160, 0) == UINT64_MAX-1); /* parent first */
    assert(call(&s, 0, 0x82000013, 0xffffffff, 0) == UINT64_MAX-1);
    assert(call(&s, 0, 0x82000011, 80, 0) == UINT64_MAX-1 && writes == 0);
    assert(!memcmp(s.iobus.pwdn, before.iobus.pwdn, sizeof(s.iobus.pwdn)));
    assert(!memcmp(s.iobus.reset, before.iobus.reset, sizeof(s.iobus.reset)));
    /* Only bit22-equivalent gate matters, not effective rate/reset/power. */
    s.bus[11].gate = true; s.bus[11].powered = false; s.bus[11].reset = true;
    assert(call(&s, 0, 0x82000011, 80, 0) == UINT64_MAX-1 && writes == 2);
    assert(s.iobus.pwdn[2] == (before.iobus.pwdn[2] | (1U << 16)));
    assert(s.iobus.reset[2] == (before.iobus.reset[2] | (1U << 16)));
    gen5w_clock_reset(&s);
    assert(!memcmp(&s.iobus, &fresh.iobus, sizeof(s.iobus)));
    assert(s.bus[11].gate && s.bus[11].powered && !s.bus[11].reset);
    result = 123; before = s;
    assert(!gen5w_clock_smc(&s, 4, 0x82000011, 0, 0, 0, &result));
    assert(result == 123 && !memcmp(&s, &before, sizeof(s)));
    return 0;
}
