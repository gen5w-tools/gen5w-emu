"""Exercise the bridge over real process pipes without firmware or Swift."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from textwrap import dedent
import threading
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from supervisor.windows import core


class WindowsCoreTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="gen5w core ")
        self.addCleanup(work.cleanup)
        self.runtime = Path(work.name)

    def child(self, body, operation="inspectImage", **fields):
        script = "import json, os, sys, time\n"
        script += "def emit(**event):\n    print(json.dumps(event), flush=True)\n"
        script += "data = json.loads(sys.stdin.buffer.read().decode('utf-8'))\n"
        script += dedent(body)
        with patch.object(core, "_command", return_value=[sys.executable, "-u", "-c", script]) as command:
            result = core.request(self.runtime, operation, **fields)
        command.assert_called_once_with(self.runtime / "Gen5WWindowsCore.exe")
        return result

    def test_request_closes_stdin_and_delivers_utf8_paths_and_ordered_progress(self):
        image = self.runtime / "image ü.qcow2"
        messages = []
        result = self.child("""
            emit(type='progress', message='Inspecting ü')
            emit(type='progress', message='Reading metadata')
            emit(type='result', result=data)
        """, progress=messages.append, image=image, runtimeDirectory="ignored")
        self.assertEqual(result, {"operation": "inspectImage", "image": str(image),
                                  "runtimeDirectory": str(self.runtime)})
        self.assertEqual(messages, ["Inspecting ü", "Reading metadata"])

    def test_malformed_output_is_not_a_result(self):
        cases = {
            "not JSON": "print('secret-looking junk')",
            "invalid UTF-8": "sys.stdout.buffer.write(b'\\xff\\n')",
            "oversized line": "print('x' * (2 * 1024 * 1024))",
            "unfinished line": "sys.stdout.write('{\"type\":\"result\",\"result\":{}}')",
            "wrong result type": "emit(type='result', result=[])",
            "no terminal frame": "emit(type='progress', message='working')",
            "duplicate terminal frame": "emit(type='result', result={}); emit(type='result', result={})",
            "progress after result": "emit(type='result', result={}); emit(type='progress', message='late')",
            "result with failure status": "emit(type='result', result={}); sys.exit(1)",
            "error with success status": "emit(type='error', message='not a real error')",
            "error with wrong failure status": "emit(type='error', message='wrong exit'); sys.exit(2)",
        }
        for case, body in cases.items():
            with self.subTest(case=case), self.assertRaisesRegex(RuntimeError, "invalid response"):
                self.child(body)

    def test_credentials_stay_in_stdin_and_out_of_errors_and_progress(self):
        key, iv = "a12b" * 8, "c34d" * 8
        messages = []
        with self.assertRaisesRegex(RuntimeError, "Image was rejected") as caught:
            self.child("""
                key, iv = data['credentials'].split(':')
                assert len(key) == len(iv) == 32
                for value in [*sys.argv, *os.environ.values()]:
                    assert key not in value and iv not in value
                sys.stderr.write('stderr-only:' + data['credentials'] + 'x' * 200_000)
                emit(type='progress', message='Inspecting ' + key.upper())
                emit(type='error', message='Image was rejected: ' + data['credentials'] + ' ' + iv.upper())
                sys.exit(1)
            """, "inspectSource", credentials=f"{key}:{iv}", progress=messages.append)
        self.assertEqual(len(messages), 1)
        self.assertIn("Inspecting", messages[0])
        public = (str(caught.exception) + repr(messages)).lower()
        self.assertNotIn(key, public)
        self.assertNotIn(iv, public)
        self.assertNotIn("stderr-only", public)

    def test_short_operation_times_out_without_stdout(self):
        with patch.object(core, "_SHORT_TIMEOUT", 0.2):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                self.child("time.sleep(4)")

    def test_build_and_storage_do_not_use_the_short_timeout(self):
        for operation in ("buildImage", "prepareStorage"):
            with self.subTest(operation=operation), patch.object(core, "_SHORT_TIMEOUT", 0.02):
                self.assertEqual(self.child("time.sleep(0.1); emit(type='result', result={'ok': True})",
                                            operation), {"ok": True})

    def test_long_operation_can_be_cancelled_before_any_stdout(self):
        ready = self.runtime / "ready"
        cancel = threading.Event()

        def cancel_child():
            deadline = monotonic() + 3
            while not ready.exists() and monotonic() < deadline:
                sleep(0.01)
            cancel.set()

        watcher = threading.Thread(target=cancel_child)
        watcher.start()
        try:
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                self.child("""
                    from pathlib import Path
                    Path(data['output']).touch()
                    time.sleep(5)
                    emit(type='result', result={})
                """, "buildImage", output=ready, cancel=cancel)
            self.assertTrue(ready.exists(), "cancellation did not reach a running child")
        finally:
            watcher.join()

    @unittest.skipUnless(os.name == "nt", "requires Windows job objects")
    def test_cancellation_terminates_a_descendant_but_not_an_unrelated_process(self):
        import _winapi

        cancel = threading.Event()
        handles = []

        def started(pid):
            handles.append(_winapi.OpenProcess(0x00100000, False, int(pid)))  # SYNCHRONIZE
            cancel.set()

        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        try:
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                self.child("""
                    import subprocess
                    worker = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'],
                                              creationflags=subprocess.CREATE_NO_WINDOW)
                    emit(type='progress', message=str(worker.pid))
                    time.sleep(8)
                """, "buildImage", progress=started, cancel=cancel)
            self.assertEqual(len(handles), 1)
            self.assertEqual(_winapi.WaitForSingleObject(handles[0], 2000), _winapi.WAIT_OBJECT_0)
            self.assertIsNone(unrelated.poll())
        finally:
            for handle in handles:
                _winapi.CloseHandle(handle)
            unrelated.kill()
            unrelated.wait()
