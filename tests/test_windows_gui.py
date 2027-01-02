"""Exercise the native launcher controls; emulator fixtures are not boot tests."""
import json
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from supervisor.windows import gui


class ControlledEmulator:
    def __init__(self, runtime_dir, state_dir):
        self.running = False
        self.log_path = None
        self.start_gate = threading.Event()
        self.start_gate.set()
        self.start_error = None
        self.stop_error = None
        self.exit_code = None
        self.start_calls = 0
        self.stop_calls = 0
        self.start_audio = None
        self.start_ev6 = None
        self.start_gps = None
        self.start_adb = None
        self.start_gps_latitude = None
        self.start_gps_longitude = None
        self.start_battery_soc = None
        self.start_ev_range_km = None
        self.start_ambient_c = None
        self.start_driver_temp_c = None
        self.start_passenger_temp_c = None
        self.adb_endpoint = None
        self.nav_calls = 0
        self.vehicle_calls = []
        self.vehicle_error = None
        self.nav_gate = threading.Event()
        self.nav_gate.set()
        self.nav_error = None
        self.stop_gate = threading.Event()
        self.stop_gate.set()

    def start(self, image, rom=None, otp_seed=None, *, audio=False, ev6=False,
              gps=False, gps_latitude=37.5665, gps_longitude=126.9780, adb=False,
              battery_soc=80, ev_range_km=320, ambient_c=22, driver_temp_c=22,
              passenger_temp_c=22):
        self.start_calls += 1
        self.start_audio = audio
        self.start_ev6 = ev6
        self.start_gps = gps
        self.start_adb = adb
        self.start_gps_latitude = gps_latitude
        self.start_gps_longitude = gps_longitude
        self.start_battery_soc = battery_soc
        self.start_ev_range_km = ev_range_km
        self.start_ambient_c = ambient_c
        self.start_driver_temp_c = driver_temp_c
        self.start_passenger_temp_c = passenger_temp_c
        self.start_gate.wait(3)
        if self.start_error:
            raise RuntimeError(self.start_error)
        self.running = True
        self.adb_endpoint = "127.0.0.1:5555" if adb else None

    def tap_nav(self):
        self.nav_calls += 1
        self.nav_gate.wait(3)
        if self.nav_error:
            raise RuntimeError(self.nav_error)

    def set_vehicle(self, **values):
        self.vehicle_calls.append(values)
        if self.vehicle_error:
            raise RuntimeError(self.vehicle_error)

    def stop(self):
        self.stop_calls += 1
        self.stop_gate.wait(3)
        if self.stop_error:
            raise RuntimeError(self.stop_error)
        self.running = False
        self.exit_code = 0

    def poll(self):
        if self.exit_code is not None:
            self.running = False
        return self.exit_code


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.destroy)
        self.controller = ControlledEmulator(None, None)
        patcher = patch.object(gui, "Emulator", return_value=self.controller)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = gui.Launcher(self.root, Path(self.temp.name))
        self.app.tabs.select(self.app.image_page)
        self.app.fields["runtime"].set("C:/runtime with spaces")
        self.app.fields["image"].set("C:/images/Kia, test.qcow2")

    def destroy(self):
        self.controller.start_gate.set()
        self.controller.nav_gate.set()
        self.controller.stop_gate.set()
        try:
            for callback in self.root.tk.call("after", "info"):
                self.root.after_cancel(callback)
            self.root.destroy()
        except tk.TclError:
            pass

    def pump_until(self, predicate):
        deadline = time.monotonic() + 3
        while not predicate() and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.01)
        self.assertTrue(predicate(), self.app.message.get())

    def test_start_is_available_from_settings_tab(self):
        self.app.tabs.select(self.app.settings_page)
        self.app._controls()
        self.assertTrue(self.app.start_button.instate(["!disabled"]))
        self.app.start_button.invoke()
        self.pump_until(lambda: self.app.phase == "running")
        self.assertEqual(self.controller.start_calls, 1)
        self.app.stop_button.invoke()
        self.pump_until(lambda: self.app.phase == "stopped")

    def test_start_stop_and_saved_selection(self):
        self.assertIs(self.app.audio.get(), False)
        self.assertIs(self.app.ev6.get(), False)
        self.app.start_button.invoke()
        self.pump_until(lambda: self.app.phase == "running")
        self.assertTrue(self.app.start_button.instate(["disabled"]))
        self.assertTrue(self.app.stop_button.instate(["!disabled"]))
        self.assertIs(self.controller.start_audio, False)
        self.assertIs(self.controller.start_ev6, False)
        self.assertTrue(self.app.nav_button.instate(["disabled"]))
        self.app.tap_nav()
        self.assertEqual(self.controller.nav_calls, 0)
        saved = json.loads(self.app.settings_path.read_text())
        self.assertEqual(saved["image"], "C:/images/Kia, test.qcow2")
        self.assertIs(saved["audio"], False)
        self.assertIs(saved["ev6"], False)
        self.app.stop_button.invoke()
        self.pump_until(lambda: self.app.phase == "stopped")
        self.assertFalse(self.controller.running)
        self.assertTrue(self.app.start_button.instate(["!disabled"]))

    def test_sound_is_captured_on_tk_thread_forwarded_and_saved(self):
        self.app.audio_checkbox.invoke()
        owner = threading.get_ident()
        get_audio = self.app.audio.get

        def read_audio():
            self.assertEqual(threading.get_ident(), owner)
            return get_audio()

        with patch.object(self.app.audio, "get", side_effect=read_audio):
            self.app.start_button.invoke()
            self.pump_until(lambda: self.app.phase == "running")
        self.assertIs(self.controller.start_audio, True)
        saved = json.loads(self.app.settings_path.read_text())
        self.assertIs(saved["audio"], True)

    def test_sound_cannot_change_during_active_operations(self):
        for phase in ("inspecting", "building", "starting", "running", "stopping"):
            with self.subTest(phase=phase):
                self.app.phase = phase
                self.app._controls()
                self.assertTrue(self.app.audio_checkbox.instate(["disabled"]))
                self.app.audio_checkbox.invoke()
                self.assertIs(self.app.audio.get(), False)
        for phase in ("stopped", "error"):
            with self.subTest(phase=phase):
                self.app.phase = phase
                self.app._controls()
                self.assertTrue(self.app.audio_checkbox.instate(["!disabled"]))
                self.app.audio_checkbox.invoke()
                self.assertIs(self.app.audio.get(), True)
                self.app.audio_checkbox.invoke()

    def test_ev6_is_captured_on_tk_thread_forwarded_and_saved(self):
        self.app.ev6_checkbox.invoke()
        owner = threading.get_ident()
        get_ev6 = self.app.ev6.get

        def read_ev6():
            self.assertEqual(threading.get_ident(), owner)
            return get_ev6()

        with patch.object(self.app.ev6, "get", side_effect=read_ev6):
            self.app.start_button.invoke()
            self.pump_until(lambda: self.app.phase == "running")
        self.assertIs(self.controller.start_ev6, True)
        saved = json.loads(self.app.settings_path.read_text())
        self.assertIs(saved["ev6"], True)
        self.assertTrue(self.app.nav_button.instate(["!disabled"]))
        self.assertIn("already be installed", self.app.message.get())

    def test_gps_and_adb_are_captured_forwarded_and_saved(self):
        self.assertIs(self.app.gps.get(), False)
        self.assertIs(self.app.adb.get(), False)
        self.app.gps_checkbox.invoke()
        self.app.adb_checkbox.invoke()
        self.app.gps_latitude.set("51.5074")
        self.app.gps_longitude.set("-0.1278")
        self.app.start_button.invoke()
        self.pump_until(lambda: self.app.phase == "running")
        self.assertIs(self.controller.start_gps, True)
        self.assertIs(self.controller.start_adb, True)
        self.assertEqual(self.controller.start_gps_latitude, 51.5074)
        self.assertEqual(self.controller.start_gps_longitude, -0.1278)
        self.assertIn("127.0.0.1:5555", self.app.message.get())
        saved = json.loads(self.app.settings_path.read_text())
        self.assertIs(saved["gps"], True)
        self.assertIs(saved["adb"], True)
        self.assertEqual(saved["gps_latitude"], "51.5074")
        self.assertEqual(saved["gps_longitude"], "-0.1278")

    def test_vehicle_values_are_forwarded_applied_and_saved(self):
        self.assertEqual(self.app.battery_soc.get(), "80")
        self.app.battery_soc.set("50")
        self.app.ev_range_km.set("210")
        self.app.ambient_c.set("18")
        self.app.driver_temp_c.set("21")
        self.app.passenger_temp_c.set("23")
        self.app.start_button.invoke()
        self.pump_until(lambda: self.app.phase == "running")
        self.assertEqual(self.controller.start_battery_soc, 50)
        self.assertEqual(self.controller.start_ev_range_km, 210)
        self.assertEqual(self.controller.start_ambient_c, 18)
        self.assertEqual(self.controller.start_driver_temp_c, 21)
        self.assertEqual(self.controller.start_passenger_temp_c, 23)
        self.assertTrue(self.app.apply_vehicle_button.instate(["!disabled"]))
        self.app.battery_soc.set("65")
        self.app.apply_vehicle_button.invoke()
        self.pump_until(lambda: not self.app.vehicle_pending)
        self.assertEqual(self.controller.vehicle_calls[-1]["battery_soc"], 65)
        self.assertIn("not confirmed", self.app.message.get())
        saved = json.loads(self.app.settings_path.read_text())
        self.assertEqual(saved["battery_soc"], "65")
        self.assertEqual(saved["ev_range_km"], "210")

    def test_gps_and_adb_cannot_change_during_active_operations(self):
        for phase in ("inspecting", "building", "starting", "running", "stopping"):
            with self.subTest(phase=phase):
                self.app.phase = phase
                self.app._controls()
                self.assertTrue(self.app.gps_checkbox.instate(["disabled"]))
                self.assertTrue(self.app.adb_checkbox.instate(["disabled"]))
                self.assertTrue(self.app.gps_latitude_entry.instate(["disabled"]))

    def test_ev6_cannot_change_and_nav_cannot_run_while_busy(self):
        self.app.ev6.set(True)
        for phase in ("inspecting", "building", "starting", "stopping"):
            with self.subTest(phase=phase):
                self.app.phase = phase
                self.app._controls()
                self.assertTrue(self.app.ev6_checkbox.instate(["disabled"]))
                self.app.ev6_checkbox.invoke()
                self.assertIs(self.app.ev6.get(), True)
                self.assertTrue(self.app.nav_button.instate(["disabled"]))
                self.app.tap_nav()
        self.assertEqual(self.controller.nav_calls, 0)

    def test_nav_rapid_clicks_queue_one_tap_then_three_sequential_taps(self):
        self.app.ev6.set(True)
        self.app.start()
        self.pump_until(lambda: self.app.phase == "running")
        self.assertTrue(self.app.ev6_checkbox.instate(["disabled"]))
        self.app.ev6_checkbox.invoke()
        self.assertIs(self.app.ev6.get(), True)
        self.controller.nav_gate.clear()
        self.app.nav_button.invoke()
        self.assertTrue(self.app.nav_pending)
        self.assertTrue(self.app.nav_button.instate(["disabled"]))
        self.app.nav_button.invoke()
        self.app.tap_nav()
        self.pump_until(lambda: self.controller.nav_calls == 1)
        self.assertTrue(self.app.stop_button.instate(["!disabled"]))
        self.controller.nav_gate.set()
        self.pump_until(lambda: not self.app.nav_pending)
        for count in (2, 3):
            self.app.nav_button.invoke()
            self.pump_until(lambda: not self.app.nav_pending)
            self.assertEqual(self.controller.nav_calls, count)
        self.assertEqual(self.app.phase, "running")
        self.assertEqual(self.app.status.get(), "Running")
        self.assertIn("queued", self.app.message.get())
        self.assertIn("not confirmed", self.app.message.get())
        self.assertTrue(self.app.nav_button.instate(["!disabled"]))

    def test_nav_failure_remains_running_and_retryable(self):
        self.app.ev6.set(True)
        self.app.start()
        self.pump_until(lambda: self.app.phase == "running")
        self.controller.nav_error = "MICOM is busy; retry"
        self.app.nav_button.invoke()
        self.pump_until(lambda: not self.app.nav_pending)
        self.assertEqual(self.app.phase, "running")
        self.assertTrue(self.controller.running)
        self.assertEqual(self.app.status.get(), "Running")
        self.assertIn("NAV tap failed: MICOM is busy", self.app.message.get())
        self.assertTrue(self.app.nav_button.instate(["!disabled"]))
        self.assertTrue(self.app.stop_button.instate(["!disabled"]))
        self.controller.nav_error = None
        self.app.nav_button.invoke()
        self.pump_until(lambda: not self.app.nav_pending)
        self.assertEqual(self.controller.nav_calls, 2)
        self.assertIn("queued", self.app.message.get())

    def test_nav_reply_during_stop_does_not_end_stopping_or_reenable_controls(self):
        self.app.ev6.set(True)
        self.app.start()
        self.pump_until(lambda: self.app.phase == "running")
        self.controller.nav_gate.clear()
        self.controller.stop_gate.clear()
        self.app.nav_button.invoke()
        self.app.stop_button.invoke()
        self.assertEqual(self.app.phase, "stopping")
        stopping_message = self.app.message.get()
        self.controller.nav_gate.set()
        self.pump_until(lambda: not self.app.nav_pending)
        self.assertEqual(self.app.phase, "stopping")
        self.assertEqual(self.app.message.get(), stopping_message)
        self.assertTrue(self.app.progress.winfo_manager())
        self.assertTrue(self.app.nav_button.instate(["disabled"]))
        self.assertTrue(self.app.ev6_checkbox.instate(["disabled"]))
        self.controller.stop_gate.set()
        self.pump_until(lambda: self.app.phase == "stopped")
        self.assertFalse(self.controller.running)

    def test_close_during_nav_stops_process_and_ignores_failed_nav_reply(self):
        self.app.ev6.set(True)
        self.app.start()
        self.pump_until(lambda: self.app.phase == "running")
        self.controller.nav_gate.clear()
        self.controller.stop_gate.clear()
        self.controller.nav_error = "QMP disconnected"
        self.app.nav_button.invoke()
        with patch.object(self.root, "destroy") as destroy:
            self.app.close()
            self.pump_until(lambda: self.controller.stop_calls == 1)
            destroy.assert_not_called()
            self.controller.nav_gate.set()
            self.pump_until(lambda: not self.app.nav_pending)
            self.assertTrue(self.app.close_pending)
            self.assertEqual(self.app.phase, "stopping")
            self.assertTrue(self.app.nav_button.instate(["disabled"]))
            self.controller.stop_gate.set()
            self.pump_until(lambda: destroy.called)
        self.assertFalse(self.controller.running)

    def test_process_exit_during_nav_is_reaped_and_late_reply_keeps_exit_error(self):
        self.app.ev6.set(True)
        self.app.start()
        self.pump_until(lambda: self.app.phase == "running")
        self.controller.nav_gate.clear()
        self.app.nav_button.invoke()
        self.controller.exit_code = 7
        self.pump_until(lambda: self.app.phase == "error")
        exit_message = self.app.message.get()
        self.controller.nav_gate.set()
        self.pump_until(lambda: not self.app.nav_pending)
        self.assertEqual(self.app.phase, "error")
        self.assertEqual(self.app.message.get(), exit_message)
        self.assertTrue(self.app.nav_button.instate(["disabled"]))
        self.assertTrue(self.app.start_button.instate(["!disabled"]))

    def test_late_nav_reply_from_old_vm_does_not_report_success_in_new_vm(self):
        self.app.ev6.set(True)
        self.app.start()
        self.pump_until(lambda: self.app.phase == "running")
        old_controller = self.controller
        old_controller.nav_gate.clear()
        self.app.nav_button.invoke()
        self.app.stop_button.invoke()
        self.pump_until(lambda: self.app.phase == "stopped")
        replacement = ControlledEmulator(None, None)
        try:
            with patch.object(gui, "Emulator", return_value=replacement):
                self.app.start()
                self.pump_until(lambda: self.app.phase == "running")
            starting_message = self.app.message.get()
            self.assertTrue(self.app.nav_button.instate(["disabled"]))
            old_controller.nav_gate.set()
            self.pump_until(lambda: not self.app.nav_pending)
            self.assertEqual(self.app.message.get(), starting_message)
            self.assertEqual(self.app.phase, "running")
            self.assertTrue(self.app.nav_button.instate(["!disabled"]))
            self.app.nav_button.invoke()
            self.pump_until(lambda: not self.app.nav_pending)
            self.assertEqual(replacement.nav_calls, 1)
        finally:
            old_controller.nav_gate.set()

    def test_missing_image_cannot_start(self):
        self.app.fields["image"].set("")
        self.assertTrue(self.app.start_button.instate(["disabled"]))
        self.app.start()
        self.assertEqual(self.controller.start_calls, 0)
        self.assertIn("Choose", self.app.message.get())

    def test_start_error_is_visible_and_retryable(self):
        self.controller.start_error = "Runtime is missing qemu-img.exe"
        self.app.start_button.invoke()
        self.pump_until(lambda: self.app.phase == "error")
        self.assertIn("qemu-img.exe", self.app.message.get())
        self.assertTrue(self.app.start_button.instate(["!disabled"]))
        self.assertFalse(self.app.settings_path.exists())

    def test_stop_during_start_keeps_ui_responsive_and_prevents_duplicate_start(self):
        self.controller.start_gate.clear()
        self.app.start()
        self.app.start()
        self.root.update()
        self.app.stop_button.invoke()
        self.assertTrue(self.app.stop_pending)
        self.assertEqual(self.app.phase, "starting")
        self.controller.start_gate.set()
        self.pump_until(lambda: self.app.phase == "stopped")
        self.assertEqual(self.controller.start_calls, 1)
        self.assertEqual(self.controller.stop_calls, 1)
        self.assertFalse(self.controller.running)

    def test_close_during_start_stops_owned_process_before_destroy(self):
        self.controller.start_gate.clear()
        self.app.start()
        with patch.object(self.root, "destroy") as destroy:
            self.app.close()
            destroy.assert_not_called()
            self.controller.start_gate.set()
            self.pump_until(lambda: destroy.called)
        self.assertEqual(self.controller.stop_calls, 1)
        self.assertFalse(self.controller.running)

    def test_failed_stop_keeps_window_open_with_retry(self):
        self.app.start()
        self.pump_until(lambda: self.app.phase == "running")
        self.controller.stop_error = "QEMU did not exit"
        with patch.object(self.root, "destroy") as destroy:
            self.app.close()
            self.pump_until(lambda: self.app.status.get() == "Stop failed")
            destroy.assert_not_called()
        self.assertTrue(self.controller.running)
        self.assertTrue(self.app.stop_button.instate(["!disabled"]))
        self.controller.stop_error = None
        self.app.stop_button.invoke()
        self.pump_until(lambda: self.app.phase == "stopped")

    def test_unexpected_exit_returns_to_editable_state(self):
        self.app.start()
        self.pump_until(lambda: self.app.phase == "running")
        self.controller.exit_code = 7
        self.pump_until(lambda: self.app.phase == "error")
        self.assertIn("7", self.app.message.get())
        self.assertIn("log", self.app.message.get())
        self.assertTrue(self.app.start_button.instate(["!disabled"]))

    def build_choices(self):
        self.app.tabs.select(self.app.build_page)
        self.app.fields["update"].set(str(Path(self.temp.name) / "EV6"))
        self.app.fields["output"].set(str(Path(self.temp.name) / "built.qcow2"))
        self.app.credentials.set("01" * 16 + ":" + "02" * 16)

    def test_update_input_opens_folder_picker_and_shows_detected_version(self):
        folder = str(Path(self.temp.name) / "EV6")
        package = SimpleNamespace(model="2022_EV6_USA", version="V016.010", system=Path(folder) / "new_system_package.tar")
        with patch.object(gui.filedialog, "askdirectory", return_value=folder) as picker, \
             patch.object(gui.filedialog, "askopenfilename") as file_picker, \
             patch.object(gui, "inspect_update", return_value=package):
            self.app.browse("update", "folder")
            self.pump_until(lambda: self.app.phase == "stopped")
        picker.assert_called_once()
        file_picker.assert_not_called()
        self.assertEqual(self.app.fields["update"].get(), folder)
        self.assertIn("V016.010", self.app.package_info.get())

    def test_load_existing_key_files_masks_them_and_does_not_save_them(self):
        folder = Path(self.temp.name)
        (folder / "image.dat").write_bytes(bytes(range(16)))
        (folder / "iv.dat").write_bytes(bytes(range(16, 32)))
        with patch.object(gui.filedialog, "askdirectory", return_value=str(folder)):
            self.app.keys_button.invoke()
        self.assertEqual(self.app.credentials.get(), bytes(range(16)).hex() + ":" + bytes(range(16, 32)).hex())
        self.assertEqual(str(self.app.credential_entry.cget("show")), "*")
        self.app._save_choices()
        self.assertNotIn(self.app.credentials.get(), self.app.settings_path.read_text())
        (folder / "iv.dat").unlink()
        with patch.object(gui.filedialog, "askdirectory", return_value=str(folder)):
            self.app.keys_button.invoke()
        self.assertEqual(self.app.credentials.get(), "")
        self.assertIn("Could not load key files", self.app.message.get())

    def test_key_files_beside_selected_update_are_loaded_automatically(self):
        folder = Path(self.temp.name)
        (folder / "image.dat").write_bytes(bytes(range(16)))
        (folder / "iv.dat").write_bytes(bytes(range(16, 32)))
        package = SimpleNamespace(model="TEST", version="TEST", system=folder / "new_system_package.tar")
        with patch.object(gui.filedialog, "askdirectory", return_value=str(folder)), \
             patch.object(gui, "inspect_update", return_value=package):
            self.app.browse("update", "folder")
            self.pump_until(lambda: self.app.phase == "stopped")
        self.assertTrue(self.app.credentials.get())
        self.assertIn("key files loaded", self.app.message.get())

    def test_build_selects_result_without_auto_start_or_saving_credentials(self):
        self.build_choices()
        secret = self.app.credentials.get()
        output = Path(self.app.fields["output"].get())

        def build(folder, destination, credentials, runtime_dir, **kwargs):
            self.assertEqual(folder.name, "EV6")
            self.assertEqual(credentials, secret)
            kwargs["progress"]("Checking the image")
            destination.write_bytes(b"synthetic GUI fixture, not a real disk")
            return destination

        with patch.object(gui, "build_image", side_effect=build):
            self.app.start_button.invoke()
            self.pump_until(lambda: self.app.status.get() == "Image ready")
        self.assertEqual(self.app.fields["image"].get(), str(output))
        self.assertEqual(self.app.tabs.select(), str(self.app.image_page))
        self.assertEqual(self.controller.start_calls, 0)
        self.assertEqual(self.app.credentials.get(), "")
        self.assertNotIn(secret, self.app.settings_path.read_text())
        self.assertNotIn("credentials", json.loads(self.app.settings_path.read_text()))
        self.app.start_button.invoke()
        self.pump_until(lambda: self.app.phase == "running")
        self.assertEqual(self.controller.start_calls, 1)

    def test_build_requires_credentials_and_never_treats_tar_as_image(self):
        self.build_choices()
        self.app.credentials.set("")
        self.assertTrue(self.app.start_button.instate(["disabled"]))
        with patch.object(gui, "build_image") as builder:
            self.app.build()
            builder.assert_not_called()
        self.app.tabs.select(self.app.image_page)
        self.app.fields["image"].set("C:/EV6/new_system_package_test.tar")
        self.app.start()
        self.assertEqual(self.controller.start_calls, 0)
        self.assertIn("Build from update folder", self.app.message.get())

    def test_failed_build_does_not_replace_selected_image(self):
        self.build_choices()
        previous = self.app.fields["image"].get()
        with patch.object(gui, "build_image", side_effect=RuntimeError("Package verification failed")):
            self.app.start_button.invoke()
            self.pump_until(lambda: self.app.phase == "error")
        self.assertEqual(self.app.fields["image"].get(), previous)
        self.assertEqual(self.app.tabs.select(), str(self.app.build_page))
        self.assertIn("verification failed", self.app.message.get())
        self.assertFalse(self.app.settings_path.exists())
        self.assertEqual(self.controller.start_calls, 0)

    def test_cancel_and_close_wait_for_builder_cleanup(self):
        self.build_choices()
        entered, cleaned = threading.Event(), threading.Event()

        def build(*args, cancel, **kwargs):
            entered.set()
            if not cancel.wait(timeout=3):
                raise RuntimeError("Test did not cancel the build")
            cleaned.set()
            raise RuntimeError("Build cancelled. Unfinished output removed.")

        with patch.object(gui, "build_image", side_effect=build), \
             patch.object(self.root, "destroy") as destroy:
            self.app.start_button.invoke()
            self.assertTrue(entered.wait(1))
            self.app.close()
            self.pump_until(lambda: destroy.called)
        self.assertTrue(cleaned.is_set())
        self.assertFalse(Path(self.app.fields["output"].get()).exists())
        self.assertEqual(self.controller.start_calls, 0)

    def test_cancelled_file_picker_keeps_selection(self):
        before = self.app.fields["image"].get()
        with patch.object(gui.filedialog, "askopenfilename", return_value=""):
            self.app.browse("image", [("Images", "*.qcow2")])
        self.assertEqual(self.app.fields["image"].get(), before)


class SettingsRecoveryTests(unittest.TestCase):
    def test_sound_settings_accept_only_boolean_true(self):
        for value in (True, False, None, 0, 1, "true", "false", "1", [], [True], {}):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary)
                (path / "launcher.json").write_text(json.dumps({"audio": value}))
                root = tk.Tk()
                root.withdraw()
                try:
                    app = gui.Launcher(root, path)
                    self.assertIs(app.audio.get(), value is True)
                    self.assertEqual(app.audio_checkbox.instate(["selected"]), value is True)
                    app._save_choices()
                    saved = json.loads(app.settings_path.read_text())
                    self.assertIs(saved["audio"], value is True)
                finally:
                    for callback in root.tk.call("after", "info"):
                        root.after_cancel(callback)
                    root.destroy()

    def test_ev6_settings_accept_only_boolean_true_and_persist(self):
        for value in (True, False, None, 0, 1, "true", "false", "1", [], [True], {}):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary)
                (path / "launcher.json").write_text(json.dumps({"ev6": value}))
                root = tk.Tk()
                root.withdraw()
                try:
                    app = gui.Launcher(root, path)
                    self.assertIs(app.ev6.get(), value is True)
                    self.assertEqual(app.ev6_checkbox.instate(["selected"]), value is True)
                    app._save_choices()
                    saved = json.loads(app.settings_path.read_text())
                    self.assertIs(saved["ev6"], value is True)
                    restored = gui.Launcher(root, path)
                    self.assertIs(restored.ev6.get(), value is True)
                finally:
                    for callback in root.tk.call("after", "info"):
                        root.after_cancel(callback)
                    root.destroy()

    def test_gps_and_adb_settings_accept_only_boolean_true_and_persist(self):
        for value in (True, False, None, 0, 1, "true"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary)
                (path / "launcher.json").write_text(json.dumps({"gps": value, "adb": value}))
                root = tk.Tk()
                root.withdraw()
                try:
                    app = gui.Launcher(root, path)
                    self.assertIs(app.gps.get(), value is True)
                    self.assertIs(app.adb.get(), value is True)
                    app._save_choices()
                    saved = json.loads(app.settings_path.read_text())
                    self.assertIs(saved["gps"], value is True)
                    self.assertIs(saved["adb"], value is True)
                finally:
                    for callback in root.tk.call("after", "info"):
                        root.after_cancel(callback)
                    root.destroy()

    def test_invalid_settings_recover_to_editable_build_workflow(self):
        for content in ("[]", "null", "{broken"):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary)
                (path / "launcher.json").write_text(content)
                root = tk.Tk()
                root.withdraw()
                try:
                    with patch.object(gui, "default_runtime_dir", return_value=""):
                        app = gui.Launcher(root, path)
                    self.assertEqual(app.tabs.select(), str(app.build_page))
                    self.assertEqual(app.fields["update"].get(), "")
                    self.assertIn("could not be loaded", app.message.get())
                    self.assertTrue(app.start_button.instate(["disabled"]))
                    app.fields["runtime"].set("C:/runtime")
                    app.fields["update"].set("C:/EV6")
                    app.fields["output"].set("C:/new.qcow2")
                    app.credentials.set("00" * 16 + ":" + "11" * 16)
                    self.assertTrue(app.start_button.instate(["!disabled"]))
                finally:
                    for callback in root.tk.call("after", "info"):
                        root.after_cancel(callback)
                    root.destroy()


if __name__ == "__main__":
    unittest.main()
