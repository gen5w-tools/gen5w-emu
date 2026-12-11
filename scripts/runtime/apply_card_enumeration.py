"""Pinned opt-in eMMC enumeration profile; host/capabilities are untouched."""
from pathlib import Path


def declared_windows(manifest=None):
    """Diagnostic policy derived from retained, measured partition geometry."""
    # The stock GPT system partition begins at LBA 235554. A diagnostic
    # caller can still supply the measured manifest to check the same pin.
    first_lba = 235554
    if manifest is not None:
        first_lba = next(p['first_lba'] for p in manifest['partitions'] if p['name'] == 'system')
    start = first_lba * 512
    assert (start + 1024, start + 1536) == (120604672, 120605184)
    return [
        dict(name='primary-metadata', offset=0, length=40*512,
             justification='Existing primary GPT metadata allowance'),
        dict(name='backup-metadata', offset='size-20480', length=40*512,
             justification='Existing backup GPT metadata allowance'),
        dict(name='system-superblock', offset=start+1024, length=1024,
             justification='Measured system/p3 geometry plus ext4 superblock; two observed sectors'),
    ]


def condition(windows):
    if len(windows) != 3:
        raise ValueError('exactly two metadata windows and one superblock required')
    terms = []
    for i, w in enumerate(windows):
        if set(w) != {'name', 'offset', 'length', 'justification'} or not w['justification']:
            raise ValueError('invalid declared allowance')
        offset, length = w['offset'], w['length']
        if type(length) is not int or length <= 0 or length > 2**64-1:
            raise ValueError('invalid length')
        if i == 1:
            if offset != 'size-20480' or length != 20480:
                raise ValueError('backup metadata changed')
            terms.append('(sd->size >= 20480ULL && addr >= sd->size - 20480ULL && addr <= sd->size && len <= sd->size - addr)')
        else:
            if type(offset) is not int or offset < 0 or offset + length > 2**64-1:
                raise ValueError('invalid offset')
            if i == 0 and (offset, length) != (0, 20480):
                raise ValueError('primary metadata changed')
            if i == 2 and (length != 1024 or offset < 20480):
                raise ValueError('superblock must be exactly 1024 bytes')
            terms.append(f'(addr >= {offset}ULL && addr - {offset}ULL <= {length}ULL && len <= {length}ULL - (addr - {offset}ULL))')
    return ' ||\n          '.join(terms)


def apply(source, windows=None):
    if windows is None:
        windows = declared_windows()
    allowed = condition(windows)
    path = Path(source)/'hw/sd/sd.c'
    text = path.read_text()
    if 'gen5w_enumeration' in text:
        raise RuntimeError('restore pristine hw/sd/sd.c from pinned archive before applying')
    edits = [
        ('#include "qemu/units.h"', '#include "qemu/units.h"\n#include "system/runstate.h"'),
        ('    DeviceState parent_obj;', '    DeviceState parent_obj;\n    bool gen5w_enumeration;'),
        ('    trace_sdcard_read_block(addr, len);',
         '    if (sd->gen5w_enumeration &&\n'
         f'        !({allowed})) {{\n'
         '        error_report("gen5w-enumeration: stopped before partition read "\n'
         '                     "offset=%" PRIu64 " length=%u", addr, len);\n'
         '        memset(sd->data, 0, len);\n'
         '        vm_stop(RUN_STATE_PAUSED);\n'
         '        return;\n'
         '    }\n'
         '    trace_sdcard_read_block(addr, len);'),
        ('        if (!blk_supports_write_perm(sd->blk)) {',
         '        if (sd->gen5w_enumeration &&\n'
         '            (!sd_is_emmc(sd) || !!blk_supports_write_perm(sd->blk))) {\n'
         '            error_setg(errp, "enumeration profile requires read-only eMMC");\n'
         '            return;\n'
         '        }\n'
         '        if (!sd->gen5w_enumeration && !blk_supports_write_perm(sd->blk)) {'),
        ('        if (blk_size > 0 && !is_power_of_2(blk_size)) {',
         '        if (!sd->gen5w_enumeration && blk_size > 0 && !is_power_of_2(blk_size)) {'),
        ('blk_set_perm(sd->blk, BLK_PERM_CONSISTENT_READ | BLK_PERM_WRITE,',
         'blk_set_perm(sd->blk, BLK_PERM_CONSISTENT_READ |\n'
         '                           (sd->gen5w_enumeration ? 0 : BLK_PERM_WRITE),'),
        ('static const Property emmc_properties[] = {',
         'static const Property emmc_properties[] = {\n'
         '    DEFINE_PROP_BOOL("gen5w-enumeration", SDState, gen5w_enumeration, false),'),
    ]
    for before,after in edits:
        if text.count(before) != 1: raise RuntimeError(f'pinned card hook mismatch: {before}')
        text=text.replace(before,after)
    path.write_text(text)
