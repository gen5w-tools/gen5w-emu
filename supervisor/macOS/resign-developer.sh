#!/bin/bash
# Re-sign an already-built Gen5W Emulator.app with the user's own Apple
# Developer identity so macOS 27 USB accessory passthrough
# (com.apple.developer.accessory-access.usb) is authorized by AMFI.
#
# The public releases are ad-hoc signed; this script is the optional,
# local step for users with a paid Apple Developer membership. It needs
# nothing beyond Xcode (which such users have anyway): no Fastlane, no
# Ruby, no Python, no Homebrew, and no App Store Connect API key.
#
# How it gets a provisioning profile without any portal clicks: it
# generates a throwaway one-file Xcode project whose only job is to
# declare the accessory-access entitlement, then builds it once with
# `xcodebuild -allowProvisioningUpdates`. Xcode's automatic signing --
# authenticated by the Apple ID already signed into Xcode (Settings >
# Accounts, a one-time setup) -- creates the "Claim USB Accessory"
# capability App ID, downloads/creates the Apple Development
# certificate, registers this Mac, and writes a managed Mac Team
# Provisioning Profile containing the entitlement. The script then
# discards the stub app and uses that profile + identity to re-sign
# the real app with codesign. Re-running the script is also how the
# profile/certificate get renewed each year.
#
# Usage:
#   resign-developer.sh [options] <Gen5W Emulator.app>
#
# Options:
#   --in-place            Re-sign the given .app itself instead of
#                         writing a " (Developer Signed)" copy beside it.
#   --output PATH         Write the resigned copy to PATH (.app).
#   --team TEAM_ID        10-character Apple Developer team ID.
#                         Default: $GEN5W_TEAM_ID, else the sole team
#                         signed into Xcode.
#   --bundle-id ID        Bundle identifier to sign for. Default: the
#                         app's current CFBundleIdentifier
#                         (org.gen5w.emulator).
#   --profile FILE        Use an existing provisioning profile instead
#                         of Xcode automatic signing. The identity in
#                         the keychain must match the profile's
#                         certificate. Use this if you already manage
#                         profiles yourself (portal, ASC API, match).
#   --identity IDENTITY   Signing identity (name or SHA-1 hash).
#                         Default: the identity whose certificate is
#                         in the provisioning profile.
#   --open                Open the resigned app when done.
#   -h, --help            Show this help.
#
# Only the main app carries the accessory-access entitlement (and the
# embedded profile); nested helpers/dylibs are re-signed inside-out
# with the same identity but no entitlements.
set -euo pipefail

PLISTBUDDY=/usr/libexec/PlistBuddy
ACCESSORY_KEY="com.apple.developer.accessory-access.usb"

die() {
    echo "error: $*" >&2
    exit 1
}

usage() {
    sed -n '/^# Usage:/,/^set -euo/p' "$0" | sed 's/^# \{0,1\}//; /^set -euo/d'
}

in_place=0
open_app=0
output=""
team_id="${GEN5W_TEAM_ID:-}"
bundle_id=""
profile_file=""
identity=""

while (($#)); do
    case "$1" in
        --in-place)
            in_place=1
            shift
            ;;
        --output)
            (($# >= 2)) || die "--output needs a path"
            output="$2"
            shift 2
            ;;
        --team)
            (($# >= 2)) || die "--team needs a team ID"
            team_id="$2"
            shift 2
            ;;
        --bundle-id)
            (($# >= 2)) || die "--bundle-id needs a bundle identifier"
            bundle_id="$2"
            shift 2
            ;;
        --profile)
            (($# >= 2)) || die "--profile needs a .provisionprofile path"
            profile_file="$2"
            shift 2
            ;;
        --identity)
            (($# >= 2)) || die "--identity needs an identity name or hash"
            identity="$2"
            shift 2
            ;;
        --open)
            open_app=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        -*)
            die "Unknown option: $1 (see --help)"
            ;;
        *)
            break
            ;;
    esac
done

(($# == 1)) || { usage >&2; die "Expected exactly one .app path"; }
source_app="$1"
[[ "$source_app" != /* ]] && source_app="$PWD/$source_app"
[[ -d "$source_app/Contents" ]] || die "Not an application bundle: $source_app"
[[ "$source_app" == *.app ]] || die "Choose a macOS .app path: $source_app"
info_plist="$source_app/Contents/Info.plist"
[[ -f "$info_plist" ]] || die "Missing Info.plist in $source_app"

if [[ -z "$bundle_id" ]]; then
    bundle_id="$($PLISTBUDDY -c 'Print :CFBundleIdentifier' "$info_plist")"
fi
[[ "$bundle_id" =~ ^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$ ]] \
    || die "Invalid bundle identifier: $bundle_id"
main_executable="$($PLISTBUDDY -c 'Print :CFBundleExecutable' "$info_plist")"

command -v xcodebuild >/dev/null 2>&1 \
    || die "xcodebuild not found. Install Xcode (full app, not just Command Line Tools) and run xcode-select to point at it."
command -v codesign >/dev/null 2>&1 || die "codesign not found"
xcodebuild -version >/dev/null 2>&1 \
    || die "Xcode is not usable from the command line. Open Xcode once, then re-run."

if [[ -n "$team_id" ]]; then
    [[ "$team_id" =~ ^[A-Z0-9]{10}$ ]] || die "Invalid team ID: $team_id"
fi

# --- Decide destination ---------------------------------------------------
if [[ -n "$output" ]]; then
    [[ "$output" != /* ]] && output="$PWD/$output"
    [[ "$output" == *.app ]] || die "--output must be a .app path: $output"
    [[ "$output" != "$source_app" ]] || die "--output is the source app; use --in-place instead"
    destination="$output"
elif [[ "$in_place" -eq 1 ]]; then
    destination="$source_app"
else
    destination="${source_app%.app} (Developer Signed).app"
fi
[[ "$destination" != "$source_app"/* ]] || die "Destination must not be inside the source app"

if [[ "$destination" == "$source_app" ]] \
    && pgrep -f "$source_app/Contents/MacOS/$main_executable" >/dev/null 2>&1; then
    die "The app is running from $source_app. Quit Gen5W Emulator first, then re-run (or drop --in-place to resign a copy)."
fi

work="$(mktemp -d "${TMPDIR:-/tmp}/gen5w-resign.XXXXXXXX")"
trap 'rm -rf "$work"' EXIT

# --- Obtain a provisioning profile -----------------------------------------
profile_plist="$work/profile.plist"

decode_profile() {
    security cms -D -i "$1" -o "$profile_plist" 2>/dev/null \
        || die "Could not decode provisioning profile: $1"
}

make_stub_project() {
    # A minimal one-target app project. The stub binary is never used;
    # building it is only how Xcode's automatic signing is invoked
    # headlessly to create/register the App ID, certificate, device,
    # and managed profile for our bundle ID -- the moral equivalent of
    # ticking "Claim USB Accessory" in Signing & Capabilities.
    local stub_root="$work/stub"
    mkdir -p "$stub_root/Stub.xcodeproj"
    cat > "$stub_root/main.swift" <<'SWIFT'
import Foundation
print("Gen5W resign stub: only used to obtain a provisioning profile.")
SWIFT
    cat > "$stub_root/Stub.entitlements" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>com.apple.developer.accessory-access.usb</key>
	<true/>
</dict>
</plist>
PLIST
    cat > "$stub_root/Stub.xcodeproj/project.pbxproj" <<'PBXPROJ'
// !$*UTF8*$!
{
	archiveVersion = 1;
	classes = {
	};
	objectVersion = 56;
	objects = {

/* Begin PBXBuildFile section */
		AA0000000000000000000001 /* main.swift in Sources */ = {isa = PBXBuildFile; fileRef = AA0000000000000000000011 /* main.swift */; };
/* End PBXBuildFile section */

/* Begin PBXFileReference section */
		AA0000000000000000000011 /* main.swift */ = {isa = PBXFileReference; lastKnownFileType = sourcecode.swift; path = main.swift; sourceTree = "<group>"; };
		AA0000000000000000000012 /* Stub.entitlements */ = {isa = PBXFileReference; lastKnownFileType = text.plist.entitlements; path = Stub.entitlements; sourceTree = "<group>"; };
		AA0000000000000000000013 /* Stub.app */ = {isa = PBXFileReference; explicitFileType = wrapper.application; includeInIndex = 0; path = Stub.app; sourceTree = BUILT_PRODUCTS_DIR; };
/* End PBXFileReference section */

/* Begin PBXFrameworksBuildPhase section */
		AA0000000000000000000021 /* Frameworks */ = {
			isa = PBXFrameworksBuildPhase;
			buildActionMask = 2147483647;
			files = (
			);
			runOnlyForDeploymentPostprocessing = 0;
		};
/* End PBXFrameworksBuildPhase section */

/* Begin PBXGroup section */
		AA0000000000000000000031 = {
			isa = PBXGroup;
			children = (
				AA0000000000000000000011 /* main.swift */,
				AA0000000000000000000012 /* Stub.entitlements */,
				AA0000000000000000000013 /* Stub.app */,
			);
			sourceTree = "<group>";
		};
/* End PBXGroup section */

/* Begin PBXNativeTarget section */
		AA0000000000000000000041 /* Stub */ = {
			isa = PBXNativeTarget;
			buildConfigurationList = AA0000000000000000000062 /* Build configuration list for PBXNativeTarget "Stub" */;
			buildPhases = (
				AA0000000000000000000022 /* Sources */,
				AA0000000000000000000021 /* Frameworks */,
				AA0000000000000000000023 /* Resources */,
			);
			buildRules = (
			);
			dependencies = (
			);
			name = Stub;
			productName = Stub;
			productReference = AA0000000000000000000013 /* Stub.app */;
			productType = "com.apple.product-type.application";
		};
/* End PBXNativeTarget section */

/* Begin PBXProject section */
		AA0000000000000000000051 /* Project object */ = {
			isa = PBXProject;
			attributes = {
				BuildIndependentTargetsInParallel = 1;
				LastSwiftUpdateCheck = 2700;
				LastUpgradeCheck = 2700;
				TargetAttributes = {
					AA0000000000000000000041 = {
						CreatedOnToolsVersion = 27.2;
					};
				};
			};
			buildConfigurationList = AA0000000000000000000061 /* Build configuration list for PBXProject "Stub" */;
			compatibilityVersion = "Xcode 14.0";
			developmentRegion = en;
			hasScannedForEncodings = 0;
			knownRegions = (
				en,
				Base,
			);
			mainGroup = AA0000000000000000000031;
			productRefGroup = AA0000000000000000000031;
			projectDirPath = "";
			projectRoot = "";
			targets = (
				AA0000000000000000000041 /* Stub */,
			);
		};
/* End PBXProject section */

/* Begin PBXResourcesBuildPhase section */
		AA0000000000000000000023 /* Resources */ = {
			isa = PBXResourcesBuildPhase;
			buildActionMask = 2147483647;
			files = (
			);
			runOnlyForDeploymentPostprocessing = 0;
		};
/* End PBXResourcesBuildPhase section */

/* Begin PBXSourcesBuildPhase section */
		AA0000000000000000000022 /* Sources */ = {
			isa = PBXSourcesBuildPhase;
			buildActionMask = 2147483647;
			files = (
				AA0000000000000000000001 /* main.swift in Sources */,
			);
			runOnlyForDeploymentPostprocessing = 0;
		};
/* End PBXSourcesBuildPhase section */

/* Begin XCBuildConfiguration section */
		AA0000000000000000000071 /* Debug */ = {
			isa = XCBuildConfiguration;
			buildSettings = {
				ALWAYS_SEARCH_USER_PATHS = NO;
				CODE_SIGN_ENTITLEMENTS = Stub.entitlements;
				CODE_SIGN_STYLE = Automatic;
				CURRENT_PROJECT_VERSION = 1;
				DEVELOPMENT_TEAM = __TEAM_ID__;
				ENABLE_APP_SANDBOX = NO;
				ENABLE_HARDENED_RUNTIME = NO;
				GENERATE_INFOPLIST_FILE = YES;
				LD_RUNPATH_SEARCH_PATHS = (
					"$(inherited)",
					"@executable_path/../Frameworks",
				);
				MACOSX_DEPLOYMENT_TARGET = 13.0;
				MARKETING_VERSION = 1.0;
				PRODUCT_BUNDLE_IDENTIFIER = __BUNDLE_ID__;
				PRODUCT_NAME = "$(TARGET_NAME)";
				SWIFT_VERSION = 5.0;
			};
			name = Debug;
		};
		AA0000000000000000000081 /* Debug */ = {
			isa = XCBuildConfiguration;
			buildSettings = {
				ALWAYS_SEARCH_USER_PATHS = NO;
				CODE_SIGN_STYLE = Automatic;
				CURRENT_PROJECT_VERSION = 1;
				DEVELOPMENT_TEAM = __TEAM_ID__;
				ENABLE_APP_SANDBOX = NO;
				ENABLE_HARDENED_RUNTIME = NO;
				MACOSX_DEPLOYMENT_TARGET = 13.0;
				PRODUCT_NAME = "$(TARGET_NAME)";
				SWIFT_VERSION = 5.0;
			};
			name = Debug;
		};
/* End XCBuildConfiguration section */

/* Begin XCConfigurationList section */
		AA0000000000000000000061 /* Build configuration list for PBXProject "Stub" */ = {
			isa = XCConfigurationList;
			buildConfigurations = (
				AA0000000000000000000081 /* Debug */,
			);
			defaultConfigurationIsVisible = 0;
			defaultConfigurationName = Debug;
		};
		AA0000000000000000000062 /* Build configuration list for PBXNativeTarget "Stub" */ = {
			isa = XCConfigurationList;
			buildConfigurations = (
				AA0000000000000000000071 /* Debug */,
			);
			defaultConfigurationIsVisible = 0;
			defaultConfigurationName = Debug;
		};
/* End XCConfigurationList section */
	};
	rootObject = AA0000000000000000000051 /* Project object */;
}
PBXPROJ
    # Both values were validated above to contain only [A-Za-z0-9.-].
    sed -i '' -e "s/__TEAM_ID__/$team_id/g" -e "s/__BUNDLE_ID__/$bundle_id/g" \
        "$stub_root/Stub.xcodeproj/project.pbxproj"
}

detect_team_from_xcode() {
    local teams
    teams="$( { defaults read com.apple.dt.Xcode IDEProvisioningTeams 2>/dev/null || true; } \
        | grep 'teamID =' | sed -E 's/.*teamID = ([A-Z0-9]+).*/\1/' | sort -u )"
    [[ -n "$teams" ]] || return 1
    if [[ "$(printf '%s\n' "$teams" | wc -l | tr -d ' ')" -ne 1 ]]; then
        echo "Multiple Apple Developer teams are signed into Xcode:" >&2
        printf '    %s\n' $teams >&2
        echo "Re-run with --team <TEAM_ID> (or set GEN5W_TEAM_ID)." >&2
        return 1
    fi
    printf '%s' "$teams"
}

fetch_profile_automatically() {
    if [[ -z "$team_id" ]]; then
        team_id="$(detect_team_from_xcode)" || die "No usable team. Sign in to Xcode with your paid Apple Developer account (Xcode > Settings > Accounts), or pass --team <TEAM_ID> / --profile <FILE>."
    fi
    echo "==> Asking Xcode automatic signing for a profile for $bundle_id (team $team_id)"
    echo "    (one-time per year of membership; Xcode must be signed in -- see README)"
    make_stub_project
    local stub_root="$work/stub"
    if ! xcodebuild -project "$stub_root/Stub.xcodeproj" -scheme Stub \
            -configuration Debug -destination 'platform=macOS' \
            -derivedDataPath "$work/DerivedData" \
            -allowProvisioningUpdates build \
            >"$work/xcodebuild.log" 2>&1; then
        tail -n 60 "$work/xcodebuild.log" >&2
        die "Xcode automatic signing failed. Usually this means Xcode is not signed in with the paid team: open Xcode > Settings > Accounts, add your Apple ID, and confirm team $team_id is listed. Full log above."
    fi
    profile_file="$work/DerivedData/Build/Products/Debug/Stub.app/Contents/embedded.provisionprofile"
    [[ -f "$profile_file" ]] || die "Stub build produced no embedded.provisionprofile (see $work/xcodebuild.log)"
    decode_profile "$profile_file"
}

if [[ -n "$profile_file" ]]; then
    [[ -f "$profile_file" ]] || die "Missing provisioning profile: $profile_file"
    [[ "$profile_file" != /* ]] && profile_file="$PWD/$profile_file"
    decode_profile "$profile_file"
else
    fetch_profile_automatically
fi

# --- Validate the profile ---------------------------------------------------
profile_app_id="$($PLISTBUDDY -c 'Print :Entitlements:com.apple.application-identifier' "$profile_plist" 2>/dev/null || true)"
profile_team="$($PLISTBUDDY -c 'Print :Entitlements:com.apple.developer.team-identifier' "$profile_plist" 2>/dev/null || true)"
accessory_value="$($PLISTBUDDY -c "Print :Entitlements:$ACCESSORY_KEY" "$profile_plist" 2>/dev/null || true)"
profile_name="$($PLISTBUDDY -c 'Print :Name' "$profile_plist" 2>/dev/null || true)"

[[ -n "$profile_team" ]] || die "Provisioning profile has no team identifier: $profile_file"
if [[ -z "$team_id" ]]; then
    team_id="$profile_team"
elif [[ "$team_id" != "$profile_team" ]]; then
    die "Profile is for team $profile_team, not $team_id"
fi
[[ "$accessory_value" == "true" ]] \
    || die "Provisioning profile does not grant $ACCESSORY_KEY. The App ID needs the 'Claim USB Accessory' capability, which requires a paid Apple Developer membership team. (Got value: '${accessory_value:-<absent>}')"
case "$profile_app_id" in
    "$team_id.$bundle_id"|"$team_id.*")
        ;;
    *)
        die "Provisioning profile is for '$profile_app_id', but the app bundle ID is '$bundle_id' (expected '$team_id.$bundle_id'). Re-run without --profile, or pass a matching --bundle-id."
        ;;
esac

expiry_text="$($PLISTBUDDY -c 'Print :ExpirationDate' "$profile_plist" 2>/dev/null || true)"
if [[ -n "$expiry_text" ]]; then
    expiry_epoch="$(date -j -f "%a %b %d %H:%M:%S %Z %Y" "$expiry_text" +%s 2>/dev/null || true)"
    if [[ -n "$expiry_epoch" && "$expiry_epoch" -le "$(date +%s)" ]]; then
        die "Provisioning profile expired on $expiry_text. Re-run without --profile so Xcode fetches a fresh one."
    fi
fi

# --- Resolve the signing identity ------------------------------------------
# The identity must be the certificate named in the profile; match it by
# SHA-1 of the DER certificate in DeveloperCertificates (the parenthetical
# in an identity's display name is not reliably the team ID).
if [[ -z "$identity" ]]; then
    sed -n '/DeveloperCertificates/,/\/array>/p' "$profile_plist" \
        | sed -n 's/.*<data>\([^<]*\)<\/data>.*/\1/p' | head -n 1 > "$work/profile-cert.b64"
    [[ -s "$work/profile-cert.b64" ]] || die "Provisioning profile lists no developer certificate"
    base64 -D -i "$work/profile-cert.b64" -o "$work/profile-cert.der" \
        || die "Could not decode the profile's developer certificate"
    cert_sha1="$(shasum -a 1 "$work/profile-cert.der" | awk '{print toupper($1)}')"
    identity_line="$(security find-identity -v -p codesigning 2>/dev/null | grep -i "$cert_sha1" || true)"
    [[ -n "$identity_line" ]] \
        || die "No codesigning identity in the keychain matches the profile's certificate ($cert_sha1). Open Xcode once with this team so automatic signing installs it, or run: security find-identity -v -p codesigning"
    identity="$(printf '%s' "$identity_line" | sed -E 's/.*"(.*)".*/\1/')"
fi
echo "==> Signing identity: $identity"
echo "==> Provisioning profile: ${profile_name:-$profile_file} (expires ${expiry_text:-unknown})"

# Developer (development) identities take no timestamp and carry
# get-task-allow; a Developer ID identity must be timestamped and
# must not claim get-task-allow.
timestamp_args=(--timestamp=none)
get_task_allow=1
case "$identity" in
    "Developer ID"*)
        timestamp_args=(--timestamp)
        get_task_allow=0
        ;;
esac

# --- Stage the copy ----------------------------------------------------------
stage_parent="$(dirname "$destination")"
mkdir -p "$stage_parent"
stage="$(mktemp -d "$stage_parent/.gen5w-resign.XXXXXXXX")"
staged_app="$stage/$(basename "$destination")"
cleanup_stage() {
    rm -rf "$stage"
}
trap 'cleanup_stage; rm -rf "$work"' EXIT

echo "==> Copying $source_app"
ditto "$source_app" "$staged_app"
# A copy made for local re-signing must not inherit the download's
# quarantine flag; we are the ones vouching for this bits now. (macOS
# xattr has no recursive delete, so clear xattrs file by file.)
find "$staged_app" -exec xattr -c {} + 2>/dev/null || true
chmod -R u+w "$staged_app"

staged_info="$staged_app/Contents/Info.plist"
current_bundle_id="$($PLISTBUDDY -c 'Print :CFBundleIdentifier' "$staged_info")"
if [[ "$current_bundle_id" != "$bundle_id" ]]; then
    echo "==> Setting CFBundleIdentifier: $current_bundle_id -> $bundle_id"
    $PLISTBUDDY -c "Set :CFBundleIdentifier $bundle_id" "$staged_info"
fi
rm -rf "$staged_app/Contents/_CodeSignature"
cp "$profile_file" "$staged_app/Contents/embedded.provisionprofile"

# --- Build merged entitlements ----------------------------------------------
# Start from whatever the app already claims (usually nothing for the
# ad-hoc release), then overlay the profile-backed identity
# entitlements AMFI checks: application-identifier, team-identifier,
# accessory-access, and get-task-allow for development signing.
entitlements_file="$work/merged.entitlements.plist"
if codesign -d --entitlements "$work/current.entitlements.plist" "$staged_app" 2>/dev/null \
    && [[ -f "$work/current.entitlements.plist" ]] \
    && plutil -lint "$work/current.entitlements.plist" >/dev/null 2>&1; then
    cp "$work/current.entitlements.plist" "$entitlements_file"
else
    cat > "$entitlements_file" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
</dict>
</plist>
PLIST
fi

set_entitlement() {
    local key="$1" type="$2" value="$3"
    $PLISTBUDDY -c "Delete :$key" "$entitlements_file" 2>/dev/null || true
    $PLISTBUDDY -c "Add :$key $type $value" "$entitlements_file"
}

set_entitlement "$ACCESSORY_KEY" bool true
set_entitlement "com.apple.application-identifier" string "$team_id.$bundle_id"
set_entitlement "com.apple.developer.team-identifier" string "$team_id"
if [[ "$get_task_allow" -eq 1 ]]; then
    set_entitlement "com.apple.security.get-task-allow" bool true
else
    $PLISTBUDDY -c "Delete :com.apple.security.get-task-allow" "$entitlements_file" 2>/dev/null || true
fi

# --- Sign nested code inside-out, then the bundle ----------------------------
main_path="$staged_app/Contents/MacOS/$main_executable"
echo "==> Re-signing nested helpers and libraries"
find "$staged_app" -type f -print0 | while IFS= read -r -d '' file; do
    [[ "$file" == "$main_path" ]] && continue
    case "$file" in
        */_CodeSignature/*) continue ;;
    esac
    file "$file" 2>/dev/null | grep -q 'Mach-O' || continue
    nested_args=(--force --sign "$identity" "${timestamp_args[@]}")
    if [[ "$file" == "$staged_app/Contents/Helpers/qemu-system-aarch64" ]]; then
        nested_args+=(--preserve-metadata=entitlements)
    fi
    codesign "${nested_args[@]}" "$file" >/dev/null 2>&1 \
        || { echo "error: failed to sign nested code: $file" >&2; exit 1; }
done

echo "==> Signing bundle"
codesign --force --sign "$identity" "${timestamp_args[@]}" \
    --entitlements "$entitlements_file" "$staged_app" \
    || die "codesign failed for the app bundle"

codesign --verify --deep --strict "$staged_app" \
    || die "codesign verification failed for the resigned app"

signed_entitlements="$(codesign -d --entitlements - --xml "$staged_app" 2>/dev/null || true)"
case "$signed_entitlements" in
    *"$ACCESSORY_KEY"*) ;;
    *) die "Resigned app does not carry $ACCESSORY_KEY (got: $signed_entitlements)" ;;
esac

# --- Install the staged copy ---------------------------------------------------
previous_app=""
if [[ -e "$destination" || -L "$destination" ]]; then
    [[ -d "$destination" ]] && [[ ! -L "$destination" ]] \
        || die "Refusing to replace non-directory destination: $destination"
    existing_id="$($PLISTBUDDY -c 'Print :CFBundleIdentifier' "$destination/Contents/Info.plist" 2>/dev/null || true)"
    if [[ "$destination" != "$source_app" && "$existing_id" != "$bundle_id" ]]; then
        die "Refusing to overwrite unrelated application at $destination (bundle ID: ${existing_id:-<none>})"
    fi
    previous_app="$stage/Previous.app"
    mv "$destination" "$previous_app"
fi
if ! mv "$staged_app" "$destination"; then
    [[ -n "$previous_app" ]] && mv "$previous_app" "$destination"
    die "Could not install resigned app to $destination"
fi
# The staged bundle was moved out; only the backup (if any) remains.
rm -rf "$stage"

echo
echo "Resigned app ready: $destination"
codesign -dvv "$destination" 2>&1 | grep -E '^(Identifier|Authority|TeamIdentifier)=' | sed 's/^/    /' || true
echo "    Profile expires: ${expiry_text:-unknown}"
echo "    Entitlement $ACCESSORY_KEY is embedded; accessory passthrough will use the system consent flow on macOS 27."
echo "    Run it with: open \"$destination\""

if [[ "$open_app" -eq 1 ]]; then
    open "$destination"
fi
