#!/usr/bin/env python3
"""Exercise CLI and MCP parity against one disposable VM library."""
import argparse
import json
import os
import platform
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import uuid


def stop_supervisor(root):
    lock = root / 'run' / 'supervisor.lock'
    if not lock.exists():
        return
    try:
        pid = int(lock.read_text())
        os.kill(pid, signal.SIGTERM)
    except (ValueError, ProcessLookupError):
        pass


def exercise(binary, runtime, root):
    linux = platform.system() == 'Linux'
    env = dict(os.environ, GEN5W_SUPERVISOR_HOME=str(root / 'library'), GEN5W_HOME=str(root / 'library'),
               GEN5W_SUPERVISOR_DIR=str(root / 'run'), GEN5W_QEMU_DIR=str(runtime),
               PATH=str(runtime) + os.pathsep + os.environ['PATH'])

    def native(*args):
        proc = subprocess.run([binary, *args, '--json'], env=env, text=True, capture_output=True, timeout=30)
        assert proc.returncode == 0, (args, proc.stderr, proc.stdout)
        return json.loads(proc.stdout)

    def cli(*args, error=False):
        proc = subprocess.run([binary, 'vm', *args], env=env, text=True, capture_output=True, timeout=30)
        if error:
            assert proc.returncode, proc.stdout
            return proc.stderr
        assert proc.returncode == 0, (args, proc.stderr)
        return json.loads(proc.stdout)

    def status(vm, expected):
        deadline = time.monotonic() + 15
        while True:
            state = cli('inspect', vm)
            if state['status'] == expected:
                return state
            assert time.monotonic() < deadline, state
            time.sleep(.1)

    with (root / 'base.raw').open('wb') as base:
        base.truncate(32 << 30)

    with subprocess.Popen([binary, 'mcp'], env=env, text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as mcp:
        request_id = 0

        def send(method, params):
            nonlocal request_id
            request_id += 1
            mcp.stdin.write(json.dumps(dict(jsonrpc='2.0', method=method, id=request_id, params=params)) + '\n')
            mcp.stdin.flush()

        def receive():
            message = json.loads(mcp.stdout.readline())
            assert message['id'] == request_id and 'result' in message, message
            return message['result']

        def tool(tool_name, **args):
            send('tools/call', dict(name=tool_name, arguments=args))
            response = receive()
            assert not response.get('isError'), response
            return response['structuredContent']

        vm = None
        try:
            send('initialize', dict(protocolVersion='2025-11-25'))
            assert receive()['protocolVersion'] == '2025-11-25'
            send('tools/list', {})
            assert len(receive()['tools']) == 8
            created = tool('vm_session', action='create', name='Smoke VM', machineImage=str(root / 'base.raw'),
                           debugger=True, startPaused=True, micom=False)
            vm = created['profile']['id']
            assert cli('ls')['vms'][0]['profile']['id'] == vm
            if linux:
                assert native('ls')[0]['id'] == vm
                native('start', vm)
            else:
                cli('start', vm)
            paused = status(vm, 'paused')
            run = paused['run']
            assert tool('vm_session', action='attach', vm=vm)['run'] == run
            duplicate = cli('start', vm, error=True).lower()
            assert 'active' in duplicate or 'stop' in duplicate, duplicate

            alias = tool('vm_session', action='create', name='Overlay alias', template=vm,
                         overlay=created['profile']['overlay'])['profile']['id']
            try:
                busy = cli('start', alias, error=True).lower()
                assert 'owns' in busy and 'overlay' in busy, busy
            finally:
                tool('vm_session', action='delete', vm=alias)
            captured = tool('vm_inspect', action='capture', vm=vm, run=run, items=[
                dict(kind='registers', cpu='r5'), dict(kind='memory', address='0x20000000', length=16),
                dict(kind='display'),
            ])
            assert all('error' not in item for item in captured['items']), captured
            assert tool('vm_run_until', action='step', vm=vm, run=run, cpu='r5', seconds=5)['matched']

            trace = tool('vm_observe', action='list', vm=vm, run=run, event='sdhci*')
            assert trace['items']
            enabled = tool('vm_observe', action='enable', vm=vm, run=run, event='sdhci*')
            assert enabled['events']
            tool('vm_observe', action='disable', vm=vm, run=run, event='sdhci*')
            assert tool('vm_read', action='read', vm=vm, run=run, stream='r5', cursor=0)['stream'] == 'r5'
            assert tool('vm_console', action='send', vm=vm, run=run, text='\n')['sent'] == 1
            adb = tool('vm_peripheral', action='adb', vm=vm, run=run)
            assert 'address' in adb or adb['available'] is False
            with (root / 'usb.img').open('wb') as usb:
                usb.truncate(32 << 20)
            tool('vm_peripheral', action='attach', vm=vm, run=run, path=str(root / 'usb.img'))
            assert tool('vm_session', action='inspect', vm=vm, run=run)['usbStorage']['path'] == str(root / 'usb.img')
            tool('vm_peripheral', action='eject', vm=vm, run=run)

            tool('vm_checkpoint', action='save', vm=vm, run=run, name='parity')
            checkpoints = tool('vm_checkpoint', action='list', vm=vm, run=run)['items']
            assert any(entry['name'] == 'parity' for entry in checkpoints), checkpoints
            assessment = tool('vm_checkpoint', action='check', vm=vm, run=run, name='parity')
            assert assessment['assessment']['compatibility'] == 'compatible', assessment
            if linux:
                native('snapshot', 'restore', vm, 'parity')
            else:
                tool('vm_checkpoint', action='restore', vm=vm, run=run, name='parity')

            cli('resume', vm)
            status(vm, 'running')
            send('tools/call', dict(name='vm_run_until', arguments=dict(
                action='wait', vm=vm, condition=dict(kind='uart', contains=str(uuid.uuid4())), seconds=8)))
            time.sleep(.4)
            if linux:
                native('pause', vm)
            else:
                cli('pause', vm)
            wait = receive()
            assert wait['structuredContent']['reason'] == 'user_pause', wait

            assert 'stale' in cli('resume', vm, json.dumps(dict(run=str(uuid.uuid4()))), error=True)
            stop_supervisor(root)
            time.sleep(.3)
            assert status(vm, 'paused')['run'] == run
            assert tool('vm_session', action='stop', vm=vm, run=run)['status'] == 'stopping'
            status(vm, 'stopped')
            fork = tool('vm_session', action='fork', vm=vm, name='Smoke fork')['profile']
            parent = Path(created['profile']['overlay'])
            child = Path(fork['overlay'])
            assert parent.stat().st_ino != child.stat().st_ino
            fork_checkpoint = tool('vm_checkpoint', action='check', vm=fork['id'], name='parity')
            assert fork_checkpoint['assessment']['compatibility'] == 'compatible', fork_checkpoint
            assert len(cli('ls')['vms']) == 2
            tool('vm_session', action='delete', vm=fork['id'])
            cli('rm', vm)
            vm = None
            assert cli('ls')['vms'] == []
            if linux:
                retained = root / 'library' / 'removed-vms'
                assert len(list(retained.glob('*/emmc.qcow2'))) == 2
                assert all(disk.with_name('OTP.bin').is_file() for disk in retained.glob('*/emmc.qcow2'))
            else:
                assert parent.exists() and child.exists()
        finally:
            mcp.stdin.close()
            mcp.wait(timeout=15)
            if vm is not None:
                cli('stop', vm)
                status(vm, 'stopped')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('gen5w', type=Path)
    parser.add_argument('runtime', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='g5w-mcp-', dir='/tmp') as temp:
        root = Path(temp)
        try:
            exercise(args.gen5w.resolve(), args.runtime.resolve(), root)
        finally:
            stop_supervisor(root)
    print('Shared CLI and MCP lifecycle passed.')


if __name__ == '__main__':
    main()
