"""Windows launcher behavior around the shared Swift image builder."""

import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from supervisor.windows import image_builder as builder


SYSTEM = "new_system_package_SYNTHETIC.1.tar"
EXTRA = "new_extra_package_SYNTHETIC.1.tar"
CREDENTIALS = "000102030405060708090a0b0c0d0e0f:101112131415161718191a1b1c1d1e1f"


def package(folder):
    folder.mkdir(parents=True)
    for name in (SYSTEM, EXTRA, "sw_backup.tar"):
        (folder / name).write_bytes(b"archive fixture")


class BuilderTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix="Gen5W 한글, "))
        self.root = Path(temporary)
        self.folder = self.root / "EV6"
        self.output = self.root / "completed image.qcow2"
        self.runtime = self.root / "runtime"
        self.cancel = threading.Event()
        package(self.folder)

    def build(self, **kwargs):
        return builder.build_image(self.root, self.output, CREDENTIALS, self.runtime,
                                   cancel=self.cancel, **kwargs)

    def assert_no_staging(self):
        self.assertEqual(set(self.root.iterdir()),
                         {self.folder} | ({self.output} if os.path.lexists(self.output) else set()))

    def test_inspection_selects_exact_metadata_for_nested_package(self):
        (self.folder / "unrelated.ver").write_text(
            f"+|1|OTHER|KM|OTHER|1|1\nOTHER|copy-{SYSTEM}|1\n", encoding="utf-8")
        (self.folder / "test.ver").write_text(
            f"+|1|CV_E.USA.SYNTHETIC|KM|TEST_EV6|1|1\nTEST_EV6|{SYSTEM}|1\n", encoding="utf-8-sig")
        update = builder.inspect_update(self.root)
        self.assertEqual((update.model, update.version), ("TEST_EV6", "CV_E.USA.SYNTHETIC"))
        self.assertEqual(update.system, self.folder.resolve() / SYSTEM)
        self.assertEqual(update.extra, self.folder.resolve() / EXTRA)
        self.assertEqual(update.navigation, (self.folder.resolve() / "sw_backup.tar",))
        self.assertEqual(update.file_count, 5)

        package(self.root / "second")
        with self.assertRaisesRegex(ValueError, "exactly one"):
            builder.inspect_update(self.root)
        self.assertEqual(builder.inspect_update(self.folder).system, update.system)

    def test_inspection_rejects_missing_or_empty_required_archives(self):
        for name in (SYSTEM, EXTRA, "sw_backup.tar"):
            with self.subTest(name=name):
                archive = self.folder / name
                archive.write_bytes(b"")
                with self.assertRaisesRegex(ValueError, "empty"):
                    builder.inspect_update(self.folder)
                archive.unlink()
                with self.assertRaises(ValueError):
                    builder.inspect_update(self.folder)
                archive.write_bytes(b"archive fixture")

    def test_map_selection_checks_gaps_and_declared_parts_for_selected_model(self):
        (self.folder / "test.ver").write_text(
            f"+|1|CV_E.USA.SYNTHETIC|KM|TEST_EV6|1|1\nTEST_EV6|{SYSTEM}|1\n"
            "TEST_EV6|navi_backup.tar2|1\nOTHER|navi_backup.tar99|1\n", encoding="utf-8")
        first = self.folder / "navi_backup.tar1"
        second = self.folder / "navi_backup.tar2"
        for present in ((), (first,), (second,)):
            with self.subTest(present=present):
                first.unlink(missing_ok=True)
                second.unlink(missing_ok=True)
                for path in present:
                    path.write_bytes(b"map")
                self.assertEqual(len(builder.inspect_update(self.folder).navigation), 1)
                with self.assertRaisesRegex(ValueError, "maps are missing or incomplete"):
                    builder.inspect_update(self.folder, True)
        for index in range(1, 11):
            (self.folder / f"navi_backup.tar{index}").write_bytes(b"map")
        selected = builder.inspect_update(self.folder, True).navigation
        self.assertEqual(tuple(path.name for path in selected),
                         ("sw_backup.tar", *(f"navi_backup.tar{i}" for i in range(1, 11))))
        second.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "navi_backup.tar2.*empty"):
            builder.inspect_update(self.folder, True)

    def test_build_rechecks_map_completeness_before_calling_bridge(self):
        builder.inspect_update(self.folder)
        (self.folder / "navi_backup.tar2").write_bytes(b"map")
        with mock.patch.object(builder, "request") as request:
            with self.assertRaisesRegex(ValueError, "maps are missing or incomplete"):
                self.build(include_maps=True)
            request.assert_not_called()
        self.assert_no_staging()

    def test_build_stages_output_and_publishes_only_after_success(self):
        backup = self.folder / "sest_backup.img"
        backup.write_bytes(b"backup fixture")
        (self.folder / "navi_backup.tar1").write_bytes(b"map")
        messages = []

        def build(runtime, operation, *, progress, cancel, **fields):
            self.assertEqual(runtime, self.runtime)
            self.assertEqual(operation, "buildImage")
            self.assertIs(cancel, self.cancel)
            staged = Path(fields.pop("output"))
            self.assertEqual(fields, {"package": str(self.folder.resolve()), "credentials": CREDENTIALS,
                                      "includeMaps": True, "diskSize": 64, "sestBackup": str(backup)})
            self.assertEqual(staged.parent.parent.resolve(), self.root.resolve())
            progress("Checking the completed disk…")
            staged.write_bytes(b"completed image")
            self.assertFalse(self.output.exists())
            return {"output": str(staged)}

        with mock.patch.object(builder, "request", side_effect=build):
            self.assertEqual(self.build(include_maps=True, disk_size=64, sest_backup=backup,
                                        progress=messages.append), self.output.resolve())
        self.assertEqual(self.output.read_bytes(), b"completed image")
        self.assertIn("Checking the completed disk…", messages)
        self.assert_no_staging()

    def test_existing_and_racing_outputs_are_not_replaced(self):
        self.output.write_bytes(b"existing image")
        with mock.patch.object(builder, "request") as request:
            with self.assertRaises(FileExistsError):
                self.build()
            request.assert_not_called()
        self.assertEqual(self.output.read_bytes(), b"existing image")
        self.output.unlink()

        def build(*args, output, **kwargs):
            Path(output).write_bytes(b"completed image")
            self.output.write_bytes(b"concurrent writer")
            return {"output": output}

        with mock.patch.object(builder, "request", side_effect=build), self.assertRaises(FileExistsError):
            self.build()
        self.assertEqual(self.output.read_bytes(), b"concurrent writer")
        self.assert_no_staging()

    def test_pre_cancel_never_starts_build(self):
        self.cancel.set()
        with mock.patch.object(builder, "request") as request:
            with self.assertRaises(builder.BuildCancelled):
                self.build()
            request.assert_not_called()
        self.assert_no_staging()

    def test_cancel_after_swift_finishes_does_not_publish_or_delete_another_output(self):
        def build(*args, output, cancel, **kwargs):
            Path(output).write_bytes(b"completed image")
            self.output.write_bytes(b"concurrent writer")
            cancel.set()
            return {"output": output}

        with mock.patch.object(builder, "request", side_effect=build), self.assertRaises(builder.BuildCancelled):
            self.build()
        self.assertEqual(self.output.read_bytes(), b"concurrent writer")
        self.assert_no_staging()

    def test_bridge_error_or_cancellation_cleans_nested_staging(self):
        def fail(*args, output, cancel, **kwargs):
            scratch = Path(output).parent / ".gen5w-windows-build-incomplete"
            scratch.mkdir()
            (scratch / "partial.img").write_bytes(b"unfinished image")
            raise RuntimeError("Image build cancelled." if cancel.is_set() else "Package verification failed.")

        with mock.patch.object(builder, "request", side_effect=fail), \
             self.assertRaisesRegex(RuntimeError, "Package verification failed"):
            self.build()
        self.assertFalse(self.output.exists())
        self.assert_no_staging()

        def cancel_build(*args, cancel, **kwargs):
            cancel.set()
            fail(*args, cancel=cancel, **kwargs)

        with mock.patch.object(builder, "request", side_effect=cancel_build), self.assertRaises(builder.BuildCancelled):
            self.build()
        self.assertFalse(self.output.exists())
        self.assert_no_staging()

    def test_credential_files_accept_raw_bytes_or_exact_hex_and_reject_invalid_input(self):
        key, iv = CREDENTIALS.split(":")
        (self.folder / "image.dat").write_bytes(bytes.fromhex(key))
        iv_file = self.folder / "iv.dat"
        iv_file.write_text(iv.upper() + "\n", encoding="utf-8-sig")
        self.assertEqual(builder.credentials_from_files(self.folder), CREDENTIALS)
        for invalid in (b"", b"bad", b"\xff" * 32, b"a" * 129, f"{iv[:2]} {iv[2:]}".encode()):
            with self.subTest(length=len(invalid)):
                iv_file.write_bytes(invalid)
                with self.assertRaisesRegex(ValueError, "iv.dat must contain"):
                    builder.credentials_from_files(self.folder)
        iv_file.unlink()
        with self.assertRaises(FileNotFoundError):
            builder.credentials_from_files(self.folder)

    def test_credential_files_reject_symlinks(self):
        key, iv = CREDENTIALS.split(":")
        (self.folder / "image.dat").write_bytes(bytes.fromhex(key))
        target = self.folder / "target.dat"
        target.write_bytes(bytes.fromhex(iv))
        try:
            (self.folder / "iv.dat").symlink_to(target)
        except OSError as exc:
            self.skipTest(f"Cannot create symlinks: {exc}")
        with self.assertRaisesRegex(ValueError, "non-linked file"):
            builder.credentials_from_files(self.folder)


if __name__ == "__main__":
    unittest.main()
