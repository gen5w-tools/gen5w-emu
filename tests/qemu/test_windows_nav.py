"""Check native Windows NAV injection through QMP and the actual UART2 RX FIFO.

Run with ``python -m tests.qemu.test_windows_nav PATH/TO/qemu-system-aarch64.exe``.
Only disposable TCG instances and a four-byte spin loader are used; no firmware,
OTP or disk is opened. This checks transport, not Android/NEMESIS behavior.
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

from tests.qemu.test_windows_display import Instance, TIMEOUT, stop


UART = 0x16620000
RX_EMPTY = 0x10
TAP = bytes.fromhex("ff408401870100030015aa ff408401870100030005ba")
WELCOME = bytes.fromhex("ff4dc300cd01000201be")


@contextmanager
def instance(qemu, root, label, *, micom=True, external=False, vehicle_peer=False):
    with ExitStack() as stack:
        listeners = []
        for _ in range(3 if external else 2):
            listener = stack.enter_context(socket.socket())
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(TIMEOUT)
            listeners.append(listener)
        log_path = root / f"{label}.log"
        log = stack.enter_context(log_path.open("wb"))
        machine = "gen5w-tcc803x-v1,diagnostic-psci=on"
        if micom:
            machine += ",diagnostic-micom=on"
        command = [str(qemu), "-M", machine, "-m", "4G", "-accel", "tcg,thread=single",
                   "-nodefaults", "-nic", "none", "-display", "none", "-serial", "none",
                   "-monitor", "none", "-S", "-qtest-log", str(root / f"{label}-qtest.log"),
                   "-device", f"loader,file={str(root / 'spin.bin').replace(',', ',,')},"
                   "addr=0x20000000,cpu-num=0,force-raw=on",
                   "-qtest", f"tcp:127.0.0.1:{listeners[0].getsockname()[1]}",
                   "-qmp", f"tcp:127.0.0.1:{listeners[1].getsockname()[1]}"]
        if vehicle_peer:
            command += ["-global", "gen5w-tcc803x-micom-bsp-test.vehicle-peer=on"]
        if external:
            command += ["-chardev", "null,id=micom-gpio", "-global",
                        "gen5w-tcc803x-micom-bsp-test.gpio-chardev=micom-gpio",
                        "-serial", "null",
                        "-serial", f"tcp:127.0.0.1:{listeners[2].getsockname()[1]}"]
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        stack.callback(stop, process)
        try:
            streams = []
            for index, listener in enumerate(listeners):
                peer, _ = listener.accept()
                stack.enter_context(peer)
                peer.settimeout(TIMEOUT)
                # The companion reads complete frames; QMP and qtest use unbuffered requests.
                streams.append(stack.enter_context(peer.makefile("rwb", buffering=-1 if index == 2 else 0)))
            assert "QMP" in json.loads(streams[1].readline())
            vm = Instance(*streams[:2], micom=streams[2] if external else None)
            vm.command("qmp_capabilities")
            yield vm
            vm.command("quit")
            assert process.wait(timeout=TIMEOUT) == 0
        except Exception:
            print(log_path.read_text(errors="replace"))
            raise


def qom_arguments(property="tap-nav", value=True):
    return {"path": "/machine", "property": property, "value": value}


def expect_error(vm, command, arguments, message):
    vm.qmp.write(json.dumps({"execute": command, "arguments": arguments}).encode() + b"\n")
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        response = json.loads(vm.qmp.readline())
        if "event" not in response:
            assert "error" in response, response
            assert message in response["error"]["desc"], response
            return
    raise TimeoutError(command)


def read(vm, offset=0):
    return int(vm.call(f"readl {UART + offset:#x}").split()[1], 0)


def configure_uart(vm):
    vm.call(f"writel {UART + 0x30:#x} 0x301")
    vm.call(f"writel {UART + 0x2c:#x} 0x70")


def wait_rx(vm):
    deadline = time.monotonic() + TIMEOUT
    while read(vm, 0x18) & RX_EMPTY:
        assert time.monotonic() < deadline, "UART2 receive timed out"
        time.sleep(.001)


def receive(vm, expected):
    received = bytearray()
    for _ in expected:
        wait_rx(vm)
        received.append(read(vm) & 0xff)
    assert received == expected, (received.hex(), expected.hex())
    assert read(vm, 0x18) & RX_EMPTY, "unexpected extra UART2 bytes"
    return received


def nav_checks(vm):
    configure_uart(vm)
    expect_error(vm, "qom-set", qom_arguments(value=False), "requires true")
    expect_error(vm, "qom-get", {"path": "/machine", "property": "tap-nav"}, "not readable")
    expect_error(vm, "qom-set", qom_arguments(), "running VM")
    vm.command("cont")
    assert read(vm, 0x18) & RX_EMPTY, "paused request leaked a key"

    # Without a guest reader, the 16-byte FIFO cannot drain a 22-byte tap.
    observed = bytearray()
    for _ in range(3):
        vm.command("qom-set", qom_arguments())
        expect_error(vm, "qom-set", qom_arguments(), "UART2 is not ready")
        expect_error(vm, "qom-set", qom_arguments(value=False), "requires true")
        expect_error(vm, "qom-set", qom_arguments("start-virtual-welcome"), "UART2 is not ready")
        observed.extend(receive(vm, TAP))
    assert observed == TAP * 3
    for offset in range(0, len(observed), 11):
        frame = observed[offset:offset + 11]
        checksum = 0
        for byte in frame[:-1]:
            checksum ^= byte
        assert frame[-1] == checksum, frame.hex()
        assert (frame[8] << 4) | (frame[9] & 15) == 5
        assert frame[9] >> 4 == (1 if offset % 22 == 0 else 0)

    # Existing Welcome traffic must survive a rejected NAV tap unchanged.
    vm.command("qom-set", qom_arguments("start-virtual-welcome"))
    vm.command("qom-set", qom_arguments("start-virtual-welcome"))
    expect_error(vm, "qom-set", qom_arguments(), "UART2 is not ready")
    receive(vm, WELCOME * 2)

    # Stop/resume preserves an accepted tap; paused clicks cannot add another.
    vm.command("qom-set", qom_arguments())
    wait_rx(vm)
    vm.command("stop")
    expect_error(vm, "qom-set", qom_arguments(), "running VM")
    vm.command("cont")
    receive(vm, TAP)

    # Reset discards both the partial FIFO contents and the remaining pair.
    vm.command("qom-set", qom_arguments())
    wait_rx(vm)
    vm.command("stop")
    vm.command("system_reset")
    configure_uart(vm)
    vm.command("cont")
    vm.command("qom-set", qom_arguments())
    receive(vm, TAP)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("qemu", type=Path)
    args = parser.parse_args()
    qemu = args.qemu.resolve()
    with tempfile.TemporaryDirectory(prefix="gen5w nav, ") as temporary:
        root = Path(temporary)
        (root / "spin.bin").write_bytes(struct.pack("<I", 0x14000000))
        with instance(qemu, root, "nav") as vm:
            nav_checks(vm)
        with instance(qemu, root, "no-micom", micom=False) as vm:
            assert not any(prop["name"] == "tap-nav"
                           for prop in vm.command("qom-list", {"path": "/machine"}))
            vm.command("cont")
            expect_error(vm, "qom-set", qom_arguments(), "not found")
        with instance(qemu, root, "external", external=True) as vm:
            configure_uart(vm)
            vm.command("cont")
            expect_error(vm, "qom-set", qom_arguments(), "external MICOM companion")
            assert read(vm, 0x18) & RX_EMPTY
            vm.command("qom-set", qom_arguments("start-virtual-welcome"))
            receive(vm, WELCOME)
    print("NAV UART bytes/checksums, three taps, busy/paused/false/missing/external rejection, "
          "Welcome preservation, stop/resume and pending reset passed.")


if __name__ == "__main__":
    main()
