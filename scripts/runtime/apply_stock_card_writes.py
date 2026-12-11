"""Opt-in writable eMMC backend; transfers use upstream QEMU implementations.

The runner supplies a disposable qcow2 overlay. Historical enumeration and
read-only profiles retain their existing permissions and validation.
"""
from pathlib import Path


def apply(source):
    path = Path(source) / 'hw/sd/sd.c'
    text = path.read_text()
    if 'bool gen5w_partition_writes;' in text:
        return
    edits = [
        ('    bool gen5w_partition_reads;',
         '    bool gen5w_partition_reads;\n    bool gen5w_partition_writes;'),
        ('    if (sd->blk) {\n        int64_t blk_size;',
         '    if (sd->gen5w_partition_writes &&\n'
         '        (!sd->gen5w_enumeration || !sd->gen5w_partition_reads)) {\n'
         '        error_setg(errp, "partition writes require the full eMMC profile");\n'
         '        return;\n    }\n\n'
         '    if (sd->blk) {\n        int64_t blk_size;'),
        ('(!sd_is_emmc(sd) || !!blk_supports_write_perm(sd->blk)))',
         '(!sd_is_emmc(sd) ||\n'
         '             (!!blk_supports_write_perm(sd->blk) != sd->gen5w_partition_writes)))'),
        ('enumeration profile requires read-only eMMC',
         'eMMC backend permissions must match the partition-writes profile'),
        ('(sd->gen5w_enumeration ? 0 : BLK_PERM_WRITE)',
         '(sd->gen5w_enumeration && !sd->gen5w_partition_writes ? 0 : BLK_PERM_WRITE)'),
        ('    DEFINE_PROP_BOOL("gen5w-partition-reads", SDState, gen5w_partition_reads, false),',
         '    DEFINE_PROP_BOOL("gen5w-partition-reads", SDState, gen5w_partition_reads, false),\n'
         '    DEFINE_PROP_BOOL("gen5w-partition-writes", SDState, gen5w_partition_writes, false),'),
    ]
    for before, after in edits:
        if text.count(before) != 1:
            raise RuntimeError(f'card write hook mismatch: {before}')
        text = text.replace(before, after)
    path.write_text(text)
