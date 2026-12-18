#!/usr/bin/env python3
"""R5 ROM aliases, shared SRAM, shared PMU paths, and reset integration."""
import argparse
from pathlib import Path
import subprocess
import tempfile
from test_supervisor import QMP, GDB, connect


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('rom', type=Path)
    ap.add_argument('--ap-cpus', type=int, choices=range(1, 5), default=1)
    args = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix='g5w-r5-') as directory:
        root = Path(directory)
        command = [str(args.qemu.resolve()), '-M',
                   'gen5w-tcc803x-v1,r5-rom=' + str(args.rom.resolve()),
                   '-smp', str(args.ap_cpus + 2), '-m', '4G', '-S', '-display', 'none',
                   '-serial', 'null', '-monitor', 'none',
                   '-gdb', f'unix:{root}/gdb,server=on,wait=off',
                   '-qmp', f'unix:{root}/qmp,server=on,wait=off',
                   '-qtest', f'unix:{root}/qtest,server=on,wait=off']
        with (root / 'host.log').open('w') as log:
            process = subprocess.Popen(command, stdout=log, stderr=log)
            qmp = None
            try:
                qmp = QMP(root / 'qmp')
                assert len(qmp.command('query-cpus-fast')) == args.ap_cpus + 2
                gdb = GDB(root / 'gdb')
                with connect(root / 'qtest') as peer:
                    stream = peer.makefile('rwb', buffering=0)
                    def call(text):
                        stream.write(text.encode() + b'\n')
                        reply = stream.readline().decode().strip()
                        assert reply.startswith('OK'), reply
                        return reply
                    def read(address):
                        return int(call(f'readl {address:#x}').split()[1], 0)
                    assert read(0x1b931000) == 0x05016404
                    call('writel 0x1b931000 0x85016404')
                    assert read(0x1b931000) & (1 << 23)
                    call('writel 0x1b931000 0x05016404')
                    assert not (read(0x1b931000) & (1 << 23))
                    call('writel 0x1b931000 0x85016400')
                    assert not (read(0x1b931000) & (1 << 23))
                    call('writel 0x1b931078 0x65000001')
                    assert read(0x1b931078) == 0xe5000001
                    assert read(0x1b933000) == 0x7fff
                    assert read(0x13540008) == 0
                    call('writel 0x13540008 0x86006403')
                    assert read(0x13540008) & (1 << 23)
                    assert read(0x13550008) == 0
                    call('writel 0x13540004 0x80000001')
                    assert read(0x13540004) == 1
                    assert read(0x17110008) == 0x05017c86
                    call('writel 0x17110008 0x85016404')
                    assert read(0x17110008) & (1 << 23)
                    assert read(0x17210008) == 0x05017c86
                    call('writel 0x17110008 0x85016400')
                    assert not (read(0x17110008) & (1 << 23))
                    call('writel 0x17110000 0x80000002')
                    assert read(0x17110000) == 2
                    # Dithered AP PLL lock is derived from enabled, valid
                    # PMS and an enabled detector; guest cannot write LOCK.
                    call('writel 0x14000088 0xc0000000')
                    assert not (read(0x14000088) & (1 << 30))
                    call('writel 0x14000048 0x80016404')
                    assert read(0x14000088) & (1 << 30)
                    call('writel 0x14000048 0x80016400')
                    assert not (read(0x14000088) & (1 << 30))
                    call('writel 0x14000048 0x80016404')
                    call('writel 0x14000088 0')
                    assert not (read(0x14000088) & (1 << 30))
                    call('writel 0x14000010 0xa0400025')
                    assert read(0x14000010) == 0x00400025
                    assert read(0x13300020) == 0
                    # PHYs have independent configuration and derived lock.
                    assert read(0x13310000) == 0x47005020
                    assert read(0x13320000) == 0x47005020
                    call('writel 0x13310050 0x10000000')
                    assert read(0x13320050) == 0
                    call('writel 0x133100b0 0')
                    assert not (read(0x133100b4) & (1 << 18))
                    call('writel 0x133100b0 0x20')
                    assert read(0x133100b4) & (1 << 18)
                    call('writel 0x133103c8 0x08000002')
                    assert read(0x133103cc) & 1
                    call('writel 0x133103c8 2')
                    assert not (read(0x133103cc) & 1)
                    # Training requires a strobe and enabled ranks. A reset
                    # DRAM or unlocked peer PHY reports timeout, not success.
                    call('writel 0x13300244 0x10000001')
                    assert read(0x13300244) & 0x1f == 0
                    call('writel 0x1330025c 2')
                    assert read(0x13300244) & 0x1f == 0x11
                    call('writel 0x1330050c 1')
                    call('writel 0x133200b0 0x20')
                    call('writel 0x13300244 0x10000000')
                    call('writel 0x1330025c 2')
                    assert read(0x13300244) & 0x1f == 1
                    assert read(0x13310100) == 0x00400040
                    assert read(0x13320120) == 0x00600060
                    assert read(0x13300020) == 0
                    call('writel 0x13300020 1')
                    assert read(0x13300020) == 1
                    qmp.command('system_reset')
                    assert read(0x13300020) == 0
                    # Paired terminals cannot manufacture peer readiness or
                    # transmit completion. OEN gates staged command delivery.
                    assert read(0x1b901004) & 31 == 15
                    assert read(0x1b810044) == 0x10001
                    call('writel 0x1b81007c 1')
                    assert read(0x1b81007c) == 1
                    assert read(0x1ba1007c) == 0x10000
                    call('writel 0x1ba1007c 1')
                    assert read(0x1b81007c) == 0x10001
                    call('writel 0x1b810040 0x13')
                    call('writel 0x1ba10040 0x100000')
                    for value in range(1, 9):
                        call(f'writel 0x1ba10000 {value}')
                    assert read(0x1b810044) >> 20 == 0
                    assert read(0x1ba10044) & 0xff == 0x82
                    call('writel 0x1ba10000 99')  # full FIFO must retain its contents
                    call('writel 0x1ba10074 0x20')
                    assert read(0x1b810044) >> 20 == 8
                    assert read(0x1b901208) & 1  # R5 mailbox 0 NS RX, INTID 64
                    assert not read(0x1b901208) & (1 << 23)
                    assert [read(0x1b810020) for _ in range(8)] == list(range(1, 9))
                    assert read(0x1b810044) == 0x10001
                    assert read(0x1b90120c) & 1  # AP endpoint TX done, R5 mirror
                    assert gdb.command('Hg1') == 'OK'
                    ap_typer = int.from_bytes(bytes.fromhex(gdb.command('m17301004,4')), 'little')
                    assert ap_typer & 31 == 7  # 256 INTIDs on the AP GIC
                    # Stock AP mailbox RX uses SPI 158 (INTID 190).
                    def ap_rx_pending():
                        # Read the reset Group 0 state from the AP's secure view.
                        pending = int.from_bytes(bytes.fromhex(gdb.command('m17301214,4')), 'little')
                        return bool(pending & (1 << 30))

                    assert not ap_rx_pending()
                    call('writel 0x1ba10040 0x10')
                    call('writel 0x1b810074 0x20')
                    call('writel 0x1b810000 0x87654321')
                    assert ap_rx_pending()
                    assert read(0x1ba10020) == 0x87654321
                    assert not ap_rx_pending()
                    call('writel 0x1b810060 0x12345678')
                    assert read(0x1ba10054) == 1
                    assert read(0x1ba10070) == 0x12345678
                    assert read(0x1ba10054) == 0x80000000

                    # CM4's camera mailbox raises IRQ 74 (SPI 42) on the AP.
                    def camera_reply_pending():
                        raw = gdb.command('m17301208,4')
                        return bool(int.from_bytes(bytes.fromhex(raw), 'little') & (1 << 10))

                    assert not camera_reply_pending()
                    call('writel 0x19000040 0x10')
                    call('writel 0x19010000 0x10000052')
                    assert not camera_reply_pending()
                    call('writel 0x19010040 0x20')
                    assert camera_reply_pending()
                    assert read(0x19000020) == 0x10000052
                    assert not camera_reply_pending()

                    call('writel 0x123c0200 0x1234')
                    call('writel 0x123c0030 0x1f4')
                    call('writel 0x123c0004 0x100')
                    assert read(0x123c0004) == 0x100
                    call('writel 0x123c0004 0x102')
                    assert read(0x123c0004) & 2 == 0
                    assert read(0x123c0030) == 0
                    assert read(0x123c0200) == 0x1234

                    qmp.command('system_reset')
                    assert read(0x1b81007c) == 0
                    assert read(0x1b810044) == 0x10001
                    assert read(0x1b810050) == 0x80000000
                    # Fresh virtual OTP starts blank, blocks protected writes,
                    # permits only 0->1 programming, and survives cold reset.
                    def otp_read(address):
                        call(f'writel 0xe0004010 {address:#x}')
                        call('writel 0xe0004014 0xf1')
                        assert read(0xe0004014) == 0x10000
                        return read(0xe0004020)
                    assert otp_read(0x3200) == 0
                    call('writel 0xe0004040 0x12345678')
                    call('writel 0xe0004014 0xa1')
                    assert otp_read(0x3200) == 0
                    call('writel 0x19101000 0')
                    call('writel 0xe0004014 0xa1')
                    assert otp_read(0x3200) == 0x12345678
                    call('writel 0xe0004040 0')
                    call('writel 0xe0004014 0xa1')
                    assert otp_read(0x3200) == 0x12345678
                    qmp.command('system_reset')
                    assert otp_read(0x3200) == 0x12345678
                    assert read(0x11db0104) == 0
                    call('writel 0x11db012c 1')
                    assert read(0x11db0104) == 1
                    entropy = [read(0x11db0114 + i * 4) for i in range(6)]
                    assert any(entropy)
                    call('writel 0x11db0108 1')
                    assert [read(0x11db0114 + i * 4) for i in range(6)] == entropy
                    assert read(0x11db0104) == 1
                    assert [read(0x11db0114 + i * 4) for i in range(6)] != entropy
                    call('writel 0x11db0140 1')
                    assert read(0x11db0104) == 0
                    # CM4 AES-256 ECB NIST known-answer vector. Firmware
                    # stores each 128-bit key/input group in reverse word order.
                    def aes_words(base, block):
                        for i in range(4):
                            call(f'writel {base + 4 * (3 - i):#x} {int.from_bytes(block[4*i:4*i+4], "big"):#x}')
                    key256 = bytes(range(32))
                    plain = bytes.fromhex('00112233445566778899aabbccddeeff')
                    cipher = bytes.fromhex('8ea2b7ca516745bfeafc49904b496089')
                    aes_words(0x19390010, key256[:16])
                    aes_words(0x19390020, key256[16:])
                    aes_words(0x19390110, plain)
                    call('writel 0x19390050 0x10001')
                    call('writel 0x19390000 0x02000001')
                    assert read(0x19390008) == 1
                    result = b''.join(read(0x19390200 + 4 * (3 - i)).to_bytes(4, 'big') for i in range(4))
                    assert result == cipher
                    call('writel 0x19390008 1')
                    assert read(0x19390008) == 0
                    aes_words(0x19390110, cipher)
                    call('writel 0x19390004 1')
                    assert read(0x19390008) == 0x10000
                    result = b''.join(read(0x19390200 + 4 * (3 - i)).to_bytes(4, 'big') for i in range(4))
                    assert result == plain
                    # AES-128 zero-key/zero-IV known-answer test. Register
                    # byte order must match the ROM's stored seal format.
                    for offset in range(0, 16, 4):
                        call(f'writel {0xc0001000 + offset:#x} 0')
                    call('writel 0x13530004 0xc0001000')
                    call('writel 0x1353000c 16')
                    call('writel 0x13530100 0x80000000')
                    call('writel 0x13530000 1')
                    assert read(0x13530010) == 0x20000000
                    expected = [0x66e94bd4, 0xef8a2c3b, 0x884cfa59, 0xca342b2e]
                    assert [read(0x13530110 + i * 4) for i in range(4)] == expected
                    call('writel 0xc0001000 1')
                    call('writel 0x13530000 1')
                    assert [read(0x13530110 + i * 4) for i in range(4)] != expected
                    call('writel 0x1353000c 17')
                    call('writel 0x13530000 1')
                    assert read(0x13530010) == 0
                    try:
                        assert gdb.command(f'Hg{args.ap_cpus + 1:x}') == 'OK'
                        assert gdb.command('m0,4') == '080000ea'
                        call('writel 0xc0000000 0x12345678')
                        call('writel 0xc1000000 0xabcdef01')
                        call('writel 0x14400014 0x200000')
                        assert read(0x1b936014) == 0x200005
                        assert gdb.command('m0,4') == '78563412'
                        assert gdb.command('m6000000,4') == '78563412'
                        assert gdb.command('mffff0000,4') == '78563412'
                        call('writel 0x1b936014 0x400000')
                        assert read(0x14400014) == 0x400005
                        assert gdb.command('m0,4') == '01efcdab'
                        assert gdb.command('m7000000,4') == '01efcdab'
                        qmp.command('system_reset')
                        assert gdb.command('m0,4') == '080000ea'
                    finally:
                        gdb.socket.close()
                    assert read(0xc4000000) == 0xea000008
                    call('writel 0xc4000000 0')
                    assert read(0xc4000000) == 0xea000008
                    call('writel 0xc0037000 0x12345678')
                    assert read(0xc0037000) == 0x12345678
                    for offset in range(0x164, 0x174, 4):
                        assert read(0x14400000 + offset) == 0
                        assert read(0x1b936000 + offset) == 0
                        call(f'writel {0x14400000 + offset:#x} 0x13579bdf')
                        assert read(0x1b936000 + offset) == 0
                    qmp.command('system_reset')
                    for offset in range(0x164, 0x174, 4):
                        assert read(0x14400000 + offset) == 0
                    assert read(0xc4000000) == 0xea000008
                qmp.command('quit')
                process.wait(timeout=5)
            finally:
                if qmp:
                    qmp.close()
                if process.poll() is None:
                    process.kill()
                    process.wait()
    print('R5 CPU inventory, ROM protection, shared SRAM, PMU aliases, OTP lifecycle and reset passed')


if __name__ == '__main__':
    main()
