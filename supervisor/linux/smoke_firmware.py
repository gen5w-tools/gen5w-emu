"""Exercise the Linux image build with generated inputs and a small navigation partition.

Self-consistency check for the native Swift image builder: synthetic update
inputs are generated locally, ``gen5w image build`` (Swift ``FirmwareBuild``)
produces the eMMC image, and this test verifies GPT geometry, TCSB seals,
OP-TEE enablement, OTP programming, provisioning receipts, and Android wraps
directly from the built artifacts. No second Python builder is used.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tarfile
import tempfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

HOME = Path(os.environ.get("GEN5W_HOME", Path.home() / ".local/share/gen5w"))
KEY, IV = bytes(range(16)), bytes(reversed(range(16)))
BOOT_AREA = 33_030_144
USER_AREA = 2 * BOOT_AREA
# Root-directory probes need only the filesystem's leading metadata, not the
# whole partition: block group 0 holds the superblock, group descriptors,
# bitmaps, the inode table (with the root inode) and the first data blocks
# (with the root directory). The synthetic navi image carries two tiny files,
# so everything a root listing touches lives in the first groups; 256 MiB
# covers two groups with margin. A short probe cannot silently pass: reads
# past the truncation fail loudly in debugfs.
NAVI_PROBE_BYTES = 256 * 1024**2
# Synthetic secure aggregate: 0x1000 + 0x2200 + 0xf400 + 0x65c00 bytes, matching
# the bootloader fixture built below. Wrapping preserves length.
SECURE_LEN = 0x1000 + 0x2200 + 0xF400 + 0x65C00
MICOM_PAYLOADS = {
    "us/cvev": bytes.fromhex("005a000000000008") + b"US flash",
    "ca/cvev": bytes.fromhex("005a000000000008") + b"Canadian flash",
}


def tar_bytes(files):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return output.getvalue()


def encrypt(payload):
    pad = 16 - len(payload) % 16
    encryptor = Cipher(algorithms.AES(KEY), modes.CBC(IV)).encryptor()
    return encryptor.update(payload + bytes([pad]) * pad) + encryptor.finalize()


def aes_ecb(key, data, decrypt=False):
    context = Cipher(algorithms.AES(key), modes.ECB())
    context = context.decryptor() if decrypt else context.encryptor()
    return context.update(data) + context.finalize()


def tcc_crypt(key, data, decrypt=False):
    """Native TCC record transform: reversed key, length-derived CBC IV."""
    if len(data) % 16:
        raise ValueError("TCC CBC input must be block aligned")
    rkey = key[::-1]
    iv = aes_ecb(rkey, struct.pack("<I", len(data)).rjust(16, b"\0"))
    context = Cipher(algorithms.AES(rkey), modes.CBC(iv))
    context = context.decryptor() if decrypt else context.encryptor()
    return context.update(data) + context.finalize()


def tcsb_seal(key, slot):
    """Native CBC-MAC over a body and trailer, excluding the final tag."""
    if len(key) != 16 or len(slot) < 32 or len(slot) % 16:
        raise ValueError("Invalid native seal key or slot size")
    encryptor = Cipher(algorithms.AES(key), modes.CBC(bytes(16))).encryptor()
    encrypted = encryptor.update(slot[:-16]) + encryptor.finalize()
    return b"".join(encrypted[-16:][i:i + 4][::-1] for i in range(0, 16, 4))


def public_seal(slot):
    return tcsb_seal(bytes(16), slot)


def load_key_material(keybase):
    """Read AES keys and derive P-256 publics from the generated keyset."""
    result = {}
    for name in ("rootkey", "mckey", "tckey", "apkey"):
        aes = (keybase / name / "enckey.bin").read_bytes()
        assert len(aes) == 16, name
        private = serialization.load_pem_private_key(
            (keybase / name / "signkey.pem").read_bytes(), password=None)
        public = private.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint)
        assert len(public) == 65 and public[0] == 4, name
        result[name] = {"aes": aes, "public": public[1:]}
    return result


def bootloader(optee_enabled):
    def record(size, seed):
        body = bytes([seed]) * (size - 16) + bytes(16)
        return body[:-16] + public_seal(body)

    secure = b"".join(record(size, index + 1)
                      for index, size in enumerate((0x1000, 0x2200, 0xF400, 0x65C00)))
    assert len(secure) == SECURE_LEN
    container = bytearray(512)
    container[:16] = b"ANDROID@TCSBLBS_"
    pieces = [record(512, 1), record(512, 2), secure, record(1024, 4)]
    descriptor = bytearray(record(512, 5))
    descriptor[0x1E] = int(optee_enabled)
    descriptor[-16:] = public_seal(descriptor)
    pieces += [descriptor] + [record(512, value) for value in range(6, 10)]
    for index, piece in enumerate(pieces):
        struct.pack_into("<QQ", container, 0x20 + index * 16, len(container), len(piece))
        container.extend(piece)
    return bytes(container)


def update_package(root, *, optee_enabled=False):
    payloads = {
        "lk.rom": bootloader(optee_enabled),
        "boot.img": b"synthetic android boot".ljust(64, b"\0"),
        "recovery.img": b"synthetic recovery".ljust(64, b"\0"),
        "splash.img": b"synthetic splash",
        "device_tree.dtb": b"synthetic device tree",
        "system.ext4": b"a" * 16_777_088 + b"last chunk",
    }

    def digest(data):
        chunk = 16_777_088
        hashes = (hashlib.sha224(data[offset:offset + chunk]).digest()
                  for offset in range(0, len(data), chunk))
        return hashlib.sha224(b"".join(hashes)).hexdigest()

    manifest = "".join(
        f": {name}:{digest(data)}\n"
        for name, data in payloads.items()
    )
    system = {f"enc_system/enc_{name}": encrypt(data) for name, data in payloads.items()}
    for variant, firmware in MICOM_PAYLOADS.items():
        manifest += f"./micom/{variant}\n: micom_sw.bin:{digest(firmware)}\n"
        system[f"./enc_micom/{variant}/enc_micom_sw.bin"] = encrypt(firmware)
    system.update({
        "update.info": manifest.encode(),
        "vr/VR2_PACKAGE.tar": tar_bytes({"vr2_backup/voice": b"test"}),
    })
    archives = {
        "new_system_package_ECOHMC.USA.test.tar": tar_bytes(system),
        "new_extra_package_ECOHMC.USA.test.tar": tar_bytes({"vr1/voice": b"test"}),
        "sw_backup.tar": tar_bytes({"navi_backup/software": b"test"}),
        "navi_backup.tar1": tar_bytes({"navi_backup/map": b"test"}),
    }
    for name, data in archives.items():
        (root / name).write_bytes(data)

    return payloads


def extract(image, region, destination):
    offset, size = region
    source = (f"driver=raw,offset={offset},size={size},file.driver=qcow2,"
              f"file.file.driver=file,file.file.filename={str(image).replace(',', ',,')}")
    # -n preserves an existing destination instead of creating one.
    with destination.open("wb") as output:
        output.truncate(size)
    subprocess.run(["qemu-img", "convert", "-n", "--image-opts", source,
                    "-O", "raw", str(destination)], check=True)


def parse_gpt_regions(image, scratch):
    """Parse the user-area GPT by name; returns absolute (offset, size)."""
    table_path = scratch / "gpt-table.raw"
    extract(image, (USER_AREA, 17_408), table_path)
    table = table_path.read_bytes()
    assert table[510:512] == b"\x55\xaa", "missing protective MBR signature"
    assert table[512:520] == b"EFI PART", "missing GPT header magic"
    entries = table[1024:1024 + 16_384]
    assert len(entries) == 16_384
    parts = {}
    for i in range(128):
        base = i * 128
        if entries[base:base + 16] == bytes(16):
            continue
        first, last = struct.unpack_from("<QQ", entries, base + 32)
        assert last >= first
        name = entries[base + 56:base + 128].decode("utf-16le").split("\x00", 1)[0]
        assert name
        parts[name] = (USER_AREA + first * 512, (last - first + 1) * 512)
    assert "navi" in parts and "system" in parts, parts.keys()
    return parts


def navi_entries(image, region, destination):
    offset, size = region
    extract(image, (offset, min(size, NAVI_PROBE_BYTES)), destination)
    # Catastrophic mode skips the allocation bitmaps, which live all over the
    # partition and are absent past the truncation. The root listing only
    # needs the leading metadata, so the output matches a full probe exactly.
    listing = subprocess.run(["debugfs", "-c", "-R", "ls -p /", str(destination)],
                             check=True, text=True, capture_output=True).stdout
    return {fields[5] for line in listing.splitlines()
            if line.startswith("/") and len(fields := line.split("/")) > 5}


def check_android_wrap(region_bytes, expected_payload, apkey):
    """Verify an ANDROID@KERN wrap decrypts to the synthetic payload."""
    assert region_bytes[:12] == b"ANDROID@KERN", region_bytes[:12]
    (record_len,) = struct.unpack_from("<I", region_bytes, 12)
    descriptor_len = 0x140 + 0x80
    total = 64 + descriptor_len + record_len
    assert len(region_bytes) >= total
    descriptor_enc = region_bytes[64:64 + 0x140]
    descriptor_trailer = region_bytes[64 + 0x140:64 + descriptor_len]
    descriptor_plain = tcc_crypt(apkey["aes"], descriptor_enc, decrypt=True)
    (inner_len,) = struct.unpack_from("<I", descriptor_plain, 0)
    assert inner_len == record_len, (inner_len, record_len)
    assert tcsb_seal(apkey["public"][:16], descriptor_plain + descriptor_trailer) == descriptor_trailer[-16:]
    record_enc = region_bytes[64 + descriptor_len:64 + descriptor_len + record_len - 0x80]
    record_trailer = region_bytes[64 + descriptor_len + record_len - 0x80:64 + descriptor_len + record_len]
    image_plain = tcc_crypt(apkey["aes"], record_enc, decrypt=True)
    assert image_plain.startswith(expected_payload), image_plain[:64]
    assert tcsb_seal(apkey["public"][:16], image_plain + record_trailer) == record_trailer[-16:]
    return total


def main():
    HOME.mkdir(parents=True, exist_ok=True)
    # No free-space gate here: the Swift builder enforces its own requirement
    # per image (unit-tested both branches without real gigabytes), which is
    # the single source of truth. This script only asserts build behavior.
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        update = root / "update"
        update.mkdir()
        payloads = update_package(update)
        credentials = f"{KEY.hex()}:{IV.hex()}\n"
        native = root / "native-tools"
        native.mkdir()
        for command in ("gen5w", "qemu-img", "mke2fs"):
            tool = Path(shutil.which(command)).absolute()
            # Resolve the executable from the original environment so its
            # relative RUNPATH still finds the Linux distribution's libraries.
            (native / command).symlink_to(tool)
        env = os.environ | {"PATH": str(native)}
        probe = root / "probe.raw"

        def build(image_id, *flags):
            result = subprocess.run(
                ["gen5w", "image", "build", image_id, "--update", str(update), "--size", "64", *flags, "--json"],
                input=credentials, stdout=subprocess.PIPE, env=env, text=True,
            )
            if result.returncode != 0:
                raise RuntimeError(result.stdout.strip())
            image = json.loads(result.stdout)
            assert image["id"] == image_id and image["format"] == "qcow2", image
            return image

        def read_prefix(image, region, size):
            offset, capacity = region
            assert size <= capacity, (size, capacity)
            extract(image, (offset, (size + 511) // 512 * 512), probe)
            return probe.read_bytes()[:size]

        complete = build("synthetic")
        micom = HOME / "images/synthetic/MICOM"
        for variant, firmware in MICOM_PAYLOADS.items():
            assert (micom / variant / "flash.bin").read_bytes() == firmware.ljust(0x180000, b"\xff")
        assert (micom / "flash.bin").read_bytes() == (micom / "us/cvev/flash.bin").read_bytes()
        regions = parse_gpt_regions(HOME / "images/synthetic/emmc", root)
        entries = navi_entries(HOME / "images/synthetic/emmc", regions["navi"],
                               root / "complete-navi.ext4")
        assert {"software", "map"} <= entries, entries
        subprocess.run(["gen5w", "image", "rm", "synthetic"], check=True)

        # The map archive is unnecessary when maps are skipped. Navigation
        # software and the same GPT remain.
        (update / "navi_backup.tar1").unlink()
        skipped = build("synthetic-no-maps", "--skip-navigation-maps")
        assert skipped["virtual_size"] == complete["virtual_size"], (complete, skipped)
        skipped_regions = parse_gpt_regions(HOME / "images/synthetic-no-maps/emmc", root)
        assert skipped_regions["navi"] == regions["navi"], (skipped_regions["navi"], regions["navi"])
        entries = navi_entries(HOME / "images/synthetic-no-maps/emmc", skipped_regions["navi"],
                               root / "skipped-navi.ext4")
        assert "software" in entries and "map" not in entries, entries
        subprocess.run(["gen5w", "image", "rm", "synthetic-no-maps"], check=True)

        keys = root / "keys"
        for name in ("rootkey", "mckey", "tckey", "apkey"):
            folder = keys / name
            folder.mkdir(parents=True)
            private = ec.generate_private_key(ec.SECP256R1())
            (folder / "signkey.pem").write_bytes(private.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption()))
            (folder / "enckey.bin").write_bytes(os.urandom(16))
        keymat = load_key_material(keys)
        sest_backup = root / "sest_backup.img"
        subprocess.run([
            "mke2fs", "-q", "-F", "-t", "ext4", "-b", "4096", "-m", "0",
            "-O", "none,has_journal,extent,filetype,dir_index,sparse_super,large_file,extra_isize",
            "-E", "root_owner=0:0", "-L", "sest_backup", str(sest_backup), "16384",
        ], check=True)
        build("synthetic-tcsb", "--skip-navigation-maps", "--enable-optee",
              "--sest-backup", str(sest_backup), "--tcsb-keys", str(keys))
        result = HOME / "images/synthetic-tcsb"
        regions = parse_gpt_regions(result / "emmc", root)
        installed_backup = read_prefix(result / "emmc", regions["sest_backup"], 64 * 1024**2)
        assert installed_backup == sest_backup.read_bytes(), "sest_backup was not installed verbatim"

        assert load_key_material(result / "TCSB-Keys") == keymat
        # OTP: 64 KiB with class AES keys, mirrored root public, jtag flag.
        otp = (result / "OTP.bin").read_bytes()
        assert len(otp) == 65_536
        assert otp[0x1490:0x14A0] == keymat["mckey"]["aes"]
        assert otp[0x14B0:0x14C0] == keymat["apkey"]["aes"]
        assert otp[0x14D0:0x14E0] == keymat["rootkey"]["aes"]
        assert otp[0x1940:0x1980] == keymat["rootkey"]["public"]
        assert otp[0x1980:0x19C0] == keymat["rootkey"]["public"]
        assert struct.unpack_from("<I", otp, 0x18)[0] == 0x08000000

        # Provisioning receipt is self-consistent with the built artifacts.
        receipt = json.loads((result / "tcsb-provisioning.json").read_text())
        assert receipt["format"] == "factory-0xff-cbc-mac-v1", receipt.get("format")
        assert receipt["native_manufacturing_required"] is True
        images = receipt["images"]
        assert len(images) == 11, images
        assert images[0]["stage"] == "initial-BL1" and images[1]["stage"] == "initial-BL1"
        assert all(img.get("already_wrapped") is False for img in images if "already_wrapped" in img)

        boot = read_prefix(result / "emmc", (0, BOOT_AREA), BOOT_AREA)
        assert hashlib.sha256(boot).hexdigest() == receipt["boot_sha256"]
        secure = read_prefix(result / "emmc", regions["secure"], SECURE_LEN)
        assert hashlib.sha256(secure).hexdigest() == receipt["secure_sha256"]
        for img in images:
            if "sha256" not in img:
                continue
            offset = int(img["offset"], 16)
            size = img["bytes"]
            if img["key_class"] == "tckey" and img["image_id"] in (3, 4, 5, 6):
                data = secure[offset:offset + size]
            else:
                data = boot[offset:offset + size]
            assert hashlib.sha256(data).hexdigest() == img["sha256"], img

        # OP-TEE: the main descriptor decrypts with the AP AES key, carries BL32,
        # and verifies under the AP public key used for factory provisioning.
        descriptor = boot[0x3F000:0x3F200]
        assert len(descriptor) == 0x200
        plain = (tcc_crypt(keymat["apkey"]["aes"], descriptor[:0x180], decrypt=True)
                 + descriptor[0x180:])
        assert struct.unpack_from("<I", plain, 0x1C)[0] & 0x10000
        assert tcsb_seal(keymat["apkey"]["public"][:16], plain) == descriptor[-16:]

        # Key package slot: zero-key sealed, factory layout with marker + tag.
        slot = boot[0x3E000:0x3E400]
        assert public_seal(slot) == slot[-16:]
        assert slot[:12] == b"KEY PACKAGES"
        assert struct.unpack_from("<I", slot, 12)[0] == 0x10000
        assert slot[0x1C0:0x1F0] == bytes([0xFF]) * 0x30

        # Manufacturing settings trigger page.
        assert read_prefix(result / "emmc", regions["settings"], 0xC00)[0xA00:] == bytes([1]) + bytes(511)

        # Android wraps decrypt to the synthetic payloads and reseal correctly.
        for name in ("boot", "recovery"):
            wrapped_len = len(payloads[name + ".img"]) + 640
            region_bytes = read_prefix(result / "emmc", regions[name], wrapped_len)
            assert len(region_bytes) == wrapped_len
            assert check_android_wrap(region_bytes, payloads[name + ".img"], keymat["apkey"]) == wrapped_len
        subprocess.run(["gen5w", "image", "rm", "synthetic-tcsb"], check=True)


if __name__ == "__main__":
    main()
