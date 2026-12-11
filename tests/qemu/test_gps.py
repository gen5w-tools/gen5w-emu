#!/usr/bin/env python3
"""HIPPO GPS receiver: UART3 reports, queries, commands, motion and reset."""
import argparse
import calendar
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import time
from test_supervisor import QMP

UART3 = 0x16630000


def packet(payload):
    checksum = -(0x81 + 0x82 + sum(payload)) & 0xff
    raw = [0x81] + list(payload) + [checksum, 0x82]
    output = bytearray()
    for i, byte in enumerate(raw):
        if i not in (0, len(raw) - 1) and 0x80 <= byte <= 0x87:
            output += bytes([0x80, byte & 0x7f])
        else:
            output.append(byte)
    return bytes(output)


def verify_message(message):
    assert len(message) >= 5 and message[0] == 0x81 and message[-1] == 0x82
    assert sum(message) & 0xff == 0, message.hex()
    return message[1], message[2], message[3:-2]


def signed_semicircles(data):
    return struct.unpack('<i', data)[0] * 180 / 2147483648


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.qemu = args.qemu.resolve()
    args.output.mkdir(exist_ok=False)

    with tempfile.TemporaryDirectory(prefix='g5w-gps-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        argv = [str(args.qemu), '-M',
                'gen5w-tcc803x-v1,diagnostic-psci=on,gps=on,'
                'gps-latitude=51.5074,gps-longitude=-0.1278,gps-altitude=11.5,'
                'gps-speed-kmh=36,gps-course=90',
                '-accel', 'tcg,thread=single', '-m', '4G', '-nodefaults',
                '-display', 'none', '-monitor', 'none', '-S',
                '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                '-qtest', f'unix:{root}/qtest,server=on,wait=off',
                '-serial', 'null', '-serial', 'null', '-serial', 'null',
                '-serial', 'null', '-serial', 'null', '-serial', 'null']
        with (args.output / 'host.log').open('w') as log:
            process = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
            qmp = None
            try:
                qmp = QMP(root / 'qmp')
                with socket.socket(socket.AF_UNIX) as peer:
                    peer.settimeout(5)
                    peer.connect(str(root / 'qtest'))
                    stream = peer.makefile('rwb', buffering=0)

                    def call(command):
                        stream.write(command.encode() + b'\n')
                        response = stream.readline().decode().strip()
                        assert response.startswith('OK'), (command, response)
                        return response

                    def read(address, size='l'):
                        return int(call(f'read{size} {address:#x}').split()[1], 0)

                    def read_message():
                        data = bytearray()
                        unstuff = False
                        deadline = time.monotonic() + 5
                        while True:
                            if read(UART3 + 0x18) & 0x10:
                                assert time.monotonic() < deadline, 'GPS report timed out'
                                time.sleep(0.0001)
                                continue
                            byte = read(UART3, 'b')
                            if not data:
                                if byte == 0x81:
                                    data.append(byte)
                                continue
                            if byte == 0x80:
                                unstuff = True
                                continue
                            unstuffed = unstuff
                            if unstuffed:
                                byte |= 0x80
                                unstuff = False
                            data.append(byte)
                            assert len(data) <= 134
                            if byte == 0x82 and not unstuffed:
                                return bytes(data)

                    def read_report(code, subcode):
                        while True:
                            message = read_message()
                            actual_code, actual_subcode, data = verify_message(message)
                            if (actual_code, actual_subcode) == (code, subcode):
                                return data

                    def send(payload):
                        for byte in packet(payload):
                            call(f'writeb {UART3:#x} {byte:#x}')

                    # 8-bit FIFO-enabled PL011, with RX and TX enabled.
                    call(f'writel {UART3 + 0x30:#x} 0x301')
                    call(f'writel {UART3 + 0x2c:#x} 0x70')
                    qmp.command('cont')

                    before = datetime.now(timezone.utc)
                    fast_fix = read_report(0x30, 0x02)
                    assert len(fast_fix) == 46 and fast_fix[0] == 0x0f
                    assert abs(signed_semicircles(fast_fix[7:11]) - 51.5074) < 0.000001
                    assert abs(signed_semicircles(fast_fix[11:15]) - (-0.1278)) < 0.000001
                    assert struct.unpack_from('<h', fast_fix, 15)[0] == 11
                    assert struct.unpack_from('<H', fast_fix, 17)[0] == 16384
                    assert struct.unpack_from('<H', fast_fix, 19)[0] == 1000
                    first_fix = read_report(0x31, 0x02)
                    assert len(first_fix) == 44 and first_fix[4] == 17
                    latitude = signed_semicircles(first_fix[6:10])
                    longitude = signed_semicircles(first_fix[10:14])
                    assert abs(latitude - 51.5074) < 0.000001
                    assert abs(longitude - (-0.1278)) < 0.000001
                    assert struct.unpack_from('<h', first_fix, 14)[0] == 11
                    assert struct.unpack_from('<H', first_fix, 16)[0] == 16384
                    assert struct.unpack_from('<H', first_fix, 18)[0] == 1000

                    summary = read_report(0x32, 0x01)
                    assert len(summary) == 18 and summary[7] == 18
                    assert summary[15] & 0x30 == 0x30 and summary[17] == 8
                    utc = read_report(0x32, 0x03)
                    assert len(utc) == 15 and utc[0] == 0x30 and utc[7] == 18
                    year, month = struct.unpack_from('<H', utc, 8)[0], utc[10]
                    report_time = calendar.timegm((year, month, utc[11], utc[12],
                                                   utc[13], utc[14], 0, 0, 0))
                    assert abs(report_time - before.timestamp()) < 5
                    channels = [read_report(0x33, 0x01) for _ in range(8)]
                    assert [channel[0] for channel in channels] == list(range(8))
                    assert all(channel[2] == 0x35 and channel[6] == 0x0f
                               for channel in channels)

                    second_fix = read_report(0x31, 0x02)
                    second_longitude = signed_semicircles(second_fix[10:14])
                    assert second_longitude > longitude

                    # Exercise host-to-module HIPPO queries through PL011 TX.
                    send([0x02, 0x11, 0x01])
                    version = read_report(0x11, 0x01)
                    assert len(version) == 7 and version[:3] == bytes([5, 17, 0])
                    send([0x02, 0x22, 0x02])
                    protocol = read_report(0x22, 0x02)
                    assert len(protocol) == 5
                    assert struct.unpack_from('<I', protocol, 1)[0] == 0x11d
                    send([0x02, 0x32, 0x03])
                    assert len(read_report(0x32, 0x03)) == 15
                    send([0x02, 0x70, 0x50])
                    constellation = read_report(0x70, 0x50)
                    assert len(constellation) == 96
                    assert struct.unpack_from('<I', constellation, 57)[0] == 1
                    send([0x02, 0x70, 0x51])
                    output_control = read_report(0x70, 0x51)
                    assert len(output_control) == 128
                    assert struct.unpack_from('<I', output_control, 20)[0] == 0x11d
                    send([0x02, 0x21, 0x01])
                    assert read_report(0x21, 0x01) == bytes(4)

                    # A set command receives a successful non-indexed ACK.
                    send([0x01, 0x22, 0x02, 0, 0x1d, 1, 0, 0])
                    ack = read_report(0x10, 0x01)
                    assert ack == bytes([0x22, 0x02, 0])
                    # Unsupported queries receive an explicit unknown-code ACK.
                    send([0x02, 0x7f, 0x01])
                    nak = read_report(0x10, 0x02)
                    assert nak == bytes([0x7f, 0x01, 3])

                    qmp.command('system_reset')
                    call(f'writel {UART3 + 0x30:#x} 0x301')
                    call(f'writel {UART3 + 0x2c:#x} 0x70')
                    reset_fix = read_report(0x31, 0x02)
                    assert abs(signed_semicircles(reset_fix[6:10]) - 51.5074) < 0.000001
                    assert abs(signed_semicircles(reset_fix[10:14]) - (-0.1278)) < 0.000001
                    (args.output / 'observations.json').write_text(json.dumps({
                        'first_fix': first_fix.hex(), 'second_fix': second_fix.hex(),
                        'version': version.hex(), 'protocol': protocol.hex(),
                        'set_ack': ack.hex(), 'unknown_query_nak': nak.hex(),
                    }, indent=2) + '\n')
                qmp.command('quit')
                process.wait(timeout=5)
            finally:
                if qmp:
                    qmp.close()
                if process.poll() is None:
                    process.kill()
                    process.wait()

    result = {
        'schema_version': 2,
        'scope': 'owned qtest UART3 RX/TX FIFO; supplied HIPPO manual and stock HAL contract',
        'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
        'passed': ['HIPPO framing, byte stuffing and additive checksums',
                   '0x3002 fast-fix and 0x3102 DR-fix coordinates/altitude/speed/course/UTC',
                   'DOP/constellation and eight satellite channel reports',
                   'version/protocol/UTC and Hyundai configuration/DR-rate queries',
                   'set/unknown-command acknowledgements and constant-course movement',
                   'system reset restores initial coordinates'],
    }
    (args.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
