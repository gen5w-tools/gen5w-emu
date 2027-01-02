"""Native TC32 width and v2/v3 snapshot regression, without firmware or a display.

Run with ``python -m tests.qemu.test_windows_timer``. Supply --old to verify
loading a snapshot from the pre-counter-width runtime as well.
"""
import argparse
from pathlib import Path
import subprocess
import tempfile
import time

from tests.qemu.test_windows_display import instance


BASE = 0x14300080
# Gen5W requires 4 GiB of RAM; savevm/loadvm can exceed 5 s under host contention.
SNAPSHOT_TIMEOUT = 20


def write(vm, offset, value):
    vm.call(f"writel {BASE + offset:#x} {value:#x}")


def counts(vm):
    return tuple(int(vm.call(f"readl {BASE + offset:#x}").split()[1], 0)
                 for offset in (20, 16))


def configure(vm, main):
    vm.call("writel 0x140000d8 0x65000000")
    write(vm, 0, 32768)
    write(vm, 4, main)


def snapshot(vm, command):
    result = vm.command("human-monitor-command", {"command-line": command},
                        timeout=SNAPSHOT_TIMEOUT)
    assert result == "", (command, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixed", type=Path,
                        default=Path(".build/windows-runtime/qemu-system-aarch64.exe"))
    parser.add_argument("--old", type=Path)
    args = parser.parse_args()
    for binary in (args.fixed, args.old):
        if binary is not None and not binary.is_file():
            parser.error(f"missing QEMU binary: {binary}")
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="gen5w-timer-snapshot-") as directory:
        root = Path(directory)
        (root / "spin.bin").write_bytes(bytes.fromhex("00000014"))
        disk = root / "state.qcow2"
        subprocess.run([str(args.fixed.resolve().parent / "qemu-img.exe"), "create",
                        "-f", "qcow2", str(disk), "1M"], check=True,
                       capture_output=True, timeout=5)
        if args.old is not None:
            with instance(args.old.resolve(), root, "old", None,
                          snapshot_disk=disk) as (vm, _):
                configure(vm, 500000)
                assert counts(vm) == (15, 8480), counts(vm)
                snapshot(vm, "savevm timer-v2")
        with instance(args.fixed.resolve(), root, "fixed", None,
                      snapshot_disk=disk) as (vm, _):
            if args.old is not None:
                snapshot(vm, "loadvm timer-v2")
                assert counts(vm) == (15, 8480), counts(vm)
                print("PASS actual v2 snapshot loaded by v3 runtime")
            configure(vm, 500000)
            assert counts(vm) == (500000, 0), counts(vm)
            snapshot(vm, "savevm timer-v3")
            write(vm, 4, 1)
            assert counts(vm) == (1, 0), counts(vm)
            snapshot(vm, "loadvm timer-v3")
            assert counts(vm) == (500000, 0), counts(vm)
            print("PASS divided LOAD and actual v3 high-counter snapshot round-trip")
            write(vm, 4, 131071)
            write(vm, 0, (1 << 24) | 32768)
            vm.command("cont")
            try:
                time.sleep(.01)
            finally:
                vm.command("stop")
            main_count, _ = counts(vm)
            assert main_count > 131071, main_count
            print("PASS running counter crosses the former 131071 limit:", main_count)
    print(f"Completed in {time.monotonic() - started:.3f}s")


if __name__ == "__main__":
    main()
