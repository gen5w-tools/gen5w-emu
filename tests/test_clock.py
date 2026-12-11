"""Portable A53 clock model regression, no vendor payload required."""
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

# Stock peripheral rates transcribed from clk_summary.txt (id -> (hz, gated)).
# timerz provides id 2 at 12 MHz; peri_2 has no capture row.
PHYSICAL_ROWS = [(24000000, True), (12000000, True), (12000000, True), (0, False), (0, False), (0, False), (0, False), (0, False), (24000000, False), (12000000, True), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (50000000, False), (24000000, False), (50000000, False), (24000000, False), (0, False), (0, False), (0, False), (0, False), (125000000, False), (24000000, False), (50000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (256000000, False), (0, False), (0, False), (0, False), (0, False), (0, False), (0, False), (0, False), (24000000, False), (198000000, True), (24000000, False), (118800000, True), (24000000, False), (1400000000, True), (297000000, True), (24000000, False), (1400000000, True), (297000000, True), (24000000, False), (24000000, False), (24000000, False), (1200000, False), (4000000, True), (4000000, True), (4000000, True), (4000000, True), (48000000, True), (48000000, True), (48000000, True), (48000000, True), (48000000, False), (24000000, False), (44100, True), (24000000, False), (24000000, True), (2000000, True), (20000000, True), (24000000, False), (24000000, False), (24000000, False), (24000000, True), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (44100, True), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (0, False), (0, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (0, False), (0, False), (0, False), (24000000, False), (24000000, True), (0, False), (0, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False), (24000000, False)]

class ClockModelTests(unittest.TestCase):
    def test_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / 'clock'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                            '-DGEN5W_CLOCK_STANDALONE',
                            '-I', str(ROOT / 'runtime/qemu/hw/arm'),
                            str(ROOT / 'runtime/qemu/hw/arm/gen5w-clock.c'),
                            str(ROOT / 'tests/diagnostics/clock-model.c'),
                            '-o', str(binary)], check=True)
            subprocess.run([str(binary)], check=True)

    def test_physical_peripheral_capture(self):
        # Compare every provider ID directly with the retained physical table,
        # including nonzero entries absent from the OSS named-ID enum.
        # Transcribed from the stock clk_summary capture (peri_0..113 with
        # timerz as id 2); no raw capture is read so the repo publishes clean.
        rows = dict(enumerate(PHYSICAL_ROWS))
        self.assertEqual(set(rows), set(range(114)))
        self.assertEqual(sum(hz != 0 for hz, _ in rows.values()), 91)
        self.assertEqual(sum(hz == 0 for hz, _ in rows.values()), 23)
        expected = ','.join('{%d,%d}' % (rows[i][0], rows[i][1]) for i in range(114))
        source = r'''#include <assert.h>
#include <string.h>
#include "gen5w-clock.h"
static const struct { unsigned hz, gate; } expected[] = {EXPECTED};
int main(void) {
    Gen5WClock s, before;
    unsigned result, id, pass;
    for (pass = 0; pass < 2; pass++) {
        gen5w_clock_reset(&s);
        for (id = 0; id < 114; id++) {
            before = s;
            result = 123;
            if (expected[id].hz) {
                assert(gen5w_clock_call(&s, 0x82000009, id, 0, 0, &result));
                assert(result == expected[id].hz);
                assert(gen5w_clock_call(&s, 0x8200000c, id, 0, 0, &result));
                assert(result == expected[id].gate);
                assert(!s.peri[id].divisor && !s.peri[id].fraction);
                assert(gen5w_clock_output(&s, true, id) ==
                       (expected[id].gate ? expected[id].hz : 0));
            } else {
                assert(!s.peri[id].known);
                assert(gen5w_clock_call(&s, 0x82000009, id, 0, 0, &result));
                assert(result == 0);
                assert(gen5w_clock_call(&s, 0x8200000c, id, 0, 0, &result));
                assert(result == expected[id].gate);
                /* Query adoption must not enable previously unknown gates. */
                assert(!gen5w_clock_call(&s, 0x8200000a, id, 0, 0, &result));
                assert(!gen5w_clock_call(&s, 0x8200000b, id, 0, 0, &result));
                if (id != 5 && id != 6) {
                    assert(!gen5w_clock_call(&s, 0x82000008, id, 1, 12000000, &result));
                }
            }
            assert(!memcmp(&s, &before, sizeof(s)));
        }
        before = s;
        result = 123;
        assert(!gen5w_clock_call(&s, 0x82000009, 114, 0, 0, &result));
        assert(!gen5w_clock_call(&s, 0x8200000c, 114, 0, 0, &result));
        assert(!gen5w_clock_call(&s, 0x82000009, 0xffffffff, 0, 0, &result));
        assert(!gen5w_clock_call(&s, 0x8200000c, 0xffffffff, 0, 0, &result));
        assert(result == 123 && !memcmp(&s, &before, sizeof(s)));
        /* Captured audio rate is exact, independent of modeled PLL state. */
        s.pll[0].locked = false;
        assert(gen5w_clock_call(&s, 0x82000009, 64, 0, 0, &result));
        assert(result == 44100);
        /* Programming replaces an observation with a modeled source. */
        assert(gen5w_clock_call(&s, 0x82000008, 0, 1, 6000000, &result));
        assert(!s.peri[0].measured_hz);
        assert(gen5w_clock_call(&s, 0x82000009, 0, 0, 0, &result));
        assert(result == 6000000);
        assert(gen5w_clock_call(&s, 0x8200000b, 2, 0, 0, &result));
        assert(gen5w_clock_output(&s, true, 2) == 0);
        assert(gen5w_clock_call(&s, 0x82000009, 2, 0, 0, &result));
        assert(result == 12000000);
        assert(gen5w_clock_output(&s, true, 1) == 12000000);
    }
}
'''.replace('EXPECTED', expected)
        with tempfile.TemporaryDirectory() as directory:
            guest = Path(directory) / 'capture.c'
            guest.write_text(source)
            binary = Path(directory) / 'capture'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                            '-DGEN5W_CLOCK_STANDALONE', '-I', str(ROOT / 'runtime/qemu/hw/arm'),
                            str(ROOT / 'runtime/qemu/hw/arm/gen5w-clock.c'), str(guest),
                            '-o', str(binary)], check=True)
            subprocess.run([str(binary)], check=True)
