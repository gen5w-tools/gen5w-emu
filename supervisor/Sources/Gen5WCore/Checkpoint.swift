import Crypto
import Foundation

public enum SaveStateCompatibility: String, Codable, Sendable {
    case compatible
    case incompatible
    case unverified
}

public struct SaveStateAssessment: Codable, Sendable {
    public var compatibility: SaveStateCompatibility
    public var issues: [String] = []
    public var warnings: [String] = []

    public init(compatibility: SaveStateCompatibility, issues: [String] = [], warnings: [String] = []) {
        self.compatibility = compatibility
        self.issues = issues
        self.warnings = warnings
    }
}

public struct SaveStateMetadata: Codable, Sendable {
    public var schemaVersion: Int
    public var created: Int64
    public var runtimeSHA256: String
    public var romSHA256: String
    public var configuration: [String: String]
    // Canonical overlay identity prevents records from following a profile to
    // an unrelated replacement overlay that happens to reuse the same tag.
    public var overlayPath: String?

    public init(schemaVersion: Int = Checkpoint.version, created: Int64,
                runtimeSHA256: String, romSHA256: String, configuration: [String: String], overlayPath: String? = nil) {
        self.schemaVersion = schemaVersion
        self.created = created
        self.runtimeSHA256 = runtimeSHA256
        self.romSHA256 = romSHA256
        self.configuration = configuration
        self.overlayPath = overlayPath
    }

    private enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case created
        case runtimeSHA256 = "runtime_sha256"
        case romSHA256 = "rom_sha256"
        case configuration
        case overlayPath = "overlay_path"
    }
}

public enum Checkpoint {
    public static let version = 1

    public static func fileSHA256(_ url: URL) throws -> String {
        let file = try FileHandle(forReadingFrom: url)
        defer { try? file.close() }
        var digest = SHA256()
        while let data = try file.read(upToCount: 1024 * 1024), !data.isEmpty {
            digest.update(data: data)
        }
        return digest.finalize().map { String(format: "%02x", $0) }.joined()
    }

    public static func assess(_ metadata: SaveStateMetadata?, runtimeSHA256: String, romSHA256: String,
                              configuration current: [String: String], overlayPath: String? = nil,
                              labels: [String: String] = [:]) -> SaveStateAssessment {
        guard let metadata else {
            return SaveStateAssessment(
                compatibility: .unverified,
                warnings: ["This legacy checkpoint has no compatibility metadata; QEMU will perform its own restore validation."]
            )
        }
        if let overlayPath {
            guard let savedOverlay = metadata.overlayPath, !savedOverlay.isEmpty else {
                return SaveStateAssessment(
                    compatibility: .unverified,
                    warnings: ["This checkpoint's metadata does not identify its overlay; treating it as unverified."]
                )
            }
            guard savedOverlay == overlayPath else {
                return SaveStateAssessment(
                    compatibility: .unverified,
                    warnings: ["Compatibility metadata belongs to a different overlay; treating this checkpoint as unverified."]
                )
            }
        }
        var result = SaveStateAssessment(compatibility: .compatible)
        if metadata.schemaVersion != version {
            result.issues.append("Checkpoint metadata schema \(metadata.schemaVersion) is unsupported (expected \(version)).")
        }
        if metadata.runtimeSHA256 != runtimeSHA256 {
            result.issues.append("QEMU runtime changed after this checkpoint was saved; use the original runtime build.")
        }
        if metadata.romSHA256 != romSHA256 {
            result.issues.append("R5 boot ROM contents changed after this checkpoint was saved; use the original ROM.")
        }
        for key in current.keys.sorted() {
            let label = labels[key] ?? key
            guard let saved = metadata.configuration[key] else {
                result.issues.append("Checkpoint metadata does not record \(label).")
                continue
            }
            if saved != current[key] {
                result.issues.append("\(label) is \(current[key]!) now but was \(saved) when saved.")
            }
        }
        if !result.issues.isEmpty { result.compatibility = .incompatible }
        return result
    }

}
