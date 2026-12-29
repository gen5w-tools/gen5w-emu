#!/usr/bin/env python3
"""Check a completed firmware MICOM run across in-guest reboots."""
import argparse
from functools import reduce
import json
from operator import xor
from pathlib import Path


def check(directory, reboots, restored):
    wire = (directory / 'ap-request.gpio').read_bytes()
    if wire.count(2) != reboots:
        raise ValueError(f'expected {reboots} reset markers, got {wire.count(2)}')
    observed = bytearray()
    identity = None
    complete = restored
    held = False
    requested = False
    bsp = False
    rx = bytearray()
    step = 0
    with (directory / 'live.jsonl').open() as events:
        for line in events:
            event = json.loads(line)
            if event['step'] < step:
                raise ValueError('instruction count went backwards')
            if held and (event['step'] != step or event.get('channel') == 1):
                raise ValueError('firmware advanced while reset was held')
            step = event['step']
            kind = event['kind']
            if kind == 'micom-reset':
                if not complete:
                    raise ValueError('reset before startup handshake')
                observed.append(2)
                held = True
                complete = requested = bsp = False
                rx.clear()
            elif kind == 'gpio-edge' and event['pin'] == 66:
                observed.append(event['value'])
                if event['value'] == 1:
                    requested = True
                    held = False
            elif not complete and event.get('channel') == 1:
                data = bytes.fromhex(event['data'])
                if kind == 'uart-rx' and bsp:
                    rx.extend(data)
                elif kind == 'uart-tx' and requested and data.startswith(b'bsp'):
                    if len(data) != 8 or reduce(xor, data) or identity not in (None, data):
                        raise ValueError('invalid or changed BSP identity')
                    identity = data
                    bsp = True
                elif (kind == 'uart-tx' and data.startswith(bytes.fromhex('ff018a018101'))
                      and bytes.fromhex('ff8a01010101000174') in rx):
                    if len(data) != 8 + int.from_bytes(data[6:8], 'big') or reduce(xor, data):
                        raise ValueError('invalid Android startup response')
                    complete = True
    if wire != observed or not complete:
        raise ValueError('missing AP events or incomplete final handshake')
    print(f'Passed {reboots} reboots with firmware BSP {identity.hex()}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, help='MICOM output directory')
    parser.add_argument('--reboots', type=int, default=2)
    parser.add_argument('--restored', action='store_true', help='started from running Android')
    args = parser.parse_args()
    if args.reboots < 1:
        parser.error('at least one reboot is required')
    check(args.directory, args.reboots, args.restored)
