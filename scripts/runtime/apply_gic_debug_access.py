"""Keep banked GIC debug accesses valid outside a running CPU context.

QEMU's debugger dispatch has no current_cpu. Like qtest and a uniprocessor
GIC, use the first CPU's bank for these otherwise context-free accesses.
"""
from pathlib import Path


def apply(source):
    p = Path(source) / 'hw/intc/arm_gic.c'
    s = p.read_text()
    before = '    if (!qtest_enabled() && s->num_cpu > 1) {'
    after = '    if (!qtest_enabled() && current_cpu && s->num_cpu > 1) {'
    if after in s:
        return
    if s.count(before) != 1:
        raise RuntimeError('unexpected QEMU GIC current CPU selection')
    p.write_text(s.replace(before, after))


if __name__ == '__main__':
    import sys
    apply(sys.argv[1])
