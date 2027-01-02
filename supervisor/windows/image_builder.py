"""Inspect Gen5W update folders and publish images built by the shared Swift core."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
from typing import Callable

from supervisor.windows.core import request


SYSTEM_PREFIX = "new_system_package_"
MAP_PATTERN = re.compile(r"navi_backup\.tar[1-9][0-9]*")
METADATA_LIMIT = 1024 * 1024


class BuildCancelled(RuntimeError):
    pass


@dataclass(frozen=True)
class Update:
    version: str
    model: str
    system: Path
    extra: Path
    navigation: tuple[Path, ...]
    file_count: int


def _check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise BuildCancelled("Image build cancelled.") from None


def _regular(path: Path) -> int:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"Expected a regular, non-linked file: {path.name}")
    return info.st_size


def _read_bounded(path: Path, limit: int, too_large: str) -> bytes:
    if _regular(path) > limit:
        raise ValueError(too_large)
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError(too_large)
    return data


def credentials_from_files(folder: Path) -> str:
    """Read an existing user-supplied pair; never discover or derive keys."""
    values = []
    for name in ("image.dat", "iv.dat"):
        invalid = f"{name} must contain 16 raw bytes or 32 hexadecimal digits."
        data = _read_bounded(Path(folder) / name, 128, invalid)
        if len(data) == 16:
            values.append(data.hex())
            continue
        try:
            text = data.decode("utf-8-sig").strip()
        except UnicodeError:
            raise ValueError(invalid) from None
        if not re.fullmatch(r"[0-9a-fA-F]{32}", text):
            raise ValueError(invalid)
        values.append(text.lower())
    return ":".join(values)


def _metadata(files: list[Path], system: Path) -> tuple[str, str, set[str]]:
    version = system.stem.removeprefix(SYSTEM_PREFIX)
    model = system.parent.name
    expected_maps: set[str] = set()
    matched = False
    for path in files:
        if path.suffix.lower() != ".ver":
            continue
        data = _read_bounded(path, METADATA_LIMIT, "Update .ver metadata is too large.")
        try:
            lines = data.decode("utf-8-sig").splitlines()
        except UnicodeError:
            raise ValueError(f"Invalid UTF-8 in update metadata: {path.name}") from None
        rows = [line.split("|", 5) for line in lines]
        owners = {row[0] for row in rows if len(row) > 1 and row[1] == system.name}
        if not owners:
            continue
        if matched:
            raise ValueError("Ambiguous .ver metadata for the selected system package.")
        matched = True
        header = rows[0]
        if len(header) >= 5 and header[0] == "+":
            version = header[2] or version
            model = header[4] or model
        expected_maps = {row[1] for row in rows if len(row) > 1 and row[0] in owners
                         and MAP_PATTERN.fullmatch(row[1])}
    return version, model, expected_maps


def inspect_update(folder: Path, include_maps: bool = False) -> Update:
    folder = Path(folder).resolve()
    if not folder.is_dir():
        raise ValueError("Choose an existing Gen5W update folder, not an image file.")
    files = list(folder.iterdir())

    def systems(entries):
        return (p for p in entries if p.name.startswith(SYSTEM_PREFIX) and p.suffix == ".tar")

    candidates = list(systems(files))
    if not candidates:
        for child in files:
            info = child.lstat()
            if (stat.S_ISDIR(info.st_mode) and
                    not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                candidates.extend(systems(child.iterdir()))
    if len(candidates) != 1:
        raise ValueError("Choose a folder containing exactly one new_system_package_*.tar update (at most one folder level below).")
    system = candidates[0]
    parent = system.parent
    if parent != folder:
        files = list(parent.iterdir())
    extra = parent / ("new_extra_" + system.name.removeprefix("new_system_"))
    software = parent / "sw_backup.tar"
    for archive in (system, extra, software):
        try:
            if _regular(archive) == 0:
                raise ValueError(f"Archive {archive.name} is empty.")
        except FileNotFoundError:
            raise ValueError(f"Required matching archive is missing: {archive.name}") from None
    version, model, expected_maps = _metadata(files, system)
    navigation = [software]
    if include_maps:
        maps = sorted((p for p in files if MAP_PATTERN.fullmatch(p.name)), key=lambda p: (len(p.name), p.name))
        if (not maps or expected_maps.difference(p.name for p in maps) or
                any(p.name != f"navi_backup.tar{i}" for i, p in enumerate(maps, 1))):
            raise ValueError("Navigation maps are missing or incomplete; supply every navi_backup.tarN file or disable maps.")
        for archive in maps:
            if _regular(archive) == 0:
                raise ValueError(f"Navigation archive {archive.name} is empty.")
        navigation.extend(maps)
    return Update(version, model, system, extra, tuple(navigation), sum(p.is_file() for p in files))


def build_image(folder: Path, output: Path, credentials: str, runtime_dir: Path, *,
                include_maps: bool = False, disk_size: int = 128, sest_backup: Path | None = None,
                progress: Callable[[str], None] | None = None,
                cancel: threading.Event | None = None) -> Path:
    _check_cancel(cancel)
    output = Path(output).absolute()
    if output.suffix.lower() != ".qcow2" or not output.parent.is_dir() or (os.name == "nt" and ":" in output.name):
        raise ValueError("Choose a new .qcow2 filename in an existing destination folder.")
    output = output.parent.resolve() / output.name
    if os.path.lexists(output):
        raise FileExistsError("The output already exists. Choose a new .qcow2 filename.")
    update = inspect_update(folder, include_maps)
    if sest_backup is not None:
        sest_backup = Path(sest_backup).absolute()
        _regular(sest_backup)
    _check_cancel(cancel)
    # The bridge can be killed mid-build. All of its temporary files and its
    # publication stay inside our staging directory until the request succeeds.
    with tempfile.TemporaryDirectory(prefix=".gen5w-build-", dir=output.parent) as directory:
        staged = Path(directory) / "image.qcow2"
        try:
            request(Path(runtime_dir).absolute(), "buildImage", progress=progress, cancel=cancel,
                    package=str(update.system.parent), output=str(staged), credentials=credentials.strip(),
                    diskSize=disk_size, includeMaps=include_maps,
                    sestBackup=str(sest_backup) if sest_backup is not None else None)
        except RuntimeError:
            _check_cancel(cancel)
            raise
        _check_cancel(cancel)
        # Publication is the commit point. Never replace or unlink the caller's path.
        if os.name == "nt":
            staged.rename(output)
        else:
            os.link(staged, output)
    return output
