#if os(macOS)
import Foundation
import Security

/// How the running app is signed. This is the single source of truth for
/// signature-gated features: the distributed .dmg is ad-hoc signed, and a
/// user re-signs with their own provisioning profile to unlock more.
public enum AppSignature: String, Equatable, Sendable {
    case adHoc = "Ad-hoc"
    case developerSigned = "Developer-signed"
}

public enum AppCapabilities {
    /// True when the running binary carries the AccessoryAccess USB entitlement.
    /// Ad-hoc signatures (`codesign --sign -`) never do; a user re-sign with
    /// their own provisioning profile flips this without rebuilding.
    public static var accessoryAccessEntitled: Bool {
        guard let task = SecTaskCreateFromSelf(nil) else { return false }
        guard let value = SecTaskCopyValueForEntitlement(
            task,
            "com.apple.developer.accessory-access.usb" as CFString,
            nil
        ) as? Bool else { return false }
        return value
    }

    public static var signature: AppSignature {
        accessoryAccessEntitled ? .developerSigned : .adHoc
    }
}
#endif
