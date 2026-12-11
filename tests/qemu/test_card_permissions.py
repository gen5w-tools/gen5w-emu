#!/usr/bin/env python3
"""Verify real QEMU backend permissions for read-only and writable eMMC profiles."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from test_supervisor import QMP


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    args = ap.parse_args()
    args.qemu = args.qemu.resolve()
    args.output.mkdir(exist_ok=False)
    cases = [
        ('historical-readonly', False, False, True, True),
        ('full-readonly', True, False, True, True),
        ('writable-overlay', True, True, False, True),
        ('reject-implicit-writes', True, False, False, False),
        ('reject-readonly-writes', True, True, True, False),
        ('reject-restricted-writes', False, True, False, False),
    ]
    results = []
    with tempfile.TemporaryDirectory(prefix='card-perms-') as tmp:
        root = Path(tmp)
        base = root/'base.qcow2'
        subprocess.run([str(args.qemu.parent/'qemu-img'), 'create', '-f', 'qcow2',
                        str(base), '65M'], check=True, capture_output=True)
        digest = hashlib.sha256(base.read_bytes()).hexdigest()
        for name, full, writes, readonly, allowed in cases:
            overlay = root/f'{name}.qcow2'
            subprocess.run([str(args.qemu.parent/'qemu-img'), 'create', '-f', 'qcow2',
                            '-F', 'qcow2', '-b', str(base), str(overlay)],
                           check=True, capture_output=True)
            argv = [str(args.qemu), '-M', f'gen5w-tcc803x-v1,lk-boot={"on" if full else "off"}',
                    '-nodefaults', '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
                    '-global', f'emmc.gen5w-partition-writes={"on" if writes else "off"}',
                    '-drive', f'if=none,id=gen5w-enumeration,format=qcow2,readonly={"on" if readonly else "off"},file={overlay}']
            log = args.output/f'{name}.log'
            if allowed:
                qp = root/'qmp'
                argv += ['-qmp', f'unix:{qp},server=on,wait=off']
                with log.open('w') as stream:
                    p = subprocess.Popen(argv, stdout=stream, stderr=subprocess.STDOUT)
                    q = None
                    try:
                        q = QMP(qp)
                        devices = q.command('query-block')
                        card = next(d for d in devices if d['device'] == 'gen5w-enumeration')
                        assert card['inserted']['ro'] == readonly, card
                        assert Path(card['inserted']['image']['filename']) == overlay
                        q.command('quit')
                        assert p.wait(timeout=5) == 0
                    finally:
                        if q:
                            q.close()
                        if p.poll() is None:
                            p.terminate()
                            p.wait(timeout=5)
                        if qp.exists():
                            qp.unlink()
            else:
                p = subprocess.run(argv, capture_output=True, text=True, timeout=5)
                log.write_text(p.stdout+p.stderr)
                assert p.returncode != 0, name
                assert ('permissions must match' in p.stderr or
                        'partition writes require' in p.stderr), p.stderr
            assert hashlib.sha256(base.read_bytes()).hexdigest() == digest
            results.append(dict(case=name, accepted=allowed, base_unchanged=True))
    result = dict(qemu_sha256=hashlib.sha256(args.qemu.read_bytes()).hexdigest(), cases=results)
    (args.output/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
