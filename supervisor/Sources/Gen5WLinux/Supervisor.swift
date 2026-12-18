import Foundation
import Gen5WControl
import Gen5WCore
import Gen5WRemote
import Glibc

extension Store {
    var socketNamespace: String { String(digest(Data(home.path.utf8)).prefix(12)) }

    var supervisorClient: SupervisorClient {
        SupervisorClient(executable: URL(fileURLWithPath: runningBinary()), namespace: socketNamespace,
                         launchArguments: ["serve", home.path])
    }
}

func serveLinux(_ store: Store) throws {
    _ = setsid()
    let root = try SupervisorSocket.runtimeDirectory(namespace: store.socketNamespace)
    guard let endpoint = try SupervisorSocket.lease(root.appendingPathComponent("supervisor.lock")) else { return }
    defer { try? endpoint.close() }
    try SupervisorSocket.recordOwner(endpoint)
    guard let registry = try SupervisorSocket.lease(store.url("locks", "supervisor")) else {
        throw Failure("The VM library is already owned by a supervisor on another socket.")
    }
    defer { try? registry.close() }
    let service = LinuxSupervisor(store)
    try service.refresh()
    let timer = DispatchSource.makeTimerSource(queue: DispatchQueue.global(qos: .utility))
    timer.schedule(deadline: .now(), repeating: .milliseconds(400))
    timer.setEventHandler { try? service.refresh() }
    timer.resume()
    defer { timer.cancel() }
    try SupervisorSocket.serve(root.appendingPathComponent("control.sock"), respond: service.respond)
}

private struct Revision {
    let number: UInt64
    let rows: Data

    func encode(epoch: UUID) throws -> Data {
        try JSONSerialization.data(withJSONObject: [
            "epoch": epoch.uuidString, "revision": number,
            "vms": JSONSerialization.jsonObject(with: rows),
        ], options: [.sortedKeys])
    }
}

final class LinuxSupervisor: DiagnosticHost, @unchecked Sendable {
    let store: Store
    let waits = VMWaits()
    private let changed = NSCondition()
    private let refreshLock = NSLock()
    private let epoch = UUID()
    private var history: [Revision] = []

    init(_ store: Store) { self.store = store }

    private func select(_ selector: String?) throws -> VMRecord {
        guard let selector, !selector.isEmpty else { throw Failure("Choose a VM ID or name.") }
        if let match = try? store.vm(selector) { return match }
        let matches = try store.ids("vms").compactMap { try? store.vm($0) }.filter { $0.displayName == selector }
        guard matches.count == 1, let profile = matches.first else {
            throw Failure(matches.isEmpty ? "VM ‘\(selector)’ was not found." : "VM name is ambiguous. Use the VM ID.")
        }
        return profile
    }

    private func profile(_ vm: VMRecord, config: VMConfig) throws -> [String: Any] {
        [
            "id": vm.id, "name": vm.displayName, "apCPUs": config.cpus, "micom": config.micom,
            "machineImage": try store.imagePath(store.image(vm.image)).path,
            "overlay": store.overlay(vm).path, "debugger": config.debugger, "startPaused": config.start_paused,
            "displayStrap": config.display_strap, "consoleGPIO": config.console_gpio,
            "configuration": try jsonObject(config),
        ]
    }

    private func row(_ vm: VMRecord, raw: [String: Any], run: RunRecord?) throws -> [String: Any] {
        var result: [String: Any] = ["profile": try profile(vm, config: vm.config),
                                     "status": raw["status"] ?? "stopped"]
        result["qemuStatus"] = raw["qemu_status"]
        result["error"] = raw["error"]
        if let run, run.id == raw["run"] as? String {
            result["run"] = run.id
            result["effectiveProfile"] = try profile(vm, config: run.effectiveConfig ?? vm.config)
            let files = store.diagnosticFiles(vm.id, run)
            let endpoints = raw["endpoints"] as? [String: String] ?? [:]
            var readable: [String: Any] = [
                "logs": files.logs.absoluteString, "usbADB": endpoints["adb"] != nil,
                "firmwareMicom": run.configuration?["micom_mode"] == "firmware",
            ]
            if let identity = run.identity { readable["saveState"] = try jsonObject(identity) }
            result["files"] = readable
            if raw["usb"] as? String == "storage" {
                result["usbStorage"] = (try? JSONSerialization.jsonObject(with: Data(contentsOf: files.media))) ??
                    ["path": "USB Storage", "folder": false]
            }
        }
        return result
    }

    func refresh() throws {
        try refreshLock.withLock {
            let previous = try changed.withLock { () -> [[String: Any]] in
                guard let entry = history.last else { return [] }
                return try JSONSerialization.jsonObject(with: entry.rows) as? [[String: Any]] ?? []
            }
            let rows = try store.ids("vms").compactMap { id -> [String: Any]? in
                guard let handle = try SupervisorSocket.lease(store.url("locks", "vm-" + id)) else {
                    return previous.first { ($0["profile"] as? [String: Any])?["id"] as? String == id }
                }
                defer { try? handle.close() }
                guard let vm = try? store.vm(id) else { return nil }
                let raw = try store.status(vm)
                let run = try store.latest(id)
                if try store.live(id), let run {
                    if raw["status"] as? String == "stopping", run.effectiveConfig == nil {
                        store.stopLegacyWorker(run)
                    }
                    try? enforceTraceBudget(store.diagnosticRun(vm, run))
                }
                return try row(vm, raw: raw, run: run)
            }
            let data = try JSONSerialization.data(withJSONObject: rows, options: [.sortedKeys])
            changed.withLock {
                guard data != history.last?.rows else { return }
                history.append(Revision(number: (history.last?.number ?? 0) + 1, rows: data))
                if history.count > 128 { history.removeFirst() }
                changed.broadcast()
            }
        }
    }

    private func snapshot(_ args: [String: Any]) throws -> Data {
        try refresh()
        return try changed.withLock {
            guard let after = args["revision"] as? UInt64, after < UInt64.max,
                  (args["epoch"] as? String).flatMap(UUID.init(uuidString:)) == epoch,
                  after + 1 >= history[0].number else { return try history.last!.encode(epoch: epoch) }
            let deadline = Date().addingTimeInterval(8)
            while history.last?.number == after && changed.wait(until: deadline) {}
            let revision = history.first { $0.number == after + 1 } ?? history.last!
            return try revision.encode(epoch: epoch)
        }
    }

    func respond(_ data: Data) -> Data {
        do {
            let request = try JSONDecoder().decode(VMRequest.self, from: data)
            return try jsonData(ServiceReply(value: execute(request)))
        } catch {
            return (try? jsonData(ServiceReply(error: String(describing: error)))) ?? Data()
        }
    }

    private func create(_ args: [String: Any]) throws -> VMRecord {
        let name = try requiredString(args, "name")
        let template = try (args["template"] as? String).map(select)
        var config = template?.config ?? VMConfig()
        try config.applyOverrides(args)
        let overlay: String?
        if let path = args["overlay"] as? String {
            guard path.hasPrefix("/") else { throw Failure("Choose an absolute overlay path.") }
            overlay = URL(fileURLWithPath: path).standardizedFileURL.resolvingSymlinksInPath().path
        } else {
            overlay = nil
        }
        let imageID: String
        var imported: String?
        if let path = args["machineImage"] as? String {
            guard path.hasPrefix("/") else { throw Failure("Choose an absolute machine image path.") }
            let input = URL(fileURLWithPath: path).resolvingSymlinksInPath()
            let bundle = (try? input.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true
            let disk = bundle ? input.appendingPathComponent("emmc.qcow2").resolvingSymlinksInPath() : input
            if let registered = try store.ids("images").map(store.image).first(where: {
                store.imagePath($0).resolvingSymlinksInPath() == disk
            }) {
                imageID = registered.id
            } else {
                let id = "mcp-" + UUID().uuidString
                let parent = disk.deletingLastPathComponent()
                let hasBundle = disk.lastPathComponent == "emmc.qcow2" &&
                    (fm.fileExists(atPath: parent.appendingPathComponent("OTP.bin").path) ||
                     fm.fileExists(atPath: MicomCompanion.bundleDirectory(parent).path))
                _ = try store.importImage(id, path: hasBundle ? parent.path : input.path, seed: nil, reference: true)
                imageID = id
                imported = id
            }
        } else if let template {
            imageID = template.image
        } else {
            throw Failure("Choose a base machine image or template.")
        }
        do {
            return try store.createVM(UUID().uuidString, image: imageID, config: config, name: name, overlay: overlay)
        } catch {
            if let imported { try? store.removeImage(imported) }
            throw error
        }
    }

    private func inspect(_ id: String, expected: String? = nil) throws -> [String: Any] {
        try store.locked(id) {
            let vm = try store.vm(id)
            let run = try store.latest(id)
            try validateRun(run, expected: expected)
            return try row(vm, raw: store.status(vm), run: run)
        }
    }

    func withDiagnosticVM<T>(_ id: String, _ action: (DiagnosticState) throws -> T) throws -> T {
        try store.locked(id) {
            let vm = try store.vm(id)
            let run = try store.latest(id)
            let status = try store.status(vm)["status"] as? String ?? "stopped"
            return try action(DiagnosticState(status: status, run: run.map { store.diagnosticRun(vm, $0) }))
        }
    }

    private func execute(_ request: VMRequest) throws -> Data {
        let args = try request.parameters()
        switch request.operation {
        case .list: return try snapshot([:])
        case .changes: return try snapshot(args)
        case .native:
            guard let values = args["arguments"] as? [String], let cwd = args["cwd"] as? String else {
                throw Failure("Invalid Linux CLI request.")
            }
            let cli = try CLI(values)
            guard cli.usesSupervisor else { throw Failure("This CLI command runs in its local process.") }
            defer { try? refresh() }
            let result = try cli.execute(store: store, cwd: URL(fileURLWithPath: cwd, isDirectory: true), waits: waits)
            return try JSONSerialization.data(withJSONObject: result ?? NSNull(), options: [.fragmentsAllowed, .sortedKeys])
        case .create:
            defer { try? refresh() }
            return try encode(inspect(create(args).id))
        default: break
        }
        let id = try select(request.selector).id
        let expected = request.run
        defer { try? refresh() }
        switch request.operation {
        case .inspect: return try encode(inspect(id, expected: expected))
        case .start:
            _ = try store.start(id, restore: args["restore"] as? String, overrides: args, expected: expected,
                                waitUntilReady: false)
            return try encode(inspect(id))
        case .stop:
            let stopping = try store.requestStop(id, expected: expected) { waits.interrupt(id, reason: "user_stop") }
            return try encode(inspect(id), forcingStatus: stopping ? "stopping" : nil)
        case .pause, .resume:
            try store.withQMP(id, expected: expected) { _, _, qmp in
                if request.operation == .resume && waits.active(id) { throw Failure("A diagnostic wait owns this run.") }
                _ = try qmp.command(request.operation == .pause ? "stop" : "cont")
                if request.operation == .pause { waits.interrupt(id, reason: "user_pause") }
            }
            return try encode(inspect(id))
        case .fork:
            let child = try store.forkVM(id, name: requiredString(args, "name"), expected: expected)
            return try encode(inspect(child.id))
        case .delete:
            try store.removeVM(id, retainFiles: true, expected: expected)
            return try jsonData(["id": id])
        case .runUntil:
            return try runUntil(id, expected: expected, args: args)
        case .cancelWait:
            guard let token = (args["waitID"] as? String).flatMap(UUID.init(uuidString:)) else {
                throw Failure("Provide a wait ID.")
            }
            waits.interrupt(id, reason: "cancelled", token: token)
            return try jsonData(["id": token])
        case .read:
            return try withDiagnosticVM(id) { state in
                try state.validate(expected: expected)
                guard let run = state.run else { throw Failure("This VM has no run logs.") }
                return try readStream(run.files, args: args)
            }
        case .console:
            let lease = try store.consoleLease(id)
            defer { try? lease.close() }
            let live = try withDiagnosticVM(id) { state in
                try state.validate(expected: expected)
                return try state.requireLiveRun()
            }
            return try console(live, args: args)
        case .checkpoint: return try checkpoint(id, expected: expected, args: args)
        case .capture, .observe, .peripheral:
            return try withDiagnosticVM(id) { state in
                try state.validate(expected: expected)
                return try control(request.operation, plan: state.requireLiveRun(), args: args)
            }
        default: throw Failure("Unsupported Linux VM operation.")
        }
    }

    private func encode(_ row: [String: Any], forcingStatus: String? = nil) throws -> Data {
        var result = row
        if let forcingStatus { result["status"] = forcingStatus }
        return try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys])
    }

    private func checkpoint(_ id: String, expected: String?, args: [String: Any]) throws -> Data {
        let action = try requiredString(args, "action")
        let active = try withDiagnosticVM(id) {
            try $0.validate(expected: expected)
            return $0.active
        }
        if action == "list" || action == "check" {
            let entries = try store.snapshots(id, expected: expected).compactMap { entry -> [String: Any]? in
                guard let name = entry["name"] as? String, let compatibility = entry["compatibility"] as? String else {
                    return nil
                }
                let assessment: [String: Any] = [
                    "compatibility": compatibility, "issues": entry["issues"] ?? [String](),
                    "warnings": entry["warnings"] ?? [String](),
                ]
                var result: [String: Any] = ["name": name, "assessment": assessment]
                if !active {
                    result["size"] = entry["vm-state-size"] ?? 0
                    if let seconds = entry["date-sec"] as? Double {
                        result["date"] = Date(timeIntervalSince1970: seconds).timeIntervalSinceReferenceDate
                    }
                }
                return result
            }
            if action == "list" { return try JSONSerialization.data(withJSONObject: entries, options: [.sortedKeys]) }
            let name = try requiredString(args, "name")
            if !active {
                guard let entry = entries.first(where: { $0["name"] as? String == name }) else {
                    throw Failure("Checkpoint was not found.")
                }
                return try encode(entry)
            }
            let fallback = Checkpoint.assess(nil, runtimeSHA256: "", romSHA256: "", configuration: [:])
            var entry = try entries.first { $0["name"] as? String == name } ??
                ["name": name, "assessment": jsonObject(fallback)]
            entry["blockers"] = try store.withQMP(id, expected: expected) { _, _, client in
                try checkpointBlockers(client)
            }
            return try encode(entry)
        }
        let tag = try requiredString(args, "name")
        guard ["restore", "save"].contains(action) else { throw Failure("Unknown checkpoint operation.") }
        if action == "restore", !active {
            _ = try store.start(id, restore: tag, expected: expected, waitUntilReady: false)
            return try encode(inspect(id))
        }
        try store.snapshotCommand(action, id: id, tag: tag, expected: expected) {
            guard !self.waits.active(id) else { throw Failure("A diagnostic wait owns this run.") }
        }
        return try jsonData(["name": tag])
    }
}
