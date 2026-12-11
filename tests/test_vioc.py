"""Interrupt register semantics without QEMU or vendor payloads."""
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class VIOCTests(unittest.TestCase):
    def test_register_contract(self):
        source = r'''
#define GEN5W_VIOC_STANDALONE
#include "gen5w-vioc.c"
#include <assert.h>
static uint32_t readreg(Gen5WVIOCRegisters *s, unsigned addr) {
    uint32_t v = 0xdeadbeef;
    assert(vioc_access(s, addr, 4, false, &v));
    return v;
}
static void write(Gen5WVIOCRegisters *s, unsigned addr, uint32_t v) {
    assert(vioc_access(s, addr, 4, true, &v));
}
int main(void) {
    Gen5WVIOCRegisters s = {0}, before;
    unsigned i, group, bank;
    uint32_t v = 123;
    for (i = 0; i < 3; i++) {
        write(&s, 0xa410+4*i, 0xa5);
        write(&s, 0xa420+4*i, 5);
        assert(readreg(&s, 0xa410+4*i) == 0xa0);
        assert(readreg(&s, 0xa420+4*i) == 0xa0);
        write(&s, 0xa420+4*i, ~0u);
        assert(readreg(&s, 0xa420+4*i) == 0);
        write(&s, 0x54+0x100*i, ~0u);
        assert(readreg(&s, 0x54+0x100*i) == 0x3f);
        assert(readreg(&s, 0x50+0x100*i) == 0);
        s.disp_status[i] = 0x3f; /* Test-only source injection. */
        write(&s, 0x50+0x100*i, 5);
        assert(readreg(&s, 0x50+0x100*i) == 0x3a);
        assert(readreg(&s, 0xa000+4*i) == 0);
        assert(readreg(&s, 0xa010+4*i) == 0);
    }
    /* DD is the independent bit-4 display source. It remains latched under
     * local/global masks, appears on unmask and clears without a new event. */
    write(&s, 0x54, 0x2f);
    write(&s, 0xa410, ~0u);
    s.disp_status[0] = VIOC_DISP_IREQ_DD;
    assert(readreg(&s, 0x50) == VIOC_DISP_IREQ_DD);
    assert(readreg(&s, 0xa000) == 1); /* CFG status precedes global mask. */
    assert((vioc_selected_sources(&s, 0, 0) &
            ~readreg(&s, 0xa410)) == 0);
    write(&s, 0xa420, 1);
    assert(readreg(&s, 0xa000) == 1);
    assert((vioc_selected_sources(&s, 0, 0) &
            ~readreg(&s, 0xa410)) == 1);
    write(&s, 0x54, 0x3f);
    assert(readreg(&s, 0x50) == VIOC_DISP_IREQ_DD);
    assert(readreg(&s, 0xa000) == 0);
    write(&s, 0x54, 0x2f);
    assert(readreg(&s, 0xa000) == 1);
    write(&s, 0x50, VIOC_DISP_IREQ_DD);
    write(&s, 0x50, 0);
    assert(readreg(&s, 0x50) == 0);
    assert(readreg(&s, 0xa000) == 0);
    /* Four output groups own distinct 0x30-byte select/mask maps. */
    for (group = 0; group < 4; group++) {
        for (bank = 0; bank < 3; bank++) {
            uint32_t base = 0xa400 + 0x30 * group;
            uint32_t selected = 0x10203040 + 0x100 * group + bank;
            write(&s, base + 4 * bank, selected);
            write(&s, base + 0x10 + 4 * bank, ~0u);
            write(&s, base + 0x20 + 4 * bank, 0x55 + group + bank);
        }
    }
    for (group = 0; group < 4; group++) {
        for (bank = 0; bank < 3; bank++) {
            uint32_t base = 0xa400 + 0x30 * group;
            uint32_t expected = ~(0x55 + group + bank);
            assert(readreg(&s, base + 4 * bank) ==
                   0x10203040 + 0x100 * group + bank);
            assert(readreg(&s, base + 0x10 + 4 * bank) == expected);
            assert(readreg(&s, base + 0x20 + 4 * bank) == expected);
        }
    }
    for (i = 0; i < 9; i++) {
        write(&s, 0x2844+0x100*i, ~0u);
        assert(readreg(&s, 0x2844+0x100*i) == 0x1ff);
        write(&s, 0x2844+0x100*i, 0);
        assert(readreg(&s, 0x2844+0x100*i) == 0);
        write(&s, 0x2840+0x100*i, ~0u);
        assert(readreg(&s, 0x2840+0x100*i) == 0);
        s.wdma_status[i] = 0x1ff;
        write(&s, 0x2840+0x100*i, 5);
        assert(readreg(&s, 0x2840+0x100*i) == 0x1fa);
    }
    for (i = 0; i < 4; i++) {
        write(&s, 0x4060+0x1000*i, ~0u);
        assert(readreg(&s, 0x4060+0x1000*i) == 0x800f0000);
        s.vin[i] |= 0xf;
        write(&s, 0x4060+0x1000*i, 0x80030005);
        assert(readreg(&s, 0x4060+0x1000*i) == 0x8003000a);
    }
    /* Stock reset layout differs from the R7 reference header (observed on NEEV V015 capture). */
    write(&s, 0x1810, 0x12345678);
    write(&s, 0x1910, 0xaabbccdd);
    assert(readreg(&s, 0x1810) == 0x12345678);
    assert(readreg(&s, 0x1910) == 0xaabbccdd);
    write(&s, 0x10020c, ~0u);
    assert(readreg(&s, 0x10020c) == 0x33333);
    write(&s, 0xa0dc, 1u << 9);
    assert(readreg(&s, 0x1810) == 0);
    assert(readreg(&s, 0x1910) == 0xaabbccdd);
    write(&s, 0x1100, 0x10000015);
    write(&s, 0xa0d4, 1u << 13);
    assert(readreg(&s, 0x1100) == 0);
    write(&s, 0xa0d4, 0);
    write(&s, 0xa0d8, 0);
    write(&s, 0x2100, 0xc0010001);
    assert(readreg(&s, 0x2100) == 0xc0010001);
    write(&s, 0x2108, 0x02d00780);
    assert(readreg(&s, 0x2108) == 0x02d00780);
    write(&s, 0x2118, 0xf);
    assert(readreg(&s, 0x2118) == 0);
    write(&s, 0xa040, 0x00010000);
    assert(readreg(&s, 0xa040) == 0x00010000);
    write(&s, 0xa048, 0x8002001c);
    assert(readreg(&s, 0xa048) == 0x8002001c);
    write(&s, 0xa048, 0x1c);
    assert(readreg(&s, 0xa048) == 0x1c);
    write(&s, 0xa054, 0x8004001c);
    assert(readreg(&s, 0xa054) == 0x8002001c);
    write(&s, 0xd100, 0x11223344);
    assert(readreg(&s, 0xd100) == 0x11223344);
    write(&s, 0xd280, 0xaabbccdd);
    assert(readreg(&s, 0xd280) == 0xaabbccdd);
    write(&s, 0x3b04, 0x12345678);
    assert(readreg(&s, 0x3b04) == 0x12345678);
    write(&s, 0xa1ac, 0x8004000f);
    assert(readreg(&s, 0xa1ac) == 0x8002000f);
    write(&s, 0xa12c, 1u << 17);
    assert(readreg(&s, 0x2100) == 0);
    /* Actual addresses, never IRQ aliases. Named timings honor field masks. */
    write(&s, 0xb4, 0x11223344);
    write(&s, 0xb8, 0xaabbccdd);
    assert(readreg(&s, 0xb4) == 0x11223344);
    assert(readreg(&s, 0xb8) == 0xaabbccdd);
    write(&s, 0x118, ~0u);
    write(&s, 0x11c, ~0u);
    assert(readreg(&s, 0x118) == 0x01ff01ff);
    assert(readreg(&s, 0x11c) == 0x003f3fff);
    write(&s, 0x27c, ~0u);
    assert(readreg(&s, 0x27c) == 0x77777777);
    for (i = 1; i < 9; i++) {
        write(&s, 0x2844 + i*0x100, 0x3ff);
        assert(readreg(&s, 0x2844 + i*0x100) == 0x1ff);
    }
    for (i = 1; i < 4; i++) {
        write(&s, 0x4060 + i*1000, 0xf);
        assert(readreg(&s, 0x4060 + i*1000) == 0xf);
    }
    write(&s, 0x4060, 0x800f000f);
    assert(readreg(&s, 0x4060) == 0x800f0000);
    write(&s, 0x4028, ~0u);
    assert(readreg(&s, 0x4028) == 0);
    write(&s, 0x2810, ~0u);
    assert(readreg(&s, 0x2810) == ~0u);
    /* RDMA initialization is between DISP and WDMA in the stock binary. */
    write(&s, 0x42c, 0x7f);
    assert(readreg(&s, 0x42c) == 0x7f);
    s.rdma_words[0x28/4] = 0x7f;
    write(&s, 0x428, 5);
    assert(readreg(&s, 0x428) == 0x7a);
    write(&s, 0x490, 0x7f);
    assert(readreg(&s, 0x490) == 0x7f);
    write(&s, 0x52c, 0x23);
    assert(readreg(&s, 0x52c) == 0x23);
    assert(readreg(&s, 0x42c) == 0x7f);
    memset(&s, 0, sizeof(s));

    /* Scanout disable completion is armed only by a genuine IEN edge. */
    write(&s, 0, 0x101);
    write(&s, 0x400, VIOC_RDMA_IEN | 12);
    write(&s, 0x400, VIOC_RDMA_IEN | 12); /* No new enable/request edge. */
    write(&s, 0x800, 12);
    write(&s, 0x800, 0x10000); /* Already disabled: no completion. */
    assert(s.rdma_disable_pending == 0);
    assert(readreg(&s, 0x428) == 0 && readreg(&s, 0x828) == 0);
    write(&s, 0x500, VIOC_RDMA_IEN | 12); /* Independent enabled channel. */
    write(&s, 0x400, 12);
    assert(s.rdma_disable_pending == 1);
    assert(readreg(&s, 0x428) == 0);
    vioc_display_vsr(&s, 0);
    assert(readreg(&s, 0x428) == 0); /* VSR is not the EOF boundary. */
    vioc_display_vsf(&s, 0);
    assert(readreg(&s, 0x428) == VIOC_RDMA_SDEOF);
    assert(readreg(&s, 0x528) == 0x06);
    assert(s.rdma_disable_pending == 0);
    vioc_display_vsf(&s, 0); /* Exactly once; subsequent VSFs retain SDEOF. */
    assert(readreg(&s, 0x428) == VIOC_RDMA_SDEOF);
    assert(readreg(&s, 0x528) == 0x06);
    write(&s, 0x428, ~0u); /* SDEOF is outside the low-seven-bit W1C mask. */
    assert(readreg(&s, 0x428) == VIOC_RDMA_SDEOF);
    write(&s, 0x400, 0x10000); /* Already-disabled writes retain the indication. */
    assert(readreg(&s, 0x428) == VIOC_RDMA_SDEOF);
    assert(s.rdma_disable_pending == 0);
    write(&s, 0x42c, 0); /* Even fully unmasked, SDEOF is not a CFG source. */
    assert((vioc_sources(&s, 0) & (1u << 4)) == 0);
    for (group = 0; group < 4; group++) {
        assert((vioc_selected_sources(&s, group, 0) & (1u << 4)) == 0);
    }
    write(&s, 0x400, VIOC_RDMA_IEN | 12); /* Re-enable clears retained SDEOF. */
    assert(readreg(&s, 0x428) == 0 && s.rdma_disable_pending == 0);

    /* Re-enable before VSF cancels rather than deferring a stale completion. */
    write(&s, 0x400, 12);
    assert(s.rdma_disable_pending == 1);
    write(&s, 0x400, VIOC_RDMA_IEN | 12);
    assert(s.rdma_disable_pending == 0 && readreg(&s, 0x428) == 0);
    vioc_display_vsf(&s, 0);
    assert(readreg(&s, 0x428) == 0x06);
    /* A real new request also clears a stale indication before arming. */
    s.rdma_words[0x28/4] |= VIOC_RDMA_SDEOF; /* Test-only retained-state injection. */
    write(&s, 0x400, 12);
    assert(readreg(&s, 0x428) == 0x06 && s.rdma_disable_pending == 1);
    write(&s, 0xa0d8, 1); /* RDMA soft reset clears request and status together. */
    assert(s.rdma_disable_pending == 0 && readreg(&s, 0x428) == 0);
    assert(readreg(&s, 0x400) == 0 && readreg(&s, 0x42c) == 0x7f);
    vioc_display_vsf(&s, 0);
    assert(readreg(&s, 0x428) == 0);

    /* Channels and displays complete independently; offline channels stay out. */
    memset(&s, 0, sizeof(s));
    for (i = 0; i < 3; i++) {
        write(&s, 0x100*i, 0x101);
    }
    for (i = 0; i < 18; i++) {
        write(&s, 0x400 + 0x100*i, VIOC_RDMA_IEN | 12);
    }
    write(&s, 0x400, 12);  /* Display 0, channel 0. */
    write(&s, 0x800, 12);  /* Display 1, channel 4. */
    write(&s, 0x1000, 12); /* Offline channel 12: deliberately not armed. */
    write(&s, 0x1500, 12); /* Offline channel 17: deliberately not armed. */
    assert(s.rdma_disable_pending == ((1u << 0) | (1u << 4)));
    vioc_display_vsf(&s, 0);
    assert(readreg(&s, 0x428) == VIOC_RDMA_SDEOF);
    assert(readreg(&s, 0x528) == 0x06);
    assert(readreg(&s, 0x828) == 0 && (s.rdma_disable_pending & (1u << 4)));
    vioc_display_vsf(&s, 1);
    assert(readreg(&s, 0x828) == VIOC_RDMA_SDEOF);
    assert(s.rdma_disable_pending == 0);
    vioc_display_vsf(&s, 2);
    assert(readreg(&s, 0xc28) == 0x06);
    assert(readreg(&s, 0x1028) == 0 && readreg(&s, 0x1528) == 0);

    /* Display shutdown has no VSF and cannot itself manufacture SDEOF. */
    write(&s, 0xc00, 12);
    assert(s.rdma_disable_pending == (1u << 8));
    write(&s, 0x200, 0);
    vioc_display_vsf(&s, 2);
    assert(readreg(&s, 0xc28) == 0x06); /* Prior ordinary EOF only. */
    assert(s.rdma_disable_pending == (1u << 8));
    write(&s, 0x200, 0x101);
    vioc_display_vsf(&s, 2);
    assert(readreg(&s, 0xc28) == (0x06 | VIOC_RDMA_SDEOF));
    assert(s.rdma_disable_pending == 0);

    memset(&s, 0, sizeof(s));
    /* Stock BOE: 88.2 MHz, 1920+30+30+4 by 720+9+10+2. */
    write(&s, 0x0c, 0x0003077f);
    write(&s, 0x10, 0x001d001d);
    write(&s, 0x14, 0x000102cf);
    write(&s, 0x18, 0x00080009);
    assert(vioc_display_htotal(&s, 0) == 1984);
    assert(vioc_display_vtotal(&s, 0) == 741);
    assert(vioc_display_period_ns(&s, 0) == 16668299);
    assert(vioc_display_vsync_ns(&s, 0) == 44989); /* FPW+1 = two lines. */
    write(&s, 0x08, 1);
    assert(vioc_display_period_ns(&s, 0) == 33336599);
    assert(vioc_display_vsync_ns(&s, 0) == 89977);
    write(&s, 0x08, 0);
    write(&s, 0x0c, (79u << 16) | 799); /* Alternative 1000x500 profile. */
    write(&s, 0x10, (79u << 16) | 39);
    write(&s, 0x14, (6u << 16) | 479);
    write(&s, 0x18, (9u << 16) | 2);
    assert(vioc_display_htotal(&s, 0) == 1000);
    assert(vioc_display_vtotal(&s, 0) == 500);
    assert(vioc_display_period_ns(&s, 0) == 5668934);
    assert(vioc_display_vsync_ns(&s, 0) == 79365);
    vioc_display_vsr(&s, 0);
    vioc_display_vsf(&s, 0);
    assert(readreg(&s, 0x50) == 0); /* Disabled display never ticks. */
    write(&s, 0, 0x101);
    write(&s, 0x100, 0x101);
    write(&s, 0x54, 0x3f);
    vioc_display_vsr(&s, 0);
    assert(readreg(&s, 0x50) == 2);
    assert(readreg(&s, 0x150) == 0);
    vioc_display_vsf(&s, 0);
    vioc_display_vsr(&s, 1);
    vioc_display_vsf(&s, 1);
    assert(readreg(&s, 0x50) == 0xe);
    assert(readreg(&s, 0x150) == 0xe);
    assert(readreg(&s, 0xa000) == 2); /* Local masking hides DISP0. */
    assert(readreg(&s, 0xa010) == 2);
    write(&s, 0x54, 0x37); /* Unmask RU with pending status. */
    assert(readreg(&s, 0xa000) == 3);
    write(&s, 0x50, 8);
    assert(readreg(&s, 0xa000) == 2);
    /* Raw and synchronized views share latched event status, but each output
     * group has its own selector for every source bank. */
    for (group = 0; group < 4; group++) {
        for (bank = 0; bank < 3; bank++) {
            uint32_t base = 0xa400 + 0x30 * group;
            write(&s, base + 4 * bank, 0);
            assert(vioc_selected_sources(&s, group, bank) ==
                   vioc_sources(&s, bank));
            write(&s, base + 4 * bank, ~0u);
            assert(vioc_selected_sources(&s, group, bank) ==
                   vioc_sources(&s, bank));
        }
    }
    write(&s, 0x150, 0xe);
    assert(readreg(&s, 0xa000) == 0);
    write(&s, 0, 0);
    vioc_display_vsr(&s, 0);
    vioc_display_vsf(&s, 0);
    vioc_display_vsr(&s, 1);
    vioc_display_vsf(&s, 1);
    assert(readreg(&s, 0x50) == 6); /* No new RU after disable. */
    assert(readreg(&s, 0x150) == 0xe);
    /* Only an enabled-to-disabled LEN edge requests shutdown. Enabling,
     * repeating disabled writes and unrelated enabled control writes do not. */
    assert(!vioc_display_disable_requested(0, 0));
    assert(!vioc_display_disable_requested(0, 0x100));
    assert(!vioc_display_disable_requested(0, 0x101));
    assert(!vioc_display_disable_requested(0x101, 0x101));
    assert(!vioc_display_disable_requested(0x101, 0x103));
    assert(vioc_display_disable_requested(0x101, 0x100));
    assert(vioc_display_disable_requested(0x103, 0));
    before = s;
    assert(!vioc_access(&s, 0x300, 4, true, &v));
    assert(!vioc_access(&s, 0x3100, 4, true, &v));
    assert(!vioc_access(&s, 0x8000, 4, true, &v));
    assert(!vioc_access(&s, 0xa020, 4, true, &v));
    assert(!vioc_access(&s, 0xa420, 2, true, &v));
    assert(!vioc_access(&s, 0xa421, 4, true, &v));
    assert(!vioc_access(&s, 0xa42c, 4, true, &v));
    assert(!vioc_access(&s, 0xa45c, 4, true, &v));
    assert(!vioc_access(&s, 0xa48c, 4, true, &v));
    assert(!vioc_access(&s, 0xa4bc, 4, true, &v));
    assert(!vioc_access(&s, 0xa000, 4, true, &v));
    assert(!memcmp(&s, &before, sizeof(s)));
}
'''
        with tempfile.TemporaryDirectory() as directory:
            c = Path(directory) / 'vioc.c'
            binary = Path(directory) / 'vioc'
            c.write_text(source)
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                            '-I', str(ROOT / 'runtime/qemu/hw/arm'), str(c),
                            '-o', str(binary)], check=True)
            subprocess.run([str(binary)], check=True)

    def test_scanout_update_done(self):
        source = r'''
#define GEN5W_VIOC_STANDALONE
#include "gen5w-vioc.c"
#include <assert.h>
static uint32_t readreg(Gen5WVIOCRegisters *s, unsigned addr) {
    uint32_t v = 0xdeadbeef;
    assert(vioc_access(s, addr, 4, false, &v));
    return v;
}
static void write(Gen5WVIOCRegisters *s, unsigned addr, uint32_t v) {
    assert(vioc_access(s, addr, 4, true, &v));
}
static uint32_t ctrl(unsigned channel) { return 0x400 + 0x100 * channel; }
static uint32_t stat(unsigned channel) { return ctrl(channel) + 0x28; }
int main(void) {
    Gen5WVIOCRegisters s = {0};
    unsigned group;
    (void)vioc_display_disable_requested;
    (void)vioc_display_period_ns;
    (void)vioc_display_vsync_ns;

    /* Neither initial/enabled control writes nor VSR request an update. */
    write(&s, 0, 0x101);
    write(&s, ctrl(0), 0);
    write(&s, ctrl(0), VIOC_RDMA_IEN | 12);
    write(&s, ctrl(0), VIOC_RDMA_IEN | 12);
    vioc_display_vsr(&s, 0);
    assert(readreg(&s, stat(0)) == 0);
    vioc_display_vsf(&s, 0);
    assert(readreg(&s, stat(0)) == 0x06);
    write(&s, stat(0), 0x7f);

    /* Repeated UPD writes coalesce. VSF consumes UPD and emits UPDD once,
     * alongside the ordinary enabled EOF rising/falling indications. */
    write(&s, ctrl(0), VIOC_RDMA_IEN | VIOC_RDMA_UPD | 12);
    write(&s, ctrl(0), VIOC_RDMA_IEN | VIOC_RDMA_UPD | 12);
    assert(readreg(&s, ctrl(0)) & VIOC_RDMA_UPD);
    assert(readreg(&s, stat(0)) == 0);
    vioc_display_vsr(&s, 0);
    assert(readreg(&s, stat(0)) == 0);
    vioc_display_vsf(&s, 0);
    assert(!(readreg(&s, ctrl(0)) & VIOC_RDMA_UPD));
    assert(readreg(&s, stat(0)) == (VIOC_RDMA_UPDD | 0x06));
    write(&s, stat(0), 0x7f);
    vioc_display_vsf(&s, 0);
    assert(readreg(&s, stat(0)) == 0x06);

    /* Clearing UPD cancels an unpublished request. Conversely, an IEN edge
     * does not independently cancel UPD when the guest retains that bit. */
    write(&s, stat(0), 0x7f);
    write(&s, ctrl(0), VIOC_RDMA_IEN | VIOC_RDMA_UPD | 12);
    write(&s, ctrl(0), VIOC_RDMA_IEN | 12);
    vioc_display_vsf(&s, 0);
    assert(readreg(&s, stat(0)) == 0x06);
    write(&s, ctrl(0), VIOC_RDMA_UPD | 12);
    write(&s, ctrl(0), VIOC_RDMA_IEN | VIOC_RDMA_UPD | 12);
    write(&s, stat(0), 0x7f);
    vioc_display_vsf(&s, 0);
    assert(readreg(&s, stat(0)) == (VIOC_RDMA_UPDD | 0x06));

    /* UPDD participates in the ordinary local mask, all four CFG selector
     * modes and global masks. It is W1C without disturbing SDEOF. */
    memset(&s, 0, sizeof(s));
    write(&s, 0, 0x101);
    for (group = 0; group < 4; group++) {
        write(&s, 0xa410 + 0x30 * group, ~0u);
    }
    write(&s, ctrl(0), VIOC_RDMA_UPD | 12);
    write(&s, ctrl(0) + 0x2c, 0x7f); /* locally mask UPDD */
    vioc_display_vsf(&s, 0);
    assert(readreg(&s, stat(0)) == VIOC_RDMA_UPDD);
    assert(!(vioc_sources(&s, 0) & (1u << 4)));
    write(&s, ctrl(0) + 0x2c, 0x7f & ~VIOC_RDMA_UPDD);
    assert(vioc_sources(&s, 0) & (1u << 4));
    for (group = 0; group < 4; group++) {
        unsigned cfg = 0xa400 + 0x30 * group;
        for (unsigned select = 0; select < 2; select++) {
            write(&s, cfg, select ? ~0u : 0);
            assert(vioc_selected_sources(&s, group, 0) & (1u << 4));
            assert((vioc_selected_sources(&s, group, 0) &
                    ~readreg(&s, cfg + 0x10)) == 0);
            write(&s, cfg + 0x20, 1u << 4);
            assert((vioc_selected_sources(&s, group, 0) &
                    ~readreg(&s, cfg + 0x10)) == (1u << 4));
            write(&s, cfg + 0x10, 1u << 4);
        }
    }
    s.rdma_words[0x28 / 4] |= VIOC_RDMA_SDEOF;
    write(&s, stat(0), VIOC_RDMA_UPDD);
    assert(readreg(&s, stat(0)) == VIOC_RDMA_SDEOF);
    assert(!(vioc_sources(&s, 0) & (1u << 4)));

    /* Driver disable sets UPD with IEN clear: UPDD and SDEOF coexist, while
     * disabled channels never manufacture ordinary EOFR/EOFF. */
    memset(&s, 0, sizeof(s));
    write(&s, 0, 0x101);
    write(&s, ctrl(0), VIOC_RDMA_IEN | 12);
    write(&s, ctrl(0), VIOC_RDMA_UPD | 12);
    vioc_display_vsf(&s, 0);
    assert(readreg(&s, ctrl(0)) == 12);
    assert(readreg(&s, stat(0)) == (VIOC_RDMA_SDEOF | VIOC_RDMA_UPDD));
    write(&s, stat(0), 0x7f);
    assert(readreg(&s, stat(0)) == VIOC_RDMA_SDEOF);
    vioc_display_vsf(&s, 0);
    assert(readreg(&s, stat(0)) == VIOC_RDMA_SDEOF);

    /* Associated displays complete independently. Offline UPD remains plain
     * storage and a disabled display cannot publish its scanout request. */
    memset(&s, 0, sizeof(s));
    write(&s, 0, 0x101);
    write(&s, 0x100, 0x101);
    write(&s, ctrl(0), VIOC_RDMA_IEN | VIOC_RDMA_UPD | 12);
    write(&s, ctrl(1), VIOC_RDMA_IEN | 12);
    write(&s, ctrl(4), VIOC_RDMA_IEN | VIOC_RDMA_UPD | 12);
    write(&s, ctrl(8), VIOC_RDMA_UPD | 12);
    write(&s, ctrl(12), VIOC_RDMA_UPD | 12);
    write(&s, ctrl(17), VIOC_RDMA_UPD | 21);
    vioc_display_vsf(&s, 0);
    assert(readreg(&s, stat(0)) == (VIOC_RDMA_UPDD | 0x06));
    assert(readreg(&s, stat(1)) == 0x06);
    assert(readreg(&s, stat(4)) == 0);
    vioc_display_vsf(&s, 1);
    assert(readreg(&s, stat(4)) == (VIOC_RDMA_UPDD | 0x06));
    vioc_display_vsf(&s, 2);
    assert(readreg(&s, ctrl(8)) & VIOC_RDMA_UPD);
    assert(readreg(&s, stat(8)) == 0);
    assert(readreg(&s, ctrl(12)) == (VIOC_RDMA_UPD | 12));
    assert(readreg(&s, ctrl(17)) == (VIOC_RDMA_UPD | 21));
    assert(readreg(&s, stat(12)) == 0 && readreg(&s, stat(17)) == 0);

    /* RDMA reset clears both an unpublished request and latched completion. */
    write(&s, ctrl(0), VIOC_RDMA_IEN | VIOC_RDMA_UPD | 12);
    write(&s, 0xa0d8, 1);
    assert(readreg(&s, ctrl(0)) == 0 && readreg(&s, stat(0)) == 0);
    assert(readreg(&s, ctrl(0) + 0x2c) == 0x7f);
    vioc_display_vsf(&s, 0);
    assert(readreg(&s, stat(0)) == 0);
    write(&s, ctrl(1), VIOC_RDMA_IEN | VIOC_RDMA_UPD | 12);
    vioc_display_vsf(&s, 0);
    assert(readreg(&s, stat(1)) & VIOC_RDMA_UPDD);
    write(&s, 0xa0d4, 1u << 1);
    assert(readreg(&s, ctrl(1)) == 0 && readreg(&s, stat(1)) == 0);
    return 0;
}
'''
        with tempfile.TemporaryDirectory() as directory:
            c = Path(directory) / 'vioc-updd.c'
            binary = Path(directory) / 'vioc-updd'
            c.write_text(source)
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                            '-I', str(ROOT / 'runtime/qemu/hw/arm'), str(c),
                            '-o', str(binary)], check=True)
            subprocess.run([str(binary)], check=True)
