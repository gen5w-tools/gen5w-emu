import CLinux
import Foundation
import Gen5WControl
import Gen5WCore

private let settingLabels = ["ap_cpus": "cpus", "micom_mode": "MICOM mode",
                             "micom_variant": "MICOM firmware variant"]

func offlineSnapshots(_ overlay: URL, qemu: URL) throws -> [[String: Any]] {
    let output = try MachineImage.run(qemu, ["info", "--output=json", overlay.path])
    guard let info = try JSONSerialization.jsonObject(with: output) as? [String: Any] else {
        throw Failure("Invalid qemu-img response.")
    }
    return info["snapshots"] as? [[String: Any]] ?? []
}

extension Store {
    func checkpointIdentity(_ vm: VMRecord, qemu: URL? = nil) throws -> SaveStateMetadata {
        let executable = try qemu ?? HostTools.executable("qemu-system-aarch64")
        let rom = try HostTools.resolveBootROM(override: vm.config.rom, qemu: executable)
        return try SaveStateMetadata(created: Int64(Date().timeIntervalSince1970),
                                     runtimeSHA256: Checkpoint.fileSHA256(executable),
                                     romSHA256: Checkpoint.fileSHA256(rom),
                                     configuration: vm.config.machine(firmwareMicom: micomFlash(vm) != nil).checkpointConfiguration,
                                     overlayPath: overlay(vm).path)
    }

    private func checkpointPath(_ id: String) -> URL { url("vms", id, "snapshots.json") }

    private func checkpointMetadata(_ id: String) throws -> [String: SaveStateMetadata] {
        let path = checkpointPath(id)
        guard fm.fileExists(atPath: path.path) else { return [:] }
        return try readJSON(path, as: Optional<[String: SaveStateMetadata]>.self) ?? [:]
    }

    private func assess(_ saved: SaveStateMetadata?, identity: SaveStateMetadata?) -> SaveStateAssessment {
        guard let identity else {
            return SaveStateAssessment(compatibility: .unverified, warnings: [
                "The running VM predates launch-identity tracking. QEMU will perform restore validation."
            ])
        }
        return Checkpoint.assess(saved, runtimeSHA256: identity.runtimeSHA256, romSHA256: identity.romSHA256,
                                 configuration: identity.configuration, overlayPath: identity.overlayPath, labels: settingLabels)
    }

    func validateRestore(_ vm: VMRecord, tag: String, identity: SaveStateMetadata?) throws {
        let assessment = assess(try checkpointMetadata(vm.id)[tag], identity: identity)
        if assessment.compatibility == .incompatible {
            throw Failure("Checkpoint \(tag) is incompatible with the current VM. \(assessment.issues.joined(separator: " "))")
        }
    }

    func snapshots(_ id: String, expected: String? = nil) throws -> [[String: Any]] {
        try locked(id) {
            let vm = try vm(id)
            try validateRun(latest(id), expected: expected)
            let run: RunRecord?
            let states: [[String: Any]]
            if try live(id) {
                guard let latest = try latest(id) else { throw Failure("VM has no launch record.") }
                run = latest
                let client = try QMPClient(latest.socket("qmp"), timeout: 5)
                let node = try GuestControl.blockNodes(client).first { $0["node-name"] as? String == QEMUMachine.emmc }
                states = (node?["image"] as? [String: Any])?["snapshots"] as? [[String: Any]] ?? []
            } else {
                run = nil
                let overlay = overlay(vm)
                guard fm.fileExists(atPath: overlay.path) else { return [] }
                states = try offlineSnapshots(overlay, qemu: HostTools.executable("qemu-img"))
            }
            guard !states.isEmpty else { return [] }
            let metadata = Result { try checkpointMetadata(id) }
            let identity = Result { try run == nil ? checkpointIdentity(vm) : run?.identity }
            return states.map { state in
                let assessment: SaveStateAssessment
                do {
                    let saved = try metadata.get()[state["name"] as? String ?? ""]
                    if run == nil && saved == nil {
                        assessment = Checkpoint.assess(nil, runtimeSHA256: "", romSHA256: "", configuration: [:])
                    } else {
                        assessment = assess(saved, identity: try identity.get())
                    }
                } catch {
                    assessment = SaveStateAssessment(compatibility: .unverified,
                                                     warnings: ["Compatibility could not be checked: \(error)"])
                }
                var result = state.filter { ["id", "name", "vm-state-size", "date-sec"].contains($0.key) }
                result["compatibility"] = assessment.compatibility.rawValue
                if !assessment.issues.isEmpty { result["issues"] = assessment.issues }
                if !assessment.warnings.isEmpty { result["warnings"] = assessment.warnings }
                return result
            }
        }
    }

    func snapshotCommand(_ verb: String, id: String, tag: String, expected: String? = nil,
                         before: () throws -> Void = {}) throws {
        try GuestControl.validateSnapshotName(tag)
        try withQMP(id, timeout: 600, expected: expected) { vm, run, client in
            try before()
            switch verb {
            case "rm":
                if try GuestControl.blockNodes(client).contains(where: { $0["node-name"] as? String == GuestControl.mediaNode }) {
                    throw Failure("Eject the USB device before using checkpoints.")
                }
                _ = try client.command("blockdev-snapshot-delete-internal-sync", arguments: ["device": QEMUMachine.emmc, "name": tag])
                var metadata = try checkpointMetadata(id)
                metadata.removeValue(forKey: tag)
                try writeJSON(metadata, to: checkpointPath(id))
            case "restore":
                try validateRestore(vm, tag: tag, identity: run.identity)
                try GuestControl.snapshot(client, tag: tag, restore: true) { gen5w_should_shutdown() != 0 }
            default:
                try GuestControl.snapshot(client, tag: tag, restore: false) { gen5w_should_shutdown() != 0 }
                do {
                    var metadata = try checkpointMetadata(id)
                    metadata[tag] = run.identity
                    try writeJSON(metadata, to: checkpointPath(id))
                } catch {
                    throw Failure("Checkpoint was saved, but its compatibility metadata could not be recorded: \(error)")
                }
            }
        }
    }

    func snapshotCapability(_ id: String) throws -> [String: Any] {
        let vm = try vm(id)
        var warnings = ["The host video decoder starts with a fresh context after restore."]
        let machine = vm.config.machine(firmwareMicom: micomFlash(vm) != nil)
        if machine.firmwareMicom {
            warnings.append("Firmware MICOM and virtual-vehicle state are external to QEMU and are not paused or rewound.")
        }
        return ["id": id, "save_restore_allowed": true, "blockers": [String](),
                "transient_blockers": ["Eject attached USB storage and disconnect USB ADB before save or restore.",
                                       "Wait for Mali GPU work and GPSB DMA to become idle before saving."],
                "warnings": warnings, "configuration": machine.checkpointConfiguration,
                "host_only_settings": ["debugger", "start_paused", "vnc", "overlay path", "MICOM ADC sample and vehicle-event script"]]
    }
}
