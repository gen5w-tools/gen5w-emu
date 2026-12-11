/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Owned behavioral implementation derived from Hyundai OSS and TOPST.
 * Shared PLLs and ordinary bus boot state use measured physical capture
 * from a same-SoC DAUDIO+ sibling unit. */
#ifdef GEN5W_CLOCK_STANDALONE
#include <string.h>
#include <limits.h>
#else
#include "qemu/osdep.h"
#endif
#include "gen5w-clock.h"

static bool bus_valid(unsigned id)
{
    return id < 17 && id != 14;
}
static bool peri_valid(unsigned id)
{
    return id < 114 && id != 3 && id != 4 && id != 7 &&
           !(id >= 20 && id <= 23) && id != 30 && id != 31 &&
           !(id >= 33 && id <= 39) && id != 75 && id != 90 && id != 91 &&
           !(id >= 101 && id <= 103) && id != 106 && id != 107;
}
static uint32_t pll_rate(const Gen5WPLL *p)
{
    return p->enabled && p->locked && p->p ?
        ((uint64_t)24000000 * p->m / p->p) >> p->s : 0;
}
static bool pll_set(Gen5WPLL *pll, uint32_t hz)
{
    uint64_t best = UINT64_MAX;
    Gen5WPLL candidate = {0};
    int s;
    unsigned p;
    /* OSS PMS constraints, integer feedback, descending S/ascending P. */
    for (s = 6; s >= 0; s--) {
        uint64_t vco = (uint64_t)hz << s;
        if (vco < 1600000000 || vco > 3200000000ULL) {
            continue;
        }
        for (p = 2; p <= 6; p++) {
            unsigned m = vco * p / 24000000;
            uint64_t actual, error;
            if (m < 64 || m > 1023) {
                continue;
            }
            actual = ((uint64_t)24000000 * m / p) >> s;
            error = actual > hz ? actual - hz : hz - actual;
            if (error < best) {
                best = error;
                candidate = (Gen5WPLL){p, m, s, true, true};
            }
        }
    }
    if (best == UINT64_MAX) {
        return false;
    }
    *pll = candidate;
    return true;
}
/* Internal sources: 0..9 PLLs, 10 XIN, 11 XTIN, 12..16 PLL0..4
 * divided by LK's explicit output divisor (still an OSS assumption). */
static uint32_t source_rate(const Gen5WClock *s, unsigned source)
{
    static const unsigned div[] = {3, 3, 3, 1, 2};
    if (source < 10) {
        return pll_rate(&s->pll[source]);
    }
    if (source == 10) {
        return 24000000;
    }
    if (source == 11) {
        return 32768;
    }
    if (source < 17) {
        return pll_rate(&s->pll[source - 12]) / div[source - 12];
    }
    /* Video PLL divided outputs: LK requests divisor 2; related OSS
     * exposes adjacent divisor 3 as the second mux input. */
    return source < 21 ? pll_rate(&s->pll[5 + (source - 17) / 2]) /
                        (2 + (source - 17) % 2) : 0;
}
static uint32_t node_rate(const Gen5WClock *s, const Gen5WClockNode *n)
{
    if (!n->known) {
        return 0;
    }
    if (n->measured_hz) {
        return n->measured_hz;
    }
    if (n->fraction) {
        return (uint64_t)source_rate(s, n->source) * n->fraction / (1U << 24);
    }
    return n->divisor ? source_rate(s, n->source) / n->divisor : 0;
}
uint32_t gen5w_clock_output(const Gen5WClock *s, bool peripheral, unsigned id)
{
    const Gen5WClockNode *n;
    if (peripheral ? id >= 114 : !bus_valid(id)) {
        return 0;
    }
    n = peripheral ? &s->peri[id] : &s->bus[id];
    return n->gate && n->powered && !n->reset ? node_rate(s, n) : 0;
}
static bool wide_peri(unsigned id)
{
    return id == 45 || id == 47 || id == 62 || id == 64 || id == 65 ||
           id == 79 || id == 48 || id == 50 || id == 73 || id == 74 ||
           id == 77 || id == 78 || (id >= 81 && id <= 89 && id % 3 != 1) ||
           (id >= 92 && id <= 100);
}
static bool configure(Gen5WClock *s, bool peri, unsigned id, uint32_t hz)
{
    Gen5WClockNode *n = peri ? &s->peri[id] : &s->bus[id];
    uint64_t best = UINT64_MAX;
    unsigned source, maxdiv = peri ? (wide_peri(id) ? 1U << 24 : 4096) : 16;
    Gen5WClockNode candidate = *n;
    candidate.measured_hz = 0;
    if (!hz) {
        return false;
    }
    if (!peri && (id == 0 || id == 8 || id == 10)) {
        unsigned pll = id == 0 ? 7 : id == 8 ? 8 : 9;
        if (!pll_set(&s->pll[pll], hz)) {
            return false;
        }
        n->source = pll;
        n->divisor = 1;
        n->known = true;
        return true;
    }
    /* Memory/other cluster ownership and audio DCO are deliberately not
     * approximated. A future implementation can add their verified rules. */
    if (!peri && (id == 1 || id == 3 || id == 4 || id == 16)) {
        return false;
    }
    if (!peri && hz <= 12000000 && id != 5 && id != 12 && id != 13 && id != 15) {
        n->source = 10;
        n->divisor = 2;
        n->fraction = 0;
        n->known = true;
        return true;
    }
    for (source = 0; source < 21; source++) {
        uint32_t rate = source_rate(s, source);
        bool video = !peri && (id == 5 || id == 12 || id == 13 || id == 15);
        if (!rate || (video ? (source != 5 && source != 6 && source != 10 && source < 17) :
                      ((source >= 5 && source <= 9) || source >= 17))) {
            continue;
        }
        unsigned mindiv = peri || video ? 1 : 2;
        unsigned divisor = rate / hz;
        unsigned tries;
        if (peri && !wide_peri(id) && rate >= 1600000000U) {
            continue;
        }
        if (divisor < mindiv) {
            divisor = mindiv;
        }
        if (divisor > maxdiv) {
            divisor = maxdiv;
        }
        for (tries = 0; tries < 2; tries++, divisor++) {
            uint32_t actual;
            uint64_t error;
            if (divisor > (video ? 1 : maxdiv)) {
                continue;
            }
            actual = rate / divisor;
            error = actual > hz ? actual - hz : hz - actual;
            if ((!peri || (id >= 41 && id <= 43)) && actual > hz) {
                continue;
            }
            if (error < best) {
                best = error;
                candidate.source = source;
                candidate.divisor = divisor;
                candidate.fraction = 0;
                candidate.known = true;
            }
        }
        if (peri && wide_peri(id) && id != 47 && id != 64) {
            uint64_t numerator = (uint64_t)hz * (1U << 24) / rate;
            for (tries = 0; tries < 2; tries++, numerator++) {
                uint32_t actual;
                uint64_t error;
                if (!numerator || numerator > (1U << 23)) {
                    continue;
                }
                actual = (uint64_t)rate * numerator / (1U << 24);
                error = actual > hz ? actual - hz : hz - actual;
                if (error < best) {
                    best = error;
                    candidate.source = source;
                    candidate.fraction = numerator;
                    candidate.divisor = 0;
                    candidate.known = true;
                }
            }
        }
    }
    if (best == UINT64_MAX) {
        return false;
    }
    *n = candidate;
    return true;
}
void gen5w_clock_reset(Gen5WClock *s)
{
    static const uint32_t pll[] = {1000000000, 768000000, 1188000000,
                                 750000000, 1400000000, 800000000, 1500000000};
    static const struct { unsigned id; uint32_t hz; } boot[] = {
        {0,1450000000}, {2,400000000}, {11,300000000}, {6,250000000},
        {7,200000000}, {9,400000000}, {8,700000000}, {10,700000000},
        {5,800000000}, {12,750000000}, {13,800000000}, {15,520000000}
    };
    /* Physical CKC words, not PMS synthesized from requested rates. PLLMON
     * lock semantics remain unknown: locked=true models observed live output. */
    static const uint32_t measured_pll[] = {
        0x85813e83, 0x85824002, 0xc00118c1, 0xc0021f41, 0x82015783
    };
    /* CKC+0x2c / IO parent bit22: measured-post-boot-derived from
     * ANSI-stripped mem-tool text 0x14000000.bin, word 0x005e3e62. */
    static const struct { unsigned id; uint32_t word; } measured_bus[] = {
        {2,0x005e3e42}, {3,0x005e3f20}, {4,0x00400024},
        {6,0x005e3e60}, {7,0x005e3e80}, {9,0x005e3e42},
        {11,0x005e3e62}
    };
    /* Measured physical clk_summary; timerz is PERI_TCZ (2).
     * No mux/divider/PMS is inferred from these rate/gate observations. */
    static const struct { unsigned id; uint32_t hz; bool gate; } measured_peri[] = {
        {0, 24000000, true},
        {1, 12000000, true},
        {2, 12000000, true},
        {8, 24000000, false},
        {9, 12000000, true},
        {10, 24000000, false},
        {11, 24000000, false},
        {12, 24000000, false},
        {13, 24000000, false},
        {14, 24000000, false},
        {15, 24000000, false},
        {16, 50000000, false},
        {17, 24000000, false},
        {18, 50000000, false},
        {19, 24000000, false},
        {24, 125000000, false},
        {25, 24000000, false},
        {26, 50000000, false},
        {27, 24000000, false},
        {28, 24000000, false},
        {29, 24000000, false},
        {30, 24000000, false},
        {31, 24000000, false},
        {32, 256000000, false},
        {40, 24000000, false},
        {41, 198000000, true},
        {42, 24000000, false},
        {43, 118800000, true},
        {44, 24000000, false},
        {45, 1400000000, true},
        {46, 297000000, true},
        {47, 24000000, false},
        {48, 1400000000, true},
        {49, 297000000, true},
        {50, 24000000, false},
        {51, 24000000, false},
        {52, 24000000, false},
        {53, 1200000, false},
        {54, 4000000, true},
        {55, 4000000, true},
        {56, 4000000, true},
        {57, 4000000, true},
        {58, 48000000, true},
        {59, 48000000, true},
        {60, 48000000, true},
        {61, 48000000, true},
        {62, 48000000, false},
        {63, 24000000, false},
        {64, 44100, true},
        {65, 24000000, false},
        {66, 24000000, true},
        {67, 2000000, true},
        {68, 20000000, true},
        {69, 24000000, false},
        {70, 24000000, false},
        {71, 24000000, false},
        {72, 24000000, true},
        {73, 24000000, false},
        {74, 24000000, false},
        {75, 24000000, false},
        {76, 24000000, false},
        {77, 24000000, false},
        {78, 24000000, false},
        {79, 44100, true},
        {80, 24000000, false},
        {81, 24000000, false},
        {82, 24000000, false},
        {83, 24000000, false},
        {84, 24000000, false},
        {85, 24000000, false},
        {86, 24000000, false},
        {87, 24000000, false},
        {88, 24000000, false},
        {89, 24000000, false},
        {92, 24000000, false},
        {93, 24000000, false},
        {94, 24000000, false},
        {95, 24000000, false},
        {96, 24000000, false},
        {97, 24000000, false},
        {98, 24000000, false},
        {99, 24000000, false},
        {100, 24000000, false},
        {104, 24000000, false},
        {105, 24000000, true},
        {108, 24000000, false},
        {109, 24000000, false},
        {110, 24000000, false},
        {111, 24000000, false},
        {112, 24000000, false},
        {113, 24000000, false},
    };
    unsigned i;
    /* IOBUS words and per-CPU saved x0 start at zero: deterministic
     * profile, independent of decode; no silicon/firmware reset claim. */
    memset(s, 0, sizeof(*s));
    for (i = 0; i < 7; i++) {
        if (pll[i]) {
            pll_set(&s->pll[i], pll[i]);
        }
    }
    for (i = 0; i < sizeof(measured_pll) / sizeof(measured_pll[0]); i++) {
        uint32_t word = measured_pll[i];
        s->pll[i] = (Gen5WPLL){word & 63, (word >> 6) & 1023,
                               (word >> 16) & 7, true, true};
    }
    s->bus[1].known = true; /* OSS CPU1 getter explicitly returns zero. */
    for (i = 0; i < sizeof(boot) / sizeof(boot[0]); i++) {
        unsigned id = boot[i].id;
        configure(s, false, id, boot[i].hz);
        s->bus[id].gate = s->bus[id].powered = true;
    }
    for (i = 0; i < sizeof(measured_bus) / sizeof(measured_bus[0]); i++) {
        uint32_t word = measured_bus[i].word;
        Gen5WClockNode *n = &s->bus[measured_bus[i].id];
        n->source = word & 15; /* captured selectors 0..4 directly name PLLs */
        n->divisor = ((word >> 5) & 15) + 1;
        n->fraction = 0;
        n->known = true;
        n->gate = (word >> 22) & 1;
        /* Effective output available; domain handshake/reset semantics are
         * not inferred from the captured CLKCTRL enable bit. */
        n->powered = true;
    }
    for (i = 0; i < sizeof(measured_peri) / sizeof(measured_peri[0]); i++) {
        Gen5WClockNode *n = &s->peri[measured_peri[i].id];
        n->measured_hz = measured_peri[i].hz;
        n->known = true;
        n->gate = measured_peri[i].gate;
        n->powered = true;
    }
}
bool gen5w_clock_init_reply_old_monitor(uint32_t fn, uint32_t result[3])
{
    if (fn != 0x82000000) {
        return false;
    }
    /* Captured old-monitor version identity plus the SDK's older-firmware
     * success/status shape. No clock or saved-context state is consumed. */
    result[0] = 0;
    result[1] = 1;
    result[2] = 26;
    return true;
}

bool gen5w_clock_call(Gen5WClock *s, uint32_t fn, uint32_t id,
                      uint32_t enable, uint32_t hz, uint32_t *result)
{
    bool peri;
    unsigned op;
    Gen5WClockNode *n;
    if (fn < 0x82000003 || fn > 0x8200000c) {
        return false;
    }
    peri = fn >= 0x82000008;
    op = fn - (peri ? 0x82000008 : 0x82000003);
    /* monitor domain table +0xeca8 maps reserved bus 14 to
     * +0x3180 (zero rate). This does not establish gate/mutation semantics. */
    if (!peri && op == 1 && id == 14) {
        *result = 0;
        return true;
    }
    /* Measured clk_summary through the kernel SMC recalc path;
     * Dedicated PHY PLL getter (+0x2140, word 0x13540008) ignores enable.
     * Keep this rate observation independent of unknown node/PLL state. */
    if (!peri && op == 1 && id == 16) {
        *result = 3200000000U;
        return true;
    }
    /* gate table +0xec6c entry16 selects +0x2490: constant one.
     * This is static contract evidence, not measured PLL/power state. */
    if (!peri && op == 4 && id == 16) {
        *result = 1;
        return true;
    }
    /* +0x2588 reads PCLKCTRL[id] for every provider ID; +0x1d50
     * reads its gate bit. There is no peripheral domain/hole table.
     * Adopt all 114 captured query observations, including 23 zero rates.
     * A zero observation does not establish programmable source state:
     * leave unknown nodes and the existing mutation predicate untouched.
     * Supported explicit programming still replaces the captured state. */
    if (peri && id < 114 && (op == 1 || op == 4)) {
        *result = op == 1 ? node_rate(s, &s->peri[id]) : s->peri[id].gate;
        return true;
    }
    if (peri ? !peri_valid(id) : !bus_valid(id)) {
        return false;
    }
    n = peri ? &s->peri[id] : &s->bus[id];
    switch (op) {
    case 0: /* configure, with enable 0/1/NOCHANGE (LK). */
        if (enable > 2) {
            return false;
        }
        /* OSS-derived TCC803x: clk-tcc803x-a7s-reg.h:70-76,87
         * encodes XIN as CLKCTRL SEL=5 and EN at bit22; clk-tcc803x.h:178
         * fixes XIN at 24 MHz; :301-306 gives freq/en/config/sel fields.
         * Node source=10 is this model's internal XIN index, NOT raw SEL=5.
         * XIN passthrough uses divisor=1 (no PLL divider approximation).
         * Only this exact LK IO-bus request replaces the captured fallback. */
        if (!peri && id == 11 && enable == 1 && hz == 24000000) {
            n->source = 10;
            n->divisor = 1;
            n->fraction = 0;
            n->measured_hz = 0;
            n->known = true;
        } else if (!configure(s, peri, id, hz)) {
            return false;
        }

        if (enable != 2) {
            n->gate = enable;
        }
        if (peri) {
            n->powered = true;
        } else if (enable != 2) {
            /* LK SET fallback couples power/reset with the gate. */
            n->powered = enable;
            n->reset = !enable;
        }
        *result = 0;
        return true;
    case 1:
        if (!n->known) {
            return false;
        }
        /* OSS GET returns programmed rate even when gated. */
        *result = node_rate(s, n);
        return true;
    case 2: case 3:
        if (!n->known || (!peri && (id == 0 || id == 1 || id == 3 || id == 4 || id == 16))) {
            return false;
        }
        n->gate = op == 2;
        if (!peri) {
            /* OSS fallback: power-up -> reset release -> gate; reverse on
             * disable. Synchronous behavioral PMU, no handshake timing claim. */
            n->powered = op == 2;
            n->reset = op == 3;
        }
        *result = 0;
        return true;
    case 4:
        if (!n->known) {
            return false;
        }
        *result = n->gate;
        return true;
    }
    return false;
}

/* AArch64 SXTW + signed remainder + W-register variable shift. Negative
 * IDs select bank zero; the shift masks to five bits even for -31..-1.
 * Use int64 arithmetic to avoid implementation-defined uint32->int32 casts. */
static void iobus_write(Gen5WIOBus *s, bool reset, unsigned bank,
                        uint32_t mask, bool set)
{
    uint32_t *word = reset ? &s->reset[bank] : &s->pwdn[bank];
    *word = set ? *word | mask : *word & ~mask;
#ifdef GEN5W_IOBUS_OBSERVER
    gen5w_iobus_observe(s, reset, bank);
#endif
}

bool gen5w_clock_smc(Gen5WClock *s, unsigned cpu, uint32_t fn, uint32_t id,
                     uint64_t a2, uint32_t hz, uint64_t *result)
{
    Gen5WIOBus *io = &s->iobus;
    uint32_t value;
    if (cpu >= GEN5W_CLOCK_CPUS) {
        return false;
    }
    if (fn >= 0x82000011 && fn <= 0x82000014) {
        int64_t signed_id = id & 0x80000000U ? (int64_t)id - 0x100000000LL : id;
        unsigned bank = signed_id < 0 ? 0 : id / 32;
        unsigned shift = (uint32_t)(signed_id % 32) & 31;
        uint32_t mask = 1U << shift;
        /* Measured CKC+0x2c bit22 is bus[11].gate. Monitor checks that
         * bit alone, not modeled effective rate, power or reset state. */
        bool parent = s->bus[11].gate;
        bool valid = signed_id < 160;
        if (fn == 0x82000013) {
            int64_t status = !parent ? -2 : !valid ? -1 :
                             !(io->pwdn[bank] & mask);
            io->context_x0[cpu] = (uint64_t)status;
        } else if (parent && valid) {
            switch (fn) {
            case 0x82000011: /* PWDN enable, then reset release. */
                iobus_write(io, false, bank, mask, true);
                iobus_write(io, true, bank, mask, true);
                break;
            case 0x82000012: /* reset assert, then PWDN disable. */
                iobus_write(io, true, bank, mask, false);
                iobus_write(io, false, bank, mask, false);
                break;
            case 0x82000014:
                iobus_write(io, true, bank, mask, a2 != 1);
                break;
            }
        }
        *result = io->context_x0[cpu];
        return true;
    }
    if (!gen5w_clock_call(s, fn, id, a2, hz, &value)) {
        return false;
    }
    /* Pinned dispatcher: SET status paths +c80 sign extend; GET paths
     * +ca0 zero extend rates (including MEM_PHY > INT32_MAX). Bus IS
     * uses +c80; peripheral IS uses +ca0. Gate mutations skip +ca4. */
    switch (fn) {
    case 0x82000003: case 0x82000007: case 0x82000008:
        io->context_x0[cpu] = value & 0x80000000U ?
                            (uint64_t)value | 0xffffffff00000000ULL : value;
        break;
    case 0x82000004: case 0x82000009: case 0x8200000c:
        io->context_x0[cpu] = value;
        break;
    }
    *result = io->context_x0[cpu];
    return true;
}

#ifndef GEN5W_CLOCK_STANDALONE
#include "qapi/error.h"
#include "qemu/module.h"
#include "hw/qdev-core.h"
#include "migration/vmstate.h"
#include "system/reset.h"

/* Separate owner permits isolated migration validation even though the PSCI
 * pending-work service and SDHCI still block whole-board migration. No MMIO
 * apertures are implied by this state-only device. QOM word properties permit
 * inspection and isolated checkpoint tests; the board binds its actual state. */
#define TYPE_GEN5W_IOBUS_STATE "gen5w-iobus-state"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WIOBusState, GEN5W_IOBUS_STATE)
struct Gen5WIOBusState {
    DeviceState parent_obj;
    Gen5WIOBus local;
    Gen5WIOBus *state;
};
static const VMStateDescription iobus_words_vmstate = {
    .name = "gen5w-iobus-words",
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(pwdn, Gen5WIOBus, GEN5W_IOBUS_BANKS),
        VMSTATE_UINT32_ARRAY(reset, Gen5WIOBus, GEN5W_IOBUS_BANKS),
        VMSTATE_UINT64_ARRAY(context_x0, Gen5WIOBus, GEN5W_CLOCK_CPUS),
        VMSTATE_END_OF_LIST()
    },
};
static const VMStateDescription iobus_vmstate = {
    .name = TYPE_GEN5W_IOBUS_STATE,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_STRUCT_POINTER(state, Gen5WIOBusState, iobus_words_vmstate,
                               Gen5WIOBus),
        VMSTATE_END_OF_LIST()
    },
};
static void iobus_state_reset(DeviceState *dev)
{
    Gen5WIOBusState *s = GEN5W_IOBUS_STATE(dev);
    memset(s->state, 0, sizeof(*s->state));
}
static void iobus_state_system_reset(void *opaque)
{
    iobus_state_reset(DEVICE(opaque));
}
static void iobus_state_unrealize(DeviceState *dev)
{
    qemu_unregister_reset(iobus_state_system_reset, dev);
}
static void iobus_state_init(Object *obj)
{
    Gen5WIOBusState *s = GEN5W_IOBUS_STATE(obj);
    s->state = &s->local;
}
static void iobus_state_realize(DeviceState *dev, Error **errp)
{
    Gen5WIOBusState *s = GEN5W_IOBUS_STATE(dev);
    unsigned i;
    /* A state-only Device has no bus reset tree. */
    qemu_register_reset(iobus_state_system_reset, dev);
    for (i = 0; i < GEN5W_IOBUS_BANKS; i++) {
        g_autofree char *p = g_strdup_printf("pwdn%u", i);
        g_autofree char *r = g_strdup_printf("reset%u", i);
        object_property_add_uint32_ptr(OBJECT(s), p, &s->state->pwdn[i],
                                       OBJ_PROP_FLAG_READWRITE);
        object_property_add_uint32_ptr(OBJECT(s), r, &s->state->reset[i],
                                       OBJ_PROP_FLAG_READWRITE);
    }
    for (i = 0; i < GEN5W_CLOCK_CPUS; i++) {
        g_autofree char *c = g_strdup_printf("context%u", i);
        object_property_add_uint64_ptr(OBJECT(s), c, &s->state->context_x0[i],
                                       OBJ_PROP_FLAG_READWRITE);
    }
}
static void iobus_state_class(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    dc->realize = iobus_state_realize;
    dc->unrealize = iobus_state_unrealize;
    dc->vmsd = &iobus_vmstate;
    device_class_set_legacy_reset(dc, iobus_state_reset);
    dc->desc = "Owned IOBUS words and clock-service saved x0 slots";
}
static const TypeInfo iobus_state_type = {
    .name = TYPE_GEN5W_IOBUS_STATE, .parent = TYPE_DEVICE,
    .instance_size = sizeof(Gen5WIOBusState),
    .instance_init = iobus_state_init, .class_init = iobus_state_class,
};
static void iobus_state_register(void)
{
    type_register_static(&iobus_state_type);
}
type_init(iobus_state_register)

void gen5w_iobus_state_bind(Gen5WIOBus *state)
{
    DeviceState *dev = qdev_new(TYPE_GEN5W_IOBUS_STATE);
    GEN5W_IOBUS_STATE(dev)->state = state;
    qdev_realize_and_unref(dev, NULL, &error_fatal);
}
#endif
