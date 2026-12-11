#!/usr/bin/env python3
"""Narrow opt-in board PSCI hooks on pinned QEMU. Other boards are unchanged."""
from pathlib import Path


def apply(source):
    edits = [
        ('target/arm/cpu.h', '    uint32_t psci_conduit;\n',
         '    uint32_t psci_conduit;\n'
         '    /* Optional board-owned diagnostic PSCI implementation. */\n'
         '    bool (*board_psci_is_call)(ARMCPU *, int);\n'
         '    void (*board_psci_call)(ARMCPU *);\n'
         '    void *board_psci_opaque;\n'),
        ('target/arm/tcg/psci.c', 'bool arm_is_psci_call(ARMCPU *cpu, int excp_type)\n{\n',
         'bool arm_is_psci_call(ARMCPU *cpu, int excp_type)\n{\n'
         '    if (cpu->board_psci_is_call) {\n'
         '        return cpu->board_psci_is_call(cpu, excp_type);\n'
         '    }\n'),
        ('target/arm/tcg/psci.c', '    int i;\n\n    for (i = 0; i < 4; i++) {',
         '    int i;\n\n'
         '    if (cpu->board_psci_call) {\n'
         '        cpu->board_psci_call(cpu);\n'
         '        return;\n'
         '    }\n\n    for (i = 0; i < 4; i++) {'),
    ]
    for relative, before, after in edits:
        path = Path(source) / relative
        text = path.read_text()
        if after in text:
            continue
        if text.count(before) != 1:
            raise RuntimeError(f'Pinned source hook mismatch: {relative}')
        path.write_text(text.replace(before, after))
