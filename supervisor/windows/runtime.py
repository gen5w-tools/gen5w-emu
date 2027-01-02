"""Native QEMU lifecycle and persistent, copy-on-write Windows VM storage."""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import platform
import queue
import re
import subprocess
import tempfile
import threading
import time
import uuid

from supervisor.windows.core import request


_QEMU = "qemu-system-aarch64.exe"
QMP_TIMEOUT = 15
STOP_TIMEOUT = 8
REAP_TIMEOUT = 1


def host_cpu_name() -> str:
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
                return str(winreg.QueryValueEx(key, "ProcessorNameString")[0])
        except OSError:
            pass
    return platform.processor()


def host_affinity_mask(cpu_name: str, logical: int | None) -> int | None:
    # 7950X3D CCD0 is logical processors 0-15; TCG pays for cross-CCD L3 misses.
    if "7950X3D" in cpu_name.upper() and (logical or 0) >= 16:
        return 0xFFFF
    return None


def tune_windows_process(process: subprocess.Popen) -> str:
    if os.name != "nt":
        return "host tuning skipped: not Windows"
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.SetPriorityClass.restype = wintypes.BOOL
    kernel32.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
    kernel32.SetProcessAffinityMask.restype = wintypes.BOOL
    handle = int(process._handle)
    notes = []
    if kernel32.SetPriorityClass(handle, 0x00000080):
        notes.append("priority high")
    else:
        notes.append("priority unchanged")
    mask = host_affinity_mask(host_cpu_name(), os.cpu_count())
    if mask is None:
        notes.append("affinity unchanged")
    elif kernel32.SetProcessAffinityMask(handle, mask):
        notes.append(f"affinity {mask:#x}")
    else:
        notes.append("affinity unchanged")
    return "host tuning: " + ", ".join(notes)


def gps_coordinate(value, name: str, minimum: float, maximum: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{name} must be a number.") from exc
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise RuntimeError(f"{name} must be between {minimum} and {maximum}.")
    return number


def vehicle_int(value, name: str, minimum: int, maximum: int, step: int = 1) -> int:
    try:
        number = int(str(value).strip(), 10)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{name} must be a whole number.") from exc
    if number < minimum or number > maximum or number % step:
        if step == 1:
            raise RuntimeError(f"{name} must be between {minimum} and {maximum}.")
        raise RuntimeError(f"{name} must be {minimum}..{maximum} in steps of {step}.")
    return number


class Emulator:
    """start/stop/tap_nav may block; run them on a worker. poll never waits."""

    def __init__(self, runtime_dir: Path, state_dir: Path):
        self.runtime_dir = Path(runtime_dir).resolve()
        self.state_dir = Path(state_dir).resolve()
        self.log_path: Path | None = None
        self._process: subprocess.Popen | None = None
        self._operation = threading.Lock()
        self._starting = False
        self._lock_file = None
        self._log = None
        self._exit_code: int | None = None
        self._qmp_messages: queue.Queue = queue.Queue()
        self._qmp_ready = False
        self._ev6 = False
        self.adb_endpoint: str | None = None

    @property
    def running(self) -> bool:
        return self._starting or (self._process is not None and self._process.poll() is None)

    def _log_line(self, text: str) -> None:
        if self._log is not None:
            self._log.write((text + "\n").encode("utf-8", errors="replace"))

    def _acquire(self, vm: Path) -> None:
        handle = (vm / "vm.lock").open("a+b")
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise RuntimeError("This image is already open in another launcher. Stop that VM first.") from exc
        self._lock_file = handle

    def _release(self) -> None:
        if self._lock_file is not None:
            self._lock_file.close()
            self._lock_file = None
        if self._log is not None:
            self._log.close()
            self._log = None

    @staticmethod
    def _identity(image: Path) -> dict:
        stat = image.stat()
        return {"path": os.path.normcase(str(image)), "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns, "device": stat.st_dev, "inode": stat.st_ino}

    def _prepare(self, image: Path, vm: Path, identity: dict, seed: Path | None) -> tuple[Path, Path]:
        metadata = vm / "base.json"
        overlay, otp = vm / "emmc.qcow2", vm / "otp.bin"
        if os.path.lexists(metadata):
            try:
                previous = json.loads(metadata.read_text(encoding="utf-8"))
            except (ValueError, OSError) as exc:
                raise RuntimeError("Cannot read this VM's base identity; existing state has been left untouched.") from exc
            if previous != identity:
                raise RuntimeError("The base image has changed since this VM was created. Restore the original base; existing state will not be reset.")
        else:
            if os.path.lexists(overlay) or os.path.lexists(otp):
                raise RuntimeError("Existing VM state has no base identity. It has been left untouched.")
            request(self.runtime_dir, "inspectImage", image=str(image))
            if self._identity(image) != identity:
                raise RuntimeError("The base image changed while preparing the VM. Nothing was launched.")
            # Pin the base before the helper can publish storage, even if its reply is lost.
            with tempfile.TemporaryDirectory(prefix=".prepare-", dir=vm) as staging:
                staged = Path(staging) / "base.json"
                staged.write_text(json.dumps(identity), encoding="utf-8")
                if os.name == "nt":
                    staged.rename(metadata)
                else:
                    os.link(staged, metadata)

        storage = request(self.runtime_dir, "prepareStorage", image=str(image), vmDirectory=str(vm),
                          otpSeed=str(seed.resolve()) if seed is not None else None)
        for field, expected in (("overlay", overlay), ("otp", otp)):
            value = storage.get(field)
            if not isinstance(value, str) or Path(value) != expected:
                raise RuntimeError(f"Gen5W Windows Core returned an invalid storage {field} response.")
        return overlay, otp

    def _arguments(self, rom: Path, otp: Path, overlay: Path, logs: Path, *,
                   audio: bool = False, ev6: bool = False, gps: bool = False,
                   gps_latitude: float = 37.5665, gps_longitude: float = 126.9780,
                   adb: bool = False) -> list[str]:
        gps_config = {"enabled": gps}
        if gps:
            gps_config.update(latitude=gps_latitude, longitude=gps_longitude)
        result = request(self.runtime_dir, "qemuArguments", rom=str(rom), otp=str(otp),
                         overlay=str(overlay), logs=str(logs), audio=audio, ev6=ev6,
                         gps=gps_config, adb=adb)
        argv = result.get("argv")
        executable = self.runtime_dir / _QEMU
        if (not isinstance(argv, list) or not argv
                or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
                or Path(argv[0]) != executable):
            raise RuntimeError("Gen5W Windows Core returned an invalid QEMU arguments response.")
        argv[0] = str(executable)
        return argv

    @staticmethod
    def _read_qmp(stream, messages: queue.Queue, log_path: Path) -> None:
        try:
            with log_path.open("ab", buffering=0) as log:
                for line in stream:
                    try:
                        message = json.loads(line)
                    except (ValueError, UnicodeError):
                        log.write(line)
                        continue
                    if isinstance(message, dict) and "event" not in message and (
                            "QMP" in message or
                            ("id" in message and ("return" in message or "error" in message))):
                        messages.put(message)
        finally:
            stream.close()
            messages.put(None)

    def _qmp_command(self, command: str, identifier: str, *,
                     arguments: dict | None = None, operation: str = "startup"):
        self._send(command, identifier, arguments=arguments)
        return self._qmp_wait("return", identifier, operation=operation)

    def _qmp_wait(self, key: str, identifier: str | None = None, *,
                  operation: str = "startup"):
        deadline = time.monotonic() + QMP_TIMEOUT
        while True:
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise queue.Empty
                message = self._qmp_messages.get(timeout=remaining)
            except queue.Empty as exc:
                detail = ("QEMU did not become ready. Check the host log and bundled DLLs."
                          if operation == "startup" else
                          f"QEMU timed out waiting for {operation}. Delivery is unknown; do not retry automatically.")
                raise RuntimeError(detail) from exc
            if message is None:
                self._qmp_ready = False
                raise RuntimeError(f"QEMU closed its control channel during {operation}. Check the host log and bundled DLLs.")
            if identifier is None:
                if key in message:
                    return message[key]
                continue
            if message.get("id") != identifier:
                continue
            if "error" in message:
                raise RuntimeError(f"QEMU {operation} failed: {message['error']}")
            if key in message:
                return message[key]

    def _send(self, command: str, identifier: str | None = None, *,
              arguments: dict | None = None) -> None:
        payload = {"execute": command}
        if identifier:
            payload["id"] = identifier
        if arguments is not None:
            payload["arguments"] = arguments
        self._process.stdin.write((json.dumps(payload, allow_nan=False) + "\n").encode("utf-8"))
        self._process.stdin.flush()

    def tap_nav(self) -> None:
        with self._operation:
            process = self._process
            if process is None:
                raise RuntimeError("Start the emulator before pressing NAV.")
            if process.poll() is not None:
                self._reap()
                raise RuntimeError("QEMU has exited. Restart the emulator before pressing NAV.")
            if not self._qmp_ready or self._starting:
                raise RuntimeError("The emulator control channel is not ready for NAV.")
            if not self._ev6:
                raise RuntimeError("NAV requires the Kia EV6 hardware profile. Stop the emulator and enable it in Settings.")
            identifier = "nav-" + uuid.uuid4().hex
            try:
                self._send("qom-set", identifier, arguments={
                    "path": "/machine", "property": "tap-nav", "value": True})
            except (OSError, ValueError) as exc:
                self._qmp_ready = False
                raise RuntimeError(f"Could not send NAV through the emulator control channel: {exc}") from exc
            self._qmp_wait("return", identifier, operation="NAV tap")
            self._log_line("NAV tap queued by the diagnostic MICOM peer; guest handling is not confirmed.")

    def _set_vehicle_locked(self, values: dict[str, int]) -> None:
        for name, value in values.items():
            identifier = "vehicle-" + uuid.uuid4().hex
            try:
                self._send("qom-set", identifier, arguments={
                    "path": "/machine", "property": name, "value": value})
            except (OSError, ValueError) as exc:
                self._qmp_ready = False
                raise RuntimeError(
                    f"Could not send {name} through the emulator control channel: {exc}") from exc
            self._qmp_wait("return", identifier, operation=name)
        self._log_line(
            "Vehicle peer set to "
            f"SOC {values['battery-soc']}%, range {values['ev-range-km']} km, "
            f"ambient {values['ambient-c']} C, driver {values['driver-temp-c']} C, "
            f"passenger {values['passenger-temp-c']} C.")

    def set_vehicle(self, *, battery_soc: int = 80, ev_range_km: int = 320,
                    ambient_c: int = 22, driver_temp_c: int = 22,
                    passenger_temp_c: int = 22) -> None:
        values = {
            "battery-soc": vehicle_int(battery_soc, "Battery SOC", 5, 100, 5),
            "ev-range-km": vehicle_int(ev_range_km, "EV range", 0, 999),
            "ambient-c": vehicle_int(ambient_c, "Ambient temperature", 14, 32),
            "driver-temp-c": vehicle_int(driver_temp_c, "Driver temperature", 14, 32),
            "passenger-temp-c": vehicle_int(passenger_temp_c, "Passenger temperature", 14, 32),
        }
        with self._operation:
            process = self._process
            if process is None:
                raise RuntimeError("Start the emulator before changing battery or climate.")
            if process.poll() is not None:
                self._reap()
                raise RuntimeError("QEMU has exited. Restart the emulator before changing battery or climate.")
            if not self._qmp_ready or self._starting:
                raise RuntimeError("The emulator control channel is not ready for battery or climate.")
            self._set_vehicle_locked(values)

    def _adb_endpoint(self) -> str:
        devices = self._qmp_command("query-chardev", "adb-chardev", operation="ADB listener")
        if not isinstance(devices, list):
            raise RuntimeError("QEMU did not report the ADB character device.")
        for device in devices:
            if isinstance(device, dict) and device.get("label") == "gen5w-adb":
                filename = device.get("filename")
                if not isinstance(filename, str):
                    break
                address = request(self.runtime_dir, "adbEndpoint", filename=filename).get("address")
                match = re.fullmatch(r"127\.0\.0\.1:([0-9]{1,5})", address) if isinstance(address, str) else None
                if match is None or not 0 < int(match[1]) <= 65535:
                    raise RuntimeError("Gen5W Windows Core returned an invalid USB ADB listener response.")
                return address
        raise RuntimeError("QEMU started without the USB ADB listener.")

    def start(self, image: Path, rom: Path | None = None, otp_seed: Path | None = None, *,
              audio: bool = False, ev6: bool = False, gps: bool = False,
              gps_latitude: float = 37.5665, gps_longitude: float = 126.9780,
              adb: bool = False, battery_soc: int = 80, ev_range_km: int = 320,
              ambient_c: int = 22, driver_temp_c: int = 22,
              passenger_temp_c: int = 22) -> None:
        with self._operation:
            if self.running:
                raise RuntimeError("The emulator is already running.")
            self._reap()
            self._starting = True
            self._exit_code = None
            self.log_path = None
            try:
                for name in (_QEMU, "qemu-img.exe", "qemu-io.exe"):
                    if not (self.runtime_dir / name).is_file():
                        raise RuntimeError(f"Missing {name} in {self.runtime_dir}. Install the custom Windows runtime, not stock QEMU.")
                image = Path(image).resolve(strict=True)
                rom = Path(rom).resolve(strict=True) if rom is not None else self.runtime_dir / "bootrom_r5.bin"
                if not rom.is_file() or rom.stat().st_size == 0:
                    raise RuntimeError(f"Boot ROM is missing or empty: {rom}")
                if gps:
                    gps_latitude = gps_coordinate(gps_latitude, "GPS latitude", -90, 90)
                    gps_longitude = gps_coordinate(gps_longitude, "GPS longitude", -180, 180)
                battery_soc = vehicle_int(battery_soc, "Battery SOC", 5, 100, 5)
                ev_range_km = vehicle_int(ev_range_km, "EV range", 0, 999)
                ambient_c = vehicle_int(ambient_c, "Ambient temperature", 14, 32)
                driver_temp_c = vehicle_int(driver_temp_c, "Driver temperature", 14, 32)
                passenger_temp_c = vehicle_int(passenger_temp_c, "Passenger temperature", 14, 32)
                key = hashlib.sha256(os.path.normcase(str(image)).encode("utf-8")).hexdigest()
                vm = self.state_dir / key
                vm.mkdir(parents=True, exist_ok=True)
                self._acquire(vm)
                logs = vm / "logs" / (time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8])
                logs.mkdir(parents=True)
                self.log_path = logs / "host.log"
                self._log = self.log_path.open("ab", buffering=0)
                audio_state = ("on (SDL output only; internal stereo sink; I2S + SPDIF; 44100 Hz)"
                               if audio else "off")
                self._log_line(f"Native Windows QEMU: Vulkan compute with CPU fallback and SDL present; audio {audio_state}; diagnostic MICOM peer (not external MICOM firmware).")
                self._log_line("Hardware profile: " + (
                    "Kia EV6 (vehicle code 204 / 0xcc); US country code 1; firmware model selection is not confirmed."
                    if ev6 else "default (vehicle code unchanged)."))
                self._log_line("RTC uses host UTC. " + (
                    f"HIPPO GPS on UART3 at {gps_latitude}, {gps_longitude}; Android clock needs this GPS UTC."
                    if gps else "HIPPO GPS off; the Android clock can stay at --:-- without GPS UTC."))
                self._log_line("Host network: this board has no Wi-Fi or Ethernet device; QEMU stays at -nic none.")
                identity = self._identity(image)
                overlay, otp = self._prepare(image, vm, identity, Path(otp_seed) if otp_seed is not None else None)
                argv = self._arguments(rom, otp, overlay, logs, audio=audio, ev6=ev6, gps=gps,
                                       gps_latitude=gps_latitude, gps_longitude=gps_longitude, adb=adb)
                if self._identity(image) != identity:
                    raise RuntimeError("The base image changed while preparing the VM. Nothing was launched.")
                self._qmp_messages = queue.Queue()
                self._qmp_ready = False
                self._process = subprocess.Popen(
                    argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=self._log, bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self._log_line(tune_windows_process(self._process))
                threading.Thread(target=self._read_qmp,
                                 args=(self._process.stdout, self._qmp_messages, self.log_path), daemon=True).start()
                self._qmp_wait("QMP")
                self._send("qmp_capabilities", "capabilities")
                self._qmp_wait("return", "capabilities")
                self._qmp_ready = True
                if self._process.poll() is not None:
                    raise RuntimeError(f"QEMU exited during startup (exit {self._process.returncode}).")
                self._ev6 = ev6
                self.adb_endpoint = self._adb_endpoint() if adb else None
                self._set_vehicle_locked({
                    "battery-soc": battery_soc, "ev-range-km": ev_range_km,
                    "ambient-c": ambient_c, "driver-temp-c": driver_temp_c,
                    "passenger-temp-c": passenger_temp_c})
                if self.adb_endpoint:
                    self._log_line(f"USB ADB listener: {self.adb_endpoint}. Guest adbd is not started by the launcher.")
            except (OSError, RuntimeError, ValueError) as exc:
                message = str(exc)
                if isinstance(exc, OSError):
                    message = f"Could not start the emulator. Check file access and the runtime's bundled DLLs: {exc}"
                self._log_line(message)
                try:
                    self._stop_process()
                except RuntimeError as cleanup_error:
                    self._log_line(str(cleanup_error))
                    message += f"\n{cleanup_error}"
                if self._process is None:
                    self._release()
                if self.log_path is not None:
                    message += f"\nHost log: {self.log_path}"
                raise RuntimeError(message) from exc
            finally:
                self._starting = False

    def _reap(self) -> int | None:
        process = self._process
        if process is not None:
            code = process.poll()
            if code is None:
                return None
            self._exit_code = code
            self._log_line(f"QEMU exited with code {code}.")
            process.stdin.close()
            self._process = None
            self._qmp_ready = False
            self._ev6 = False
            self.adb_endpoint = None
            self._release()
        return self._exit_code

    def poll(self) -> int | None:
        if not self._operation.acquire(blocking=False):
            return None
        try:
            return self._reap()
        finally:
            self._operation.release()

    def _stop_process(self) -> bool:
        process = self._process
        if process is None:
            return False
        forced = False
        if process.poll() is None:
            if self._qmp_ready:
                try:
                    self._send("quit")
                except (OSError, ValueError):
                    pass
            try:
                # QMP EOF can arrive before the OS reports the child's exit.
                process.wait(timeout=STOP_TIMEOUT if self._qmp_ready else REAP_TIMEOUT)
            except subprocess.TimeoutExpired:
                forced = True
                self._log_line("QEMU did not stop gracefully; terminating the owned process.")
                try:
                    process.terminate()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    if process.poll() is None:
                        raise RuntimeError(f"Could not stop QEMU; it is still running: {exc}") from exc
        self._reap()
        return forced

    def stop(self) -> None:
        with self._operation:
            try:
                if self._stop_process():
                    raise RuntimeError("QEMU was forcibly stopped. Disk changes may not have been saved.")
            finally:
                if self._process is None:
                    self._release()
