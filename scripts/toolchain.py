"""Locate toolchain executables without assuming an installation prefix."""
from functools import lru_cache
import os
from pathlib import Path
import shutil
import subprocess
import sys


@lru_cache(maxsize=None)
def llvm_tool(name):
    """Find an LLVM executable, honoring GEN5W_LLVM_<TOOL> and GEN5W_LLVM_BIN."""
    variable = 'GEN5W_' + name.upper().replace('-', '_')
    if override := os.environ.get(variable):
        if tool := shutil.which(override):
            return tool
        raise RuntimeError(f'{variable} does not name an executable: {override}')

    if llvm_bin := os.environ.get('GEN5W_LLVM_BIN'):
        candidate = Path(llvm_bin) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        raise RuntimeError(f'{name} is not executable in GEN5W_LLVM_BIN: {llvm_bin}')

    if tool := shutil.which(name):
        return tool

    if sys.platform == 'darwin':
        try:
            tool = subprocess.check_output(
                ['xcrun', '--find', name], text=True,
                stderr=subprocess.DEVNULL).strip()
            if tool:
                return tool
        except (OSError, subprocess.CalledProcessError):
            pass

        # LLVM is keg-only in Homebrew, so its tools are commonly absent from PATH.
        try:
            prefix = subprocess.check_output(
                ['brew', '--prefix', 'llvm'], text=True,
                stderr=subprocess.DEVNULL).strip()
            candidate = Path(prefix) / 'bin' / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        except (OSError, subprocess.CalledProcessError):
            pass

    raise RuntimeError(
        f'{name} not found; add it to PATH or set {variable} to its executable path')


@lru_cache(maxsize=None)
def rust_tool(name):
    """Find a Rust executable, preferring rustup over package-manager builds."""
    variable = 'GEN5W_' + name.upper().replace('-', '_')
    if override := os.environ.get(variable):
        if tool := shutil.which(override):
            return tool
        raise RuntimeError(f'{variable} does not name an executable: {override}')

    if rust_bin := os.environ.get('GEN5W_RUST_BIN'):
        candidate = Path(rust_bin) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        raise RuntimeError(f'{name} is not executable in GEN5W_RUST_BIN: {rust_bin}')

    # A rustup proxy honors rust-toolchain.toml and its target list. In
    # particular, do not accidentally select Homebrew's cargo merely because
    # ~/.cargo/bin is absent from PATH.
    cargo_home = Path(os.environ.get('CARGO_HOME', Path.home() / '.cargo'))
    candidate = cargo_home / 'bin' / name
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)

    if tool := shutil.which(name):
        return tool

    raise RuntimeError(
        f'{name} not found; install Rust or set {variable} to its executable path')
