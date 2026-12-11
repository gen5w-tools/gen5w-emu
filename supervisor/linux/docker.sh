#!/bin/sh
# Build and test the native Linux stack from macOS, then export bin/, lib/ and share/.
# Docker is a build tool here, never a way to run the emulator.
set -eu

if [ "$(uname -s)" != Darwin ]; then
    echo "docker.sh is only for macOS. Build and test natively on Linux." >&2
    exit 2
fi

architecture=${1:-$(uname -m)}
case "$architecture" in
    arm64|aarch64) architecture=arm64 ;;
    amd64|x86_64) architecture=amd64 ;;
    *)
        echo "usage: supervisor/linux/docker.sh [arm64|amd64] [output-directory]" >&2
        exit 2
        ;;
esac

repo=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
output=${2:-"$repo/.build/linux-$architecture"}
case "$output" in
    /*) ;;
    *) output="$PWD/$output" ;;
esac

command -v docker >/dev/null 2>&1 || {
    echo "Docker is required only for this macOS Linux build/test tool." >&2
    exit 1
}
docker info >/dev/null 2>&1 || {
    echo "Docker is not running. Start Docker Desktop and retry." >&2
    exit 1
}
mkdir -p "$output"

docker build \
    --platform "linux/$architecture" \
    --file "$repo/supervisor/linux/Dockerfile" \
    --target export \
    --build-arg "BUILD_JOBS=${BUILD_JOBS:-6}" \
    --build-arg "QEMU_VNC=${QEMU_VNC:-on}" \
    --output "type=local,dest=$output" \
    "$repo"

printf 'Linux %s build and tests passed. Native artifacts: %s\n' "$architecture" "$output"
printf 'Run them on Linux with PATH=%s/bin:$PATH\n' "$output"
