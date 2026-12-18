import Gen5WRemote
import Foundation
import Gen5WControl
import Gen5WCore
import Gen5WRemote

extension VMService {
    func checkpoint(_ profile: VMProfile, state: VMStatus, args: [String: Any]) throws -> Data {
        let action = try requiredString(args, "action")
        if !state.active {
            if action == "restore" {
                var startArgs = args
                startArgs["restore"] = try requiredString(args, "name")
                return try jsonData(startVM(profile, state: state, args: startArgs))
            }
            guard action == "list" || action == "check" || action == "rm" else {
                throw Failure("Start the VM before saving a checkpoint.")
            }
            guard let lease = try diskLease(profile.overlayURL()) else { throw Failure("The overlay has a live writer.") }
            defer { try? lease.close() }
            if action == "rm" {
                let tag = try requiredString(args, "name")
                try Core.deleteSavedState(named: tag, profile: profile, runtime: runtime)
                return try jsonData(["name": tag])
            }
            let checkpoints = try Core.savedStates(profile, runtime: runtime, bootROM: try bootROM())
            if action == "list" { return try jsonData(checkpoints) }
            let tag = try requiredString(args, "name")
            guard let entry = checkpoints.first(where: { $0.name == tag }) else { throw Failure("Checkpoint was not found.") }
            return try jsonData(entry)
        }
        guard !waits.active(profile.id.uuidString) else { throw Failure("A diagnostic wait owns this run.") }
        let plan = try livePlan(profile, state: state)
        let profile = plan.profile
        let qmp = try QMPClient(plan.files.qmp, timeout: 3)
        if action == "list" {
            let nodes = try GuestControl.blockNodes(qmp)
            let node = nodes.first { $0["node-name"] as? String == QEMUMachine.emmc }
            let snapshots = (node?["image"] as? [String: Any])?["snapshots"] as? [[String: Any]] ?? []
            let metadata = try SaveStateStore.read(for: profile.id)
            let identity = state.files?.saveState
            let entries = try snapshots.map { entry -> [String: Any] in
                let name = entry["name"] as? String ?? ""
                let assessment = identity.map {
                    Core.assessRestore(metadata[name], profile: profile, runtimeSHA256: $0.runtimeSHA256,
                                       romSHA256: $0.romSHA256, overlayPath: $0.overlayPath)
                } ?? SaveStateAssessment(compatibility: .unverified)
                return ["name": name, "assessment": try jsonObject(assessment)]
            }
            return try JSONSerialization.data(withJSONObject: entries)
        }
        let tag = try requiredString(args, "name")
        let identity = try state.files?.saveState ?? Core.saveStateMetadata(profile, runtime: plan.runtime, bootROM: plan.bootROM)
        if action == "check" {
            let metadata = try SaveStateStore.read(for: profile.id)
            let assessment = Core.assessRestore(metadata[tag], profile: profile, runtimeSHA256: identity.runtimeSHA256,
                                                romSHA256: identity.romSHA256, overlayPath: identity.overlayPath)
            let blockers = try checkpointBlockers(qmp)
            return try JSONSerialization.data(withJSONObject: [
                "name": tag, "assessment": try jsonObject(assessment), "blockers": blockers,
            ])
        }
        guard action == "save" || action == "restore" else { throw Failure("Unknown checkpoint operation.") }
        if action == "restore" {
            try Core.validateRestore(named: tag, profile: profile, runtime: plan.runtime, bootROM: plan.bootROM, launched: identity)
        }
        qmp.setTimeout(600)
        try GuestControl.snapshot(qmp, tag: tag, restore: action == "restore")
        if action == "save" {
            var metadata = identity
            metadata.created = Int64(Date().timeIntervalSince1970)
            try SaveStateStore.record(metadata, name: tag, profile: profile)
        }
        return try jsonData(["name": tag])
    }

}
