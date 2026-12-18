"""Assembler-only owned freestanding diagnostics; refuse unresolved text relocations."""
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys

_toolchain_spec = importlib.util.spec_from_file_location(
    'toolchain', Path(__file__).resolve().parents[2] / 'scripts' / 'toolchain.py')
_toolchain = sys.modules.get('toolchain')
if _toolchain is None:
    _toolchain = importlib.util.module_from_spec(_toolchain_spec)
    sys.modules['toolchain'] = _toolchain
    _toolchain_spec.loader.exec_module(_toolchain)
llvm_tool = _toolchain.llvm_tool

CLANG = ['xcrun', 'clang'] if sys.platform == 'darwin' else [os.environ.get('CLANG', 'clang')]
OBJCOPY = llvm_tool('llvm-objcopy')
READOBJ = llvm_tool('llvm-readobj')


def assembly(source, target, output):
    obj = output.with_suffix('.o')
    subprocess.run([*CLANG, '-target', target, '-c', str(source), '-o', str(obj)], check=True)
    subprocess.run([OBJCOPY, '-O', 'binary', '--only-section=.text', str(obj), str(output)], check=True)


def freestanding(entry, source, output, symbols):
    generated = output.with_suffix('.c.S')
    subprocess.run([*CLANG, '-target', 'armv7-none-eabi', '-marm', '-mfloat-abi=soft',
                    '-ffreestanding', '-fno-builtin', '-fno-jump-tables', '-O2', '-S',
                    str(source), '-o', str(generated)], check=True)
    text = entry.read_text() + '\n' + re.sub(r'\.globl\s+(\w+)', r'.local \1', generated.read_text())
    for symbol in symbols:
        text = re.sub(r'\b' + re.escape(symbol) + r'\b', '.L' + symbol, text)
    combined = output.with_suffix('.S')
    combined.write_text(text)
    obj = output.with_suffix('.o')
    subprocess.run([*CLANG, '-target', 'armv7-none-eabi', '-c', str(combined), '-o', str(obj)], check=True)
    relocations = subprocess.check_output([READOBJ, '--relocations', str(obj)], text=True)
    if re.search(r'\.rela?\.text\b', relocations):
        raise RuntimeError('owned diagnostic has unresolved text relocations: ' + relocations)
    subprocess.run([OBJCOPY, '-O', 'binary', '--only-section=.text', str(obj), str(output)], check=True)
