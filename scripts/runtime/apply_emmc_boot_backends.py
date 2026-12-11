"""Optional separate eMMC boot-area backends; user-area sectors stay unchanged.

Avoids copying a full Android user disk just to prepend boot partitions.
Default upstream combined-image layout remains supported.
"""
from pathlib import Path


def apply(source):
    p = Path(source) / 'hw/sd/sd.c'
    s = p.read_text()
    if 'gen5w-boot0' in s:
        return
    def replace(a, b):
        nonlocal s
        if s.count(a) != 1:
            raise RuntimeError('unexpected QEMU eMMC source: ' + a[:70])
        s = s.replace(a, b)
    replace('    uint64_t boot_part_size;', '    BlockBackend *gen5w_boot0, *gen5w_boot1;\n    uint64_t boot_part_size;')
    replace('    if (!sd->boot_part_size || !sd_is_emmc(sd)) {',
            '    if (sd->gen5w_boot0 || !sd->boot_part_size || !sd_is_emmc(sd)) {')
    replace('    if (sd_is_emmc(sd)) {\n        size -= sd->boot_part_size * 2;',
            '    if (sd_is_emmc(sd) && !sd->gen5w_boot0) {\n        size -= sd->boot_part_size * 2;')
    helper = '''static BlockBackend *gen5w_partition_backend(SDState *sd)
{
    unsigned part = sd->ext_csd[EXT_CSD_PART_CONFIG] & EXT_CSD_PART_CONFIG_ACC_MASK;
    if (!sd->gen5w_boot0 || !sd_is_emmc(sd)) { return sd->blk; }
    if (part == EXT_CSD_PART_CONFIG_ACC_BOOT0) { return sd->gen5w_boot0; }
    if (part == EXT_CSD_PART_CONFIG_ACC_BOOT0 + 1) { return sd->gen5w_boot1; }
    return part == EXT_CSD_PART_CONFIG_ACC_DEFAULT ? sd->blk : NULL;
}

'''
    replace('static void sd_blk_read(SDState *sd, uint64_t addr, uint32_t len)\n{',
            helper + 'static void sd_blk_read(SDState *sd, uint64_t addr, uint32_t len)\n{\n    BlockBackend *backend = gen5w_partition_backend(sd);')
    replace('if (!sd->blk || blk_pread(sd->blk, addr, len, sd->data, 0) < 0)',
            'if (!backend || blk_pread(backend, addr, len, sd->data, 0) < 0)')
    replace('static void sd_blk_write(SDState *sd, uint64_t addr, uint32_t len)\n{',
            'static void sd_blk_write(SDState *sd, uint64_t addr, uint32_t len)\n{\n    BlockBackend *backend = gen5w_partition_backend(sd);')
    replace('if (!sd->blk || blk_pwrite(sd->blk, addr, len, sd->data, 0) < 0)',
            'if (!backend || blk_pwrite(backend, addr, len, sd->data, 0) < 0)')
    replace('    sd->spec_version = SD_PHY_SPECv3_01_VERS; /* Actually v4.3 */', '''    if (!!sd->gen5w_boot0 != !!sd->gen5w_boot1) {
        error_setg(errp, "both eMMC boot backends are required");
        return;
    }
    if (sd->gen5w_boot0) {
        BlockBackend *areas[] = { sd->gen5w_boot0, sd->gen5w_boot1 };
        for (unsigned i = 0; i < 2; i++) {
            if (blk_getlength(areas[i]) != sd->boot_part_size ||
                blk_set_perm(areas[i], BLK_PERM_CONSISTENT_READ, BLK_PERM_ALL, errp) < 0) {
                if (!*errp) { error_setg(errp, "incorrect eMMC boot backend size"); }
                return;
            }
        }
    }
    sd->spec_version = SD_PHY_SPECv3_01_VERS; /* Actually v4.3 */''')
    replace('    DEFINE_PROP_UINT64("boot-partition-size", SDState, boot_part_size, 0),',
            '    DEFINE_PROP_DRIVE("gen5w-boot0", SDState, gen5w_boot0),\n    DEFINE_PROP_DRIVE("gen5w-boot1", SDState, gen5w_boot1),\n    DEFINE_PROP_UINT64("boot-partition-size", SDState, boot_part_size, 0),')
    p.write_text(s)


if __name__ == '__main__':
    import sys
    apply(sys.argv[1])
