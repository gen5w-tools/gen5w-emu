/* SPDX-License-Identifier: GPL-2.0-or-later */
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "gen5w-clock.h"
static uint32_t call(Gen5WClock *s, unsigned op, unsigned id, unsigned en, unsigned hz)
{
    uint32_t result = 0xdeadbeef;
    assert(gen5w_clock_call(s, 0x82000003 + op, id, en, hz, &result));
    return result;
}
static void rejected(Gen5WClock *s, unsigned fn, unsigned id, unsigned en, unsigned hz)
{
    Gen5WClock before = *s;
    uint32_t result = 123;
    assert(!gen5w_clock_call(s, fn, id, en, hz, &result));
    assert(!memcmp(s, &before, sizeof(*s)) && result == 123);
}
int main(void)
{
    Gen5WClock s;
    uint32_t rate;
    gen5w_clock_reset(&s);
    /* Success-only captured mobis_kk_v0.1.26 SIP_CLK_INIT version reply.
     * The helper owns exactly three results and rejects every other FID. */
    {
        uint32_t reply[4] = {0x11111111, 0x22222222, 0x33333333, 0x44444444};
        uint32_t before[4];
        assert(gen5w_clock_init_reply_old_monitor(0x82000000, reply));
        assert(reply[0] == 0 && reply[1] == 1 && reply[2] == 26);
        assert(reply[3] == 0x44444444);
        memcpy(before, reply, sizeof(before));
        assert(!gen5w_clock_init_reply_old_monitor(0xc2000000, reply));
        assert(!gen5w_clock_init_reply_old_monitor(0x82000001, reply));
        assert(!memcmp(reply, before, sizeof(reply)));
    }
    assert(call(&s, 1, 0, 0, 0) == 1450000000);
    assert(call(&s, 1, 1, 0, 0) == 0);
    assert(call(&s, 6, 1, 0, 0) == 12000000);
    assert(gen5w_clock_output(&s, true, 1) == 12000000);
    /* All ten IDs; GET preserves programmed rate across power transitions. */
    rate = call(&s, 1, 7, 0, 0);
    assert(rate == 200000000 && call(&s, 4, 7, 0, 0) == 1);
    call(&s, 3, 7, 0, 0);
    assert(!s.bus[7].powered && s.bus[7].reset && !s.bus[7].gate);
    assert(!gen5w_clock_output(&s, false, 7));
    assert(call(&s, 1, 7, 0, 0) == rate && call(&s, 4, 7, 0, 0) == 0);
    call(&s, 2, 7, 0, 0);
    assert(s.bus[7].powered && !s.bus[7].reset);
    call(&s, 0, 7, 1, 24000000);
    assert(call(&s, 1, 7, 0, 0) <= 24000000 && call(&s, 1, 7, 0, 0) > 23000000);
    call(&s, 0, 7, 2, 200000000);
    assert(call(&s, 4, 7, 0, 0) == 1);
    call(&s, 5, 1, 1, 6000000);
    assert(call(&s, 6, 1, 0, 0) == 6000000);
    call(&s, 8, 1, 0, 0);
    assert(call(&s, 9, 1, 0, 0) == 0 && !gen5w_clock_output(&s, true, 1));
    call(&s, 7, 1, 0, 0);
    assert(call(&s, 9, 1, 0, 0) == 1 && gen5w_clock_output(&s, true, 1) == 6000000);
    /* Real source/PLL lock dependency, not cached canned rate. */
    call(&s, 0, 0, 1, 1200000000);
    assert(call(&s, 1, 0, 0, 0) == 1200000000);
    s.pll[7].locked = false;
    assert(call(&s, 1, 0, 0, 0) == 0);
    call(&s, 5, 41, 1, 52000000);
    assert(call(&s, 6, 41, 0, 0) <= 52000000);
    call(&s, 5, 45, 1, 11289600);
    rate = call(&s, 6, 45, 0, 0);
    assert(rate >= 11289500 && rate <= 11289700);
    /* Measured sibling state: live PLL dependency, gate and exact mux/divisor. */
    assert(s.bus[3].source == 0 && s.bus[3].divisor == 10);
    assert(s.bus[4].source == 4 && s.bus[4].divisor == 2);
    assert(call(&s, 1, 3, 0, 0) == 100000000);
    assert(call(&s, 1, 4, 0, 0) == 700000000);
    assert(call(&s, 4, 3, 0, 0) == 1 && call(&s, 4, 4, 0, 0) == 1);
    assert(gen5w_clock_output(&s, false, 3) == 100000000);
    assert(gen5w_clock_output(&s, false, 4) == 700000000);
    s.pll[0].m /= 2;
    assert(call(&s, 1, 3, 0, 0) == 50000000);
    s.pll[4].locked = false;
    assert(call(&s, 1, 4, 0, 0) == 0);
    rejected(&s, 0x82000003, 3, 1, 100000000);
    rejected(&s, 0x82000003, 4, 1, 700000000);
    rejected(&s, 0x82000006, 3, 0, 0);
    rejected(&s, 0x82000006, 4, 0, 0);
    /* MEM_PHY queries ignore unknown/stale node, enable and PLL state.
     * All mutations remain atomic rejections. */
    {
        Gen5WClock before = s;
        assert(call(&s, 1, 16, 0xffffffff, 0xffffffff) == 3200000000U);
        assert(call(&s, 4, 16, 0xffffffff, 0xffffffff) == 1);
        assert(!memcmp(&s, &before, sizeof(s)));
        s.bus[16] = s.bus[3];
        s.bus[16].gate = false;
        s.bus[16].powered = false;
        s.bus[16].reset = true;
        before = s;
        assert(call(&s, 1, 16, 0, 0) == 3200000000U);
        assert(call(&s, 4, 16, 0, 0) == 1);
        assert(!memcmp(&s, &before, sizeof(s)));
        rejected(&s, 0x82000003, 16, 1, 3200000000U);
        rejected(&s, 0x82000005, 16, 0, 0);
        rejected(&s, 0x82000006, 16, 0, 0);
    }
    /* Reserved bus GET is a constant, side-effect-free zero even if stale
     * internal fields exist. Other operations/holes never inherit success. */
    {
        Gen5WClock before;
        unsigned fn;
        s.bus[14] = s.bus[3];
        before = s;
        assert(call(&s, 1, 14, 0xffffffff, 0xffffffff) == 0);
        assert(!memcmp(&s, &before, sizeof(s)));
        for (fn = 0x82000003; fn <= 0x82000007; fn++) {
            if (fn != 0x82000004) rejected(&s, fn, 14, 1, 12000000);
        }
        for (fn = 0x82000008; fn <= 0x8200000c; fn++) {
            if (fn == 0x82000009 || fn == 0x8200000c) {
                assert(gen5w_clock_call(&s, fn, 3, 1, 12000000, &rate));
                assert(rate == 0);
            } else {
                rejected(&s, fn, 3, 1, 12000000);
            }
        }
        rejected(&s, 0x82000004, 17, 0, 0);
        rejected(&s, 0x82000004, 0xffffffff, 0, 0);
        assert(!gen5w_clock_output(&s, false, 14));
    }
    /* Measured provider holes permit queries, not inferred mutations. */
    rejected(&s, 0x82000008, 30, 1, 12000000);
    rejected(&s, 0x8200000a, 31, 0, 0);
    rejected(&s, 0x8200000b, 75, 0, 0);
    rejected(&s, 0x82000009, 114, 0, 0);
    rejected(&s, 0x82000008, 3, 1, 12000000);
    rejected(&s, 0x82000003, 0, 1, 1); /* impossible PLL */
    rejected(&s, 0x82000003, 7, 3, 12000000);
    rejected(&s, 0x82000008, 1, 1, 0);
    rejected(&s, 0x82000006, 0, 0, 0); /* no fake CPU halt */
    rejected(&s, 0x82000010, 0, 0, 0);
    gen5w_clock_reset(&s);
    assert(call(&s, 1, 0, 0, 0) == 1450000000);
    assert(call(&s, 6, 1, 0, 0) == 12000000);
    assert(call(&s, 1, 3, 0, 0) == 100000000);
    assert(call(&s, 1, 4, 0, 0) == 700000000);
    assert(call(&s, 1, 14, 0, 0) == 0);
    assert(call(&s, 4, 16, 0, 0) == 1);
    assert(call(&s, 1, 16, 0, 0) == 3200000000U);
    assert(s.pll[2].p == 1 && s.pll[2].m == 99 && s.pll[2].s == 1);
    assert(call(&s, 1, 2, 0, 0) == 396000000);
    assert(call(&s, 1, 11, 0, 0) == 297000000);
    assert(call(&s, 1, 6, 0, 0) == 250000000);
    assert(call(&s, 1, 7, 0, 0) == 200000000);
    assert(call(&s, 1, 9, 0, 0) == 396000000);
    puts("clock tree: all ten service IDs, PMS, divider, DCO, gates, PMU/reset, rejection atomicity and reset passed");
}
