#!/usr/bin/env python3
"""Exercise the native QMP client against bounded, scripted local peers."""
import argparse
import fcntl
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import threading


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('supervisor', type=Path)
    ap.add_argument('report', type=Path)
    args = ap.parse_args()
    cli = str(args.supervisor.resolve())
    passed = []
    with tempfile.TemporaryDirectory(prefix='g5w-control-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        execution = root / 'execution'
        execution.mkdir()
        (root / 'vm.json').write_text(json.dumps({
            'schemaVersion': 1, 'id': 'protocol-fixture', 'kind': 'owned-diagnostic',
            'machine': 'gen5w-tcc803x-v1', 'files': {}}))
        with (execution / 'lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for action in ('status', 'reset', 'stop'):
                result = subprocess.run([cli, action, str(root), *(['--force'] if action == 'stop' else [])],
                                        capture_output=True, text=True, timeout=8)
                assert result.returncode == 1 and 'not a local socket' in result.stderr, result
                assert 'runtime-stopped' not in result.stderr, result
            passed.append('busy lock without endpoint is an error for every control command')

            def check(name, action, reply, expected=None, error=None):
                path = execution / 'qmp.sock'
                path.unlink(missing_ok=True)
                failures = []
                with socket.socket(socket.AF_UNIX) as server:
                    server.bind(str(path))
                    server.listen(1)
                    server.settimeout(8)

                    def serve():
                        try:
                            with server.accept()[0] as peer:
                                peer.settimeout(8)
                                with peer.makefile('rwb', buffering=0) as stream:
                                    reply(peer, stream)
                        except (BrokenPipeError, ConnectionResetError):
                            pass  # Expected when the client rejects a malformed peer.
                        except Exception as exc:
                            failures.append(exc)

                    thread = threading.Thread(target=serve)
                    thread.start()
                    result = subprocess.run([cli, action, str(root), *(['--force'] if action == 'stop' else [])],
                                            capture_output=True, text=True, timeout=12)
                    thread.join(timeout=9)
                    assert not thread.is_alive() and not failures, (name, failures)
                if error:
                    assert result.returncode == 1 and error in result.stderr, (name, result)
                    assert 'runtime-stopped' not in result.stderr, result
                else:
                    assert result.returncode == 0, (name, result)
                    assert json.loads(result.stdout)['state'] == expected, result
                passed.append(name)

            def send(stream, obj):
                stream.write(json.dumps(obj).encode() + b'\r\n')

            def handshake(stream):
                send(stream, {'QMP': {'version': {}, 'capabilities': []}})
                request = json.loads(stream.readline())
                assert request['execute'] == 'qmp_capabilities'
                send(stream, {'return': {}, 'id': request['id']})
                return json.loads(stream.readline())

            def fragmented(peer, stream):
                request = handshake(stream)
                assert request['execute'] == 'query-status'
                data = (json.dumps({'event': 'STOP'}) + '\n' + json.dumps({
                    'return': {'status': 'running'}, 'id': request['id']}) + '\n').encode()
                for start in range(0, len(data), 3):
                    peer.sendall(data[start:start + 3])

            check('fragmented responses and interleaved events', 'status', fragmented, expected='running')

            def rejected(peer, stream):
                request = handshake(stream)
                send(stream, {'error': {'class': 'GenericError', 'desc': 'injected refusal'}, 'id': request['id']})

            check('QMP errors remain failures', 'reset', rejected, error='injected refusal')

            def wrong_id(peer, stream):
                request = handshake(stream)
                send(stream, {'return': {}, 'id': request['id'] + 1})

            check('mismatched reply IDs rejected', 'reset', wrong_id, error='unexpected QMP response ID')
            check('invalid greeting rejected', 'status', lambda p, f: send(f, {}), error='invalid QMP greeting')
            check('malformed JSON rejected', 'status', lambda p, f: f.write(b'{bad}\n'), error='gen5w:')
            check('premature EOF rejected', 'status', lambda p, f: None, error='closed before command acknowledgement')
            check('oversized response rejected', 'status', lambda p, f: p.sendall(b'x' * (1024 * 1024 + 4096)),
                  error='exceeds size limit')

            def stall(peer, stream):
                # Wait for the client's deadline/close, rather than sleeping.
                assert peer.recv(1) == b''

            check('silent peer bounded by deadline', 'status', stall, error='timed out')

            def quit_with_lock(peer, stream):
                request = handshake(stream)
                assert request['execute'] == 'quit'
                send(stream, {'return': {}, 'id': request['id']})

            check('quit acknowledgement cannot substitute for writer exit', 'stop', quit_with_lock,
                  error='writer lock is still held')
            path = execution / 'qmp.sock'
            path.unlink()
            outside = root / 'external-socket'
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(outside))
                path.symlink_to(outside)
                result = subprocess.run([cli, 'status', str(root)], capture_output=True, text=True, timeout=8)
                assert result.returncode == 1 and 'not a local socket' in result.stderr, result
            passed.append('symlinked endpoint rejected')

        result = subprocess.run([cli, 'status', str(root)], capture_output=True, text=True, timeout=8)
        assert result.returncode == 0 and json.loads(result.stdout)['state'] == 'stopped', result
        passed.append('available writer lock establishes stopped state despite stale endpoint')

    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps({'schema_version': 1, 'passed': passed}, indent=2) + '\n')
    print(json.dumps(passed, indent=2))


if __name__ == '__main__':
    main()
