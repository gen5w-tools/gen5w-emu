#!/usr/bin/env python3
"""Focused synthetic checks for the LK peripheral and rendering paths."""
import argparse
import hashlib
import json
from pathlib import Path
import shlex
import subprocess
import tempfile
import time
from test_supervisor import QMP, connect


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    ap.add_argument("--vehicle-code", type=lambda x: int(x, 0), default=0xbd)
    ap.add_argument("--engine-type", type=int, choices=range(6))
    a = ap.parse_args()
    assert 0 <= a.vehicle_code <= 255
    a.output.mkdir(exist_ok=False)
    out = a.output.resolve()
    # Synthetic neutral JPEG: no vendor image or firmware dependency.
    c = out/'neutral.c'
    c.write_text('''#include <stdio.h>
#include <jpeglib.h>
int main(int argc, char **argv) {
    struct jpeg_compress_struct c; struct jpeg_error_mgr e;
    FILE *f = fopen(argv[1], "wb"); unsigned char row[16*3];
    for (unsigned i=0; i<sizeof(row); i++) row[i]=128;
    c.err=jpeg_std_error(&e); jpeg_create_compress(&c); jpeg_stdio_dest(&c,f);
    c.image_width=16; c.image_height=16; c.input_components=3; c.in_color_space=JCS_RGB;
    jpeg_set_defaults(&c); jpeg_start_compress(&c,1);
    while(c.next_scanline<16) { JSAMPROW p=row; jpeg_write_scanlines(&c,&p,1); }
    jpeg_finish_compress(&c); jpeg_destroy_compress(&c); fclose(f); return 0;
}
''')
    flags = shlex.split(subprocess.check_output(['pkg-config', '--cflags', '--libs', 'libjpeg'], text=True))
    subprocess.run(['cc', str(c), '-o', str(out/'neutral'), *flags], check=True)
    subprocess.run([str(out/'neutral'), str(out/'neutral.jpg')], check=True)
    jpeg = (out/'neutral.jpg').read_bytes()
    with tempfile.TemporaryDirectory(prefix='lk-dev-', dir='/tmp') as tmp:
        root = Path(tmp)
        argv = [str(a.qemu.resolve()), '-M',
                'gen5w-tcc803x-v1,lk-boot=on,diagnostic-micom=on,diagnostic-psci=on',
                '-global', f'gen5w-tcc803x-micom-bsp-test.vehicle-code={a.vehicle_code}',
                '-nodefaults', '-display', 'none', '-serial', 'none', '-serial', 'null',
                '-serial', f'unix:{root}/micom,server=on,wait=off', '-monitor', 'none', '-S',
                '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                '-qtest', f'unix:{root}/qtest,server=on,wait=off']
        if a.engine_type is not None:
            argv += ['-global', f'gen5w-tcc803x-micom-bsp-test.engine-type={a.engine_type}']
        with (out/'host.log').open('w') as host:
            p = subprocess.Popen(argv, stdout=host, stderr=subprocess.STDOUT)
            q = None
            try:
                q = QMP(root/'qmp')
                with connect(root/'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)
                    def call(command):
                        stream.write(command.encode()+b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply
                    def read(addr): return int(call(f'readl {addr:#x}').split()[1], 0)
                    def write(addr, value): call(f'writel {addr:#x} {value:#x}')
                    # HDMI status is read-only, PHY stores only eight bits.
                    write(0x12380010, 0xffffffff)
                    assert read(0x12380010) == 0xfffffe3f
                    write(0x12480084, 0xffffff82)
                    assert read(0x12480084) == 0x82
                    write(0x12410014, 1)
                    assert read(0x12410014) == 1
                    call('writeb 0x12380010 0xff')
                    assert read(0x12380010) == 0xfffffe3f
                    for hole in (0x1238000c, 0x12480088, 0x1518007c, 0x1200180c):
                        write(hole, 0xdeadbeef)
                        assert read(hole) == 0
                    # Empty I2C bus completes with NACK and clears pending on IACK.
                    for bus in range(8):
                        base = 0x16300000 + bus*0x10000
                        write(base+4, 0x80)
                        write(base+8, 0x88)
                        write(base+12, 0x90)
                        assert read(base+12) & 0xf0 == 0
                        assert read(base+20) == 0x81
                        write(base+12, 1)
                        assert read(base+20) == 0x80
                    # GPIO request -> timed UART2 bytes, FIFO consumed by normal DR reads.
                    write(0x16620030, 0x301)
                    write(0x1662002c, 0x70)
                    write(0x14200004, 1 << 22)
                    for attempt in range(2):
                        q.command('cont')
                        write(0x14200000, 1 << 22)
                        data = []
                        for i in range(8):
                            deadline = time.monotonic() + 1
                            while read(0x16620018) & 0x10:
                                assert time.monotonic() < deadline, 'MICOM response timed out'
                                time.sleep(.001)
                            data.append(read(0x16620000) & 0xff)
                        engine_type = 1 if a.engine_type is None else a.engine_type
                        assert bytes(data[:7]) == b'bsp' + bytes([a.vehicle_code, 6, 0x40 | (engine_type << 3), 0x80])
                        checksum = 0
                        for byte in data: checksum ^= byte
                        assert checksum == 0
                        assert read(0x16620018) & 0x10
                        write(0x14200000, 0)
                        q.command('stop')
                    # Runtime traffic uses the same UART after the BSP reply.
                    with connect(root/'micom') as micom:
                        q.command('cont')
                        write(0x16620000, ord('A'))
                        assert micom.recv(1) == b'A'
                        micom.sendall(b'R')
                        deadline = time.monotonic() + 1
                        while read(0x16620018) & 0x10:
                            assert time.monotonic() < deadline, 'UART2 receive timed out'
                            time.sleep(.001)
                        assert read(0x16620000) & 0xff == ord('R')
                        # The stock UART2 DMA specifier selects PL081
                        # controller 2, using requests 4 (TX) and 5 (RX).
                        dma = 0x16682000
                        uart = 0x16620000
                        send_pa, recv_pa = 0x20410000, 0x20411000
                        call(f'write {send_pa:#x} 2 0x4341')
                        write(dma + 0x30, 1)
                        for offset, value in (
                            (0x100, send_pa), (0x104, uart),
                            (0x10c, (1 << 31) | (1 << 26) | 2),
                            (0x110, (1 << 15) | (1 << 11) | (4 << 6) | 1),
                        ):
                            write(dma + offset, value)
                        assert not read(dma + 0x04) & 1
                        write(uart + 0x48, 2)
                        assert micom.makefile('rb').read(2) == b'CA'
                        assert read(dma + 0x04) & 1
                        write(dma + 0x08, 1)
                        for offset, value in (
                            (0x120, uart), (0x124, recv_pa),
                            (0x12c, (1 << 31) | (1 << 27) | 2),
                            (0x130, (1 << 15) | (2 << 11) | (5 << 1) | 1),
                        ):
                            write(dma + offset, value)
                        # With FIFOs disabled the UART uses single DMA requests.
                        write(uart + 0x2c, 0x60)
                        write(uart + 0x48, 1)
                        micom.sendall(b'BC')
                        deadline = time.monotonic() + 1
                        while not read(dma + 0x04) & 2:
                            assert time.monotonic() < deadline, 'UART2 RX DMA timed out'
                            time.sleep(.001)
                        assert read(recv_pa) & 0xffff == 0x4342
                        assert read(uart + 0x18) & 0x10
                        write(dma + 0x08, 2)
                        assert not read(dma + 0x04) & 3
                        write(uart + 0x48, 0)
                        write(uart + 0x24, 26)
                        write(uart + 0x28, 3)
                        write(uart + 0x2c, 0x70)
                        write(uart + 0x38, 0x40)
                        write(dma + 0x124, recv_pa)
                        write(dma + 0x12c, (1 << 31) | (1 << 27) | 0xfff)
                        write(dma + 0x130, (1 << 15) | (2 << 11) | (5 << 1) | 1)
                        write(uart + 0x48, 1)
                        payload = b'DEFGHIJKLM'
                        micom.sendall(payload)
                        deadline = time.monotonic() + 1
                        while not read(uart + 0x40) & 0x40:
                            assert time.monotonic() < deadline, 'UART2 RX timeout interrupt missing'
                            time.sleep(.001)
                        write(uart + 0x48, 0)
                        transferred = 0xfff - (read(dma + 0x12c) & 0xfff)
                        assert 0 < transferred < len(payload)
                        prefix = bytes.fromhex(call(f'read {recv_pa:#x} {transferred}').split()[1][2:])
                        tail = bytes(read(uart) & 0xff for _ in payload[transferred:])
                        assert prefix + tail == payload
                        assert not read(uart + 0x3c) & 0x40
                        write(dma + 0x130, 0)
                        q.command('qom-set', {
                            'path': '/machine', 'property': 'start-virtual-welcome', 'value': True,
                        })
                        request = bytes(read(uart) & 0xff for _ in range(10))
                        assert request == bytes.fromhex('ff4dc300cd01000201be')
                        assert read(uart + 0x18) & 0x10
                        # Without firmware, the lightweight peer answers Android's
                        # startup request so Welcome can reach its connected path.
                        for byte in bytes.fromhex('ff8a01010101000174'):
                            write(uart, byte)
                        expected_startup = bytes.fromhex(
                            'ff018a018101009601000000010102c840051e222e02124b4b1500050502010101010101000000000000000000000000'
                            '0000000000000000000100000000000000222e010100140000020100100100000f010f000000ffffffffffffffff0000'
                            '00140000070000000000000000000f03000a0a000000000001000000000101030200010000000201000100000001000a'
                            '01f402010064006401f4ff02001b')
                        startup = []
                        deadline = time.monotonic() + 1
                        while len(startup) < len(expected_startup):
                            assert time.monotonic() < deadline, 'Android startup reply timed out'
                            if read(uart + 0x18) & 0x10:
                                time.sleep(.001)
                            else:
                                startup.append(read(uart) & 0xff)
                        assert bytes(startup) == expected_startup
                        assert read(uart + 0x18) & 0x10
                        # A valid SOC query gets no synthetic reply by default.
                        for byte in bytes.fromhex('ff8a0101019b0001ee'):
                            write(uart, byte)
                        assert read(uart + 0x18) & 0x10
                        # A bad checksum does not trigger the virtual cluster.
                        for byte in bytes.fromhex('ff8a010101fb0002018d'):
                            write(uart, byte)
                        assert read(uart + 0x18) & 0x10
                        # Welcome's exact 0x01fb option-info request does, even
                        # when every UART byte arrives in a separate MMIO write.
                        for byte in bytes.fromhex('ff8a010101fb0002018c'):
                            write(uart, byte)
                        automatic = bytes(read(uart) & 0xff for _ in range(10))
                        assert automatic == request
                        assert read(uart + 0x18) & 0x10
                        q.command('stop')
                    # JPU: neutral JPEG -> real planar samples; strides and padding.
                    call(f'write 0x20400000 {len(jpeg)} 0x{jpeg.hex()}')
                    jpu = 0x15180000
                    gic = 0x17301000
                    jpu_irq = 1 << 7  # INTID167 in GICD word5: SPI 135.
                    write(gic+0x8a4, 0x01010101)  # ITARGETSR164..167 -> CPU0.
                    write(gic+0x114, jpu_irq)  # GICD_ISENABLER5.
                    write(gic+0x294, jpu_irq)  # GICD_ICPENDR5.
                    assert not read(gic+0x214) & jpu_irq  # GICD_ISPENDR5.
                    for off, value in [(0x230,0x20400000),(0x14,0x100010),
                                       (0x34,0x20500000),(0x38,0x20510000),(0x3c,0x20520000),
                                       (0x64,32),(0x68,16),(0,1)]: write(jpu+off,value)
                    assert read(jpu+4) == 1
                    assert read(gic+0x214) & jpu_irq  # successful completion IRQ
                    # With no trailing bytes, decoding consumes through the final EOI marker.
                    assert read(jpu+0x118) == len(jpeg) * 8  # consumed bits
                    assert read(jpu+0x210) == 0x20400000 + len(jpeg)
                    assert read(0x20500000) == 0x80808080
                    assert read(0x20510000) == 0x80808080
                    assert read(0x20520000) == 0x80808080
                    assert read(0x20500010) == 0  # padding is not overwritten
                    write(jpu+4, 1)
                    assert read(jpu+4) == 0
                    write(gic+0x294, jpu_irq)
                    assert not read(gic+0x214) & jpu_irq  # W1C deasserts the level.
                    write(jpu+0x1c, 0x10)  # unsupported rotation -> explicit error
                    write(jpu, 1)
                    assert read(jpu+4) == 2
                    assert read(gic+0x214) & jpu_irq  # error IRQ
                    write(jpu+4, 2)
                    assert read(jpu+4) == 0
                    write(gic+0x294, jpu_irq)
                    assert not read(gic+0x214) & jpu_irq
                    # VIOC fixed conversion route with synthetic YUV444 planes.
                    call('memset 0x20600000 1280 0xa5')
                    rdma, wdma = 0x12001100, 0x12002b00
                    for off, value in [(8,0x100010),(12,0x20500000),(20,0x20500000),
                                       (24,0x20500000),(28,32|(32<<16)),(0,0x10000015)]:
                        write(rdma+off,value)
                    for off, value in [(8,0x100010),(12,0x20600000),(28,80),
                                       (0,0x1003000c)]: write(wdma+off,value)
                    assert not read(wdma+0x40) & 32
                    assert read(0x20600000) == 0xff808080
                    assert read(0x20600040) == 0xa5a5a5a5
                    q.command('cont')
                    deadline = time.monotonic() + 1
                    while not read(wdma+0x40) & 32:
                        assert time.monotonic() < deadline, 'WDMA3 completion timed out'
                        time.sleep(.001)
                    q.command('stop')
                    write(wdma+0x40, 32)
                    assert read(wdma+0x40) == 0
                    # CM4 SRAM and explicit configuration latches, no invented peer ACK.
                    for addr in (0x19080000,0x1909fffc,0x19000040,0x19100010,0x19100018):
                        write(addr,0x12345678)
                        assert read(addr) == 0x12345678
                    write(jpu, 1)  # Leave an error IRQ active across reset.
                    assert read(jpu+4) == 2
                    assert read(gic+0x214) & jpu_irq
                    q.command('system_reset')
                    for addr in (0x12380010,0x12480084,jpu+4,0x1200a0d4,0x1200a0d8,
                                 0x19000040,0x19100010,0x19100018): assert read(addr) == 0
                    assert not read(gic+0x214) & jpu_irq  # reset drives the level low
                q.command('quit')
                assert p.wait(timeout=5) == 0
            finally:
                if q: q.close()
                if p.poll() is None: p.kill(); p.wait()
    result = {'qemu_sha256': hashlib.sha256(a.qemu.read_bytes()).hexdigest(),
              'passed': ['HDMI control/status/PHY widths', 'eight empty I2C buses report NACK',
                         'GPA22 timed BSP reply, UART2 PIO, PL081 DMA, receive timeout, Android startup reply, and manual/automatic virtual cluster requests',
                         'JPU JPEG DMA, planar output, stride, consumed accounting, SPI-135 success/error IRQ, W1C, unsupported mode error and reset silence',
                         'VIOC YUV444 to RGB888 DMA, EOF, padding preservation',
                         'CM4 SRAM/configuration and device reset']}
    (out/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__': main()
