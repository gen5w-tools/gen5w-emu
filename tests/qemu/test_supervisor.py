#!/usr/bin/env python3
"""Native integration checks against owned guests; temporary APFS bundles only."""
import argparse
import json
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time


def connect(path):
    deadline = time.monotonic() + 5
    while True:
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(5)
        try:
            s.connect(str(path))
            return s
        except (FileNotFoundError, ConnectionRefusedError):
            s.close()
            if time.monotonic() > deadline:
                raise
            time.sleep(.02)


class QMP:
    def __init__(self, path, *, timeout=5):
        self.socket = connect(path)
        self.socket.settimeout(timeout)
        self.file = self.socket.makefile('rwb', buffering=0)
        assert 'QMP' in json.loads(self.file.readline())
        self.command('qmp_capabilities')

    def command(self, command, arguments=None):
        message = {'execute': command, 'id': 1}
        if arguments is not None:
            message['arguments'] = arguments
        self.file.write(json.dumps(message).encode() + b'\n')
        while True:
            line = self.file.readline()
            if not line:
                raise RuntimeError('QMP closed')
            reply = json.loads(line)
            if reply.get('id') == 1:
                if 'error' in reply:
                    raise RuntimeError(reply)
                return reply['return']

    def close(self):
        self.file.close()
        self.socket.close()


class GDB:
    def __init__(self, path):
        self.socket = connect(path)

    def command(self, text):
        data = text.encode()
        self.socket.sendall(b'$' + data + b'#' + f'{sum(data) % 256:02x}'.encode())
        while True:
            char = self.socket.recv(1)
            if not char:
                raise RuntimeError('GDB closed before response')
            if char == b'$':
                break
        packet = b''
        while True:
            char = self.socket.recv(1)
            if not char:
                raise RuntimeError('GDB closed')
            if char == b'#':
                break
            packet += char
        checksum = self.socket.recv(2)
        assert int(checksum, 16) == sum(packet) % 256
        self.socket.sendall(b'+')
        return packet.decode()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('supervisor', type=Path)
    ap.add_argument('runtime', type=Path)
    ap.add_argument('guests', type=Path)
    ap.add_argument('report', type=Path)
    args = ap.parse_args()
    cli = str(args.supervisor.resolve())
    results = []
    def command(*argv, success=True):
        r = subprocess.run([cli, *map(str, argv)], capture_output=True, text=True, timeout=10)
        assert (r.returncode == 0) == success, (argv, r.returncode, r.stderr)
        return r
    with tempfile.TemporaryDirectory(prefix='g5w-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        parent = root / 'parent.gen5w'
        command('init-diagnostic', args.runtime.resolve(), args.guests.resolve(), parent)
        command('inspect', parent)
        assert json.loads(command('status', parent).stdout)['state'] == 'stopped'
        command('reset', parent, success=False)
        command('stop', parent, success=False)
        assert json.loads(command('stop', parent, '--force').stderr)['alreadyStopped']
        command('status', success=False)
        command('reset', success=False)
        process = subprocess.Popen([cli, 'run', str(parent), '--paused', '--debug'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        qmp = None
        child = None
        try:
            started = json.loads(process.stderr.readline())
            assert started['event'] == 'runtime-started', started
            child = started['pid']
            qmp = QMP(parent / 'execution/qmp.sock')
            assert qmp.command('query-status')['status'] == 'prelaunch'
            command('run', parent, success=False)
            command('fork', parent, root / 'busy', success=False)
            results.append('active run/fork rejected')
            gdb = GDB(parent / 'execution/gdb.sock')
            assert gdb.command('m20000000,4') == (args.guests / 'entry64.bin').read_bytes()[:4].hex()
            assert gdb.command('M1a0000000,4:78563412') == 'OK'
            assert gdb.command('m1a0000000,4') == '78563412'
            assert gdb.command('s').startswith('T')
            registers64 = qmp.command('human-monitor-command', {'command-line': 'info registers'})
            assert gdb.command('Z0,20200000,4') == 'OK'
            assert gdb.command('c').startswith('T')
            registers32 = qmp.command('human-monitor-command', {'command-line': 'info registers'})
            assert 'R15=20200000' in registers32, registers32
            assert gdb.command('s').startswith('T')
            assert gdb.command('z0,20200000,4') == 'OK'
            results.append('GDB memory above 4 GiB, breakpoint, A64/A32 single-step')
            assert gdb.command('M16600024,1:a5') == 'OK'
            assert gdb.command('m16600024,1') == 'a5'
            assert gdb.command('Mf0000000,4:78563412') == 'OK'
            assert gdb.command('M140000d8,4:01000065') == 'OK'
            assert gdb.command('M14300080,4:00000001') == 'OK'
            assert gdb.command('M16440034,4:00800100') == 'OK'
            cold_caps = gdb.command('m16440040,8')
            assert gdb.command('M16470004,4:7099feed') == 'OK'
            assert gdb.command('M16470008,4:07000000') == 'OK'
            assert gdb.command('m16440040,8') == '7099feed07000000'
            assert gdb.command('M16440004,4:ff0f0000') == 'OK'
            assert gdb.command('m16440004,4') == '00080000'  # FIFO grew to 2048
            qmp.close(); qmp = None
            state = json.loads(command('status', parent).stdout)['state']
            assert state in ('paused', 'debug'), state
            command('reset', parent)
            qmp = QMP(parent / 'execution/qmp.sock')
            assert gdb.command('m16600024,1') == '00'
            assert gdb.command('m14300080,4') == '00000000'
            assert gdb.command('m14300094,4') == '00000000'
            assert gdb.command('m14300098,4') == '00000000'
            assert gdb.command('m140000d8,4') == '00000000'
            assert gdb.command('m16440034,4') == '00000000'
            assert gdb.command('m16440040,8') == cold_caps
            assert gdb.command('m16470004,4') == cold_caps[:8]
            assert gdb.command('m16470008,4') == cold_caps[8:]
            assert gdb.command('M16440004,4:ff0f0000') == 'OK'
            fifo_bytes = 512 << ((int.from_bytes(bytes.fromhex(cold_caps[:8]), 'little') >> 16) & 3)
            assert gdb.command('m16440004,4') == fifo_bytes.to_bytes(4, 'little').hex()
            assert gdb.command('M16440004,4:00000000') == 'OK'
            results.append('QMP reset restores capability aliases and actual FIFO block bounds')
            assert gdb.command('mf0000000,4') == '78563412'
            results.append('QMP warm reset clears UART/timer/clock/SDHCI state and retains diagnostic SRAM')
            # The child must retain the lock when the supervisor crashes.
            process.kill(); process.wait(timeout=5)
            command('fork', parent, root / 'orphan-copy', success=False)
            results.append('QEMU retains exclusive bundle lock after supervisor SIGKILL')
            gdb.socket.close()
            serial = connect(parent / 'execution/serial.sock')
            qmp.command('cont')
            output = b''
            while b'GEN5W CORE PASS\n' not in output:
                chunk = serial.recv(4096)
                if not chunk:
                    break
                output += chunk
            # PL011 model sends the loopback test byte to its host backend too.
            assert output == b'UGEN5W CORE PASS\n', output
            serial.close()
            # Exit has no supervisor to reap it; wait for lock release through a bounded retry.
            deadline = time.monotonic() + 5
            while True:
                r = subprocess.run([cli, 'fork', str(parent), str(root / 'b.gen5w')], capture_output=True, text=True)
                if r.returncode == 0:
                    break
                assert time.monotonic() < deadline, r.stderr
                time.sleep(.02)
            child = None
            command('fork', parent, root / 'c.gen5w')
            shutil.rmtree(parent)
            moved = root / 'relocated with spaces.gen5w'
            (root / 'b.gen5w').rename(moved)
            for bundle in [moved, root / 'c.gen5w']:
                command('inspect', bundle)
                command('run', bundle)
            results.append('two APFS forks cold-boot after parent deletion and path relocation')
            cold = subprocess.Popen([cli, 'run', str(root / 'c.gen5w'), '--paused', '--debug'],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            cold_qmp = None
            try:
                assert json.loads(cold.stderr.readline())['event'] == 'runtime-started'
                cold_qmp = QMP(root / 'c.gen5w/execution/qmp.sock')
                cold_gdb = GDB(root / 'c.gen5w/execution/gdb.sock')
                assert cold_gdb.command('mf0000000,4') == '00000000'
                cold_gdb.socket.close()
                cold_qmp.close(); cold_qmp = None
                # Control survives an absent supervisor; no process IDs are trusted.
                cold.kill(); cold.wait(timeout=5)
                assert json.loads(command('status', root / 'c.gen5w').stdout)['state'] == 'prelaunch'
                command('reset', root / 'c.gen5w')
                stopped = json.loads(command('stop', root / 'c.gen5w', '--force').stderr)
                assert stopped['consistency'] == 'forced-power-off' and not stopped['alreadyStopped']
                assert json.loads(command('status', root / 'c.gen5w').stdout)['state'] == 'stopped'
                command('fork', root / 'c.gen5w', root / 'after-stop.gen5w')
                command('run', root / 'after-stop.gen5w')
            finally:
                if cold_qmp: cold_qmp.close()
                if cold.poll() is None:
                    cold.kill(); cold.wait(timeout=5)
            results.append('fresh process cold boot zeroes SRAM; RAM is not bundled or forked')
            results.append('CLI status/reset/forced stop survive supervisor crash and release writer lock for cold boot')
            managed = subprocess.Popen([cli, 'run', str(root / 'after-stop.gen5w'), '--paused'],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            managed_qmp = None
            try:
                assert json.loads(managed.stderr.readline())['event'] == 'runtime-started'
                managed_qmp = QMP(root / 'after-stop.gen5w/execution/qmp.sock')
                managed_qmp.close(); managed_qmp = None
                command('stop', root / 'after-stop.gen5w', '--force')
                assert managed.wait(timeout=5) == 0
                assert json.loads(managed.stderr.readline())['event'] == 'runtime-exited'
                assert json.loads(command('stop', root / 'after-stop.gen5w', '--force').stderr)['alreadyStopped']
            finally:
                if managed_qmp: managed_qmp.close()
                if managed.poll() is None:
                    managed.kill(); managed.wait(timeout=5)
            results.append('forced stop reaps managed runtime; repeat stop is idempotent')
            (moved / 'firmware/core.bin').write_bytes(b'corrupt')
            command('run', moved, success=False)
            command('inspect', root / 'c.gen5w')
            results.append('modified payload rejected; sibling remains valid')
            execution = root / 'c.gen5w/execution'
            execution.rename(root / 'saved-execution')
            outside = root / 'outside'
            outside.mkdir()
            execution.symlink_to(outside, target_is_directory=True)
            command('run', root / 'c.gen5w', success=False)
            command('fork', root / 'c.gen5w', root / 'unsafe-fork', success=False)
            command('status', root / 'c.gen5w', success=False)
            command('reset', root / 'c.gen5w', success=False)
            command('stop', root / 'c.gen5w', '--force', success=False)
            assert list(outside.iterdir()) == []
            results.append('symlinked execution directory rejected without external writes')
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps({'schema_version': 1, 'scope': 'owned diagnostic bundles only; no eMMC/storage snapshot claim',
                                               'passed': results, 'registers_a64': registers64,
                                               'registers_a32': registers32}, indent=2) + '\n')
            print(json.dumps(results, indent=2))
        finally:
            if qmp is not None:
                qmp.close()
            if process.poll() is None:
                process.kill(); process.wait(timeout=5)
            if child:
                import os
                import signal
                try: os.kill(child, signal.SIGTERM)
                except ProcessLookupError: pass


if __name__ == '__main__':
    main()
