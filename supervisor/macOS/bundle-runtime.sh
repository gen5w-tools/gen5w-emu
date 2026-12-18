#!/bin/bash
# Bundle a Gen5W QEMU build and its non-system dylibs into a .app bundle.
#
# Usage: bundle-runtime.sh <QEMU build directory> <Gen5W Emulator.app bundle>
#
# The build directory must contain qemu-system-aarch64, qemu-img and qemu-io
# produced by scripts/runtime/build.py. The parent directory may contain
# build-manifest.json and source/pc-bios/keymaps; both are copied when present.
# Homebrew dependencies are rewritten to @rpath so the app does not depend on
# the machine that built QEMU.
set -euo pipefail

runtime="${1:?usage: bundle-runtime.sh <qemu build dir> <app bundle>}"
app="${2:?usage: bundle-runtime.sh <qemu build dir> <app bundle>}"
if [[ "$runtime" != /* ]]; then runtime="$PWD/$runtime"; fi
if [[ "$app" != /* ]]; then app="$PWD/$app"; fi
if [[ ! -d "$app/Contents" ]]; then
    echo "Not an application bundle: $app" >&2
    exit 1
fi

helpers="$app/Contents/Helpers"
libraries="$helpers/lib"
resources="$app/Contents/Resources"
mkdir -p "$helpers" "$libraries" "$resources"

for tool in qemu-system-aarch64 qemu-img qemu-io; do
    if [[ ! -x "$runtime/$tool" ]]; then
        echo "Missing QEMU executable: $runtime/$tool" >&2
        exit 1
    fi
    cp "$runtime/$tool" "$helpers/$tool"
done
if [[ ! -f "$runtime/bootrom_r5.bin" ]] || [[ "$(stat -L -f %z "$runtime/bootrom_r5.bin")" != 131072 ]]; then
    echo "Missing or invalid 128 KiB R5 boot stub: $runtime/bootrom_r5.bin" >&2
    exit 1
fi
cp "$runtime/bootrom_r5.bin" "$helpers/bootrom_r5.bin"
mkdir -p "$resources/BootstubNotices"
bootstub_root="$(cd "$(dirname "$0")/../.." && pwd)/runtime/bootstub"
cp "$bootstub_root/COPYING" "$resources/BootstubNotices/COPYING"
# gen5w-micom is already placed by build-app.sh before this script runs.

manifest=""
if [[ -f "$runtime/build-manifest.json" ]]; then
    manifest="$runtime/build-manifest.json"
elif [[ -f "$runtime/../build-manifest.json" ]]; then
    manifest="$runtime/../build-manifest.json"
fi
if [[ -n "$manifest" ]]; then
    cp "$manifest" "$resources/build-manifest.json"
fi
for notice in LICENSE COPYING COPYING.LIB; do
    if [[ -f "$runtime/../source/$notice" ]]; then
        mkdir -p "$resources/QEMUNotices"
        cp "$runtime/../source/$notice" "$resources/QEMUNotices/"
    fi
done

# Prefer the source keymaps: a build configured with --disable-install-blobs
# leaves build/pc-bios/keymaps empty while source/pc-bios/keymaps has the data.
keymaps=""
for candidate in "$runtime/../source/pc-bios/keymaps" "$runtime/pc-bios/keymaps"; do
    if [[ -d "$candidate" ]] && [[ -n "$(ls -A "$candidate" 2>/dev/null)" ]]; then
        keymaps="$candidate"
        break
    fi
done
if [[ -z "$keymaps" ]]; then
    echo "QEMU keymaps not found next to $runtime (expected a non-empty pc-bios/keymaps)." >&2
    exit 1
fi
# QEMU relocates its compiled-in /usr/local/share/qemu datadir relative to the
# executable, so <Helpers>/../share/qemu must hold the keymaps. Copy contents
# so repeated builds do not nest keymaps/keymaps.
mkdir -p "$app/Contents/share/qemu/keymaps"
cp -R "$keymaps/" "$app/Contents/share/qemu/keymaps/"

# Collect every non-system dylib reachable from the bundled executables.
# macOS still ships bash 3.2, so track copied names as |name| tokens instead of
# an associative array.
copied=""
queue=()
for executable in "$helpers"/* "$app/Contents/MacOS/Gen5WDesktop"; do
    if [[ -f "$executable" && -x "$executable" ]]; then queue+=("$executable"); fi
done

is_system() {
    case "$1" in
        /usr/lib/*|/System/Library/*|@executable_path/*|@loader_path/*|@rpath/*) return 0 ;;
        *) return 1 ;;
    esac
}

while ((${#queue[@]})); do
    binary="${queue[0]}"
    queue=("${queue[@]:1}")
    while IFS= read -r line; do
        # otool prints: <tab>/path/libfoo.dylib (compatibility version ...)
        dependency="$(printf '%s' "$line" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+\(.*$//')"
        [[ "$dependency" == *.dylib ]] || continue
        if is_system "$dependency"; then continue; fi
        [[ -f "$dependency" ]] || { echo "Unresolved dylib: $dependency" >&2; exit 1; }
        name="${dependency##*/}"
        if [[ "$copied" != *"|$name|"* ]]; then
            cp "$dependency" "$libraries/$name"
            copied="$copied|$name|"
            queue+=("$libraries/$name")
        fi
    done < <(otool -L "$binary" | tail -n +2)
done

# Rewrite references to @rpath. Each binary gets two rpaths: its own lib/
# directory (for executables in Helpers) and the directory itself (for dylibs
# inside lib/). @loader_path cannot be used directly because inside a dylib it
# resolves to lib/, producing lib/lib/<name>.
rewrite() {
    local binary="$1"
    local id
    id="$(otool -D "$binary" 2>/dev/null | tail -n +2 | head -n 1 | sed -E 's/^[[:space:]]+//')"
    while IFS= read -r line; do
        local dependency name
        dependency="$(printf '%s' "$line" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+\(.*$//')"
        [[ "$dependency" == *.dylib ]] || continue
        if is_system "$dependency"; then continue; fi
        name="${dependency##*/}"
        if [[ -f "$libraries/$name" ]]; then
            install_name_tool -change "$dependency" "@rpath/$name" "$binary"
        fi
    done < <(otool -L "$binary" | tail -n +2)
    if [[ "$binary" == "$libraries/"* ]]; then
        if [[ -n "$id" && "$id" != @rpath/* ]]; then
            install_name_tool -id "@rpath/${binary##*/}" "$binary"
        fi
        # A dylib in Helpers/lib finds its siblings in the same directory.
        install_name_tool -add_rpath "@loader_path" "$binary" 2>/dev/null || true
    elif [[ "$binary" == "$app/Contents/MacOS/"* ]]; then
        # The main app executable finds dylibs in Helpers/lib.
        install_name_tool -add_rpath "@loader_path/../Helpers/lib" "$binary" 2>/dev/null || true
    else
        # An executable in Helpers finds dylibs in Helpers/lib.
        install_name_tool -add_rpath "@loader_path/lib" "$binary" 2>/dev/null || true
    fi
}

for executable in "$helpers"/* "$app/Contents/MacOS/Gen5WDesktop"; do
    if [[ -f "$executable" && -x "$executable" ]]; then rewrite "$executable"; fi
done
for library in "$libraries"/*.dylib; do
    [[ -e "$library" ]] || continue
    rewrite "$library"
done

# Every helper must load only bundled or system dylibs after rewriting.
for executable in "$helpers"/* "$app/Contents/MacOS/Gen5WDesktop" "$libraries"/*.dylib; do
    [[ -f "$executable" ]] || continue
    while IFS= read -r line; do
        dependency="$(printf '%s' "$line" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+\(.*$//')"
        [[ "$dependency" == *.dylib ]] || continue
        if ! is_system "$dependency"; then
            echo "Unbundled dylib reference in ${executable##*/}: $dependency" >&2
            exit 1
        fi
    done < <(otool -L "$executable" | tail -n +2)
done

# install_name_tool invalidates previous signatures. Re-sign every helper and
# dylib ad-hoc before build-app.sh signs the outer bundle.
for library in "$libraries"/*.dylib; do
    [[ -e "$library" ]] || continue
    codesign --force --sign - "$library"
done
for executable in "$helpers"/*; do
    if [[ -f "$executable" && -x "$executable" ]]; then
        if [[ "$executable" == "$helpers/qemu-system-aarch64" ]]; then
            codesign --force --sign - --entitlements "$(dirname "$0")/qemu.entitlements.plist" "$executable"
        else
            codesign --force --sign - "$executable"
        fi
    fi
done
# The raw ROM is nested code from codesign's perspective even though it is data
# to the supervisor. Sign it explicitly without making it executable.
codesign --force --sign - "$helpers/bootrom_r5.bin"

count=0
for library in "$libraries"/*.dylib; do
    [[ -e "$library" ]] || continue
    count=$((count + 1))
done
printf 'Bundled %d dylibs into %s\n' "$count" "$app"
