#!/usr/bin/env python3
"""Drive the stock DT audio MMIO paths and verify the actual host PCM."""
import argparse
from functools import reduce
from operator import xor
from pathlib import Path
import struct
import subprocess
import tempfile
import time
import wave

from test_supervisor import QMP, connect


I2S = 0x16200000
SPDIF = 0x16800000
CHMUX = 0x16051000
GIC_PENDING = 0x1730120C
BUFFER = 0x20100000
SAMPLE = struct.pack("<hh", 12000, -9000)


def run(qemu, root, path, inputs, base, channel, mux, port, gate, enable, bsp=False):
    wav = root / f"{path}-{inputs}.wav"
    spin = root / "spin.bin"
    spin.write_bytes(struct.pack("<I", 0x14000000))  # AArch64 b .
    cmd = [
        str(qemu), "-M", f"gen5w-tcc803x-v1,diagnostic-psci=on,audio-path={path},audio-inputs={inputs},"
                        "audio-audiodev=pcm,board-adc-hw=700",
        "-nodefaults", "-display", "none", "-serial", "none", "-monitor", "none", "-S",
        "-device", f"loader,file={spin},addr=0x20000000,cpu-num=0,force-raw=on",
        "-audiodev", f"wav,id=pcm,path={wav}",
        "-qmp", f"unix:{root}/qmp,server=on,wait=off",
        "-qtest", f"unix:{root}/qtest,server=on,wait=off",
    ]
    if bsp:
        cmd[2] += ",diagnostic-micom=on"
        for setting, value in (("vehicle-code", 0xe8), ("country-code", 1), ("engine-type", 2)):
            cmd += ["-global", f"gen5w-tcc803x-micom-bsp-test.{setting}={value}"]
    with (root / f"{path}-{inputs}.log").open("w") as log:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
        try:
            with connect(root / "qtest") as peer:
                qmp = QMP(root / "qmp")
                try:
                    stream = peer.makefile("rwb", buffering=0)

                    def call(command):
                        stream.write(command.encode() + b"\n")
                        reply = stream.readline().decode().strip()
                        assert reply.startswith("OK"), (command, reply)
                        return reply.split()[1:]

                    def read(addr):
                        return int(call(f"readl {addr:#x}")[0], 0)

                    def write(addr, value):
                        call(f"writel {addr:#x} {value:#x}")

                    def wait_pending(addr, bits):
                        deadline = time.monotonic() + 5
                        while read(addr) & bits != bits:
                            assert time.monotonic() < deadline, (hex(addr), hex(read(addr)))
                            time.sleep(.002)

                    def setup(dma, ch, position, count_reg, buf=BUFFER):
                        write(dma + 0x38, (3 << (2 * ch)) | (3 << (8 + 2 * ch)) | (1 << (16 + ch)))
                        write(dma + count_reg, 0x80000000 | (4096 // 4 - 1))
                        write(dma + position + 0x4, 4)
                        write(dma + position + 0x8, 512 // 32 - 1)
                        write(dma + position, buf)
                        write(dma + 0x78, (1 << (28 + ch)) | (1 << (12 + ch)) | (1 << ch))

                    # Override drives the actual AIN3 conversion.
                    write(0x1b700000, 1 << 3)
                    assert read(0x1b700000) & 0x80000000
                    assert read(0x1b700080) & 0xfff == 700
                    for bank in (0x16100000, 0x16200000, 0x16700000, 0x16800000,
                                 0x16a00000, 0x16b00000, 0x16c00000):
                        write(bank + 0x88, bank)
                        assert read(bank + 0x88) == bank

                    for offset in range(0, 4096, 512):
                        call(f"write {BUFFER + offset:#x} 512 0x{(SAMPLE * 128).hex()}")
                    write(mux, port)
                    position = 0x40 + 0x10 * channel
                    setup(base, channel, position, 0x88 + 0x8 * channel)
                    spi = 82 if channel == 0 else 94
                    irq = 1 << (spi % 32)
                    write(0x1730110c, irq)
                    qmp.command("cont")
                    if bsp:
                        uart = 0x16620000
                        write(uart + 0x30, 0x301)
                        write(uart + 0x2c, 0x70)
                        write(0x14200004, 1 << 22)
                        write(0x14200000, 1 << 22)
                        reply = bytearray()
                        while len(reply) < 8:
                            deadline = time.monotonic() + 2
                            while read(uart + 0x18) & 0x10:
                                assert time.monotonic() < deadline, "BSP reply timed out"
                                time.sleep(.001)
                            reply.append(read(uart) & 0xff)
                        assert reply[:7] == bytes.fromhex("62 73 70 e8 01 50 80")
                        assert reduce(xor, reply) == 0
                        write(0x14200000, 0)
                    time.sleep(.01)
                    assert read(base + position + 0xc) == BUFFER
                    if channel == 0:
                        write(I2S + 0x1050, 1 << 20)
                        write(gate, enable)
                        time.sleep(.01)
                        assert read(base + position + 0xc) == BUFFER
                        assert read(I2S + 0x1050) == 1 << 20
                        write(I2S + 0x1050, 0)
                    else:
                        write(gate, enable)
                    bits = 0x11 << channel
                    wait_pending(base + 0x7c, bits)
                    assert read(GIC_PENDING) & irq
                    # Crossing the ring boundary keeps the current address in range.
                    time.sleep(.08)
                    write(gate, 0)
                    position_value = read(base + position + 0xc)
                    assert BUFFER <= position_value < BUFFER + 4096
                    write(base + 0x7c, bits)
                    time.sleep(.01)
                    assert read(base + 0x7c) & bits == 0
                    assert read(GIC_PENDING) & irq == 0
                    assert read(base + position + 0xc) == position_value

                    # Capture completes periods and transfers silence.
                    call(f"write {BUFFER:#x} 512 0x{'ff' * 512}")
                    setup(I2S, 2, 0, 0x8c)
                    write(I2S + 0x1040, 1 << 13)
                    wait_pending(I2S + 0x7c, 0x44)
                    chunk = call(f"read {BUFFER:#x} 512")[0]
                    assert int(chunk, 16) == 0
                    qmp.command("stop")
                    qmp.command("system_reset")
                    assert read(I2S + 0x78) == read(SPDIF + 0x78) == 0
                    qmp.command("quit")
                    assert proc.wait(timeout=5) == 0
                finally:
                    qmp.close()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    with wave.open(str(wav)) as audio:
        assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (2, 2, 44100)
        return audio.readframes(audio.getnframes())


def run_microphone(qemu, root, backend):
    """A capture-only machine follows the stock I2S3 mono address-count setup."""
    spin = root / "spin.bin"
    spin.write_bytes(struct.pack("<I", 0x14000000))
    cmd = [
        str(qemu), "-M", "gen5w-tcc803x-v1,diagnostic-psci=on,microphone-audiodev=mic",
        "-audiodev", backend or "none,id=mic", "-nodefaults", "-display", "none",
        "-serial", "none", "-monitor", "none", "-S",
        "-device", f"loader,file={spin},addr=0x20000000,cpu-num=0,force-raw=on",
        "-qmp", f"unix:{root}/qmp,server=on,wait=off",
        "-qtest", f"unix:{root}/qtest,server=on,wait=off",
        "-qtest-log", "/dev/null",
    ]
    with (root / "microphone.log").open("w") as log:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
        try:
            with connect(root / "qtest") as peer:
                qmp = QMP(root / "qmp")
                try:
                    stream = peer.makefile("rwb", buffering=0)

                    def call(command):
                        stream.write(command.encode() + b"\n")
                        reply = stream.readline().decode().split()
                        assert reply and reply[0] == "OK", (command, reply)
                        return reply[1:]

                    def write(addr, value):
                        call(f"writel {addr:#x} {value:#x}")

                    def read(addr):
                        return int(call(f"readl {addr:#x}")[0], 0)

                    def samples():
                        data = bytes.fromhex(call(f"read {BUFFER:#x} 4096")[0][2:])
                        return struct.unpack("<2048h", data)

                    for offset in range(0, 4096, 512):
                        call(f"write {BUFFER + offset:#x} 512 0x{'ff' * 512}")
                    write(I2S + 0x00, BUFFER + 4096)  # Guest driver's dummy buffer.
                    write(I2S + 0x28, BUFFER)        # Actual mono ring.
                    write(I2S + 0x04, 4)
                    write(I2S + 0x08, 15)
                    write(I2S + 0x8c, (1 << 31) | (8192 // 4 - 1))
                    write(I2S + 0x38, (3 << 4) | (3 << 12) | (1 << 18))
                    write(I2S + 0x78, (1 << 30) | (1 << 18) | (1 << 14) | (1 << 2))
                    write(I2S + 0x1050, 1 << 21)
                    write(I2S + 0x1040, 1 << 13)
                    qmp.command("cont")
                    time.sleep(.02)
                    assert read(I2S + 0x2c) == BUFFER

                    write(I2S + 0x1050, 0)
                    deadline = time.monotonic() + 5
                    while read(I2S + 0x7c) & 0x44 != 0x44:
                        assert time.monotonic() < deadline, "I2S RX period IRQ timed out"
                        time.sleep(.002)
                    time.sleep(.12)
                    assert not any(samples()), "Disconnected I2S mux must receive silence"

                    write(CHMUX + 0x60, 1 << 4)
                    if backend:
                        deadline = time.monotonic() + 5
                        while not any(abs(sample) > 100 for sample in samples()):
                            assert time.monotonic() < deadline, "No host PCM reached I2S3"
                            time.sleep(.02)
                    else:
                        time.sleep(.12)
                        assert not any(samples()), "A silent input backend must supply zero PCM"

                    qmp.command("stop")
                    position = read(I2S + 0x2c)
                    assert BUFFER <= position < BUFFER + 4096
                    time.sleep(.04)
                    assert read(I2S + 0x2c) == position
                    qmp.command("cont")
                    write(CHMUX + 0x60, 0)
                    time.sleep(.12)
                    assert not any(samples()), "Disconnect must return RX to silence"
                    qmp.command("quit")
                    assert proc.wait(timeout=5) == 0
                finally:
                    qmp.close()
        except Exception:
            for line in (root / "microphone.log").read_text().splitlines()[-25:]:
                print(line[:160])
            raise
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("qemu", type=Path)
    parser.add_argument("--microphone-audiodev", help="Input backend with id=mic and a live test signal")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="g5w-audio-") as tmp:
        root = Path(tmp)
        pcm = run(args.qemu.resolve(), root, "internal", 1, I2S, 0,
                  CHMUX + 0x60, 1 << 4, I2S + 0x1040, 1 << 14, bsp=True)
        assert SAMPLE * 128 in pcm, "I2S must reach the internal output"
        pcm = run(args.qemu.resolve(), root, "external", 2, SPDIF, 1,
                  CHMUX + 0x70, 1 << 2, SPDIF + 0x2004, 1)
        assert SAMPLE * 128 in pcm, "SPDIF must reach the external output"
        pcm = run(args.qemu.resolve(), root, "external", 1, SPDIF, 1,
                  CHMUX + 0x70, 1 << 2, SPDIF + 0x2004, 1)
        assert not any(pcm), "Input selection must leave guest DMA running with a silent sink"
        pcm = run(args.qemu.resolve(), root, "internal", 3, I2S, 0,
                  CHMUX + 0x60, 1 << 5, I2S + 0x1040, 1 << 14)
        assert not any(pcm), "An unconnected mux port must leave the sink silent"
        run_microphone(args.qemu.resolve(), root, args.microphone_audiodev)
    print("Audio DMA, ADC straps, BSP identity, IRQ acknowledgement, capture, and WAV routing passed.")


if __name__ == "__main__":
    main()
