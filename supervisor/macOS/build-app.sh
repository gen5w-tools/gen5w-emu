#!/bin/bash
set -euo pipefail

package="$(cd "$(dirname "$0")/.." && pwd)"
destination="${1:-$package/.build/Gen5W Emulator.app}"
runtime="${2:-${GEN5W_QEMU_DIR:-}}"
if [[ "$destination" != /* ]]; then destination="$PWD/$destination"; fi
if [[ "$destination" != *.app ]]; then
    echo "Choose a macOS .app path." >&2
    exit 1
fi
if [[ -z "$runtime" ]]; then
    echo "Choose a QEMU build directory containing qemu-system-aarch64, qemu-img and qemu-io." >&2
    echo "Usage: $0 [app destination] <QEMU build directory>" >&2
    echo "Or set GEN5W_QEMU_DIR to that build directory." >&2
    exit 1
fi
if [[ "$runtime" != /* ]]; then runtime="$PWD/$runtime"; fi
for tool in qemu-system-aarch64 qemu-img qemu-io; do
    if [[ ! -x "$runtime/$tool" ]]; then
        echo "Missing QEMU executable: $runtime/$tool" >&2
        echo "Build it with scripts/runtime/prepare.py and scripts/runtime/build.py first." >&2
        exit 1
    fi
done
if [[ ! -f "$runtime/bootrom_r5.bin" ]] || [[ "$(stat -L -f %z "$runtime/bootrom_r5.bin")" != 131072 ]]; then
    echo "Missing or invalid 128 KiB R5 boot stub: $runtime/bootrom_r5.bin" >&2
    echo "Build it with runtime/bootstub/build.py or rebuild QEMU with scripts/runtime/build.py." >&2
    exit 1
fi

# Homebrew is used on the build machine to source the relocatable formatter.
e2fsprogs="${GEN5W_E2FSPROGS_DIR:-}"
if [[ -z "$e2fsprogs" ]] && command -v brew >/dev/null 2>&1; then
    e2fsprogs="$(brew --prefix e2fsprogs 2>/dev/null || true)"
fi
if [[ ! -x "$e2fsprogs/sbin/mke2fs" ]]; then
    echo "Build dependency missing: install e2fsprogs with Homebrew or set GEN5W_E2FSPROGS_DIR." >&2
    exit 1
fi

micom="$package/../runtime/micom"
micom_target="$package/.build/micom"
repo_root="$(cd "$package/.." && pwd)"
# Never embed the builder's $HOME (username) or checkout location in binaries.
# RUSTFLAGS/Swift prefix maps rewrite them to generic placeholders at compile
# time, so every future build is path-clean by default.
path_map_home="$HOME"
RUSTFLAGS="${RUSTFLAGS:-} --remap-path-prefix=$path_map_home=~ --remap-path-prefix=$repo_root=/gen5w-emu"
export RUSTFLAGS
cargo build --locked --release --manifest-path "$micom/Cargo.toml" --target-dir "$micom_target"
swift build --package-path "$package" -c release \
    -debug-info-format none \
    -Xswiftc -file-prefix-map -Xswiftc "$path_map_home=~" \
    -Xswiftc -file-prefix-map -Xswiftc "$repo_root=/gen5w-emu" \
    -Xswiftc -debug-prefix-map -Xswiftc "$path_map_home=~" \
    -Xswiftc -debug-prefix-map -Xswiftc "$repo_root=/gen5w-emu" \
    -Xswiftc -file-compilation-dir -Xswiftc /gen5w-emu \
    -Xcc "-ffile-prefix-map=$path_map_home=~" \
    -Xcc "-ffile-prefix-map=$repo_root=/gen5w-emu" \
    -Xcc "-fdebug-prefix-map=$path_map_home=~" \
    -Xcc "-fdebug-prefix-map=$repo_root=/gen5w-emu"
bin="$(swift build --package-path "$package" -c release --show-bin-path)"
# The prebuilt Ghostty static archive carries debug info; linking it leaves
# N_OSO stabs (libghostty.a(member.o) with our build path) in the executable.
# Strip them so the shipped binary embeds no builder paths.
strip -S "$bin/Gen5WDesktop"
mkdir -p "$(dirname "$destination")"
stage="$(mktemp -d "$(dirname "$destination")/.gen5w-app.XXXXXXXX")"
trap 'rm -r "$stage"' EXIT
bundle="$stage/Gen5W Emulator.app"
mkdir -p "$bundle/Contents/MacOS" "$bundle/Contents/Resources" "$bundle/Contents/Helpers"
cp "$micom_target/release/gen5w-micom" "$bundle/Contents/Helpers/"
codesign --force --sign - "$bundle/Contents/Helpers/gen5w-micom"
if command -v brew >/dev/null 2>&1; then
    for formula in usbredir libusb; do
        prefix="$(brew --prefix "$formula" 2>/dev/null || true)"
        if [[ -n "$prefix" && -d "$prefix" ]]; then
            mkdir -p "$bundle/Contents/Resources/$formula"
            for notice in COPYING COPYING.LIB LICENSE README README.md AUTHORS; do
                if [[ -f "$prefix/$notice" ]]; then cp "$prefix/$notice" "$bundle/Contents/Resources/$formula/"; fi
            done
        fi
    done
fi
mkdir -p "$bundle/Contents/Resources/MicomNotices"
cp "$micom"/LICENSE-Icicle-* "$micom/spec/LICENSE-Ghidra" "$bundle/Contents/Resources/MicomNotices/"
cp "$package/macOS/Info.plist" "$bundle/Contents/Info.plist"
cp "$bin/Gen5WDesktop" "$bundle/Contents/MacOS/Gen5WDesktop"
cp "$bin/gen5w" "$bundle/Contents/Helpers/gen5w"
cp "$bin/gen5w-usbhelper" "$bundle/Contents/Helpers/gen5w-usbhelper"
mkdir -p "$bundle/Contents/Resources/SwiftNotices"
for dependency in swift-crypto swift-asn1; do
    cp "$package/.build/checkouts/$dependency/LICENSE.txt" "$bundle/Contents/Resources/SwiftNotices/$dependency.txt"
done
for resource in "$bin"/*_GhosttyTerminal.bundle; do
    if [[ -d "$resource" ]]; then cp -R "$resource" "$bundle/Contents/Resources/"; fi
done
cp "$e2fsprogs/sbin/mke2fs" "$bundle/Contents/Helpers/"
cp "$package/macOS/mke2fs.conf" "$bundle/Contents/Resources/"
mkdir -p "$bundle/Contents/Resources/e2fsprogs"
for notice in NOTICE README COPYING; do
    if [[ -f "$e2fsprogs/$notice" ]]; then cp "$e2fsprogs/$notice" "$bundle/Contents/Resources/e2fsprogs/"; fi
done
# QEMU and its Homebrew dylibs ship inside the app so runtime and supervisor
# are one versioned artifact; no Application Support/Runtime symlink needed.
"$package/macOS/bundle-runtime.sh" "$runtime" "$bundle"
# Fail closed if any shipped Mach-O binary or manifest still embeds the
# builder's home directory or checkout path.
leak_pattern="$path_map_home|$repo_root"
if grep -r -F -q -e "$path_map_home" -e "$repo_root" "$bundle/Contents/Helpers" "$bundle/Contents/MacOS" 2>/dev/null; then
    echo "Build leaks builder paths matching: $leak_pattern" >&2
    echo "Leaking files:" >&2
    grep -r -F -l -e "$path_map_home" -e "$repo_root" "$bundle/Contents/Helpers" "$bundle/Contents/MacOS" 2>/dev/null | while IFS= read -r f; do
        echo "--- $f" >&2
        grep -a -F -o -e "$path_map_home[^\"' ]*" -e "$repo_root[^\"' ]*" "$f" 2>/dev/null | sort -u | head -5 >&2 || true
    done
    exit 1
fi
if grep -F -q -e "$path_map_home" -e "$repo_root" "$bundle/Contents/Resources/build-manifest.json" 2>/dev/null; then
    echo "Build manifest leaks builder paths." >&2
    exit 1
fi
# Exercise the relocated formatter before shipping it.
env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin MKE2FS_CONFIG="$bundle/Contents/Resources/mke2fs.conf" \
    "$bundle/Contents/Helpers/mke2fs" -q -F -t ext4 -b 4096 -m 0 \
    -O none,has_journal,extent,filetype,dir_index,sparse_super,large_file,extra_isize \
    -E root_owner=0:0 "$stage/ext4-check.img" 16384
sign_identity="${GEN5W_SIGN_IDENTITY:--}"
sign_args=(--force --sign "$sign_identity")
if [[ -n "${GEN5W_PROVISIONING_PROFILE:-}" ]]; then
    if [[ ! -f "$GEN5W_PROVISIONING_PROFILE" ]]; then
        echo "Missing provisioning profile: $GEN5W_PROVISIONING_PROFILE" >&2
        exit 1
    fi
    if [[ "$sign_identity" == "-" ]]; then
        echo "GEN5W_PROVISIONING_PROFILE needs a real GEN5W_SIGN_IDENTITY." >&2
        exit 1
    fi
    cp "$GEN5W_PROVISIONING_PROFILE" "$bundle/Contents/embedded.provisionprofile"
    # AMFI only honours the restricted accessory-access entitlement when
    # the signed entitlements carry the profile's application/team
    # identifiers (plus get-task-allow for development signing); derive
    # them from the profile so they cannot drift. Resigning a
    # downloaded release instead: see resign-developer.sh.
    plistbuddy=/usr/libexec/PlistBuddy
    profile_plist="$stage/profile.plist"
    security cms -D -i "$GEN5W_PROVISIONING_PROFILE" -o "$profile_plist" 2>/dev/null \
        || { echo "Could not decode provisioning profile: $GEN5W_PROVISIONING_PROFILE" >&2; exit 1; }
    bundle_id="$($plistbuddy -c 'Print :CFBundleIdentifier' "$bundle/Contents/Info.plist")"
    profile_app_id="$($plistbuddy -c 'Print :Entitlements:com.apple.application-identifier' "$profile_plist" 2>/dev/null || true)"
    profile_team="$($plistbuddy -c 'Print :Entitlements:com.apple.developer.team-identifier' "$profile_plist" 2>/dev/null || true)"
    accessory_value="$($plistbuddy -c 'Print :Entitlements:com.apple.developer.accessory-access.usb' "$profile_plist" 2>/dev/null || true)"
    if [[ -z "$profile_team" || "$accessory_value" != "true" ]]; then
        echo "Provisioning profile does not authorize com.apple.developer.accessory-access.usb; its App ID needs the 'Claim USB Accessory' capability." >&2
        exit 1
    fi
    case "$profile_app_id" in
        "$profile_team.$bundle_id"|"$profile_team".*) ;;
        *) echo "Provisioning profile is for '$profile_app_id', not this app's '$profile_team.$bundle_id'." >&2; exit 1 ;;
    esac
    entitlements_plist="$stage/entitlements.plist"
    cat > "$entitlements_plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
</dict>
</plist>
PLIST
    set_entitlement() {
        $plistbuddy -c "Delete :$1" "$entitlements_plist" 2>/dev/null || true
        $plistbuddy -c "Add :$1 $2 $3" "$entitlements_plist"
    }
    set_entitlement "com.apple.developer.accessory-access.usb" bool true
    set_entitlement "com.apple.application-identifier" string "$profile_team.$bundle_id"
    set_entitlement "com.apple.developer.team-identifier" string "$profile_team"
    timestamp_args=(--timestamp=none)
    case "$sign_identity" in
        "Developer ID"*)
            timestamp_args=(--timestamp)
            ;;
        *)
            set_entitlement "com.apple.security.get-task-allow" bool true
            ;;
    esac
    sign_args+=("${timestamp_args[@]}" --entitlements "$entitlements_plist")
    # bundle-runtime.sh ad-hoc signed the nested code; a profile-backed
    # signature must seal helpers/dylibs with the same identity.
    main_executable="$($plistbuddy -c 'Print :CFBundleExecutable' "$bundle/Contents/Info.plist")"
    main_path="$bundle/Contents/MacOS/$main_executable"
    find "$bundle" -type f -print0 | while IFS= read -r -d '' file; do
        [[ "$file" == "$main_path" ]] && continue
        case "$file" in */_CodeSignature/*) continue ;; esac
        file "$file" 2>/dev/null | grep -q 'Mach-O' || continue
        chmod u+w "$file" 2>/dev/null || true
        nested_args=(--force --sign "$sign_identity" "${timestamp_args[@]}")
        if [[ "$file" == "$bundle/Contents/Helpers/qemu-system-aarch64" ]]; then
            nested_args+=(--preserve-metadata=entitlements)
        fi
        codesign "${nested_args[@]}" "$file" >/dev/null 2>&1 \
            || { echo "Failed to sign nested code: $file" >&2; exit 1; }
    done
fi
codesign "${sign_args[@]}" "$bundle"
codesign --verify --strict "$bundle"
if [[ -e "$destination" || -L "$destination" ]]; then
    identifier="$(/usr/libexec/PlistBuddy -c 'Print CFBundleIdentifier' "$destination/Contents/Info.plist" 2>/dev/null || true)"
    if [[ -L "$destination" || "$identifier" != org.gen5w.emulator ]]; then
        echo "Refusing to overwrite an unrelated application." >&2
        exit 1
    fi
    mv "$destination" "$stage/Previous.app"
fi
if ! mv "$bundle" "$destination"; then
    if [[ -e "$stage/Previous.app" ]]; then mv "$stage/Previous.app" "$destination"; fi
    exit 1
fi
printf '%s\n' "$destination"
