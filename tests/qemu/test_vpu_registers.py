#!/usr/bin/env python3
"""VPU host-window init, widths, BUSY, IRQ SPI-134, mailbox and real H.264 decode."""
import argparse
import subprocess
import tempfile
from pathlib import Path
from test_supervisor import QMP, connect


GIC = 0x17301000
VPU = 0x15000000
IRQ_BIT = 1 << 6  # INTID166 in word5 (160..191): SPI-134
TARGET_WORD = GIC + 0x8a4  # ITARGETSR164..167
ENABLE_SET = GIC + 0x114  # ISENABLER5
PENDING = GIC + 0x214  # ISPENDR5
CLEAR_PENDING = GIC + 0x294  # ICPENDR5
VPU_IRQ_ENABLE = 0xe40b  # Vendor BIT init value; bit 3 is the global IRQ gate.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='g5w-vpu-') as directory:
        out = Path(directory)
        # Synthetic 16x16 gray H.264 IDR: no vendor image dependency.
        raw = out / 'gray.yuv'
        width, height = 16, 16
        raw.write_bytes(bytes([0x80]) * (width * height) +
                        bytes([0x80]) * (width * height // 4) +
                        bytes([0x80]) * (width * height // 4))
        h264 = out / 'gray.264'
        subprocess.run([
            'ffmpeg', '-hide_banner', '-loglevel', 'error',
            '-f', 'rawvideo', '-pix_fmt', 'yuv420p',
            '-s', f'{width}x{height}', '-i', str(raw),
            # NOTE: no -qp 0 lossless here: lossless forces High 4:4:4,
            # which real CODA firmware rejects (RETCODE_ERR_CHROMA_FORMAT).
            '-c:v', 'libx264', '-preset', 'ultrafast', '-qp', '10',
            '-frames:v', '1', '-f', 'h264', str(h264)], check=True)
        bitstream = h264.read_bytes()
        assert 64 <= len(bitstream) <= 1024 * 1024, len(bitstream)
        # Asymmetric 48x16 probe: pins the vendor 0x1c4 packing order
        # (LOW16 width, HIGH16 height) that mainline gets backwards.
        raw_w = out / 'wide.yuv'
        raw_w.write_bytes(bytes([0x80]) * (48 * 16) +
                          bytes([0x80]) * (48 * 16 // 4) +
                          bytes([0x80]) * (48 * 16 // 4))
        h264_w = out / 'wide.264'
        subprocess.run([
            'ffmpeg', '-hide_banner', '-loglevel', 'error',
            '-f', 'rawvideo', '-pix_fmt', 'yuv420p',
            '-s', '48x16', '-i', str(raw_w),
            '-c:v', 'libx264', '-preset', 'ultrafast', '-qp', '10',
            '-frames:v', '1', '-f', 'h264', str(h264_w)], check=True)
        bitstream_w = h264_w.read_bytes()
        assert 64 <= len(bitstream_w) <= 1024 * 1024, len(bitstream_w)
        process = subprocess.Popen([
            str(args.qemu.resolve()), '-M', 'gen5w-tcc803x-v1,diagnostic-psci=on',
            '-nodefaults', '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
            '-qtest', f'unix:{out}/qtest,server=on,wait=off',
            '-qmp', f'unix:{out}/qmp,server=on,wait=off'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        qmp = None
        channel = None
        try:
            qmp = QMP(out / 'qmp')
            channel = connect(out / 'qtest')
            stream = channel.makefile('rwb', buffering=0)

            def call(command):
                stream.write(command.encode() + b'\n')
                reply = stream.readline().decode().strip()
                assert reply.startswith('OK'), (command, reply)
                return reply

            def read(addr):
                return int(call(f'readl {addr:#x}').split()[1], 0)

            def write(addr, value):
                call(f'writel {addr:#x} {value:#x}')

            def vread(offset):
                return read(VPU + offset)

            def vwrite(offset, value):
                write(VPU + offset, value)

            def wait_idle(msg='PIC completion timed out'):
                # PIC completion is asynchronous (timer models decode
                # latency); poll BUSY clear with a generous timeout.
                import time as _time
                deadline = _time.monotonic() + 15
                while vread(0x160) != 0:
                    if _time.monotonic() > deadline:
                        raise AssertionError(msg)
                return True

            # Initialization: storage retention except completion/status paths.
            # 0x024 (SW_RESET) and 0x10f0 (GDI_BUS_CTRL) also have side
            # effects (INT_REASON/IRQ, GDI_BUS_STATUS), tested separately.
            special = {0x004, 0x00c, 0x010, 0x164, 0x024, 0x10f0}
            for offset in range(0, 0x200, 4):
                assert vread(offset) == 0, hex(offset)
                if offset in special:
                    continue
                vwrite(offset, 0x12340000 | offset)
                assert vread(offset) == 0x12340000 | offset, hex(offset)
            call('writeb 0x15000000 0xff')
            call('writew 0x15000000 0xffff')
            assert vread(0) == 0x12340000
            for offset in range(0, 0x200, 4):
                if offset in special:
                    continue
                vwrite(offset, 0)
                assert vread(offset) == 0, hex(offset)
            # Mailbox W1C / status RO behavior.
            vwrite(0x004, 0xffffffff)
            assert vread(0x004) == 0
            assert vread(0x010) == 0
            vwrite(0x010, 0xffffffff)
            assert vread(0x010) == 0
            for offset in (0x4a0, 0x59c, 0x3ffc):
                vwrite(offset, 0x87654321)
                assert vread(offset) == 0x87654321
            vwrite(0x160, 1)
            assert vread(0x160) == 1  # BUSY retained without RUN command.
            # Route SPI-134 to CPU0, enable, ensure silence.
            write(TARGET_WORD, 0x01010101)
            call(f'writel {ENABLE_SET:#x} {IRQ_BIT:#x}')
            call(f'writel {CLEAR_PENDING:#x} {IRQ_BIT:#x}')
            assert read(PENDING) & IRQ_BIT == 0
            # BIT firmware boot handshake: driver downloads via 0x004,
            # arms the IRQ, sets BUSY, releases with CODE_RUN; firmware
            # clears BUSY and reports boot-done via INT_STATUS/SPI-134.
            vwrite(0x004, 0xffffffff)
            vwrite(0x170, VPU_IRQ_ENABLE)
            vwrite(0x160, 1)
            vwrite(0x000, 1)
            assert vread(0x160) == 0
            assert vread(0x018) != 0
            assert vread(0x004) == 0
            assert vread(0x010) & 0x1
            assert vread(0x174) == 0x1  # firmware reports boot reason
            assert read(PENDING) & IRQ_BIT
            vwrite(0x00c, 0x1)
            vwrite(0x004, 0x1)
            call(f'writel {CLEAR_PENDING:#x} {IRQ_BIT:#x}')
            assert read(PENDING) & IRQ_BIT == 0
            # GDI front-end handshake: firmware's 0x11 to GDI_BUS_CTRL is
            # answered with bus-idle 0x77 in GDI_BUS_STATUS (mainline coda
            # reset poll); the vendor init spins on this before SEQ_INIT.
            assert vread(0x10f4) == 0
            vwrite(0x10f0, 0x11)
            assert vread(0x10f0) == 0x11
            assert vread(0x10f4) == 0x77
            # SW reset reports status/reason even while its IRQ is masked.
            # Bits 0/1 are not per-status enables: global enable bit 3 is clear.
            vwrite(0x00c, 0xffffffff)
            assert vread(0x174) == 0x1  # reason latches, not W1C'd away
            vwrite(0x170, 0x3)
            vwrite(0x024, 0x78)
            assert vread(0x174) == 0x1
            assert vread(0x010) & 0x1
            assert read(PENDING) & IRQ_BIT == 0
            # Enabling an already-pending status asserts the level IRQ;
            # disabling it deasserts the IRQ without clearing status/reason.
            vwrite(0x170, VPU_IRQ_ENABLE)
            assert read(PENDING) & IRQ_BIT
            vwrite(0x170, 0)
            assert read(PENDING) & IRQ_BIT == 0
            assert vread(0x010) & 0x1
            assert vread(0x174) == 0x1
            vwrite(0x170, VPU_IRQ_ENABLE)
            assert read(PENDING) & IRQ_BIT
            vwrite(0x00c, 0x1)
            call(f'writel {CLEAR_PENDING:#x} {IRQ_BIT:#x}')
            assert read(PENDING) & IRQ_BIT == 0
            assert vread(0x174) == 0x1  # W1C does not alter INT_REASON
            # SEQ_INIT parses real headers: BB_START/SIZE/OPTION like the
            # vendor driver programs, then RET_DEC_SEQ_* carries coded size.
            stream_base, y_base, cb_base, cr_base = 0x20400000, 0x20500000, 0x20510000, 0x20520000
            call(f'write {stream_base:#x} {len(bitstream)} 0x{bitstream.hex()}')
            for off, value in [(0x180, stream_base), (0x184, len(bitstream)),
                               (0x188, 0x2),
                               (0x168, 0), (0x16c, 0),
                               (0x160, 1), (0x164, 1)]:
                vwrite(off, value)
            assert vread(0x160) == 0
            assert vread(0x004) == 1
            assert vread(0x010) & 0x1
            assert vread(0x174) == 0x2  # CMD_DONE selects result readout
            assert vread(0x1c0) == 1  # RET_DEC_SEQ_SUCCESS
            assert vread(0x1c4) == (16 << 16) | 16  # coded size
            assert vread(0x1cc) == 4  # frame buffers needed
            assert vread(0x1ec) & 0xff == 66  # constrained baseline profile
            assert (vread(0x1ec) >> 16) & 0xff != 0  # level reported
            assert (vread(0x1ec) >> 23) & 0x3 == 0x1  # vendor SEQ gate
            assert read(PENDING) & IRQ_BIT
            vwrite(0x00c, 0x1)
            vwrite(0x004, 0x1)
            call(f'writel {CLEAR_PENDING:#x} {IRQ_BIT:#x}')
            assert read(PENDING) & IRQ_BIT == 0
            # Vendor 0x1c4 order probe: HIGH16 width, LOW16 height
            # (matches mainline CODA and the struct layout).
            # Uses its own bitstream address so the decode stream below
            # stays intact.
            probe_base = 0x20800000
            call(f'write {probe_base:#x} {len(bitstream_w)} 0x{bitstream_w.hex()}')
            for off, value in [(0x180, probe_base), (0x184, len(bitstream_w)),
                               (0x188, 0x2),
                               (0x168, 0), (0x16c, 0),
                               (0x160, 1), (0x164, 1)]:
                vwrite(off, value)
            assert vread(0x160) == 0
            assert vread(0x004) == 1
            assert vread(0x1c0) == 1
            assert vread(0x1c4) == (48 << 16) | 16  # HIGH16 width, LOW16 height
            assert vread(0x1d0) == 0  # no B-frames: no display delay
            assert read(PENDING) & IRQ_BIT
            vwrite(0x00c, 0x1)
            vwrite(0x004, 0x1)
            call(f'writel {CLEAR_PENDING:#x} {IRQ_BIT:#x}')
            assert read(PENDING) & IRQ_BIT == 0
            # Real decode: bitstream plus per-decode frame buffers.
            for off, value in [(0x180, stream_base), (0x184, len(bitstream)),
                               (0x188, y_base), (0x18c, cb_base), (0x190, cr_base),
                               (0x194, 32), (0x198, 16),
                               (0x168, 0), (0x16c, 0),
                               (0x160, 1), (0x164, 3)]:
                vwrite(off, value)
            wait_idle()  # async PIC completion clears BUSY
            assert vread(0x160) == 0
            assert vread(0x004) == 1  # mailbox done, not fabricated error
            assert vread(0x010) & 0x1  # INT_STATUS done
            assert vread(0x174) == 0x508  # PIC_DONE + output-ready (0x108 routes the vendor worker to GetOutputInfo)
            assert vread(0x1cc) == (1 << 6)  # progressive IDR
            # Shared SEQ/PIC words carry per-PIC indices after a produced
            # picture (GetOutputInfo copies 0x1c4 as the display index;
            # serving SEQ resolution there oopses the stock lib).
            # 0x1bc carries packed frame dims (HIGH16 width, LOW16 height).
            assert vread(0x1c4) == 0
            assert vread(0x1dc) == 0
            assert vread(0x1bc) == (16 << 16) | 16  # first PIC is the 16x16 stream
            assert read(PENDING) & IRQ_BIT  # SPI-134 asserted
            assert read(y_base) == 0x80808080
            assert read(cb_base) == 0x80808080
            assert read(cr_base) == 0x80808080
            assert read(y_base + 16) == 0  # stride padding not overwritten
            # Second decode uses different buffers (per-decode addresses).
            y2, cb2, cr2 = 0x20600000, 0x20610000, 0x20620000
            for off, value in [(0x4a0, stream_base), (0x4a4, len(bitstream)),
                               (0x4a8, y2), (0x4ac, cb2), (0x4b0, cr2),
                               (0x4b4, 32), (0x4b8, 16),
                               (0x180, 0), (0x184, 0), (0x188, 0),
                               (0x18c, 0), (0x190, 0),
                               (0x160, 1), (0x164, 3)]:
                vwrite(off, value)
            wait_idle()
            assert vread(0x004) == 1
            assert read(y2) == 0x80808080
            # SET_FRAME_BUF retention: registration at 0x190/0x194/0x198
            # with stride at 0x184 is latched; a later PIC_RUN with a
            # zeroed mailbox still decodes into the retained buffers
            # (guest zeroes the mailbox after registration; real firmware
            # behavior observed in the boot trace).
            y3, cb3, cr3 = 0x20700000, 0x20710000, 0x20720000
            for off, value in [(0x190, y3), (0x194, cb3), (0x198, cr3),
                               (0x184, 32), (0x180, 4),
                               (0x160, 1), (0x164, 4)]:
                vwrite(off, value)
            assert vread(0x004) == 1
            assert vread(0x010) & 0x1
            vwrite(0x00c, 0x1)
            vwrite(0x004, 0x1)
            call(f'writel {CLEAR_PENDING:#x} {IRQ_BIT:#x}')
            for off in (0x180, 0x184, 0x188, 0x18c, 0x190, 0x194, 0x198,
                        0x19c, 0x1a0, 0x1a4, 0x1b8, 0x1bc):
                vwrite(off, 0)
            for off in (0x4a0, 0x4a4, 0x4a8, 0x4ac, 0x4b0, 0x4b4, 0x4b8):
                vwrite(off, 0)
            call(f'writel 0x15000120 {stream_base:#x}')
            call(f'writel 0x15000124 {stream_base + len(bitstream):#x}')
            vwrite(0x160, 1)
            vwrite(0x164, 3)
            wait_idle()
            assert vread(0x004) == 1
            assert read(y3) == 0x80808080
            assert read(cb3) == 0x80808080
            # Interrupt clear deasserts the line (W1C paths).
            vwrite(0x00c, 0x1)
            vwrite(0x004, 0x1)
            assert vread(0x010) == 0
            assert vread(0x004) == 0
            call(f'writel {CLEAR_PENDING:#x} {IRQ_BIT:#x}')
            assert read(PENDING) & IRQ_BIT == 0
            # Register word-swapped Y/Cb/Cr triples through PARA_BUF.
            para, dpb = 0x21100000, 0x21200000
            stride = 0x40000
            for i in range(8):
                y = dpb + i * stride
                for plane, value in enumerate((y, y + 0x10000, y + 0x18000)):
                    word = (3 * i + plane) ^ 1
                    write(para + 4 * word, value)
            for off, value in ((0x108, para), (0x184, 32),
                               (0x180, 8), (0x160, 1), (0x164, 4)):
                vwrite(off, value)
            assert vread(0x004) == 1
            for expected in (3, 4):
                call(f'writel 0x15000120 {stream_base:#x}')
                call(f'writel 0x15000124 {stream_base + len(bitstream):#x}')
                vwrite(0x160, 1)
                vwrite(0x164, 3)
                wait_idle()
                assert vread(0x004) == 1
                assert vread(0x1c4) == expected
                assert vread(0x1dc) == expected
                assert vread(0x1cc) == (1 << 6)
                y = dpb + expected * stride
                assert read(y) == 0x80808080
                assert read(y + 0x10000) == 0x80808080
                assert read(y + 0x18000) == 0x80808080
                vwrite(0x00c, 1)
                vwrite(0x004, 1)
                call(f'writel {CLEAR_PENDING:#x} {IRQ_BIT:#x}')
            # Chroma interleave writes complete UV rows to Cb and leaves
            # the separate Cr output alone.
            vwrite(0x110, 4)
            call(f'writel 0x15000120 {stream_base:#x}')
            call(f'writel 0x15000124 {stream_base + len(bitstream):#x}')
            vwrite(0x160, 1)
            vwrite(0x164, 3)
            wait_idle()
            assert vread(0x1c4) == 5
            y = dpb + 5 * stride
            assert read(y + 0x10000 + 12) == 0x80808080
            assert read(y + 0x10000 + 32) == 0x80808080
            assert read(y + 0x18000) == 0
            vwrite(0x110, 0)
            vwrite(0x00c, 1)
            vwrite(0x004, 1)
            # Invalid bitstream reports real error, never fake success.
            vwrite(0x180, stream_base)
            vwrite(0x184, 16)
            vwrite(0x188, y_base)
            vwrite(0x18c, cb_base)
            vwrite(0x190, cr_base)
            vwrite(0x160, 1)
            vwrite(0x164, 3)
            wait_idle()
            assert vread(0x004) == 2
            assert vread(0x010) & 0x2
            assert vread(0x174) == 0x4000  # honest frame-error reason
            assert read(PENDING) & IRQ_BIT
            vwrite(0x00c, 0xffffffff)
            vwrite(0x004, 0xffffffff)
            call(f'writel {CLEAR_PENDING:#x} {IRQ_BIT:#x}')
            assert read(PENDING) & IRQ_BIT == 0
            # An empty ring with STREAM_END needs a successful result
            # readout so the vendor decoder can observe display index -1.
            vwrite(0x120, stream_base)
            vwrite(0x124, stream_base)
            vwrite(0x114, 0x14)
            for _ in range(2):
                vwrite(0x160, 1)
                vwrite(0x164, 3)
                wait_idle()
                assert vread(0x004) == 1
                assert vread(0x174) == 0x508
                assert vread(0x1d8) == 1
                assert vread(0x1c4) == 0xffffffff
                assert vread(0x1dc) == 0xffffffff
                assert vread(0x120) == stream_base
                assert read(PENDING) & IRQ_BIT
                vwrite(0x00c, 1)
                vwrite(0x004, 1)
                call(f'writel {CLEAR_PENDING:#x} {IRQ_BIT:#x}')
            qmp.command('system_reset')
            assert all(vread(offset) == 0 for offset in list(range(0, 0x200, 4)) + [0x4a0, 0x59c, 0x3ffc])
            assert read(PENDING) & IRQ_BIT == 0
            stream.close()
            qmp.command('quit')
            process.wait(timeout=5)
        finally:
            if channel:
                channel.close()
            if qmp:
                qmp.close()
            if process.poll() is None:
                process.kill()
                process.wait()
    print('VPU init, widths, BUSY, SPI-134 IRQ/status, mailbox 0x004, per-decode buffers and real H.264 frames passed')


if __name__ == '__main__':
    main()
