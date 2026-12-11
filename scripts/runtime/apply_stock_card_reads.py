"""Add explicit unrestricted read opt-in to the historical enumeration card.

This removes only the old research stop-before-partition-read policy, not
block permissions or errors. Writable backends require the separate explicit
apply_stock_card_writes opt-in; historical profiles remain read-only.
"""
from pathlib import Path


def apply(source):
    path = Path(source) / 'hw/sd/sd.c'
    text = path.read_text()
    if 'bool gen5w_partition_reads;' in text:
        return
    edits = [
        ('    bool gen5w_enumeration;',
         '    bool gen5w_enumeration;\n    bool gen5w_partition_reads;'),
        ('    if (sd->gen5w_enumeration &&\n        !(',
         '    if (sd->gen5w_enumeration && !sd->gen5w_partition_reads &&\n        !('),
        ('    DEFINE_PROP_BOOL("gen5w-enumeration", SDState, gen5w_enumeration, false),',
         '    DEFINE_PROP_BOOL("gen5w-enumeration", SDState, gen5w_enumeration, false),\n'
         '    DEFINE_PROP_BOOL("gen5w-partition-reads", SDState, gen5w_partition_reads, false),'),
    ]
    for before, after in edits:
        if text.count(before) != 1:
            raise RuntimeError(f'card read hook mismatch: {before}')
        text = text.replace(before, after)
    path.write_text(text)
