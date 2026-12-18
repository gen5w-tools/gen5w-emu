#!/usr/bin/env python3
"""Create a pinned external QEMU development tree; never overwrite a tree."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile

PIN = 'e0517349b50ca73ebec2fa85b06050d5c463ca65c738833bd8fc1f15f180be51'


def main():
    root = Path(sys.argv[1]).resolve()
    # The pinned QEMU tree stays small: ~135 MiB tarball, ~200 MiB source and
    # ~150 MiB for the minimal aarch64-softmmu build this repo produces.
    # 4 GiB keeps 8x headroom over the measured ~0.5 GiB peak.
    if shutil.disk_usage(root.parent).free < 4 * 1024**3:
        raise RuntimeError('need 4 GiB free for external source/build allocation')
    root.mkdir(exist_ok=True)
    if any(p.name != 'qemu-10.1.0.tar.xz' for p in root.iterdir()):
        raise RuntimeError('destination must be empty or contain only the archive')
    archive = root / 'qemu-10.1.0.tar.xz'
    if not archive.exists():
        download = archive.with_suffix('.download')
        try:
            subprocess.run(['curl', '-fL', '--retry', '2',
                            'https://download.qemu.org/qemu-10.1.0.tar.xz', '-o', str(download)], check=True)
            download.rename(archive)
        finally:
            download.unlink(missing_ok=True)
    with archive.open('rb') as f:
        digest = hashlib.file_digest(f, 'sha256').hexdigest()
    if digest != PIN:
        raise RuntimeError('QEMU archive hash mismatch')
    dest = root / 'source'
    dest.mkdir(exist_ok=False)
    with tarfile.open(archive) as t:
        for m in t:
            parts = Path(m.name).parts[1:]
            if not parts or parts[0] == 'roms' or not (m.isfile() or m.isdir()):
                continue
            assert '..' not in parts
            p = dest.joinpath(*parts)
            if m.isdir():
                p.mkdir(parents=True, exist_ok=True)
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                with t.extractfile(m) as inp, p.open('xb') as out:
                    shutil.copyfileobj(inp, out)
                p.chmod(m.mode & 0o777)
    (root / 'pin.json').write_text(json.dumps({'version': '10.1.0', 'archive_sha256': digest,
        'tag_commit': 'f8b2f64e2336a28bf0d50b6ef8a7d8c013e9bcf3'}, indent=2) + '\n')
    print(root)


if __name__ == '__main__':
    main()
