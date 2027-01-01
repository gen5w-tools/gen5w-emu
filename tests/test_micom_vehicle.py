"""Compile the diagnostic MICOM EV home range encoder without QEMU."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


INCLUDE_DIR = Path(__file__).resolve().parents[1] / 'runtime/qemu/hw/arm'
CHECK = r'''
#include <assert.h>
#include "gen5w-micom-protocol.h"

int main(void)
{
    static const uint8_t header[] = { 0xff, 0x0c, 0x88, 0x01, 0x8c, 0x02, 0x00, 0x05 };
    static const struct {
        uint16_t km;
        uint8_t payload_and_checksum[5];
    } cases[] = {
        {   0, { 0x2a, 0x00, 0x00, 0x00, 0xdb } },
        { 255, { 0x2a, 0x00, 0xff, 0x00, 0x24 } },
        { 256, { 0x2a, 0x01, 0x00, 0x00, 0xda } },
        { 320, { 0x2a, 0x01, 0x40, 0x00, 0x9a } },
        { 999, { 0x2a, 0x03, 0xe7, 0x00, 0x3f } },
    };
    uint8_t frame[13];
    uint8_t sentinel[sizeof(frame)];

    for (size_t i = 0; i < sizeof(cases) / sizeof(cases[0]); i++) {
        assert(gen5w_micom_build_ev_home_range_frame(frame, sizeof(frame),
                                                   cases[i].km) == sizeof(frame));
        assert(memcmp(frame, header, sizeof(header)) == 0);
        assert(memcmp(frame + sizeof(header), cases[i].payload_and_checksum,
                      sizeof(cases[i].payload_and_checksum)) == 0);
    }

    memset(sentinel, 0xa5, sizeof(sentinel));
    memcpy(frame, sentinel, sizeof(frame));
    assert(gen5w_micom_build_ev_home_range_frame(frame, sizeof(frame) - 1, 320) == 0);
    assert(memcmp(frame, sentinel, sizeof(frame)) == 0);
    return 0;
}
'''


class MicomVehicleTests(unittest.TestCase):
    def test_ev_home_range_frame(self):
        compiler = os.environ.get('CC') or shutil.which('cc') or shutil.which('clang')
        if not compiler:
            raise RuntimeError('Set CC to a C compiler')
        with tempfile.TemporaryDirectory(prefix='gen5w-micom-') as directory:
            root = Path(directory)
            source = root / 'vehicle.c'
            exe = root / ('vehicle.exe' if os.name == 'nt' else 'vehicle')
            source.write_text(CHECK, encoding='utf-8')
            subprocess.run([compiler, '-std=c11', '-UNDEBUG', '-I', str(INCLUDE_DIR),
                            str(source), '-o', str(exe)], check=True, timeout=30)
            subprocess.run([str(exe)], check=True, timeout=10)


if __name__ == '__main__':
    unittest.main()
