#!/bin/sh
# Run natively on Linux against gen5w, QEMU and MICOM.
# The Mac-only Docker build invokes this same script in its Linux test stage.
set -eu

if [ "$(uname -s)" != Linux ]; then
    echo "smoke.sh runs on Linux; use supervisor/linux/docker.sh on macOS." >&2
    exit 2
fi
for tool in gen5w qemu-system-aarch64 qemu-img qemu-io python3 debugfs; do
    command -v "$tool" >/dev/null 2>&1 || {
        echo "Required smoke-test tool not found on PATH: $tool" >&2
        exit 1
    }
done

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
root=$(mktemp -d "${TMPDIR:-/tmp}/gen5w-smoke.XXXXXXXX")
home="$root/home"
work="$root/work"
mkdir -p "$home" "$work"
export GEN5W_HOME="$home"

cleanup() {
    if [ -d "$home/vms" ]; then
        gen5w stop alpha >/dev/null 2>&1 || true
        gen5w stop beta >/dev/null 2>&1 || true
    fi
    rm -rf "$root"
}
trap cleanup EXIT HUP INT TERM

assert_json() {
    python3 -c '
import json, sys
value = json.load(sys.stdin)
try:
    assert eval(sys.argv[1], {"value": value})
except Exception as exc:
    raise AssertionError(f"{sys.argv[1]} failed for {value!r}") from exc
' "$1"
}

uname -m
qemu-system-aarch64 -machine help | grep 'gen5w-tcc803x-v1'
gen5w image build -h >/dev/null
gen5w snapshot restore -h >/dev/null
gen5w snapshot restore -h --json | assert_json '"usage" in value'
if gen5w create missing --json >"$work/expected-error.json"; then exit 1; fi
assert_json '"error" in value' <"$work/expected-error.json"

truncate -s 128K "$work/rom.bin"
qemu-img create -f qcow2 "$work/card.qcow2" 30G
qemu-io -f qcow2 -c 'write -P 0x5a 0 512' "$work/card.qcow2"
vnc=false
if qemu-system-aarch64 -help | grep -q '^-vnc '; then vnc=true; fi
# Omitted rom exercises the exported default beside qemu-system-aarch64.
printf 'cpus: 1\ndebugger: true\nstart_paused: true\nvnc: %s\n' \
    "$vnc" >"$work/vm.yaml"
gen5w image import card "$work/card.qcow2" --json | assert_json 'value["id"] == "card"'
gen5w image import external "$work/card.qcow2" --reference --json >"$work/external.json"
assert_json "value[\"source\"] == \"$work/card.qcow2\"" <"$work/external.json"
gen5w create alpha --config "$work/vm.yaml" --image card --json | assert_json 'value["status"] == "stopped"'
gen5w start alpha --json >"$work/start.json" || {
    gen5w logs alpha --stream host >&2
    cat "$work/start.json"
    exit 1
}
assert_json 'value["status"] == "paused" and "gdb" in value["endpoints"]' <"$work/start.json"
gen5w run beta --config "$work/vm.yaml" --image card --json | assert_json 'value["status"] == "paused"'
gen5w ls --json | assert_json '[(v["id"], v["status"]) for v in value] == [("alpha", "paused"), ("beta", "paused")]'
gen5w registers alpha --json | assert_json '"PC" in value["text"] or "R15" in value["text"]'
gen5w console alpha --send '' --json | assert_json 'value["text"] == ""'
gen5w screenshot alpha "$work/shot.ppm" --json >"$work/screenshot.json"
assert_json "value[\"path\"] == \"$work/shot.ppm\"" <"$work/screenshot.json"
test -s "$work/shot.ppm"
gen5w resume alpha --json | assert_json 'value["status"] == "running"'
gen5w touch alpha 0.5 0.5 --phase down --json | assert_json 'value["id"] == "alpha"'
gen5w touch alpha 0.5 0.5 --phase up --json | assert_json 'value["id"] == "alpha"'
mkdir "$work/usb"
printf 'test' >"$work/usb/file.txt"
gen5w usb attach alpha "$work/usb" --folder --json | assert_json 'value["id"] == "alpha"'
gen5w pause alpha --json | assert_json 'value["status"] == "paused"'
gen5w usb eject alpha --json | assert_json 'value["id"] == "alpha"'
gen5w registers alpha --json >"$work/registers-before-save.json"
gen5w snapshot save alpha sample --json | assert_json 'value["name"] == "sample"'
gen5w snapshot ls alpha --json | assert_json 'any(s["name"] == "sample" and s["compatibility"] == "compatible" for s in value)'
gen5w snapshot restore alpha sample --json | assert_json 'value["name"] == "sample"'
gen5w logs alpha --stream uart0 --json | assert_json '"text" in value'
gen5w stop alpha --json | assert_json 'value["status"] == "stopped"'
gen5w snapshot check alpha --json | assert_json 'value["save_restore_allowed"] and not value["blockers"]'
gen5w snapshot ls alpha --json | assert_json 'any(s["name"] == "sample" and s["compatibility"] == "compatible" for s in value)'
qemu-io -r -f qcow2 -c 'read -P 0x5a 33030144 512' "$home/vms/alpha/emmc.qcow2"
qemu-io -r -f qcow2 -c 'read -P 0x00 33030144 512' "$home/images/card/emmc"
gen5w stop beta --json | assert_json 'value["status"] == "stopped"'
# Restore in a fresh QEMU process: this must not boot ROM/Linux/Android again.
gen5w start alpha --snapshot sample --json | assert_json 'value["status"] == "paused"'
gen5w registers alpha --json >"$work/registers-after-cold-restore.json"
cmp "$work/registers-before-save.json" "$work/registers-after-cold-restore.json"
gen5w snapshot ls alpha --json | assert_json 'any(s["name"] == "sample" and s["compatibility"] == "compatible" for s in value)'
gen5w snapshot rm alpha sample --json | assert_json 'value["name"] == "sample"'
gen5w stop alpha --json | assert_json 'value["status"] == "stopped"'
if gen5w image rm card --json >"$work/expected-error.json"; then exit 1; fi
assert_json '"in use" in value["error"]' <"$work/expected-error.json"
gen5w rm alpha --json | assert_json 'value["id"] == "alpha"'
gen5w rm beta --json | assert_json 'value["id"] == "beta"'
gen5w image rm card --json | assert_json 'value["id"] == "card"'
gen5w image rm external --json | assert_json 'value["id"] == "external"'
test -f "$work/card.qcow2"

python3 "$script_dir/smoke_firmware.py"
# VM start and ordinary control must not depend on Python. Keep QEMU, MICOM,
# and shell tools available while hiding every Python interpreter.
python_free="$root/python-free"
mkdir -p "$python_free"
for tool in gen5w qemu-system-aarch64 qemu-img qemu-io gen5w-micom debugfs e2fsck mke2fs; do
    path=$(command -v "$tool" 2>/dev/null || true)
    if [ -n "$path" ]; then ln -s "$path" "$python_free/$tool"; fi
done
truncate -s 128K "$work/rom.bin"
printf 'rom: %s\ncpus: 1\nstart_paused: true\n' "$work/rom.bin" >"$work/no-python.yaml"
gen5w image import no-python "$work/card.qcow2" --json >/dev/null
gen5w create no-python --config "$work/no-python.yaml" --image no-python --json >/dev/null
PATH="$python_free" gen5w start no-python --json >"$work/no-python-start.json"
assert_json 'value["status"] == "paused"' <"$work/no-python-start.json"
PATH="$python_free" gen5w registers no-python --json | assert_json '"PC" in value["text"] or "R15" in value["text"]'
PATH="$python_free" gen5w stop no-python --json | assert_json 'value["status"] == "stopped"'
gen5w rm no-python --json >/dev/null
gen5w image rm no-python --json >/dev/null

printf '%s\n' 'Linux supervisor smoke test passed.'
