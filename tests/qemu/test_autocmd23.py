#!/usr/bin/env python3
"""Exercise counted PIO and ADMA transfers through SDHCI and eMMC."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import tempfile
from test_supervisor import QMP, connect


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('qemu', type=Path)
    ap.add_argument('output', type=Path)
    a = ap.parse_args()
    a.qemu = a.qemu.resolve()
    a.output.mkdir(exist_ok=False)
    receipts = []
    with tempfile.TemporaryDirectory(prefix='g5w-auto23-') as tmp:
        root = Path(tmp)
        card = root/'card.raw'
        boot_size = 128 * 1024
        user_offset = 2 * boot_size
        with card.open('wb') as f:
            f.truncate(user_offset + 4 * 1024**3)
            f.seek(user_offset + 32 * 512)
            for value in (0x12340010, 0x12340014):
                f.write(struct.pack('<I', value) * 128)
        qp, tp = root/'qmp', root/'qtest'
        argv = [str(a.qemu), '-M', 'gen5w-tcc803x-v1,lk-boot=on',
                '-nodefaults', '-display', 'none', '-serial', 'none', '-monitor', 'none', '-S',
                '-qmp', f'unix:{qp},server=on,wait=off',
                '-qtest', f'unix:{tp},server=on,wait=off',
                '-global', 'emmc.gen5w-partition-writes=on',
                '-global', f'emmc.boot-partition-size={boot_size}',
                '-drive', f'if=none,id=gen5w-enumeration,format=raw,file={card}']
        with (a.output/'host.log').open('w') as log:
            p = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
            q = None
            try:
                q = QMP(qp)
                with connect(tp) as peer:
                    f = peer.makefile('rwb', buffering=0)
                    def call(cmd):
                        f.write((cmd+'\n').encode())
                        while True:
                            result = f.readline().decode().strip()
                            if result.startswith('IRQ '):
                                continue
                            assert result.startswith('OK'), result
                            return result
                    base = 0x16440000
                    def write(off, value, width='l'):
                        call(f'write{width} {base+off:#x} {value:#x}')
                    def read(off, width='l'):
                        return int(call(f'read{width} {base+off:#x}').split()[1], 0)
                    def cmd(index, arg=0, flags=2):
                        write(0x30, 0xffffffff)
                        write(8, arg)
                        write(0xe, index << 8 | flags, 'w')
                        assert not read(0x32, 'w'), (index, hex(read(0x32, 'w')))
                        return read(0x10)
                    write(0x2c, 7, 'w')  # internal and SD clocks
                    write(0x34, 0xffffffff)
                    cmd(0, flags=0)
                    cmd(1, 0x40ff8000)
                    cmd(2, flags=1)
                    cmd(3, 0x10000)
                    cmd(7, 0x10000, 3)
                    # No Auto CMD23: host completion alone leaves card in RCV.
                    write(4, 512 | 2 << 16)
                    write(0xc, 0x22, 'w')
                    cmd(25, 8, 0x22)
                    for _ in range(256):
                        write(0x20, 0x55667788)
                    state = (cmd(13, 0x10000) >> 9) & 15
                    assert state == 6, state
                    cmd(12, flags=3)
                    receipts.append(dict(case='uncounted-write-needs-stop', state=state))
                    for direction in ['write', 'read']:
                        for sector in [16, 20]:
                            write(0, 2)  # Argument2, count distinct from sector
                            write(4, 512 | 2 << 16)
                            write(0xc, 0x2a if direction == 'write' else 0x3a, 'w')
                            assert read(0xc, 'w') & 8
                            cmd(25 if direction == 'write' else 18, sector, 0x22)
                            if direction == 'write':
                                for _ in range(256):
                                    write(0x20, 0x12340000 | sector)
                            else:
                                values = [read(0x20) for _ in range(256)]
                                assert values == [0x12340000 | sector] * 256, (sector, values[:4], values[124:132], values[-4:])
                            assert read(0x30, 'w') & 2, 'host transfer incomplete'
                            state = (cmd(13, 0x10000) >> 9) & 15
                            assert state == 4, (direction, sector, state)
                            receipts.append(dict(case=direction, sector=sector, blocks=2, state=state))
                    # Split a 1 KiB ADMA read within the first card block.
                    # Both destinations must contain current card data, and the
                    # final block must move the card back to Transfer state.
                    table, first, second = 0x20001000, 0x20002000, 0x20003000
                    descriptors = struct.pack('<HHIHHI', 0x21, 128, first,
                                              0x23, 896, second)
                    call(f'write {table:#x} 16 0x{descriptors.hex()}')
                    write(0x28, 2 << 3, 'b')
                    write(0x58, table)
                    write(0, 2)  # Auto CMD23
                    write(4, 512 | 2 << 16)
                    write(0xc, 0x3b, 'w')
                    cmd(18, 32, 0x22)
                    assert read(0x30, 'w') & 2, 'ADMA transfer incomplete'
                    for address, expected in (
                        (first, struct.pack('<I', 0x12340010) * 32),
                        (second, struct.pack('<I', 0x12340010) * 96 +
                         struct.pack('<I', 0x12340014) * 128),
                    ):
                        result = call(f'read {address:#x} {len(expected)}')
                        assert bytes.fromhex(result.split()[1][2:]) == expected
                    assert (cmd(13, 0x10000) >> 9) & 15 == 4
                    receipts.append(dict(case='split-adma-read', blocks=2, state=4))
                    # Reuse the split descriptor chain with different data
                    # in each segment and verify the card commits both blocks.
                    adma_payloads = (bytes(range(128)), bytes([0x5a]) * 896)
                    for address, data in zip((first, second), adma_payloads):
                        call(f'write {address:#x} {len(data)} 0x{data.hex()}')
                    write(0x58, table)
                    write(0, 2)
                    write(4, 512 | 2 << 16)
                    write(0xc, 0x2b, 'w')
                    cmd(25, 32, 0x22)
                    assert read(0x30, 'w') & 2, 'ADMA transfer incomplete'
                    assert (cmd(13, 0x10000) >> 9) & 15 == 4
                    write(0x28, 0, 'b')
                    receipts.append(dict(case='split-adma-write', blocks=2, state=4))
                    # Auto CMD12 remains functional with the new mask.
                    write(4, 512 | 2 << 16)
                    write(0xc, 0x36, 'w')
                    cmd(18, 16, 0x22)
                    assert [read(0x20) for _ in range(256)] == [0x12340010] * 256
                    assert (cmd(13, 0x10000) >> 9) & 15 == 4
                    receipts.append(dict(case='auto-cmd12-read', state=4))
                    # An automatic command with no card response must stop
                    # before the main command and report Auto CMD error.
                    write(4, 512 | 2 << 16)
                    write(0xc, 0x22, 'w')
                    cmd(25, 24, 0x22)
                    for _ in range(256):
                        write(0x20, 0xabcdef01)
                    write(0, 2)
                    write(4, 512 | 2 << 16)
                    write(0xc, 0x2a, 'w')
                    write(0x30, 0xffffffff)
                    write(8, 28)
                    write(0xe, 25 << 8 | 0x22, 'w')
                    assert read(0x32, 'w') == 0x100
                    assert read(0x3c, 'w') == 2
                    assert read(0x30, 'w') & 0x8003 == 0x8000
                    cmd(12, flags=3)
                    receipts.append(dict(case='auto-command-timeout', auto_error=2,
                                         error_status=0x100, main_command_not_completed=True))
                    q.command('system_reset')
                    assert read(0xc, 'w') == 0
                q.command('quit')
                assert p.wait(timeout=5) == 0
            finally:
                if q:
                    q.close()
                if p.poll() is None:
                    p.terminate()
                    p.wait(timeout=5)
        with card.open('rb') as f:
            for sector in [16, 20]:
                f.seek(user_offset + sector * 512)
                expected = (0x12340000 | sector).to_bytes(4, 'little') * 256
                assert f.read(1024) == expected
            f.seek(user_offset + 32 * 512)
            assert f.read(1024) == b''.join(adma_payloads)
    result = dict(qemu_sha256=hashlib.sha256(a.qemu.read_bytes()).hexdigest(), cases=receipts,
                  persisted_bytes_verified=True)
    (a.output/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
