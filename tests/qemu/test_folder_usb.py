#!/usr/bin/env python3
"""Exercise the Gen5W folder driver through QEMU's NBD and QMP interfaces."""
import argparse
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time

from test_supervisor import QMP, connect


class NBD:
    """The fixed newstyle handshake and simple requests used by this fixture."""

    def __init__(self, socket_path):
        self.socket = connect(socket_path)
        self.socket.settimeout(60)
        self.stream = self.socket.makefile('rwb', buffering=0)
        greeting = self.receive(18)
        assert greeting[:16] == b'NBDMAGICIHAVEOPT'
        self.socket.sendall(struct.pack('>IQII', 3, 0x49484156454F5054, 1, 4) + b'disk')
        self.size, _ = struct.unpack('>QH', self.receive(10))

    def receive(self, count):
        data = bytearray()
        while len(data) < count:
            chunk = self.stream.read(count - len(data))
            assert chunk, 'NBD disconnected'
            data.extend(chunk)
        return bytes(data)

    def request(self, command, offset=0, size=0, data=b''):
        self.socket.sendall(struct.pack('>IHHQQI', 0x25609513, 0, command, 1, offset, size) + data)
        magic, error, handle = struct.unpack('>IIQ', self.receive(16))
        assert (magic, handle) == (0x67446698, 1)
        if command == 0 and error == 0:
            return self.receive(size)
        return error

    def read(self, offset, size):
        return b''.join(self.request(0, offset + part, min(1 << 20, size - part))
                        for part in range(0, size, 1 << 20))

    def write(self, offset, data):
        assert self.request(1, offset, len(data), data) == 0

    def close(self):
        self.stream.close()
        self.socket.close()


class Fat32:
    def __init__(self, disk):
        self.disk = disk
        mbr = disk.read(0, 512)
        assert mbr[450] == 0x0c and mbr[-2:] == b'\x55\xaa'
        partition, count = struct.unpack_from('<II', mbr, 454)
        self.offset = partition * 512
        self.length = count * 512
        boot = disk.read(self.offset, 512)
        assert boot[82:90] == b'FAT32   '
        self.cluster_size = boot[13] * 512
        self.fat_start = self.offset + struct.unpack_from('<H', boot, 14)[0] * 512
        self.fat_size = struct.unpack_from('<I', boot, 36)[0] * 512
        self.data_start = self.fat_start + boot[16] * self.fat_size

    def address(self, cluster):
        return self.data_start + (cluster - 2) * self.cluster_size

    def fat(self):
        return self.disk.read(self.fat_start, self.fat_size)

    def chain(self, first):
        fat = self.fat()
        chain = []
        while 2 <= first < 0x0ffffff8:
            assert first not in chain
            chain.append(first)
            first = struct.unpack_from('<I', fat, first * 4)[0] & 0x0fffffff
        return chain

    def root(self):
        long = []
        records = {}
        for cluster in self.chain(2):
            directory = self.disk.read(self.address(cluster), self.cluster_size)
            for index in range(0, len(directory), 32):
                item = directory[index:index + 32]
                loc = self.address(cluster) + index
                if item[0] == 0:
                    return records
                if item[0] == 0xe5:
                    long.clear()
                elif item[11] == 15:
                    long.append((loc, item))
                elif item[11] != 8:
                    if long:
                        name = b''.join(part[1:11] + part[14:26] + part[28:32]
                                        for _, part in reversed(long))
                        name = name.decode('utf-16le').split('\0')[0]
                    else:
                        name = item[:8].decode().rstrip()
                        if item[8:11] != b'   ':
                            name += '.' + item[8:11].decode().rstrip()
                    first = struct.unpack_from('<H', item, 20)[0] << 16
                    first |= struct.unpack_from('<H', item, 26)[0]
                    records[name] = (first, [at for at, _ in long] + [loc])
                    long.clear()
        return records

    def change_sector(self, address, data):
        sector = address // 512 * 512
        current = bytearray(self.disk.read(sector, 512))
        start = address - sector
        current[start:start + len(data)] = data
        self.disk.write(sector, current)

    def change_fat(self, cluster, value):
        self.change_sector(self.fat_start + cluster * 4, struct.pack('<I', value))

    def check(self, image):
        """Export allocated clusters into a sparse test artifact for fsck."""
        with image.open('wb') as raw:
            raw.truncate(self.length)
            raw.write(self.disk.read(self.offset, self.data_start - self.offset))
            for index, (value,) in enumerate(struct.iter_unpack('<I', self.fat())):
                if index >= 2 and value & 0x0fffffff:
                    address = self.address(index)
                    raw.seek(address - self.offset)
                    raw.write(self.disk.read(address, self.cluster_size))

        fsck = shutil.which('fsck.fat') or shutil.which('fsck_msdos')
        if not fsck:
            raise RuntimeError('Install dosfstools or make fsck_msdos available')
        subprocess.run([fsck, '-n', str(image)], check=True)


def add_folder(qmp, folder, name='folder'):
    qmp.command('blockdev-add', {'driver': 'gen5w-folder', 'node-name': name,
                                'dir': str(folder)})


def export(qmp, base):
    path = base / 'nbd'
    qmp.command('nbd-server-start', {'addr': {'type': 'unix', 'data': {'path': str(path)}}})
    qmp.command('block-export-add', {'type': 'nbd', 'node-name': 'folder',
                                     'id': 'fixture', 'name': 'disk', 'writable': True})
    return NBD(path)


def check_writeback(qmp, base, fsck=True):
    folder = base / 'share'
    folder.mkdir()
    (folder / 'Long original name.txt').write_bytes(b'original')
    (folder / 'Deleted package.txt').write_bytes(b'delete')
    (folder / 'KEEP.TXT').write_bytes(b'keep')
    (folder / 'Nested directory').mkdir()
    kept_inode = (folder / 'KEEP.TXT').stat().st_ino
    add_folder(qmp, folder)
    try:
        add_folder(qmp, folder, 'duplicate')
    except RuntimeError as error:
        assert 'exclusively attach' in str(error), error
    else:
        raise AssertionError('Duplicate attachment succeeded')
    disk = export(qmp, base)
    try:
        volume = Fat32(disk)
        files = volume.root()
        first, rename_slots = files['Long original name.txt']
        deleted, delete_slots = files['Deleted package.txt']
        assert disk.read(volume.address(first), 512).startswith(b'original')

        # Reject cross-links before publishing file data.
        disk.write(volume.address(first), b'modified'.ljust(512, b'\0'))
        volume.change_fat(first, 2)
        assert disk.request(3) != 0
        assert (folder / 'Long original name.txt').read_bytes() == b'original'
        volume.change_fat(first, 0x0fffffff)

        # Remove its LFN to rename to the existing 8.3 alias.
        original_alias = disk.read(rename_slots[-1] // 512 * 512, 512)
        alias = original_alias[rename_slots[-1] % 512:][:8].decode().rstrip()
        for address in rename_slots[:-1] + delete_slots:
            volume.change_sector(address, b'\xe5')
        volume.change_fat(deleted, 0)
        assert disk.request(3) == 0
        assert not (folder / 'Long original name.txt').exists()
        assert not (folder / 'Deleted package.txt').exists()
        assert (folder / alias).read_bytes() == b'modified'
        assert (folder / 'KEEP.TXT').stat().st_ino == kept_inode

        # Reuse a deleted slot and cluster to create a new file.
        slot = bytearray(32)
        slot[:11] = b'NEWFILE TXT'
        slot[11] = 0x20
        struct.pack_into('<H', slot, 26, deleted)
        struct.pack_into('<I', slot, 28, 7)
        volume.change_sector(delete_slots[-1], slot)
        volume.change_fat(deleted, 0x0fffffff)
        disk.write(volume.address(deleted), b'created'.ljust(512, b'\0'))
        assert disk.request(3) == 0
        assert (folder / 'NEWFILE.TXT').read_bytes() == b'created'
        assert (folder / 'KEEP.TXT').stat().st_ino == kept_inode

        # The stock FAT driver can sync its dirty buffers without a cache flush.
        disk.write(volume.address(deleted), b'updated'.ljust(512, b'\0'))
        for _ in range(50):
            if (folder / 'NEWFILE.TXT').read_bytes() == b'updated':
                break
            time.sleep(0.1)
        assert (folder / 'NEWFILE.TXT').read_bytes() == b'updated'
        if fsck:
            volume.check(base / 'checked.img')

        (folder / 'KEEP.TXT').write_bytes(b'host conflict')
        disk.write(volume.address(first), b'conflict'.ljust(512, b'\0'))
        assert disk.request(3) != 0
        assert (folder / alias).read_bytes() == b'modified'
        assert (folder / 'KEEP.TXT').read_bytes() == b'host conflict'
    finally:
        disk.close()
        qmp.command('nbd-server-stop')


def check_large(qmp, base, update):
    if update:
        folder = update
        names = {path.name for path in folder.iterdir()}
    else:
        folder = base / 'large'
        folder.mkdir()
        names = {f'Long root package for model {i:04d}.bin' for i in range(3500)}
        for name in names:
            (folder / name).touch()
        for index in range(19):
            name = f'Sparse volume member {index:02d}.bin'
            names.add(name)
            with (folder / name).open('wb') as file:
                file.seek(3 * 1024**3 - 1)
                file.write(b'X')

    add_folder(qmp, folder)
    disk = export(qmp, base)
    try:
        volume = Fat32(disk)
        root = volume.root()
        assert names == set(root)
        assert len(volume.chain(2)) > 1
        if not update:
            assert disk.size > 57 * 1024**3
            assert sum(file.stat().st_blocks * 512 for file in folder.iterdir()) < 32 << 20
            first, _ = root['Sparse volume member 18.bin']
            end = volume.address(first) + 3 * 1024**3
            assert disk.read(end - 512, 512) == bytes(511) + b'X'
    finally:
        disk.close()
        qmp.command('nbd-server-stop')
    qmp.command('blockdev-del', {'node-name': 'folder'})


def prepare_interrupted_write(qmp, base):
    folder = base / 'interrupted'
    folder.mkdir()
    file = folder / 'Package.bin'
    file.write_bytes(b'original')
    add_folder(qmp, folder)
    disk = export(qmp, base)
    try:
        volume = Fat32(disk)
        cluster, _ = volume.root()[file.name]
        disk.write(volume.address(cluster), b'accepted'.ljust(512, b'\0'))
        assert disk.request(3) == 0
        volume.change_fat(cluster, cluster)
        disk.write(volume.address(cluster), b'rejected'.ljust(512, b'\0'))
        assert disk.request(3) != 0
    finally:
        disk.close()
    return file


def run(qemu, test, interrupted=False):
    with tempfile.TemporaryDirectory(prefix='g5w-folder-') as directory:
        base = Path(directory)
        qmp_socket = base / 'qmp'
        with subprocess.Popen([qemu, '-M', 'none', '-nodefaults', '-display', 'none',
                               '-qmp', f'unix:{qmp_socket},server=on,wait=off']) as process:
            qmp = QMP(qmp_socket, timeout=60)
            try:
                file = test(qmp, base)
                if interrupted:
                    process.kill()
                    process.wait(timeout=60)
                    assert file.read_bytes() == b'accepted'
            finally:
                if process.poll() is None:
                    qmp.command('quit')
                qmp.close()
                process.wait(timeout=60)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('qemu', type=Path)
    parser.add_argument('--update-folder', type=Path)
    parser.add_argument('--skip-fsck', action='store_true')
    args = parser.parse_args()
    binary = str(args.qemu.resolve())
    run(binary, lambda qmp, base: check_large(qmp, base, None))
    if args.update_folder:
        run(binary, lambda qmp, base: check_large(qmp, base, args.update_folder.resolve()))
    run(binary, lambda qmp, base: check_writeback(qmp, base, not args.skip_fsck))
    run(binary, prepare_interrupted_write, interrupted=True)
    print('FAT32 host-folder checks passed')
