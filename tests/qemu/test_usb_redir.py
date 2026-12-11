#!/usr/bin/env python3
"""Verify QEMU usb-redir chardev/device_add lifecycle on usb-bus.4 (HS) and usb-bus.3 (FS)."""
import argparse
import json
import socket
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from test_supervisor import QMP


USBREDIR_HELLO = 0
USBREDIR_DEVICE_CONNECT = 1
USBREDIR_INTERFACE_INFO = 4
USBREDIR_EP_INFO = 5

USBREDIR_CAP_64BITS_IDS = 5


USBREDIR_CAPS = (
    (1 << 1)   # connect_device_version
    | (1 << 3)  # device_disconnect_ack
    | (1 << 4)  # ep_info_max_packet_size
    | (1 << USBREDIR_CAP_64BITS_IDS)
    | (1 << 6)  # 32bits_bulk_length
)


def pack_packet(pkt_type: int, pkt_id: int, body: bytes, wide_ids: bool = True) -> bytes:
    """Frame one usbredir packet.

    usbredirparser sizes the header from the caps both sides advertised, and
    neither side knows the peer's caps while the hello is in flight, so hello
    always uses usb_redir_header_32bit_id (12 bytes) and later packets use
    usb_redir_header (16 bytes) once both sides advertise cap_64bits_ids.
    """
    if wide_ids:
        return struct.pack('<IIQ', pkt_type, len(body), pkt_id) + body
    return struct.pack('<III', pkt_type, len(body), pkt_id) + body


def drain_packets(conn: socket.socket, state: dict):
    """Append whatever is readable to state['buffer'] and yield complete packets."""
    try:
        chunk = conn.recv(4096)
    except socket.timeout:
        return
    if not chunk:
        raise RuntimeError('usbredir peer closed the connection')
    buffer = state['buffer']
    buffer += chunk
    while len(buffer) >= state['header_len']:
        header_len = state['header_len']
        if header_len == 12:
            pkt_type, pkt_len, pkt_id = struct.unpack('<III', buffer[:12])
        else:
            pkt_type, pkt_len, pkt_id = struct.unpack('<IIQ', buffer[:16])
        if len(buffer) < header_len + pkt_len:
            return
        body = bytes(buffer[header_len:header_len + pkt_len])
        del buffer[:header_len + pkt_len]
        if pkt_type == USBREDIR_HELLO and len(body) >= 68:
            peer_caps = struct.unpack('<I', body[64:68])[0]
            state['header_len'] = 16 if (peer_caps & (1 << USBREDIR_CAP_64BITS_IDS)) else 12
        yield pkt_type, pkt_id, body


def run_mock_usbredir_server(sock_path: Path, speed: int, got_hello: threading.Event, stop: threading.Event):
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(1)
    srv.settimeout(0.2)
    conn = None
    try:
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
                break
            except socket.timeout:
                continue
        if conn is None:
            return
        conn.settimeout(0.5)
        # QEMU only creates its parser when the usb-redir device is realized, so
        # announce the device up front and drain its traffic afterwards.
        hello_body = b'mock-usbredir'.ljust(64, b'\x00') + struct.pack('<I', USBREDIR_CAPS)
        conn.sendall(pack_packet(USBREDIR_HELLO, 0, hello_body, wide_ids=False))

        # interface_info: count, interface[32], class[32], subclass[32], protocol[32]
        iface_body = (struct.pack('<I', 1)
                      + bytes(32)                      # interface numbers
                      + bytes([3] + [0] * 31)          # class: HID
                      + bytes(32)                      # subclass
                      + bytes(32))                     # protocol
        conn.sendall(pack_packet(USBREDIR_INTERFACE_INFO, 0, iface_body))

        # ep_info without max_streams: we do not advertise cap_bulk_streams, so
        # usbredirparser expects usb_redir_ep_info_header_no_max_streams (160 bytes).
        ep_types = [255] * 32
        ep_types[17] = 3  # EP1 IN interrupt
        ep_intervals = [0] * 32
        ep_intervals[17] = 10
        ep_max_pkts = [0] * 32
        ep_max_pkts[17] = 8
        ep_body = bytes(ep_types) + bytes(ep_intervals) + bytes(32) + struct.pack('<32H', *ep_max_pkts)
        conn.sendall(pack_packet(USBREDIR_EP_INFO, 0, ep_body))

        conn_body = struct.pack('<BBBBHHH', speed, 0, 0, 0, 0x1234, 0x5678, 0x0100)
        conn.sendall(pack_packet(USBREDIR_DEVICE_CONNECT, 0, conn_body))

        buffer = {'buffer': bytearray(), 'header_len': 12}
        while not stop.is_set():
            try:
                for pkt_type, _, _ in drain_packets(conn, buffer):
                    if pkt_type == USBREDIR_HELLO:
                        got_hello.set()
            except (RuntimeError, OSError):
                break
    finally:
        if conn is not None:
            conn.close()
        srv.close()


def wait_event(q: QMP, event: str, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f'no {event} event within {timeout}s')
        q.socket.settimeout(remaining)
        line = q.file.readline()
        if not line:
            raise RuntimeError('QMP closed')
        message = json.loads(line)
        if message.get('event') == event:
            return message


SPEED_NAMES = {0: '1.5 Mb/s', 1: '12 Mb/s', 2: '480 Mb/s', 3: '5000 Mb/s'}


def exercise_slot(q: QMP, sock_path: Path, bus: str, speed: int):
    got_hello = threading.Event()
    stop = threading.Event()
    t = threading.Thread(target=run_mock_usbredir_server, args=(sock_path, speed, got_hello, stop), daemon=True)
    t.start()
    try:
        q.command('chardev-add', {
            'id': 'gen5w-usb-passthrough-ch',
            'backend': {
                'type': 'socket',
                'data': {
                    'addr': {'type': 'unix', 'data': {'path': str(sock_path)}},
                    'server': False,
                },
            },
        })
        q.command('device_add', {
            'driver': 'usb-redir',
            'id': 'gen5w-usb-passthrough',
            'bus': bus,
            'port': '1',
            'chardev': 'gen5w-usb-passthrough-ch',
        })
        assert got_hello.wait(timeout=5.0), f'QEMU did not send usb_redir_hello on {bus}'

        # QEMU attaches asynchronously once device_connect has been parsed and
        # the negotiated speed fits the port, so poll the monitor for it.
        wanted = f'Speed {SPEED_NAMES[speed]}'
        deadline = time.monotonic() + 5.0
        usb_info = ''
        while time.monotonic() < deadline:
            usb_info = q.command('human-monitor-command', {'command-line': 'info usb'})
            if 'gen5w-usb-passthrough' in usb_info and wanted in usb_info:
                break
            time.sleep(0.1)
        assert 'USB Redirect' in usb_info, usb_info
        assert wanted in usb_info, f'{bus}: expected {wanted}, got:\n{usb_info}'

        q.command('device_del', {'id': 'gen5w-usb-passthrough'})
        wait_event(q, 'DEVICE_DELETED')
        chardevs = q.command('human-monitor-command', {'command-line': 'info chardev'})
        if 'gen5w-usb-passthrough-ch:' in chardevs:
            q.command('chardev-remove', {'id': 'gen5w-usb-passthrough-ch'})
    finally:
        stop.set()
        t.join(timeout=2.0)
        sock_path.unlink(missing_ok=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    a = ap.parse_args()
    a.qemu = a.qemu.resolve()
    a.output = a.output.resolve()
    a.output.mkdir(exist_ok=False)

    with tempfile.TemporaryDirectory(prefix='g5w-usbredir-', dir=tempfile.gettempdir()) as directory:
        root = Path(directory)
        cmd = [str(a.qemu), '-M', 'gen5w-tcc803x-v1,diagnostic-psci=on', '-nodefaults',
               '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
               '-qmp', f'unix:{root}/qmp,server=on,wait=off']
        with (a.output / 'host.log').open('w') as log:
            p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
            q = None
            try:
                q = QMP(root / 'qmp')
                q.command('cont')
                # High-Speed on mux EHCI (usb-bus.4)
                exercise_slot(q, root / 'redir-hs.sock', 'usb-bus.4', 2)
                # Full-Speed on mux OHCI (usb-bus.3)
                exercise_slot(q, root / 'redir-fs.sock', 'usb-bus.3', 1)
                q.command('quit')
                assert p.wait(timeout=5) == 0
            finally:
                if q:
                    q.close()
                if p.poll() is None:
                    p.kill()
                    p.wait()


if __name__ == '__main__':
    main()
