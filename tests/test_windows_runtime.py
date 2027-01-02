"""Controller fixtures exercise real child ownership, not a QEMU/firmware boot."""

import json
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from supervisor.windows import runtime


CHILD = r'''
import json, sys
mode = sys.argv[1]
nav_count = 0
late_id = None
if mode in ("fail", "audio-fail"):
    detail = ("synthetic SDL audio initialization failure" if mode == "audio-fail"
              else "synthetic DLL initialization failure")
    print(detail, file=sys.stderr, flush=True)
    sys.exit(7)
if mode != "silent":
    print(json.dumps({"QMP": {"version": {}}}), flush=True)
for line in sys.stdin:
    command = json.loads(line)
    print("QMP command: " + json.dumps(command), file=sys.stderr, flush=True)
    if command["execute"] == "qmp_capabilities":
        print(json.dumps({"event": "RESUME"}), flush=True)
        print(json.dumps({"error": {"desc": "unrelated"}, "id": "old"}), flush=True)
        print(json.dumps({"return": {}, "id": "old"}), flush=True)
        reply = ({"error": {"desc": "capabilities rejected"}} if mode == "capabilities-error"
                 else {"return": {}})
        print(json.dumps({**reply, "id": command["id"]}), flush=True)
    elif command["execute"] == "qom-set":
        if command.get("arguments", {}).get("property") != "tap-nav":
            print(json.dumps({"return": {}, "id": command["id"]}), flush=True)
            continue
        nav_count += 1
        if mode == "nav-exit":
            sys.exit(9)
        if mode == "nav-silent":
            continue
        if mode == "nav-stale" and nav_count == 1:
            late_id = command["id"]
            continue
        if mode == "nav-stale" and nav_count == 2:
            print(json.dumps({"return": {}, "id": late_id}), flush=True)
            print(json.dumps({"error": {"desc": "unrelated"}, "id": "old"}), flush=True)
            print(json.dumps({"event": "RESUME", "id": command["id"], "return": {}}), flush=True)
            reply = {"error": {"desc": "current request rejected"}}
        elif mode in ("nav-error", "nav-paused"):
            detail = "VM is not running (paused)" if mode == "nav-paused" else "MICOM transmit queue is busy"
            reply = {"error": {"class": "GenericError", "desc": detail}}
        else:
            reply = {"return": {}}
        print(json.dumps({**reply, "id": command["id"]}), flush=True)
    elif command["execute"] == "crash":
        print("synthetic runtime failure", file=sys.stderr, flush=True)
        sys.exit(9)
    elif command["execute"] == "query-chardev":
        devices = [{"label": "gen5w-adb", "filename": "disconnected:tcp:127.0.0.1:5555,server=on"}]
        print(json.dumps({"return": [] if mode == "adb-unavailable" else devices,
                          "id": command["id"]}), flush=True)
    elif command["execute"] == "quit" and mode != "stubborn":
        print("graceful QMP quit", file=sys.stderr, flush=True)
        sys.exit(0)
'''


OTP_SIZE = 65_536


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="gen5w spaces, unicode-é-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bundle = self.root / "runtime with spaces, é"
        self.bundle.mkdir()
        for name in ("qemu-system-aarch64.exe", "qemu-img.exe", "qemu-io.exe", "bootrom_r5.bin"):
            (self.bundle / name).write_bytes(b"fixture")
        self.image = self.root / "combined eMMC, 한글.raw"
        self.image.write_bytes(b"base must never change")
        self.emulator = runtime.Emulator(self.bundle, self.root / "state, é")
        self.core_errors = {}
        self.mode = "ready"
        self.children = []
        self.real_popen = subprocess.Popen
        core_patch = mock.patch.object(runtime, "request", side_effect=self.call_core)
        core_patch.start()
        self.addCleanup(core_patch.stop)
        self.popen_patch = mock.patch.object(runtime.subprocess, "Popen", side_effect=self.launch)
        self.popen_patch.start()
        self.addCleanup(self.popen_patch.stop)
        self.addCleanup(self.cleanup_children)

    def call_core(self, runtime_dir, operation, **fields):
        if operation in self.core_errors:
            raise RuntimeError(self.core_errors[operation])
        if operation == "inspectImage":
            return {"format": "raw", "virtualSize": 25_742_558_208}
        if operation == "prepareStorage":
            vm = Path(fields["vmDirectory"])
            overlay, otp = vm / "emmc.qcow2", vm / "otp.bin"
            if not overlay.exists():
                if not otp.exists():
                    seed = fields.get("otpSeed")
                    otp.write_bytes(Path(seed).read_bytes() if seed else bytes(OTP_SIZE))
                overlay.write_bytes(b"synthetic overlay")
            return {"overlay": str(overlay), "otp": str(otp)}
        if operation == "qemuArguments":
            return {"argv": [str(runtime_dir / "qemu-system-aarch64.exe"), "-u", "-c", CHILD, self.mode]}
        if operation == "adbEndpoint":
            return {"address": "127.0.0.1:5555", "port": 5555, "connected": False}
        raise AssertionError(operation)

    def launch(self, args, **kwargs):
        child = self.real_popen([sys.executable, *args[1:]], **kwargs)
        self.children.append(child)
        return child

    def cleanup_children(self):
        with mock.patch.object(runtime, "STOP_TIMEOUT", .1):
            self.emulator.stop()
        for child in self.children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=2)

    def vm(self):
        return self.emulator.log_path.parent.parent.parent

    def test_start_stop_persist_state_and_never_modify_input(self):
        original = self.image.read_bytes()
        seed = self.root / "otp seed, é.bin"
        seed.write_bytes(b"a" * OTP_SIZE)
        self.emulator.start(self.image, otp_seed=seed)
        self.assertTrue(self.emulator.running)
        self.assertIsNone(self.emulator.poll())
        first = self.children[-1]
        vm = self.vm()
        self.emulator.stop()
        self.assertEqual(first.returncode, 0)
        self.assertEqual(self.emulator.poll(), 0)
        self.assertFalse(self.emulator.running)
        self.assertIn("graceful QMP quit", self.emulator.log_path.read_text())
        (vm / "otp.bin").write_bytes(b"b" * OTP_SIZE)
        (vm / "emmc.qcow2").write_bytes(b"saved guest writes")
        self.emulator.start(self.image, otp_seed=seed, audio=True)
        self.emulator.stop()
        self.assertEqual((vm / "otp.bin").read_bytes(), b"b" * OTP_SIZE)
        self.assertEqual((vm / "emmc.qcow2").read_bytes(), b"saved guest writes")
        self.assertEqual(self.image.read_bytes(), original)
        self.assertEqual(seed.read_bytes(), b"a" * OTP_SIZE)

    def test_host_affinity_is_specific_to_the_7950x3d(self):
        self.assertEqual(runtime.host_affinity_mask("AMD Ryzen 9 7950X3D 16-Core Processor", 32), 0xFFFF)
        self.assertIsNone(runtime.host_affinity_mask("AMD Ryzen 9 5950X 16-Core Processor", 32))

    def test_audio_start_failure_releases_child_and_preserves_saved_state(self):
        self.emulator.start(self.image)
        self.emulator.stop()
        vm = self.vm()
        saved = {path: path.read_bytes() for path in
                 (self.image, vm / "otp.bin", vm / "emmc.qcow2", vm / "base.json")}
        self.mode = "audio-fail"
        with self.assertRaisesRegex(RuntimeError, "control channel"):
            self.emulator.start(self.image, audio=True)
        self.assertEqual(self.children[-1].returncode, 7)
        self.assertIn("synthetic SDL audio initialization failure",
                      self.emulator.log_path.read_text())
        self.assertFalse(self.emulator.running)
        self.assertIsNone(self.emulator._process)
        self.assertIsNone(self.emulator._lock_file)
        self.assertIsNone(self.emulator._log)
        for path, data in saved.items():
            self.assertEqual(path.read_bytes(), data)
        self.mode = "ready"
        self.emulator.start(self.image, audio=False)
        self.assertTrue(self.emulator.running)

    def test_gps_and_adb_status_and_local_validation(self):
        self.emulator.start(self.image, gps=True, gps_latitude=51.5074,
                            gps_longitude=-0.1278, adb=True)
        self.assertEqual(self.emulator.adb_endpoint, "127.0.0.1:5555")
        log = self.emulator.log_path.read_text()
        self.assertIn("HIPPO GPS on UART3 at 51.5074, -0.1278", log)
        self.assertIn("USB ADB listener: 127.0.0.1:5555", log)
        self.assertIn("no Wi-Fi or Ethernet device", log)
        self.assertIn("Vehicle peer set to SOC 80%", log)
        self.emulator.stop()
        self.assertIsNone(self.emulator.adb_endpoint)
        with self.assertRaisesRegex(RuntimeError, "GPS latitude"):
            self.emulator.start(self.image, gps=True, gps_latitude=91)
        self.assertFalse(self.emulator.running)

    def test_unavailable_or_invalid_adb_listener_fails_startup(self):
        self.mode = "adb-unavailable"
        with self.assertRaisesRegex(RuntimeError, "without the USB ADB listener"):
            self.emulator.start(self.image, adb=True)
        self.mode = "ready"
        self.core_errors["adbEndpoint"] = "Invalid local USB ADB listener."
        with self.assertRaisesRegex(RuntimeError, "Invalid local USB ADB listener"):
            self.emulator.start(self.image, adb=True)
        self.assertIsNone(self.emulator.adb_endpoint)
        self.assertIsNone(self.emulator._lock_file)
        self.assertFalse(self.emulator.running)
        self.assertEqual([child.returncode for child in self.children], [0, 0])

    def test_vehicle_values_are_validated_and_sent_after_start(self):
        with self.assertRaisesRegex(RuntimeError, "Battery SOC"):
            self.emulator.start(self.image, battery_soc=42)
        self.emulator.start(self.image, battery_soc=55, ev_range_km=180,
                            ambient_c=19, driver_temp_c=21, passenger_temp_c=23)
        self.emulator.set_vehicle(battery_soc=70, ev_range_km=250,
                                  ambient_c=20, driver_temp_c=22, passenger_temp_c=24)
        self.emulator.stop()
        log = self.emulator.log_path.read_text()
        commands = [json.loads(line.removeprefix("QMP command: "))
                    for line in log.splitlines() if line.startswith("QMP command: ")]
        vehicle = [command["arguments"] for command in commands if command["execute"] == "qom-set"]
        self.assertEqual(vehicle[0], {"path": "/machine", "property": "battery-soc", "value": 55})
        self.assertEqual(vehicle[5], {"path": "/machine", "property": "battery-soc", "value": 70})
        self.assertIn("SOC 70%", log)

    def test_nav_sends_one_hardware_tap_per_click_and_no_activity_command(self):
        self.emulator.start(self.image, ev6=True)
        saved = {path: path.read_bytes() for path in
                 (self.image, self.vm() / "otp.bin", self.vm() / "emmc.qcow2")}
        for _ in range(3):
            self.emulator.tap_nav()
        self.emulator.stop()
        log = self.emulator.log_path.read_text()
        commands = [json.loads(line.removeprefix("QMP command: "))
                    for line in log.splitlines() if line.startswith("QMP command: ")]
        self.assertEqual([command["execute"] for command in commands],
                         ["qmp_capabilities", "qom-set", "qom-set", "qom-set", "qom-set",
                          "qom-set", "qom-set", "qom-set", "qom-set", "quit"])
        self.assertEqual([command["arguments"]["property"] for command in commands[1:6]],
                         ["battery-soc", "ev-range-km", "ambient-c", "driver-temp-c",
                          "passenger-temp-c"])
        identifiers = set()
        for command in commands[6:-1]:
            self.assertEqual(set(command), {"execute", "id", "arguments"})
            self.assertEqual(command["arguments"],
                             {"path": "/machine", "property": "tap-nav", "value": True})
            self.assertIs(command["arguments"]["value"], True)
            identifiers.add(command["id"])
        self.assertEqual(len(identifiers), 3)
        self.assertEqual(log.count("NAV tap queued by"), 3)
        self.assertIn("guest handling is not confirmed", log)
        for path, data in saved.items():
            self.assertEqual(path.read_bytes(), data)

    def test_nav_requires_running_ready_ev6_process(self):
        with self.assertRaisesRegex(RuntimeError, "Start the emulator"):
            self.emulator.tap_nav()
        self.emulator.start(self.image)
        with self.assertRaisesRegex(RuntimeError, "Kia EV6 hardware profile"):
            self.emulator.tap_nav()
        self.emulator.stop()
        self.emulator.start(self.image, ev6=True)
        self.emulator._qmp_ready = False
        with self.assertRaisesRegex(RuntimeError, "not ready"):
            self.emulator.tap_nav()
        self.emulator._qmp_ready = True
        self.emulator._send("crash")
        self.children[-1].wait(timeout=3)
        with self.assertRaisesRegex(RuntimeError, "QEMU has exited"):
            self.emulator.tap_nav()
        self.assertIsNone(self.emulator._lock_file)
        self.emulator.start(self.image)
        with self.assertRaisesRegex(RuntimeError, "Kia EV6 hardware profile"):
            self.emulator.tap_nav()
        self.emulator.stop()
        self.assertNotIn('"property": "tap-nav"', self.emulator.log_path.read_text())

    def test_nav_device_errors_and_paused_vm_are_not_reported_as_success(self):
        for mode, message in (("nav-error", "MICOM transmit queue is busy"),
                              ("nav-paused", "VM is not running")):
            with self.subTest(mode=mode):
                self.mode = mode
                self.emulator.start(self.image, ev6=True)
                with self.assertRaisesRegex(RuntimeError, message):
                    self.emulator.tap_nav()
                self.assertTrue(self.emulator.running)
                self.assertIsNone(self.emulator.poll())
                self.emulator.stop()
                self.assertNotIn("NAV tap queued by", self.emulator.log_path.read_text())

    def test_nav_timeout_late_response_does_not_acknowledge_retry(self):
        self.mode = "nav-stale"
        self.emulator.start(self.image, ev6=True)
        with mock.patch.object(runtime, "QMP_TIMEOUT", .05):
            with self.assertRaisesRegex(RuntimeError, "timed out.*Delivery is unknown"):
                self.emulator.tap_nav()
        with self.assertRaisesRegex(RuntimeError, "current request rejected"):
            self.emulator.tap_nav()
        self.emulator.tap_nav()
        self.emulator.stop()
        log = self.emulator.log_path.read_text()
        self.assertEqual(log.count('"property": "tap-nav"'), 3)
        self.assertEqual(log.count("NAV tap queued by"), 1)

    def test_capabilities_error_is_not_hidden_by_unrelated_reply(self):
        self.mode = "capabilities-error"
        with self.assertRaisesRegex(RuntimeError, "capabilities rejected"):
            self.emulator.start(self.image, ev6=True)
        self.assertFalse(self.emulator.running)
        self.assertIsNone(self.emulator._lock_file)

    def test_nav_child_exit_is_reported_and_stop_releases_state(self):
        self.mode = "nav-exit"
        self.emulator.start(self.image, ev6=True)
        with self.assertRaisesRegex(RuntimeError, "control channel during NAV"):
            self.emulator.tap_nav()
        self.emulator.stop()
        self.assertEqual(self.children[-1].returncode, 9)
        self.assertIsNone(self.emulator._lock_file)
        self.assertNotIn("NAV tap queued by", self.emulator.log_path.read_text())

    def test_stop_during_nav_serializes_reply_and_timeout_without_deadlock(self):
        for mode in ("ready", "nav-silent"):
            with self.subTest(mode=mode):
                self.mode = mode
                self.emulator.start(self.image, ev6=True)
                entered, release = threading.Event(), threading.Event()
                errors = queue.Queue()
                send = self.emulator._send

                def delayed(command, *args, **kwargs):
                    send(command, *args, **kwargs)
                    if command == "qom-set":
                        entered.set()
                        if not release.wait(timeout=3):
                            raise RuntimeError("test did not release NAV")

                def tap():
                    try:
                        self.emulator.tap_nav()
                    except Exception as exc:
                        errors.put(exc)

                with mock.patch.object(self.emulator, "_send", side_effect=delayed), \
                        mock.patch.object(runtime, "QMP_TIMEOUT", .1):
                    tapper = threading.Thread(target=tap)
                    stopper = threading.Thread(target=self.emulator.stop)
                    tapper.start()
                    try:
                        self.assertTrue(entered.wait(timeout=3))
                        self.assertIsNone(self.emulator.poll())
                        stopper.start()
                    finally:
                        release.set()
                        tapper.join(timeout=3)
                        if stopper.ident is not None:
                            stopper.join(timeout=3)
                    self.assertFalse(tapper.is_alive())
                    self.assertFalse(stopper.is_alive())
                if mode == "ready":
                    if not errors.empty():
                        raise errors.get()
                else:
                    self.assertRegex(str(errors.get_nowait()), "timed out")
                    self.assertTrue(errors.empty())
                self.assertFalse(self.emulator.running)
                self.assertEqual(self.children[-1].returncode, 0)
                self.assertIsNone(self.emulator._lock_file)

    def test_duplicate_start_leaves_owned_child_alive(self):
        self.emulator.start(self.image)
        with self.assertRaisesRegex(RuntimeError, "already running"):
            self.emulator.start(self.image)
        self.assertEqual(len(self.children), 1)
        self.assertTrue(self.emulator.running)

    def test_cross_process_lock_excludes_other_launcher_and_releases(self):
        self.emulator.start(self.image)
        script = ("from pathlib import Path; from supervisor.windows.runtime import Emulator; "
                  "import sys; e=Emulator(Path(sys.argv[1]),Path(sys.argv[2])); "
                  "e._acquire(Path(sys.argv[3])); e._release()")
        def probe():
            child = self.real_popen([sys.executable, "-c", script, str(self.bundle),
                                     str(self.root / "state, é"), str(self.vm())],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            output = child.communicate(timeout=5)
            return child.returncode, output
        code, output = probe()
        self.assertNotEqual(code, 0)
        self.assertIn(b"already open", output[1])
        self.emulator.stop()
        self.assertEqual(probe()[0], 0)

    def test_prepare_failure_reports_details_and_allows_retry(self):
        self.core_errors["prepareStorage"] = "synthetic mirror write failure"
        with self.assertRaisesRegex(RuntimeError, "synthetic mirror write failure") as error:
            self.emulator.start(self.image)
        self.assertIn(str(self.emulator.log_path), str(error.exception))
        self.assertIn("synthetic mirror write failure", self.emulator.log_path.read_text())
        self.assertIsNone(self.emulator._lock_file)
        self.assertEqual(self.children, [])
        del self.core_errors["prepareStorage"]
        self.emulator.start(self.image)
        self.assertTrue(self.emulator.running)

    def test_prepare_failure_after_publishing_keeps_vm_reusable(self):
        def interrupted(runtime_dir, operation, **fields):
            result = self.call_core(runtime_dir, operation, **fields)
            if operation == "prepareStorage":
                raise RuntimeError("Storage helper exited without a result.")
            return result

        with mock.patch.object(runtime, "request", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "exited without a result"):
                self.emulator.start(self.image)
        self.assertFalse(self.emulator.running)
        vm = self.vm()
        saved = {path: path.read_bytes() for path in
                 (vm / "base.json", vm / "emmc.qcow2", vm / "otp.bin")}
        self.emulator.start(self.image)
        self.emulator.stop()
        for path, data in saved.items():
            self.assertEqual(path.read_bytes(), data)

    def test_malformed_core_results_release_vm_for_another_launcher(self):
        self.emulator.start(self.image)
        self.emulator.stop()
        vm = self.vm()
        (vm / "emmc.qcow2").write_bytes(b"saved guest writes")
        saved = {path: path.read_bytes() for path in
                 (vm / "base.json", vm / "emmc.qcow2", vm / "otp.bin")}
        storage = {"overlay": str(vm / "emmc.qcow2"), "otp": str(vm / "otp.bin")}
        qemu = str(self.bundle / "qemu-system-aarch64.exe")
        cases = (
            ("prepareStorage", {}),
            ("prepareStorage", dict(storage, overlay=str(self.root / "emmc.qcow2"))),
            ("prepareStorage", dict(storage, otp=None)),
            ("prepareStorage", dict(storage, otp=str(self.root / "otp.bin"))),
            ("qemuArguments", {}),
            ("qemuArguments", {"argv": qemu}),
            ("qemuArguments", {"argv": []}),
            ("qemuArguments", {"argv": [qemu, 42]}),
            ("qemuArguments", {"argv": [qemu, "bad\0argument"]}),
            ("qemuArguments", {"argv": [str(self.root / "qemu-system-aarch64.exe")]}),
            ("adbEndpoint", {}),
            ("adbEndpoint", {"address": 5555}),
            ("adbEndpoint", {"address": ""}),
            ("adbEndpoint", {"address": "192.0.2.1:5555"}),
            ("adbEndpoint", {"address": "127.0.0.1:0"}),
            ("adbEndpoint", {"address": "127.0.0.1:65536"}),
        )
        for operation, reply in cases:
            def malformed(runtime_dir, requested, **fields):
                result = self.call_core(runtime_dir, requested, **fields)
                return reply if requested == operation else result

            with self.subTest(operation=operation, reply=reply):
                before = len(self.children)
                with mock.patch.object(runtime, "request", side_effect=malformed):
                    with self.assertRaisesRegex(RuntimeError, "invalid .* response"):
                        self.emulator.start(self.image, adb=True)
                self.assertFalse(self.emulator.running)
                self.assertIsNone(self.emulator._log)
                if operation == "adbEndpoint":
                    self.assertEqual([child.returncode for child in self.children[before:]], [0])
                else:
                    self.assertEqual(len(self.children), before)

        other = runtime.Emulator(self.bundle, self.emulator.state_dir)
        self.addCleanup(other.stop)
        other.start(self.image, adb=True)
        self.assertEqual(other.adb_endpoint, "127.0.0.1:5555")
        other.stop()
        for path, data in saved.items():
            self.assertEqual(path.read_bytes(), data)

    def test_changed_base_or_rejected_storage_is_not_reset(self):
        self.emulator.start(self.image)
        self.emulator.stop()
        vm = self.vm()
        saved = {path: path.read_bytes() for path in
                 (vm / "base.json", vm / "emmc.qcow2", vm / "otp.bin")}
        self.core_errors["prepareStorage"] = "The existing overlay is not an overlay of the selected image."
        with self.assertRaisesRegex(RuntimeError, "existing overlay"):
            self.emulator.start(self.image)
        del self.core_errors["prepareStorage"]
        self.image.write_bytes(b"different base content")
        with self.assertRaisesRegex(RuntimeError, "base image has changed"):
            self.emulator.start(self.image)
        self.assertEqual(len(self.children), 1)
        for path, data in saved.items():
            self.assertEqual(path.read_bytes(), data)

    def test_missing_otp_is_not_silently_reset(self):
        self.emulator.start(self.image)
        self.emulator.stop()
        otp = self.vm() / "otp.bin"
        otp.unlink()
        self.core_errors["prepareStorage"] = "Existing VM is missing its OTP state; it will not be reset."
        with self.assertRaisesRegex(RuntimeError, "missing its OTP"):
            self.emulator.start(self.image)
        self.assertFalse(otp.exists())
        self.assertEqual(len(self.children), 1)

    def test_base_changed_during_preparation_is_not_launched(self):
        def changed_base(runtime_dir, operation, **fields):
            result = self.call_core(runtime_dir, operation, **fields)
            if operation == "prepareStorage":
                self.image.write_bytes(b"replacement base")
            return result

        with mock.patch.object(runtime, "request", side_effect=changed_base):
            with self.assertRaisesRegex(RuntimeError, "base image changed while preparing"):
                self.emulator.start(self.image)
        self.assertEqual(self.children, [])
        self.assertIsNone(self.emulator._lock_file)
        self.assertTrue((self.vm() / "emmc.qcow2").exists())

    def test_existing_storage_without_base_identity_is_not_adopted(self):
        self.emulator.start(self.image)
        self.emulator.stop()
        vm = self.vm()
        (vm / "base.json").unlink()
        with self.assertRaisesRegex(RuntimeError, "Existing VM state has no base identity"):
            self.emulator.start(self.image)
        self.assertEqual((vm / "emmc.qcow2").read_bytes(), b"synthetic overlay")
        self.assertFalse((vm / "base.json").exists())
        self.assertEqual(len(self.children), 1)

    def test_invalid_image_does_not_claim_vm_state(self):
        self.core_errors["inspectImage"] = "An update ZIP is not a combined eMMC image."
        with self.assertRaisesRegex(RuntimeError, "update ZIP"):
            self.emulator.start(self.image)
        self.assertIsNone(self.emulator._lock_file)
        self.assertEqual(self.children, [])
        self.assertFalse((self.vm() / "base.json").exists())
        self.assertFalse((self.vm() / "emmc.qcow2").exists())
        self.assertFalse((self.vm() / "otp.bin").exists())

    def test_rejected_seed_leaves_disk_and_otp_unpublished(self):
        seed = self.root / "short.bin"
        seed.write_bytes(b"invalid")
        self.core_errors["prepareStorage"] = "Expected a 65536-byte regular file."
        with self.assertRaisesRegex(RuntimeError, "65536-byte"):
            self.emulator.start(self.image, otp_seed=seed)
        self.assertFalse((self.vm() / "emmc.qcow2").exists())
        self.assertFalse((self.vm() / "otp.bin").exists())
        self.assertEqual(seed.read_bytes(), b"invalid")
        self.assertEqual(self.children, [])

    def test_missing_rom_and_missing_binaries_are_friendly(self):
        (self.bundle / "bootrom_r5.bin").unlink()
        with self.assertRaisesRegex(RuntimeError, "Boot ROM"):
            self.emulator.start(self.image)
        (self.bundle / "qemu-io.exe").unlink()
        with self.assertRaisesRegex(RuntimeError, "Missing qemu-io.exe"):
            self.emulator.start(self.image)

    def test_qemu_launch_oserror_and_startup_exit_release_state(self):
        with mock.patch.object(runtime.subprocess, "Popen", side_effect=OSError("DLL not found")):
            with self.assertRaisesRegex(RuntimeError, "DLL not found"):
                self.emulator.start(self.image)
        self.assertIsNone(self.emulator._lock_file)
        self.mode = "fail"
        with self.assertRaisesRegex(RuntimeError, "control channel"):
            self.emulator.start(self.image)
        self.assertEqual(self.children[-1].returncode, 7)
        self.assertIn("synthetic DLL initialization failure", self.emulator.log_path.read_text())
        self.assertFalse(self.emulator.running)
        self.assertIsNone(self.emulator._lock_file)

    def test_nonzero_exit_poll_keeps_log_and_releases_lock(self):
        self.emulator.start(self.image)
        self.emulator._send("crash")
        self.children[-1].wait(timeout=3)
        self.assertEqual(self.emulator.poll(), 9)
        self.assertEqual(self.emulator.poll(), 9)
        self.assertIn("synthetic runtime failure", self.emulator.log_path.read_text())
        self.assertIsNone(self.emulator._lock_file)

    def test_unresponsive_qmp_and_stop_terminate_only_owned_child(self):
        unrelated = self.real_popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        try:
            self.mode = "silent"
            with mock.patch.object(runtime, "QMP_TIMEOUT", .1):
                with self.assertRaisesRegex(RuntimeError, "did not become ready"):
                    self.emulator.start(self.image)
            self.assertIsNotNone(self.children[-1].returncode)
            self.assertFalse(self.emulator.running)
            self.mode = "stubborn"
            self.emulator.start(self.image)
            child = self.children[-1]
            with mock.patch.object(runtime, "STOP_TIMEOUT", 0):
                with self.assertRaisesRegex(RuntimeError, "forcibly stopped.*Disk changes may not have been saved"):
                    self.emulator.stop()
            self.assertIsNotNone(child.returncode)
            self.assertEqual(self.emulator.poll(), child.returncode)
            self.assertFalse(self.emulator.running)
            self.assertIsNone(unrelated.poll())
            self.assertIn("terminating the owned process", self.emulator.log_path.read_text())
            self.mode = "ready"
            self.emulator.start(self.image)
            self.emulator.stop()
        finally:
            unrelated.stdin.close()
            unrelated.wait(timeout=3)

    def test_failed_forced_stop_keeps_live_child_and_lock_for_retry(self):
        self.mode = "stubborn"
        self.emulator.start(self.image)
        child = self.children[-1]
        with mock.patch.object(child, "terminate", side_effect=OSError("synthetic access denied")), \
                mock.patch.object(runtime, "STOP_TIMEOUT", 0):
            with self.assertRaisesRegex(RuntimeError, "it is still running.*access denied"):
                self.emulator.stop()
        self.assertTrue(self.emulator.running)
        self.assertIsNone(child.poll())
        other = runtime.Emulator(self.bundle, self.root / "state, é")
        with self.assertRaisesRegex(RuntimeError, "already open"):
            other._acquire(self.vm())
        with mock.patch.object(runtime, "STOP_TIMEOUT", 0):
            with self.assertRaisesRegex(RuntimeError, "forcibly stopped"):
                self.emulator.stop()
        other._acquire(self.vm())
        other._release()

    def test_stop_during_start_serializes_and_poll_does_not_wait(self):
        entered, release = threading.Event(), threading.Event()
        errors = queue.Queue()
        def delayed(runtime_dir, operation, **fields):
            if operation == "prepareStorage":
                entered.set()
                if not release.wait(timeout=3):
                    raise RuntimeError("test did not release preparation")
            return self.call_core(runtime_dir, operation, **fields)
        def start():
            try:
                self.emulator.start(self.image)
            except Exception as exc:
                errors.put(exc)
        with mock.patch.object(runtime, "request", side_effect=delayed):
            starter = threading.Thread(target=start)
            stopper = threading.Thread(target=self.emulator.stop)
            starter.start()
            try:
                self.assertTrue(entered.wait(timeout=3))
                self.assertTrue(self.emulator.running)
                self.assertIsNone(self.emulator.poll())
                stopper.start()
            finally:
                release.set()
                starter.join(timeout=3)
                if stopper.ident is not None:
                    stopper.join(timeout=3)
            self.assertFalse(starter.is_alive())
            self.assertFalse(stopper.is_alive())
            if not errors.empty():
                raise errors.get()
        self.assertFalse(self.emulator.running)
        self.assertEqual(self.children[-1].returncode, 0)
        self.assertIsNone(self.emulator._lock_file)


if __name__ == "__main__":
    unittest.main()
