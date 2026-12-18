import Gen5WRemote
import Gen5WCore
import Foundation
import Gen5WControl

package struct SavedState: Codable, Identifiable, Sendable {
    package var name: String
    package var size: Int64
    package var date: Date?
    package var assessment: SaveStateAssessment

    package var id: String { name }
    package var compatibility: SaveStateCompatibility { assessment.compatibility }
    package var issues: [String] { assessment.issues }
    package var warnings: [String] { assessment.warnings }
}

package enum SaveStateStore {
    package static func metadataURL(for id: UUID, root: URL = DesktopPaths.vmState) -> URL {
        root.appendingPathComponent(id.uuidString, isDirectory: true)
            .appendingPathComponent("SaveStates.json")
    }

    package static func read(for id: UUID, root: URL = DesktopPaths.vmState) throws -> [String: SaveStateMetadata] {
        let url = metadataURL(for: id, root: root)
        guard FileManager.default.fileExists(atPath: url.path) else { return [:] }
        do {
            return try JSONDecoder().decode([String: SaveStateMetadata].self, from: Data(contentsOf: url))
        } catch {
            throw Failure("Could not read save-state compatibility metadata. \(error)")
        }
    }

    package static func record(_ metadata: SaveStateMetadata, name: String, profile: VMProfile,
                       root: URL = DesktopPaths.vmState) throws {
        do {
            var saved = try read(for: profile.id, root: root)
            saved[name] = metadata
            try write(saved, for: profile.id, root: root)
        } catch {
            throw Failure("The state was saved, but its compatibility metadata could not be recorded. \(error)")
        }
    }

    package static func remove(_ name: String, profile: VMProfile,
                               root: URL = DesktopPaths.vmState) throws {
        do {
            var saved = try read(for: profile.id, root: root)
            saved.removeValue(forKey: name)
            try write(saved, for: profile.id, root: root)
        } catch {
            throw Failure("The checkpoint was deleted, but its compatibility metadata could not be removed. \(error)")
        }
    }

    private static func write(_ saved: [String: SaveStateMetadata], for id: UUID,
                              root: URL) throws {
        let url = metadataURL(for: id, root: root)
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        try encoder.encode(saved).write(to: url, options: .atomic)
    }
}

extension Core {
    private static let saveStateSettingLabels = [
        "ap_cpus": "A53 application cores",
        "audio_path": "Audio path",
        "audio_rate": "Audio sample rate",
        "board_adc_hw": "Hardware revision ADC strap",
        "board_adc_main": "Main board ADC strap",
        "board_adc_bt": "Bluetooth ADC strap",
        "board_adc_lcd": "LCD ADC strap",
        "micom_vehicle_code": "BSP vehicle code",
        "micom_country_code": "BSP country code",
        "micom_adc_sample": "Firmware MICOM ADC sample",
        "console_gpio": "Boot console GPIO",
        "diagnostic_psci": "Diagnostic PSCI",
        "display_strap": "Display panel straps",
        "gps": "GPS receiver",
        "gps_latitude": "GPS latitude",
        "gps_longitude": "GPS longitude",
        "gps_altitude": "GPS altitude",
        "gps_speed_kmh": "GPS speed",
        "gps_course": "GPS course",
        "micom": "Emulate MICOM",
        "micom_engine_type": "BSP engine type",
        "micom_mode": "MICOM mode",
        "micom_variant": "MICOM firmware variant",
        "pause_tzc_violation": "Pause on TZC violations",
    ]

    package static func saveStateConfiguration(_ profile: VMProfile) -> [String: String] {
        machine(profile).checkpointConfiguration
    }

    package static func fileSHA256(_ url: URL) throws -> String { try Checkpoint.fileSHA256(url) }

    package static func saveStateMetadata(_ profile: VMProfile, runtime: URL = DesktopPaths.runtime,
                                  bootROM: String) throws -> SaveStateMetadata {
        SaveStateMetadata(
            schemaVersion: Checkpoint.version,
            created: Int64(Date().timeIntervalSince1970),
            runtimeSHA256: try fileSHA256(runtime.appendingPathComponent("qemu-system-aarch64")),
            romSHA256: try fileSHA256(HostTools.resolveBootROM(override: bootROM,
                qemu: runtime.appendingPathComponent("qemu-system-aarch64"))),
            configuration: saveStateConfiguration(profile),
            overlayPath: try profile.overlayURL().path
        )
    }

    package static func assessRestore(_ metadata: SaveStateMetadata?, profile: VMProfile,
                              runtimeSHA256: String, romSHA256: String,
                              overlayPath: String? = nil) -> SaveStateAssessment {
        Checkpoint.assess(metadata, runtimeSHA256: runtimeSHA256, romSHA256: romSHA256,
                          configuration: saveStateConfiguration(profile), overlayPath: overlayPath,
                          labels: saveStateSettingLabels)
    }

    package static func validateRestore(named tag: String, profile: VMProfile,
                                runtime: URL = DesktopPaths.runtime, bootROM: String,
                                launched: SaveStateMetadata? = nil) throws {
        let all = try SaveStateStore.read(for: profile.id)
        let current = try launched ?? saveStateMetadata(profile, runtime: runtime, bootROM: bootROM)
        let assessment = assessRestore(all[tag], profile: profile,
                                       runtimeSHA256: current.runtimeSHA256, romSHA256: current.romSHA256,
                                       overlayPath: current.overlayPath)
        if assessment.compatibility == .incompatible {
            throw Failure("Save state ‘\(tag)’ is incompatible with the current VM: \(assessment.issues.joined(separator: " "))")
        }
    }

    package static func savedStates(_ profile: VMProfile, runtime: URL = DesktopPaths.runtime,
                            bootROM: String) throws -> [SavedState] {
        let overlay = try profile.overlayURL()
        guard FileManager.default.fileExists(atPath: overlay.path) else { return [] }
        let tool = runtime.appendingPathComponent("qemu-img")
        let data = try runTool(tool, ["info", "--output=json", overlay.path])
        guard let image = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw Failure("qemu-img returned invalid checkpoint information.")
        }
        let raw = image["snapshots"] as? [[String: Any]] ?? []
        guard !raw.isEmpty else { return [] }
        let metadata = try SaveStateStore.read(for: profile.id)
        let current = try saveStateMetadata(profile, runtime: runtime, bootROM: bootROM)
        return raw.map { entry in
            let name = entry["name"] as? String ?? ""
            let seconds = (entry["date-sec"] as? NSNumber)?.int64Value ?? 0
            let assessment = assessRestore(metadata[name], profile: profile,
                                           runtimeSHA256: current.runtimeSHA256, romSHA256: current.romSHA256,
                                           overlayPath: current.overlayPath)
            return SavedState(
                name: name,
                size: (entry["vm-state-size"] as? NSNumber)?.int64Value ?? 0,
                date: seconds > 0 ? Date(timeIntervalSince1970: TimeInterval(seconds)) : nil,
                assessment: assessment
            )
        }.sorted {
            ($0.date ?? .distantPast, $0.name) > ($1.date ?? .distantPast, $1.name)
        }
    }

    package static func deleteSavedState(named tag: String, profile: VMProfile,
                                         runtime: URL = DesktopPaths.runtime,
                                         metadataRoot: URL = DesktopPaths.vmState) throws {
        try GuestControl.validateSnapshotName(tag)
        let overlay = try profile.overlayURL()
        guard FileManager.default.fileExists(atPath: overlay.path) else {
            throw Failure("The VM's writable overlay does not exist.")
        }
        // qemu-img deletes the qcow2 snapshot without loading its VM state, so
        // an old or incompatible QEMU runtime must not make it undeletable.
        _ = try runTool(runtime.appendingPathComponent("qemu-img"), ["snapshot", "-d", tag, overlay.path])
        try SaveStateStore.remove(tag, profile: profile, root: metadataRoot)
    }

    package static func validateLaunchRestore(named tag: String, profile: VMProfile,
                                      runtime: URL = DesktopPaths.runtime, bootROM: String) throws {
        let states = try savedStates(profile, runtime: runtime, bootROM: bootROM)
        guard let state = states.first(where: { $0.name == tag }) else {
            throw Failure("Save state ‘\(tag)’ does not exist in this VM's writable overlay.")
        }
        if state.compatibility == .incompatible {
            throw Failure("Save state ‘\(tag)’ is incompatible with the current VM: \(state.issues.joined(separator: " "))")
        }
    }
}
