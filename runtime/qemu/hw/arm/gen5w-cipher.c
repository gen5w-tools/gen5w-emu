/* SPDX-License-Identifier: GPL-2.0-or-later */
/* TCC803x AES DMA engine. The BootROM uses ECB to derive an IV and CBC to
 * transform records in place. OTP selector 3 reads the live SB key at 0x1100.
 * Unsupported operations fail without asserting DMA completion.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "hw/qdev-properties.h"
#include "crypto/aes.h"
#include "crypto/hash.h"
#include "qapi/error.h"
#include "qemu/bswap.h"
#include "qemu/log.h"
#include "system/address-spaces.h"
#include "migration/vmstate.h"
#include "gen5w-r5-otp.h"

#define TYPE_GEN5W_CIPHER "gen5w-cipher"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WCipher, GEN5W_CIPHER)

struct Gen5WCipher {
    SysBusDevice parent_obj;
    MemoryRegion regs;
    DeviceState *otp;
    GByteArray *hash_data;
    uint32_t hash_state[8];
    uint32_t words[0x200 / 4];
};

static bool cipher_read_block_key(Gen5WCipher *s, uint8_t key[16])
{
    unsigned selector = (s->words[0x100 / 4] >> 8) & 7;
    if (selector == 0) {
        for (unsigned i = 0; i < 4; i++) {
            stl_be_p(key + i * 4, s->words[0x180 / 4 + 3 - i]);
        }
        return true;
    }
    if (selector != 3 || !s->otp) {
        return false;
    }
    uint32_t secure_info = 0;
    uint32_t key_offset = 0x1100;
    if (gen5w_r5_otp_read(s->otp, 0x14, &secure_info, sizeof(secure_info)) &&
        (secure_info & 1) && (secure_info & 0x1fff0000) &&
        !(secure_info & 0x0f000000)) {
        /* CBC-MAC secure boot uses the root class key for BL1 records. The
         * individualized SB slot is used by the signed/provisioning path. */
        key_offset = 0x14d0;
    }
    if (!gen5w_r5_otp_read(s->otp, key_offset, key, 16)) {
        return false;
    }
    /* OTP bytes are presented to the AES engine in reversed order, matching
     * the monitor's software cipher and the native record known-answer tests.
     */
    for (unsigned i = 0; i < 8; i++) {
        uint8_t byte = key[i];
        key[i] = key[15 - i];
        key[15 - i] = byte;
    }
    return true;
}

static const uint32_t sha256_k[64] = {
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
};

static void sha256_init(Gen5WCipher *s)
{
    static const uint32_t initial[8] = {
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    };
    memcpy(s->hash_state, initial, sizeof(s->hash_state));
}

static void sha256_compress(Gen5WCipher *s, const uint8_t block[64])
{
    uint32_t w[64];
    for (unsigned i = 0; i < 16; i++) {
        w[i] = ldl_be_p(block + i * 4);
    }
    for (unsigned i = 16; i < 64; i++) {
        uint32_t x = w[i - 15], y = w[i - 2];
        uint32_t s0 = ((x >> 7) | (x << 25)) ^ ((x >> 18) | (x << 14)) ^ (x >> 3);
        uint32_t s1 = ((y >> 17) | (y << 15)) ^ ((y >> 19) | (y << 13)) ^ (y >> 10);
        w[i] = w[i - 16] + s0 + w[i - 7] + s1;
    }
    uint32_t a = s->hash_state[0], b = s->hash_state[1], c = s->hash_state[2], d = s->hash_state[3];
    uint32_t e = s->hash_state[4], f = s->hash_state[5], g = s->hash_state[6], h = s->hash_state[7];
    for (unsigned i = 0; i < 64; i++) {
        uint32_t s1 = ((e >> 6) | (e << 26)) ^ ((e >> 11) | (e << 21)) ^ ((e >> 25) | (e << 7));
        uint32_t t1 = h + s1 + ((e & f) ^ (~e & g)) + sha256_k[i] + w[i];
        uint32_t s0 = ((a >> 2) | (a << 30)) ^ ((a >> 13) | (a << 19)) ^ ((a >> 22) | (a << 10));
        uint32_t t2 = s0 + ((a & b) ^ (a & c) ^ (b & c));
        h = g; g = f; f = e; e = d + t1; d = c; c = b; b = a; a = t1 + t2;
    }
    s->hash_state[0] += a; s->hash_state[1] += b; s->hash_state[2] += c; s->hash_state[3] += d;
    s->hash_state[4] += e; s->hash_state[5] += f; s->hash_state[6] += g; s->hash_state[7] += h;
}

static bool cipher_execute(Gen5WCipher *s)
{
    uint32_t source = s->words[1];
    uint32_t destination = s->words[2];
    uint32_t length = s->words[3] & 0xffffff;
    uint32_t mode = s->words[0x100 / 4] & 7;
    uint32_t operation = (s->words[0x104 / 4] >> 24) & 7;
    bool encrypt = s->words[0x104 / 4] & (1u << 27);
    uint8_t key[16], iv[16] = {0};

    if (!length || length > 16 * 1024 * 1024 || (mode != 0 && mode != 1 && mode != 6) ||
        (mode == 1 && ((length & 15) || operation > 1 ||
                       ((s->words[0x104 / 4] >> 2) & 3) != 0))) {
        return false;
    }
    g_autofree uint8_t *input = g_malloc(length);
    g_autofree uint8_t *output = g_malloc(length);
    if (address_space_read(&address_space_memory, source,
                           MEMTXATTRS_UNSPECIFIED, input, length) != MEMTX_OK) {
        return false;
    }
    if (mode == 6) {
        if (!s->hash_data) {
            sha256_init(s);
            s->hash_data = g_byte_array_new();
        }
        g_byte_array_append(s->hash_data, input, length);
        uint8_t *digest = NULL;
        size_t digest_len = 0;
        bool final = length == 64 && input[0] == 0x80;
        Error *error = NULL;
        if (final) {
            if (qcrypto_hash_bytes(QCRYPTO_HASH_ALGO_SHA256,
                                   (const char *)s->hash_data->data,
                                   s->hash_data->len - 64, &digest, &digest_len, &error) < 0) {
                error_free(error);
                return false;
            }
            g_byte_array_free(s->hash_data, true);
            s->hash_data = NULL;
        } else {
            if (length & 63) {
                return false;
            }
            digest = g_malloc(32);
            digest_len = 32;
            for (uint32_t offset = 0; offset < length; offset += 64) {
                sha256_compress(s, input + offset);
            }
            for (unsigned i = 0; i < 8; i++) {
                stl_be_p(digest + i * 4, s->hash_state[i]);
            }
        }
        bool ok = digest_len == 32 &&
                  address_space_write(&address_space_memory, destination,
                                      MEMTXATTRS_UNSPECIFIED, digest, 32) == MEMTX_OK;
        g_free(digest);
        return ok;
    }
    if (mode == 0) {
        memcpy(output, input, length);
    } else {
        if (!cipher_read_block_key(s, key)) {
            return false;
        }
        uint32_t secure_info = 0;
        if (((s->words[0x100 / 4] >> 8) & 7) == 3 && s->otp &&
            !gen5w_r5_otp_read(s->otp, 0x14, &secure_info, sizeof(secure_info))) {
            return false;
        }
        if (((s->words[0x100 / 4] >> 8) & 7) == 3 &&
            (secure_info & 0x1fff0000) == 0) {
            /* The unfused factory path authenticates plaintext directly.
             * Manufacturing progress enables decryption on later boots. */
            memcpy(output, input, length);
            goto write_output;
        }
        if (operation == 1) {
            for (unsigned i = 0; i < 4; i++) {
                stl_le_p(iv + i * 4, s->words[0x1c0 / 4 + i]);
            }
        }
        AES_KEY aes;
        if (encrypt) {
            if (AES_set_encrypt_key(key, 128, &aes) != 0) {
                return false;
            }
        } else if (AES_set_decrypt_key(key, 128, &aes) != 0) {
            return false;
        }
        for (uint32_t offset = 0; offset < length; offset += 16) {
            uint8_t block[16];
            if (encrypt) {
                for (unsigned i = 0; i < 16; i++) {
                    block[i] = input[offset + i] ^ iv[i];
                }
                AES_encrypt(block, output + offset, &aes);
                memcpy(iv, output + offset, 16);
            } else {
                AES_decrypt(input + offset, block, &aes);
                for (unsigned i = 0; i < 16; i++) {
                    output[offset + i] = block[i] ^ iv[i];
                }
                memcpy(iv, input + offset, 16);
            }
        }
    }
write_output:
    if (address_space_write(&address_space_memory, destination,
                            MEMTXATTRS_UNSPECIFIED, output, length) != MEMTX_OK) {
        return false;
    }
    return true;
}

static MemTxResult cipher_read(void *opaque, hwaddr off, uint64_t *value,
                               unsigned size, MemTxAttrs attrs)
{
    Gen5WCipher *s = opaque;
    if (off >= sizeof(s->words)) {
        return MEMTX_DECODE_ERROR;
    }
    *value = s->words[off / 4];
    return MEMTX_OK;
}

static MemTxResult cipher_write(void *opaque, hwaddr off, uint64_t value,
                                unsigned size, MemTxAttrs attrs)
{
    Gen5WCipher *s = opaque;
    if (off >= sizeof(s->words)) {
        return MEMTX_DECODE_ERROR;
    }
    s->words[off / 4] = value;
    if (off == 0 && (value & 1)) {
        if (!cipher_execute(s)) {
            qemu_log_mask(LOG_GUEST_ERROR,
                          "AES DMA rejected src=0x%x dst=0x%x length=0x%x control=0x%x adm=0x%x\n",
                          s->words[1], s->words[2], s->words[3],
                          s->words[0x100 / 4], s->words[0x104 / 4]);
            return MEMTX_ERROR;
        }
        s->words[0x10 / 4] |= 1u << 29;
        s->words[0] &= ~1u;
    }
    return MEMTX_OK;
}

static const MemoryRegionOps cipher_ops = {
    .read_with_attrs = cipher_read,
    .write_with_attrs = cipher_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void cipher_reset(DeviceState *dev)
{
    Gen5WCipher *s = GEN5W_CIPHER(dev);
    if (s->hash_data) {
        g_byte_array_free(s->hash_data, true);
        s->hash_data = NULL;
    }
    memset(s->words, 0, sizeof(s->words));
}

static const VMStateDescription cipher_vmstate = {
    .name = TYPE_GEN5W_CIPHER,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(words, Gen5WCipher, 0x200 / 4),
        VMSTATE_END_OF_LIST()
    },
};

static const Property cipher_properties[] = {
    DEFINE_PROP_LINK("otp", Gen5WCipher, otp, "gen5w-r5-otp", DeviceState *),
};

static void cipher_init(Object *obj)
{
    Gen5WCipher *s = GEN5W_CIPHER(obj);
    memory_region_init_io(&s->regs, obj, &cipher_ops, s, TYPE_GEN5W_CIPHER,
                          sizeof(s->words));
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
}

static void cipher_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    device_class_set_legacy_reset(dc, cipher_reset);
    device_class_set_props(dc, cipher_properties);
    dc->vmsd = &cipher_vmstate;
}

static const TypeInfo cipher_type = {
    .name = TYPE_GEN5W_CIPHER,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WCipher),
    .instance_init = cipher_init,
    .class_init = cipher_class_init,
};

static void cipher_register(void)
{
    type_register_static(&cipher_type);
}
type_init(cipher_register)
