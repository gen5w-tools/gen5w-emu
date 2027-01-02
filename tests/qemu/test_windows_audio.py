"""Check native Windows audio initialization and actual modeled PCM without firmware.

Run with ``python -m tests.qemu.test_windows_audio PATH/TO/qemu-system-aarch64.exe``
with Gen5WWindowsCore.exe next to QEMU.
SDL audio is initialized while paused; synthetic PCM goes only to disposable
WAV files, never the speakers. This does not establish live guest audibility.
"""

import argparse
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import time
import wave

from supervisor.windows.core import request
from tests.qemu.test_windows_display import Instance, TIMEOUT, stop


I2S = 0x16200000
SPDIF = 0x16800000
CHMUX = 0x16051000
BUFFER = 0x20100000
SAMPLE = struct.pack("<hh", 12000, -9000)


def qemu_path(path):
    return str(path).replace(",", ",,")


@contextmanager
def instance(qemu, root, label, *, audio, wav=None):
    rom = qemu.parent / "bootrom_r5.bin"
    launch = request(qemu.parent, "qemuArguments",
                     rom=str(rom if rom.is_file() else root / "spin.bin"),
                     overlay=str(root / "unused-overlay"), otp=str(root / "unused-otp"),
                     logs=str(root), audio=audio)["argv"]
    # Keep the launcher's audio settings, but never open a ROM, OTP or disk.
    fields = launch[launch.index("-M") + 1].split(",")
    machine = ",".join([fields[0], "diagnostic-psci=on"] + [
        field for field in fields[1:] if field.startswith("audio-")])
    with ExitStack() as stack:
        listeners = []
        for _ in range(2):
            listener = stack.enter_context(socket.socket())
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(TIMEOUT)
            listeners.append(listener)
        log_path = root / f"{label}.log"
        log = stack.enter_context(log_path.open("wb"))
        command = [str(qemu), "-M", machine, "-m", "4G", "-accel", "tcg,thread=single",
                   "-nodefaults", "-nic", "none", "-display", "none", "-serial", "none",
                   "-monitor", "none", "-S", "-qtest-log", str(root / f"{label}-qtest.log"),
                   "-device", f"loader,file={qemu_path(root / 'spin.bin')},"
                   "addr=0x20000000,cpu-num=0,force-raw=on",
                   "-qtest", f"tcp:127.0.0.1:{listeners[0].getsockname()[1]}",
                   "-qmp", f"tcp:127.0.0.1:{listeners[1].getsockname()[1]}"]
        if audio:
            backend = launch[launch.index("-audiodev") + 1]
            if wav is not None:
                backend = backend.replace("sdl,", "wav,", 1) + f",path={qemu_path(wav)}"
            command += ["-audiodev", backend]
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        stack.callback(stop, process)
        try:
            streams = []
            for listener in listeners:
                peer, _ = listener.accept()
                stack.enter_context(peer)
                peer.settimeout(TIMEOUT)
                streams.append(stack.enter_context(peer.makefile("rwb", buffering=0)))
            assert "QMP" in json.loads(streams[1].readline())
            vm = Instance(*streams)
            vm.command("qmp_capabilities")
            yield vm
            vm.command("quit")
            assert process.wait(timeout=TIMEOUT) == 0
        except Exception:
            print(log_path.read_text(errors="replace"))
            raise
    text = log_path.read_text(errors="replace")
    assert "Could not" not in text and "audio: Failed" not in text, text


def read(vm, address):
    return int(vm.call(f"readl {address:#x}").split()[1], 0)


def write(vm, address, value):
    vm.call(f"writel {address:#x} {value:#x}")


def wait_period(vm, address, bits):
    deadline = time.monotonic() + TIMEOUT
    while read(vm, address) & bits != bits:
        assert time.monotonic() < deadline, "audio DMA period timed out"
        time.sleep(.002)


def pcm(qemu, root, label, base, channel, mux, port, gate, enable):
    wav = root / f"{label}.wav"
    with instance(qemu, root, label, audio=True, wav=wav) as vm:
        for offset in range(0, 4096, 512):
            vm.call(f"write {BUFFER + offset:#x} 512 0x{(SAMPLE * 128).hex()}")
        write(vm, mux, port)
        write(vm, base + 0x38, (3 << (2 * channel)) | (3 << (8 + 2 * channel)) |
              (1 << (16 + channel)))
        write(vm, base + 0x88 + 8 * channel, 0x80000000 | (4096 // 4 - 1))
        position = 0x40 + 0x10 * channel
        write(vm, base + position + 4, 4)
        write(vm, base + position + 8, 512 // 32 - 1)
        write(vm, base + position, BUFFER)
        write(vm, base + 0x78, (1 << (28 + channel)) | (1 << (12 + channel)) | (1 << channel))
        write(vm, gate, enable)
        vm.command("cont")
        wait_period(vm, base + 0x7c, 0x11 << channel)
        time.sleep(.12)
        write(vm, gate, 0)
        current = read(vm, base + position + 12)
        assert BUFFER <= current < BUFFER + 4096

        # Even when the guest requests its microphone DMA, no host input is bound.
        vm.call(f"write {BUFFER:#x} 512 0x{'ff' * 512}")
        write(vm, I2S + 0x38, (3 << 4) | (3 << 12) | (1 << 18))
        write(vm, I2S + 0x8c, 0x80000000 | (4096 // 4 - 1))
        write(vm, I2S + 4, 4)
        write(vm, I2S + 8, 512 // 32 - 1)
        write(vm, I2S, BUFFER)
        write(vm, CHMUX + 0x60, 1 << 4)
        write(vm, I2S + 0x78, (1 << 30) | (1 << 14) | 4)
        write(vm, I2S + 0x1040, 1 << 13)
        wait_period(vm, I2S + 0x7c, 0x44)
        assert int(vm.call(f"read {BUFFER:#x} 512").split()[1], 16) == 0
        vm.command("stop")
    with wave.open(str(wav)) as captured:
        assert (captured.getnchannels(), captured.getsampwidth(), captured.getframerate()) == (2, 2, 44100)
        assert SAMPLE * 128 in captured.readframes(captured.getnframes()), label


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("qemu", type=Path)
    args = parser.parse_args()
    qemu = args.qemu.resolve()
    with tempfile.TemporaryDirectory(prefix="gen5w audio, ") as temporary:
        root = Path(temporary)
        (root / "spin.bin").write_bytes(struct.pack("<I", 0x14000000))
        for enabled in (False, True):
            with instance(qemu, root, "sdl" if enabled else "off", audio=enabled) as vm:
                devices = vm.command("human-monitor-command", {"command-line": "info qtree"})
                assert ("dev: gen5w-tcc803x-audio," in devices) == enabled
        pcm(qemu, root, "i2s", I2S, 0, CHMUX + 0x60, 1 << 4, I2S + 0x1040, 1 << 14)
        pcm(qemu, root, "spdif", SPDIF, 1, CHMUX + 0x70, 1 << 2, SPDIF + 0x2004, 1)
    print("Silent-off and SDL initialization, I2S/SPDIF PCM WAV output, and silent capture passed.")


if __name__ == "__main__":
    main()
