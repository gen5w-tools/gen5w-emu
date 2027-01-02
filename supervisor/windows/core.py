"""Private stdin/stdout client for the bundled Windows Swift executable."""
from collections.abc import Callable
from contextlib import contextmanager
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import subprocess
import sys
from threading import Event, Thread
from time import monotonic


_MAX_FRAME = 1024 * 1024  # Swift's request limit; also bound each response line.
_SHORT_TIMEOUT = 30.0
_FINISH_TIMEOUT = 5.0
_POLL = 0.05
_LONG_OPERATIONS = {"buildImage", "prepareStorage"}
_PATH_FIELDS = ("package", "output", "sestBackup", "image", "vmDirectory",
                "otpSeed", "rom", "overlay", "otp", "logs")
_BROKER = "--gen5w-core-broker"
_INVALID = "Gen5W Windows Core returned an invalid response."


def _command(executable):
    if os.name == "nt" and getattr(sys, "frozen", False):
        return [sys.executable, _BROKER]
    return [str(executable)]


def _frozen_broker():
    import _winapi
    import ctypes
    import msvcrt

    # A windowed PyInstaller executable may not have Python sys.std* streams.
    current = _winapi.GetCurrentProcess()
    stdin = _winapi.DuplicateHandle(current, _winapi.GetStdHandle(_winapi.STD_INPUT_HANDLE),
                                    current, 0, False, _winapi.DUPLICATE_SAME_ACCESS)
    with os.fdopen(msvcrt.open_osfhandle(stdin, os.O_RDONLY | os.O_BINARY), "rb") as source:
        payload = source.read(_MAX_FRAME + 1)
    if not payload or len(payload) > _MAX_FRAME:
        return 2
    # The parent sends stdin only after job assignment. Reset the loader only
    # in this one-shot broker, never in the multithreaded supervisor.
    if not ctypes.WinDLL("kernel32").SetDllDirectoryW(None):
        return 2
    executable = Path.cwd() / "Gen5WWindowsCore.exe"
    with subprocess.Popen([str(executable)], stdin=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=subprocess.CREATE_NO_WINDOW) as child:
        child.communicate(payload)
        return child.returncode


@contextmanager
def _owned_job(process):
    if os.name != "nt":
        yield lambda: None
        return

    import ctypes as ct
    from ctypes import wintypes as wt

    class BasicLimits(ct.Structure):
        _fields_ = [("process_time", ct.c_longlong), ("job_time", ct.c_longlong),
                    ("flags", wt.DWORD), ("min_working_set", ct.c_size_t),
                    ("max_working_set", ct.c_size_t), ("max_processes", wt.DWORD),
                    ("affinity", ct.c_size_t), ("priority", wt.DWORD), ("scheduling", wt.DWORD)]

    class ExtendedLimits(ct.Structure):
        _fields_ = [("basic", BasicLimits), ("io", ct.c_ulonglong * 6),
                    ("process_memory", ct.c_size_t), ("job_memory", ct.c_size_t),
                    ("peak_process_memory", ct.c_size_t), ("peak_job_memory", ct.c_size_t)]

    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ct.c_void_p, wt.LPCWSTR]
    kernel.CreateJobObjectW.restype = wt.HANDLE
    kernel.SetInformationJobObject.argtypes = [wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    handle = kernel.CreateJobObjectW(None, None)
    if not handle:
        raise RuntimeError("Could not create the Gen5W Windows Core process job.")

    def close():
        nonlocal handle
        if handle:
            kernel.CloseHandle(handle)
            handle = None

    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE; no breakaway.
        if not (kernel.SetInformationJobObject(handle, 9, ct.byref(limits), ct.sizeof(limits))
                and kernel.AssignProcessToJobObject(handle, int(process._handle))):
            raise RuntimeError("Could not contain the Gen5W Windows Core process tree in a Windows job.")
        yield close
    finally:
        close()


def _invalid_constant(_):
    raise ValueError("Invalid JSON constant")


def _read_frames(stdout, frames, stopped):
    while not stopped.is_set():
        try:
            line = stdout.readline(_MAX_FRAME + 1) or None
        except OSError:
            line = b""  # An invalid frame, without the OS diagnostic.
        while not stopped.is_set():
            try:
                frames.put(line, timeout=_POLL)
                break
            except Full:
                pass
        if line is None or len(line) > _MAX_FRAME or not line.endswith(b"\n"):
            return


def _events(process, close_job, payload, progress, cancel, deadline, redact, threads, stopped):
    frames = Queue(maxsize=4)
    write_failed = Event()

    def send():
        try:
            with process.stdin:
                process.stdin.write(payload)
        except OSError:
            write_failed.set()

    def check():
        if cancel is not None and cancel.is_set():
            raise RuntimeError("Gen5W Windows Core operation cancelled.")
        if deadline is not None and monotonic() >= deadline:
            raise RuntimeError("Gen5W Windows Core operation timed out.")

    check()
    for target, args in ((_read_frames, (process.stdout, frames, stopped)), (send, ())):
        thread = Thread(target=target, args=args)
        thread.start()
        threads.append(thread)

    terminal = None
    while True:
        check()
        try:
            line = frames.get(timeout=_POLL)
        except Empty:
            if process.poll() is not None:
                close_job()  # Descendants must not hold the pipe open after the bridge exits.
            continue
        check()
        if line is None:
            break
        if terminal is not None or len(line) > _MAX_FRAME or not line.endswith(b"\n"):
            raise RuntimeError(_INVALID)
        try:
            event = json.loads(line.decode("utf-8"), parse_constant=_invalid_constant)
        except (ValueError, RecursionError):
            raise RuntimeError(_INVALID) from None
        if not isinstance(event, dict):
            raise RuntimeError(_INVALID)
        kind = event.get("type")
        message = event.get("message")
        if kind == "progress" and isinstance(message, str):
            if progress is not None:
                try:
                    progress(redact(message))
                except Exception:
                    raise RuntimeError("Could not deliver Gen5W Windows Core progress.") from None
        elif ((kind == "error" and isinstance(message, str)) or
              (kind == "result" and isinstance(event.get("result"), dict))):
            terminal = event
            finish = monotonic() + _FINISH_TIMEOUT
            deadline = min(deadline, finish) if deadline is not None else finish
        else:
            raise RuntimeError(_INVALID)

    finish = monotonic() + _FINISH_TIMEOUT
    deadline = min(deadline, finish) if deadline is not None else finish
    while True:
        check()
        try:
            status = process.wait(timeout=_POLL)
            break
        except subprocess.TimeoutExpired:
            pass
    close_job()
    threads[1].join()
    check()
    if terminal is None:
        if status != 0:
            raise RuntimeError(f"Gen5W Windows Core exited without a response (exit code {status}).")
    elif terminal["type"] == "error" and status == 1:
        raise RuntimeError(redact(terminal["message"]) or "Gen5W Windows Core could not complete the operation.")
    elif terminal["type"] == "result" and status == 0 and not write_failed.is_set():
        return terminal["result"]
    raise RuntimeError(_INVALID)


def _path_string(value):
    if isinstance(value, os.PathLike):
        return os.fsdecode(os.fspath(value))
    raise TypeError("Expected a JSON value or a path")


def request(runtime_dir: Path, operation: str, *, progress: Callable[[str], None] | None = None,
            cancel: Event | None = None, **fields) -> dict:
    """Send one request; deliver progress on the calling thread and return its result object."""
    if cancel is not None and cancel.is_set():
        raise RuntimeError("Gen5W Windows Core operation cancelled.")
    runtime = runtime_dir.absolute()
    windows = os.name == "nt"
    if windows:
        # Native tools are bundled beside the bridge, not found through the Python bundle or PATH.
        env = {name: os.environ[name] for name in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP")
               if name in os.environ}
        for name in _PATH_FIELDS:
            if isinstance(fields.get(name), (str, os.PathLike)) and fields[name]:
                fields[name] = os.path.abspath(os.fsdecode(fields[name]))
    else:
        env = None
    try:
        data = json.dumps(dict(fields, operation=operation, runtimeDirectory=str(runtime)),
                          ensure_ascii=False, allow_nan=False, default=_path_string).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        raise RuntimeError("Could not encode the Gen5W Windows Core request as UTF-8 JSON.") from None
    if len(data) > _MAX_FRAME:
        raise RuntimeError("Gen5W Windows Core request exceeds 1 MiB.")

    credentials = fields.get("credentials")
    secrets = set()
    if isinstance(credentials, str):
        secrets = {text for part in [credentials, *credentials.split(":")] if (text := part.strip())}
    sensitive = re.compile("|".join(re.escape(part) for part in sorted(secrets, key=len, reverse=True)),
                           re.IGNORECASE) if secrets else None

    def redact(message):
        return sensitive.sub("[redacted]", message) if sensitive is not None else message

    deadline = None if operation in _LONG_OPERATIONS else monotonic() + _SHORT_TIMEOUT
    try:
        process = subprocess.Popen(_command(runtime / "Gen5WWindowsCore.exe"), stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                                   cwd=runtime if windows else None,
                                   creationflags=subprocess.CREATE_NO_WINDOW if windows else 0)
    except (OSError, ValueError):
        raise RuntimeError("Could not start Gen5WWindowsCore.exe. Check the selected Windows runtime bundle.") from None

    threads = []
    stopped = Event()
    with process:
        try:
            with _owned_job(process) as close_job:
                return _events(process, close_job, data, progress, cancel, deadline, redact, threads, stopped)
        finally:
            stopped.set()
            if process.poll() is None:
                process.kill()
            process.wait()
            for thread in threads:
                thread.join()


# The frozen GUI imports this module before creating a window. Reuse that
# executable as the broker so a portable install needs no extra Python runtime.
if os.name == "nt" and getattr(sys, "frozen", False) and sys.argv[1:] == [_BROKER]:
    try:
        status = _frozen_broker()
    except (OSError, ValueError):
        status = 2
    raise SystemExit(status)
