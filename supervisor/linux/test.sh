#!/bin/sh
# Run the standard Linux test suite against a native build.
set -eu

if [ "$(uname -s)" != Linux ]; then
    echo "test.sh runs on Linux; use supervisor/linux/docker.sh on macOS." >&2
    exit 2
fi

repo=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
swift test --package-path "$repo/supervisor"
cargo test --locked --release --manifest-path "$repo/runtime/micom/Cargo.toml"
(
    cd "$repo"
    python3 -m unittest discover -s tests -p 'test_*.py'
)
"$repo/supervisor/linux/smoke.sh"
camera_test=$(mktemp -d)
trap 'rm -r "$camera_test"' EXIT
python3 "$repo/tests/qemu/test_camera.py" "$(command -v qemu-system-aarch64)" "$camera_test/result"
python3 "$repo/tests/qemu/test_shared_supervisor.py" "$(command -v gen5w)" "$(dirname "$(command -v qemu-system-aarch64)")"
