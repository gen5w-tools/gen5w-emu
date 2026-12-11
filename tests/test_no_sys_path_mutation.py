"""Reject implicit sys.path mutation in host tests and active fixtures."""
import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
PREFIXES = ('fixture', 'gate', 'replay', 'audit', 'probe', 'verify', 'check')
MUTATORS = {'insert', 'append', 'extend', 'remove', 'pop', 'clear', 'sort', 'reverse',
            '__setitem__', '__delitem__', '__iadd__', '__imul__'}


def mutations(source):
    tree = ast.parse(source)
    modules = {'sys'}
    aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(item.asname or item.name for item in node.names if item.name == 'sys')
        elif isinstance(node, ast.ImportFrom) and node.module == 'sys':
            aliases.update(item.asname or item.name for item in node.names if item.name == 'path')

    def is_path(node):
        if isinstance(node, ast.Subscript):
            return is_path(node.value)
        return (isinstance(node, ast.Name) and node.id in aliases or
                isinstance(node, ast.Attribute) and node.attr == 'path' and
                isinstance(node.value, ast.Name) and node.value.id in modules)

    # Follow simple aliases too, rather than allowing a renamed list to escape.
    for _ in range(len(tree.body) + 1):
        previous = set(aliases)
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and is_path(node.value):
                aliases.update(target.id for target in node.targets if isinstance(target, ast.Name))
        if aliases == previous:
            break
    found = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and
                node.func.attr in MUTATORS and is_path(node.func.value)):
            found.add(node.lineno)
        targets = (node.targets if isinstance(node, (ast.Assign, ast.Delete)) else
                   [node.target] if isinstance(node, (ast.AugAssign, ast.AnnAssign)) else [])
        if any(is_path(target) for target in targets):
            found.add(node.lineno)
    return sorted(found)


class ImportPathTests(unittest.TestCase):
    def test_covered_tree_has_no_mutations(self):
        files = sorted((ROOT / 'tests').glob('*.py'))
        files += sorted(path for path in (ROOT / 'tests/fixtures').rglob('*.py')
                        if path.name.startswith(PREFIXES))
        files += sorted((ROOT / 'tests/qemu').rglob('*.py'))
        failures = []
        for path in files:
            failures.extend(f'{path.relative_to(ROOT)}:{line}' for line in mutations(path.read_text()))
        self.assertEqual(failures, [], '\n'.join(failures))

    def test_detects_old_patterns_without_executing_them(self):
        target = '.'.join(('sys', 'path'))
        for statement in (f'{target}.insert(0, runtime)', f'{target}.append(runtime)',
                          f'{target}[:0] = [runtime]', f'{target} += [runtime]',
                          f'{target}.remove(runtime)', f'{target} = [runtime]',
                          f'alias = {target}\nalias.append(runtime)',
                          'import sys as system\nsystem.path.insert(0, runtime)',
                          'from sys import path as paths\npaths.append(runtime)'):
            with self.subTest(statement=statement):
                self.assertTrue(mutations(statement))
        self.assertEqual(mutations('paths = []\npaths.append("runtime")'), [])


if __name__ == '__main__':
    unittest.main()
