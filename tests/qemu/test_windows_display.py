"""Native Windows controls for disabled-RDMA completion and the SDL pointer.

Run with ``python -m tests.qemu.test_windows_display`` on an interactive desktop.
Only disposable TCG instances and a four-byte spin loader are used. The test
focuses their SDL windows (caption-only clicks if needed), then restores the
host pointer and attempts to restore the original foreground window.
"""

import argparse
from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time


BASE = 0x12000000
UPDD = 1 << 3
SDEOF = 1 << 19
TIMEOUT = 5


class Instance:
    def __init__(self, qtest, qmp, *, qmp_peer=None, micom=None):
        self.qtest = qtest
        self.qmp = qmp
        self.qmp_peer = qmp_peer
        self.micom = micom

    def command(self, name, arguments=None, *, timeout=None):
        request = {"execute": name}
        if arguments is not None:
            request["arguments"] = arguments
        payload = json.dumps(request).encode() + b"\n"
        if timeout is not None:
            previous_timeout = self.qmp_peer.gettimeout()
            self.qmp_peer.settimeout(timeout)
        deadline = time.monotonic() + (TIMEOUT if timeout is None else timeout)
        try:
            written = self.qmp.write(payload)
            assert written == len(payload), (request, "incomplete QMP request", written)
            while (remaining := deadline - time.monotonic()) > 0:
                if timeout is not None:
                    self.qmp_peer.settimeout(remaining)
                line = self.qmp.readline()
                assert line.endswith(b"\n"), (request, "incomplete QMP response", line)
                if time.monotonic() >= deadline:
                    break
                response = json.loads(line)
                assert "error" not in response, (request, response)
                if "event" not in response:
                    assert "return" in response, (request, response)
                    return response["return"]
            raise TimeoutError(request)
        finally:
            if timeout is not None:
                self.qmp_peer.settimeout(previous_timeout)

    def call(self, command):
        self.qtest.write(command.encode() + b"\n")
        response = self.qtest.readline().decode().strip()
        assert response.startswith("OK"), (command, response)
        return response

    def read(self, offset):
        return int(self.call(f"readl {BASE + offset:#x}").split()[1], 0)

    def write(self, offset, value):
        self.call(f"writel {BASE + offset:#x} {value:#x}")

    def run_frames(self):
        self.command("cont")
        deadline = time.monotonic() + TIMEOUT
        try:
            for _ in range(3):
                self.write(0x50, 0x3f)
                while not self.read(0x50) & 8:
                    assert time.monotonic() < deadline, "no display VSF"
                    time.sleep(.001)
        finally:
            self.command("stop")


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=TIMEOUT)


@contextmanager
def instance(qemu, root, label, cursor, *, snapshot_disk=None):
    with ExitStack() as stack:
        listeners = []
        for _ in range(2):
            listener = stack.enter_context(socket.socket())
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(TIMEOUT)
            listeners.append(listener)
        log = stack.enter_context((root / f"{label}.log").open("wb"))
        command = [str(qemu), "-M", "gen5w-tcc803x-v1,display-strap=on", "-m", "4G",
                   "-accel", "tcg,thread=single", "-nodefaults", "-nic", "none",
                   "-display", "none" if cursor is None else f"sdl,gl=off,show-cursor={cursor}",
                   "-serial", "none", "-monitor", "none", "-S",
                   "-device", f"loader,file={str(root / 'spin.bin').replace(',', ',,')},"
                   "addr=0x20000000,cpu-num=0,force-raw=on",
                   "-qtest", f"tcp:127.0.0.1:{listeners[0].getsockname()[1]}",
                   "-qmp", f"tcp:127.0.0.1:{listeners[1].getsockname()[1]}"]
        if snapshot_disk is not None:
            command += ["-drive", "if=none,id=timer-snapshot,format=qcow2,file="
                        + str(snapshot_disk).replace(",", ",,")]
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        stack.callback(stop, process)
        streams = []
        for listener in listeners:
            peer, _ = listener.accept()
            stack.enter_context(peer)
            peer.settimeout(TIMEOUT)
            streams.append(stack.enter_context(peer.makefile("rwb", buffering=0)))
        assert "QMP" in json.loads(streams[1].readline())
        vm = Instance(*streams, qmp_peer=peer)
        vm.command("qmp_capabilities")
        assert any(mouse["absolute"] and mouse["current"]
                   for mouse in vm.command("query-mice")), "Gen5W touch input is absent"
        yield vm, process.pid
        vm.command("quit")
        process.wait(timeout=TIMEOUT)


def rdma_completion(vm, expected):
    # Same 1984x741 / 88.2 MHz stock timing as test_vioc_timing.py.
    for offset, value in ((0x0c, (3 << 16) | 1919),
                          (0x10, (29 << 16) | 29),
                          (0x14, (1 << 16) | 719),
                          (0x18, (8 << 16) | 9), (0x08, 0)):
        vm.write(offset, value)
    assert vm.read(0x400) == 0
    assert vm.read(0x428) == 0
    vm.write(0x400, 1 << 16)  # UPD with IEN already clear: the original failure.
    assert vm.read(0x428) == 0, "UPD completed before display VSF"
    vm.write(0, 0x101)
    vm.run_frames()
    completed = vm.read(0x428)
    assert completed == expected, ("completion", hex(completed), hex(expected))
    assert vm.read(0x400) & (1 << 16) == 0, "UPD was not consumed"
    vm.write(0x428, UPDD)
    retained = expected & SDEOF
    assert vm.read(0x428) == retained, "UPDD acknowledgement lost SDEOF"
    vm.run_frames()
    assert vm.read(0x428) == retained, "UPDD repeated without a request"
    vm.write(0x400, 1 << 16)
    assert vm.read(0x428) == retained, "repeated disabled UPD lost SDEOF"
    vm.run_frames()
    assert vm.read(0x428) == expected, "repeated UPD did not complete"
    return {"completion": hex(completed), "after_ack_and_later_frames": hex(retained)}


class CursorInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("hCursor", wintypes.HANDLE), ("ptScreenPos", wintypes.POINT)]


class Desktop:
    def __init__(self):
        self.api = ctypes.WinDLL("user32", use_last_error=True)
        self.enum_callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND,
                                               wintypes.LPARAM)
        signatures = {
            "SetProcessDPIAware": ([], wintypes.BOOL),
            "EnumWindows": ([self.enum_callback, wintypes.LPARAM], wintypes.BOOL),
            "GetWindowThreadProcessId": ([wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
            "IsWindowVisible": ([wintypes.HWND], wintypes.BOOL),
            "SetForegroundWindow": ([wintypes.HWND], wintypes.BOOL),
            "GetWindowRect": ([wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
            "SendMessageTimeoutW": ([wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                     wintypes.LPARAM, wintypes.UINT, wintypes.UINT,
                                     ctypes.POINTER(ctypes.c_size_t)], wintypes.LPARAM),
            "mouse_event": ([wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                             wintypes.DWORD, ctypes.c_size_t], None),
            "GetForegroundWindow": ([], wintypes.HWND),
            "GetClassNameW": ([wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            "SetWindowPos": ([wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, wintypes.UINT], wintypes.BOOL),
            "GetClientRect": ([wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
            "ClientToScreen": ([wintypes.HWND, ctypes.POINTER(wintypes.POINT)], wintypes.BOOL),
            "GetCursorPos": ([ctypes.POINTER(wintypes.POINT)], wintypes.BOOL),
            "SetCursorPos": ([ctypes.c_int, ctypes.c_int], wintypes.BOOL),
            "WindowFromPoint": ([wintypes.POINT], wintypes.HWND),
            "GetAncestor": ([wintypes.HWND, wintypes.UINT], wintypes.HWND),
            "GetCursorInfo": ([ctypes.POINTER(CursorInfo)], wintypes.BOOL),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.api, name)
            function.argtypes = arguments
            function.restype = result
        self.check(self.api.SetProcessDPIAware())

    @staticmethod
    def check(result):
        if not result:
            raise ctypes.WinError(ctypes.get_last_error())

    def focus(self, hwnd, pid):
        self.api.SetForegroundWindow(hwnd)
        if self.api.GetForegroundWindow() == hwnd:
            return
        # Windows foreground locking can require an actual non-client click.
        rect = wintypes.RECT()
        self.check(self.api.GetWindowRect(hwnd, ctypes.byref(rect)))
        client = wintypes.POINT()
        self.check(self.api.ClientToScreen(hwnd, ctypes.byref(client)))
        point = wintypes.POINT((rect.left + rect.right) // 2,
                              (rect.top + client.y) // 2)
        self.check(self.api.SetCursorPos(point.x, point.y))
        owner = wintypes.DWORD()
        self.api.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        assert owner.value == pid, "refusing to click another process"
        assert self.api.GetAncestor(self.api.WindowFromPoint(point), 2) == hwnd
        hit = ctypes.c_size_t()
        position = (point.x & 0xffff) | ((point.y & 0xffff) << 16)
        self.check(self.api.SendMessageTimeoutW(hwnd, 0x84, 0, position, 2,
                                               1000, ctypes.byref(hit)))
        assert hit.value == 2, ("refusing non-caption click", hit.value)
        try:
            self.api.mouse_event(2, 0, 0, 0, 0)
        finally:
            self.api.mouse_event(4, 0, 0, 0, 0)
        deadline = time.monotonic() + TIMEOUT
        while self.api.GetForegroundWindow() != hwnd and time.monotonic() < deadline:
            time.sleep(.01)
        assert self.api.GetForegroundWindow() == hwnd, "desktop refused SDL focus"

    def observe(self, pid, visible):
        windows = []

        @self.enum_callback
        def collect(hwnd, _):
            owner = wintypes.DWORD()
            self.api.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            name = ctypes.create_unicode_buffer(128)
            self.api.GetClassNameW(hwnd, name, len(name))
            if owner.value == pid and self.api.IsWindowVisible(hwnd) and name.value.startswith("SDL"):
                windows.append(hwnd)
            return True

        deadline = time.monotonic() + TIMEOUT
        while not windows and time.monotonic() < deadline:
            self.check(self.api.EnumWindows(collect, 0))
            if not windows:
                time.sleep(.02)
        assert len(windows) == 1, ("expected one disposable SDL window", windows)
        hwnd = windows[0]
        # Raise only our disposable window; never click guest content.
        self.check(self.api.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x53))
        self.focus(hwnd, pid)
        rect = wintypes.RECT()
        self.check(self.api.GetClientRect(hwnd, ctypes.byref(rect)))
        assert rect.right > 0 and rect.bottom > 0, "empty SDL client surface"
        point = wintypes.POINT(rect.right // 2, rect.bottom // 2)
        self.check(self.api.ClientToScreen(hwnd, ctypes.byref(point)))
        self.check(self.api.SetCursorPos(point.x, point.y))
        # Exercise SDL's input handler with motion, not only a cursor warp.
        self.api.mouse_event(1, 1, 0, 0, 0)
        info = CursorInfo()
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            time.sleep(.03)
            info.cbSize = ctypes.sizeof(info)
            self.check(self.api.GetCursorInfo(ctypes.byref(info)))
            hovered = self.api.GetAncestor(self.api.WindowFromPoint(info.ptScreenPos), 2)
            if hovered == hwnd and bool(info.flags & 1) == visible:
                assert not visible or info.hCursor, "visible cursor has no native handle"
                return {"visible": visible, "cursor_flags": info.flags,
                        "hovered_disposable_sdl": True,
                        "client_size": [rect.right, rect.bottom]}
        raise AssertionError(("native cursor state", visible, info.flags,
                              "hovered", hovered, "expected", hwnd,
                              "foreground", self.api.GetForegroundWindow(),
                              "pointer", info.ptScreenPos.x, info.ptScreenPos.y,
                              "target", point.x, point.y))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old", type=Path, help="Optional pre-fix binary for the negative control.")
    parser.add_argument("--fixed", type=Path, default=Path(".build/windows-runtime/qemu-system-aarch64.exe"))
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("requires native Windows and an interactive desktop")
    for binary in (args.old, args.fixed):
        if binary is not None and not binary.is_file():
            parser.error(f"missing QEMU binary: {binary}")
    cases = [("fixed_off", args.fixed, "off", UPDD | SDEOF),
             ("fixed_on", args.fixed, "on", UPDD | SDEOF)]
    if args.old is not None:
        cases.insert(0, ("old_off", args.old, "off", UPDD))
    desktop = Desktop()
    original = wintypes.POINT()
    desktop.check(desktop.api.GetCursorPos(ctypes.byref(original)))
    foreground = desktop.api.GetForegroundWindow()
    started = time.monotonic()
    result = {}
    try:
        with tempfile.TemporaryDirectory(prefix="gen5w-windows-display-") as directory:
            root = Path(directory)
            (root / "spin.bin").write_bytes(bytes.fromhex("00000014"))
            for label, binary, cursor, expected in cases:
                began = time.monotonic()
                try:
                    with instance(binary.resolve(), root, label, cursor) as (vm, pid):
                        result[label] = rdma_completion(vm, expected)
                        result[label]["cursor"] = desktop.observe(pid, cursor == "on")
                except Exception:
                    print((root / f"{label}.log").read_text(errors="replace")[-2000:], file=sys.stderr)
                    raise
                result[label]["seconds"] = round(time.monotonic() - began, 3)
    finally:
        desktop.check(desktop.api.SetCursorPos(original.x, original.y))
        restored = wintypes.POINT()
        desktop.check(desktop.api.GetCursorPos(ctypes.byref(restored)))
        result["cursor_restored"] = (restored.x, restored.y) == (original.x, original.y)
        if foreground:
            desktop.api.SetForegroundWindow(foreground)
        result["foreground_restored"] = desktop.api.GetForegroundWindow() == foreground
        assert result["cursor_restored"], "host pointer was not restored"
    result["seconds"] = round(time.monotonic() - started, 3)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
