import Gen5WRemote
import Darwin
import Foundation
import Gen5WControl
import Gen5WCore

package func serveVMs(executable: URL) throws {
    _ = setsid()
    let root = try SupervisorSocket.runtimeDirectory()
    guard let lease = try SupervisorSocket.lease(root.appendingPathComponent("supervisor.lock")) else { return }
    defer { try? lease.close() }
    try SupervisorSocket.recordOwner(lease)
    try FileManager.default.createDirectory(at: DesktopPaths.support, withIntermediateDirectories: true)
    let registryURL = DesktopPaths.support.appendingPathComponent("Supervisor.lock")
    guard let registryLease = try SupervisorSocket.lease(registryURL) else {
        throw Failure("The VM library is already owned by a supervisor on another socket.")
    }
    defer { try? registryLease.close() }
    let service = try VMService(executable: executable, root: root)
    try service.refreshSnapshot()
    let timer = DispatchSource.makeTimerSource(queue: DispatchQueue.global(qos: .utility))
    timer.schedule(deadline: .now(), repeating: .milliseconds(400))
    timer.setEventHandler { try? service.refreshSnapshot() }
    timer.resume()
    defer { timer.cancel() }
    try SupervisorSocket.serve(root.appendingPathComponent("control.sock"), respond: service.respond)
}

// Registry operations, per-VM controls and subscription state have separate locks.
final class VMService: DiagnosticHost, @unchecked Sendable {
    let executable: URL
    let root: URL
    let fm = FileManager.default
    let epoch = UUID()
    private let registry = NSLock()
    private let changed = NSCondition()
    private let snapshotRefresh = NSLock()
    private let consoleLocks = (0..<64).map { _ in NSLock() }
    private let vmLocks = (0..<64).map { _ in NSLock() }
    private var history: [LibrarySnapshot] = []
    private var snapshotData: Data?
    let waits = VMWaits()

    init(executable: URL, root: URL) throws {
        self.executable = executable
        self.root = root
        try fm.createDirectory(at: DesktopPaths.support, withIntermediateDirectories: true)
        _ = try profiles()
        if !fm.fileExists(atPath: DesktopPaths.appSettings.path) {
            let legacyROM = try bootROM()
            if !legacyROM.isEmpty { try save(["bootROM": legacyROM], to: DesktopPaths.appSettings) }
        }
    }

    var runtime: URL {
        if let path = ProcessInfo.processInfo.environment["GEN5W_QEMU_DIR"], !path.isEmpty {
            return URL(fileURLWithPath: path, isDirectory: true)
        }
        return executable.deletingLastPathComponent()
    }

    func profiles() throws -> [VMProfile] {
        let entries: [VMProfile] = fm.fileExists(atPath: DesktopPaths.profiles.path) ? try decode(DesktopPaths.profiles) : []
        guard Set(entries.map(\.id)).count == entries.count else { throw Failure("The profile library contains duplicate IDs.") }
        return entries
    }

    func find(_ selector: String?) throws -> VMProfile {
        guard let selector, !selector.isEmpty else { throw Failure("Choose a VM ID or name.") }
        let entries = try profiles()
        if let id = UUID(uuidString: selector), let match = entries.first(where: { $0.id == id }) { return match }
        let matches = entries.filter { $0.name == selector }
        guard matches.count == 1, let profile = matches.first else {
            throw Failure(matches.isEmpty ? "VM ‘\(selector)’ was not found." : "VM name is ambiguous. Use the VM ID.")
        }
        return profile
    }

    func planURL(_ id: UUID) -> URL {
        DesktopPaths.otp(for: id).deletingLastPathComponent().appendingPathComponent("Run.json")
    }

    func plan(_ id: UUID) throws -> WorkerPlan? {
        let url = planURL(id)
        return fm.fileExists(atPath: url.path) ? try decode(url) : nil
    }

    func bootROM() throws -> String {
        struct Settings: Decodable { let bootROM: String? }
        if fm.fileExists(atPath: DesktopPaths.appSettings.path) {
            return try decode(DesktopPaths.appSettings, as: Settings.self).bootROM ?? ""
        }
        struct Legacy: Decodable { let rom: String? }
        if fm.fileExists(atPath: DesktopPaths.profiles.path) {
            let profiles: [Legacy] = try decode(DesktopPaths.profiles)
            return profiles.compactMap(\.rom).first { !$0.isEmpty } ?? ""
        }
        return ""
    }

    func vmLock(_ id: UUID) -> NSLock { vmLocks[Int(UInt(bitPattern: id.hashValue) % UInt(vmLocks.count))] }

    func status(_ profile: VMProfile) throws -> VMStatus {
        var result = VMStatus(profile: profile)
        guard let plan = try plan(profile.id) else { return result }
        result.run = plan.id
        result.effectiveProfile = plan.profile
        result.files = (try? decode(plan.ready)) ?? plan.files
        let lease = try workerLease(profile.id)
        defer { try? lease?.close() }
        let orphanExited: Bool
        if lease != nil, let pid: Int32 = try? decode(plan.pid), pid > 0 {
            orphanExited = kill(pid, 0) == -1 && errno == ESRCH
        } else {
            orphanExited = false
        }
        if let exit: WorkerExit = try? decode(plan.exit), lease != nil {
            result.status = exit.error == nil ? "stopped" : "failed"
            result.error = exit.error
        } else if let qmp = try? QMPClient(plan.files.qmp, timeout: 0.25),
                  let qemu = try? GuestControl.status(qmp) {
            result.qemuStatus = qemu
            if (try? GuestControl.hasStorageAttached(qmp)) == true {
                result.usbStorage = (try? decode(plan.media)) ?? VMUSBStorage(path: "USB Storage", folder: false)
            }
            switch qemu {
            case "running": result.status = "running"
            case "paused", "prelaunch", "debug", "restore-vm", "suspended": result.status = "paused"
            default: result.status = qemu
            }
            if lease != nil { result.error = "The VM is live and its worker lease was lost." }
        } else if lease == nil {
            result.status = fm.fileExists(atPath: plan.stop.path) ? "stopping" :
                (fm.fileExists(atPath: plan.ready.path) ? "unreachable" : "starting")
        } else if orphanExited && fm.fileExists(atPath: plan.stop.path) {
            result.status = "stopped"
        } else if !orphanExited && fm.fileExists(atPath: plan.files.qmp) {
            // A lost worker with an existing control socket needs reconciliation.
            result.status = "unreachable"
            result.error = "The previous worker exited and QEMU control is unreachable."
        } else {
            result.status = "failed"
            result.error = "The VM worker exited without a result."
        }
        if result.active && fm.fileExists(atPath: plan.stop.path) && (lease == nil || result.qemuStatus != nil) {
            result.status = "stopping"
        }
        return result
    }

    func refreshSnapshot() throws {
        snapshotRefresh.lock()
        defer { snapshotRefresh.unlock() }
        let entries = try profiles()
        changed.lock()
        let previous = history.last
        changed.unlock()
        let byID = Dictionary(uniqueKeysWithValues: (previous?.vms ?? []).map { ($0.profile.id, $0) })
        let vms = try entries.map { profile -> VMStatus in
            let lock = vmLock(profile.id)
            // A checkpoint can take minutes. Keep publishing other VMs while it runs.
            guard lock.try() else { return byID[profile.id] ?? VMStatus(profile: profile, status: "starting") }
            defer { lock.unlock() }
            let state = try status(profile)
            if state.active { try? enforceTraceBudget(plan(profile.id)?.diagnostic) }
            return state
        }
        try recordSnapshot(vms)
    }

    private func publish(_ state: VMStatus? = nil, removing id: UUID? = nil) throws {
        snapshotRefresh.lock()
        defer { snapshotRefresh.unlock() }
        changed.lock()
        var vms = history.last?.vms ?? []
        changed.unlock()
        if let id { vms.removeAll { $0.profile.id == id } }
        if let state {
            if let index = vms.firstIndex(where: { $0.profile.id == state.profile.id }) { vms[index] = state }
            else { vms.append(state) }
        }
        try recordSnapshot(vms)
    }

    private func recordSnapshot(_ vms: [VMStatus]) throws {
        let data = try jsonData(vms)
        changed.lock()
        defer { changed.unlock() }
        guard snapshotData != data else { return }
        snapshotData = data
        history.append(LibrarySnapshot(epoch: epoch, revision: (history.last?.revision ?? 0) + 1, vms: vms))
        if history.count > 128 { history.removeFirst() }
        changed.broadcast()
    }

    func snapshot(after revision: UInt64?, epoch expected: UUID?) throws -> LibrarySnapshot {
        try refreshSnapshot()
        changed.lock()
        defer { changed.unlock() }
        guard let revision, expected == epoch, let first = history.first,
              revision < UInt64.max, revision + 1 >= first.revision else { return history.last! }
        let deadline = Date().addingTimeInterval(8)
        while history.last!.revision == revision && changed.wait(until: deadline) {}
        return history.first(where: { $0.revision == revision + 1 }) ?? history.last!
    }

    func respond(_ data: Data) -> Data {
        do {
            let request = try JSONDecoder().decode(VMRequest.self, from: data)
            let result = try execute(request)
            return try jsonData(ServiceReply(value: result))
        } catch {
            return (try? jsonData(ServiceReply(error: String(describing: error)))) ?? Data()
        }
    }

    private func execute(_ request: VMRequest) throws -> Data {
        let args = try request.parameters()
        switch request.operation {
        case .list, .changes:
            return try jsonData(snapshot(after: request.operation == .changes ? args["revision"] as? UInt64 : nil,
                                         epoch: (args["epoch"] as? String).flatMap(UUID.init(uuidString:))))
        case .create:
            registry.lock()
            defer { registry.unlock() }
            var entries = try profiles()
            let profile: VMProfile
            if let raw = args["profile"] {
                profile = try JSONDecoder().decode(VMProfile.self, from: JSONSerialization.data(withJSONObject: raw))
                if let backing = try? VMProfile.file(profile.machineImage),
                   let overlay = try? profile.overlayURL(), backing == overlay {
                    throw Failure("The base image and writable overlay must be separate files.")
                }
            } else {
                var new = VMProfile()
                if let template = args["template"] as? String {
                    new = try find(template)
                    new.id = UUID()
                    new.usbDevices = []
                }
                new.name = try requiredString(args, "name")
                if let path = args["machineImage"] as? String { new.machineImage = try VMProfile.file(path).path }
                guard !new.machineImage.isEmpty else { throw Failure("Choose a base machine image or template.") }
                if let apCPUs = args["apCPUs"] as? Int { new.apCPUs = apCPUs }
                if let micom = args["micom"] as? Bool { new.micom = micom }
                if let debugger = args["debugger"] as? Bool { new.debugger = debugger }
                if let paused = args["startPaused"] as? Bool { new.startPaused = paused }
                if let overlay = args["overlay"] as? String { new.overlay = overlay; _ = try new.overlayURL() }
                else { new.overlay = try defaultOverlay(new.id).path }
                profile = new
            }
            try validateProfile(profile)
            guard !entries.contains(where: { $0.id == profile.id }) else { throw Failure("VM ID already exists.") }
            entries.append(profile)
            try save(entries, to: DesktopPaths.profiles)
            let state = VMStatus(profile: profile)
            try publish(state)
            return try jsonData(state)
        default:
            break
        }
        let id = try find(request.selector).id
        if request.operation == .cancelWait {
            guard let token = (args["waitID"] as? String).flatMap(UUID.init(uuidString:)) else {
                throw Failure("Provide a wait ID.")
            }
            waits.interrupt(id.uuidString, reason: "cancelled", token: token)
            return try jsonData(["id": token])
        }
        if request.operation == .runUntil {
            return try runUntil(id.uuidString, expected: request.run, args: args)
        }
        if request.operation == .console {
            let live = try withVM(id) { profile in
                let state = try status(profile)
                guard request.run == nil || request.run?.caseInsensitiveCompare(state.run?.uuidString ?? "") == .orderedSame else { throw Failure("The run ID is stale.") }
                return try livePlan(profile, state: state)
            }
            let lock = consoleLocks[Int(UInt(bitPattern: id.hashValue) % UInt(consoleLocks.count))]
            guard lock.try() else { throw Failure("A console exchange is already in progress.") }
            defer { lock.unlock() }
            return try console(live.diagnostic, args: args)
        }
        return try withVM(id) { profile in
            let state = try status(profile)
            if let run = request.run, run.caseInsensitiveCompare(state.run?.uuidString ?? "") != .orderedSame { throw Failure("The run ID is stale. Refresh the VM state.") }
            switch request.operation {
            case .inspect:
                return try jsonData(state)
            case .start:
                let started = try startVM(profile, state: state, args: args)
                try publish(started)
                return try jsonData(started)
            case .stop:
                guard state.active, let plan = try plan(id) else { return try jsonData(state) }
                waits.interrupt(id.uuidString, reason: "user_stop")
                try Data().write(to: plan.stop, options: .atomic)
                if let lease = try workerLease(id) {
                    defer { try? lease.close() }
                    _ = try QMPClient(plan.files.qmp, timeout: 3).command("quit")
                }
                var stopping = state
                stopping.status = "stopping"
                try publish(stopping)
                return try jsonData(stopping)
            case .pause, .resume:
                let live = try livePlan(profile, state: state)
                if request.operation == .resume && waits.active(id.uuidString) { throw Failure("A diagnostic wait owns this run.") }
                let qmp = try QMPClient(live.files.qmp, timeout: 3)
                _ = try qmp.command(request.operation == .pause ? "stop" : "cont")
                if request.operation == .pause { waits.interrupt(id.uuidString, reason: "user_pause") }
                let observed = try status(profile)
                try publish(observed)
                return try jsonData(observed)
            case .update, .delete:
                try requireStopped(state)
                registry.lock()
                defer { registry.unlock() }
                var entries = try profiles()
                if request.operation == .update {
                    let updated = try JSONDecoder().decode(VMProfile.self, from: JSONSerialization.data(withJSONObject: args["profile"] ?? NSNull(), options: .fragmentsAllowed))
                    guard updated.id == id else { throw Failure("An update cannot change the VM ID.") }
                    try validateProfile(updated)
                    entries = entries.map { $0.id == id ? updated : $0 }
                } else {
                    entries.removeAll { $0.id == id }
                }
                try save(entries, to: DesktopPaths.profiles)
                if request.operation == .delete { try publish(removing: id) }
                else if let updated = entries.first(where: { $0.id == id }) { try publish(status(updated)) }
                return try jsonData(["id": id])
            case .fork:
                try requireStopped(state)
                let child = try VMStatus(profile: fork(profile, name: requiredString(args, "name")))
                try publish(child)
                return try jsonData(child)
            case .rememberUSB:
                guard state.active, request.run != nil, let raw = args["device"] else {
                    throw Failure("Choose an active run and a USB device.")
                }
                let entry = try JSONDecoder().decode(USBRememberedDevice.self, from: JSONSerialization.data(withJSONObject: raw))
                guard !profile.usbDevices.contains(where: {
                    $0.vendorID == entry.vendorID && $0.productID == entry.productID && $0.serial == entry.serial
                }) else { throw Failure("This device is already remembered.") }
                registry.lock()
                defer { registry.unlock() }
                var updated = profile
                updated.usbDevices.append(entry)
                try save(profiles().map { $0.id == id ? updated : $0 }, to: DesktopPaths.profiles)
                try publish(status(updated))
                return try jsonData(["id": id])
            case .resetOTP:
                try requireStopped(state)
                try Core.resetOTP(profile)
                return try jsonData(["id": id])
            case .read:
                guard let files = state.files else { throw Failure("This VM has no run logs.") }
                return try readStream(files.diagnostic, args: args)
            case .checkpoint:
                return try checkpoint(profile, state: state, args: args)
            default:
                let live = try livePlan(profile, state: state)
                return try control(request.operation, plan: live.diagnostic, args: args)
            }
        }
    }

    func withDiagnosticVM<T>(_ id: String, _ action: (DiagnosticState) throws -> T) throws -> T {
        guard let uuid = UUID(uuidString: id) else { throw Failure("Invalid VM ID.") }
        return try withVM(uuid) { profile in
            let state = try status(profile)
            return try action(DiagnosticState(status: state.status, run: plan(uuid)?.diagnostic))
        }
    }

    func withVM<T>(_ id: UUID, action: (VMProfile) throws -> T) throws -> T {
        let lock = vmLock(id)
        lock.lock()
        defer { lock.unlock() }
        return try action(find(id.uuidString))
    }

    func livePlan(_ profile: VMProfile, state: VMStatus) throws -> WorkerPlan {
        guard state.active, let plan = try plan(profile.id), plan.id == state.run else { throw Failure("The VM is stopped.") }
        return plan
    }

    private func validateProfile(_ profile: VMProfile) throws {
        guard !profile.name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              (1...4).contains(profile.apCPUs) else { throw Failure("Choose a VM name and one to four A53 CPUs.") }
        try profile.validateAudioAndStraps()
        if let image = profile.rearCamera?.imagePath { _ = try VMProfile.file(image) }
    }

    private func requireStopped(_ state: VMStatus) throws {
        guard !state.active else { throw Failure("Stop the VM before changing its library entry.") }
    }

    private func defaultOverlay(_ id: UUID) throws -> URL {
        let dir = DesktopPaths.virtualMachineStorage
        try fm.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir.appendingPathComponent("\(id).qcow2")
    }

    private func fork(_ source: VMProfile, name: String) throws -> VMProfile {
        let overlay = try source.overlayURL()
        guard let lease = try diskLease(overlay) else { throw Failure("Another VM owns this writable overlay.") }
        defer { try? lease.close() }
        var clone = source
        clone.id = UUID()
        clone.name = name
        clone.usbDevices = []
        // A sibling path preserves any relative qcow2 backing path in imported profiles.
        let destination = overlay.deletingLastPathComponent().appendingPathComponent("\(clone.id).qcow2")
        clone.overlay = destination.path
        let sourceOTP = DesktopPaths.otp(for: source.id)
        let otp = DesktopPaths.otp(for: clone.id)
        let state = otp.deletingLastPathComponent()
        let staging = destination.deletingLastPathComponent().appendingPathComponent(".fork-\(clone.id)")
        defer { try? fm.removeItem(at: staging) }
        var copiedOverlay = false
        var copiedState = false
        do {
            if fm.fileExists(atPath: overlay.path) {
                if clonefile(overlay.path, staging.path, 0) != 0 { try fm.copyItem(at: overlay, to: staging) }
                try fm.moveItem(at: staging, to: destination)
                copiedOverlay = true
            }
            var checkpoints = try SaveStateStore.read(for: source.id)
            for tag in Array(checkpoints.keys) where checkpoints[tag]?.overlayPath == overlay.path {
                checkpoints[tag]?.overlayPath = destination.path
            }
            if fm.fileExists(atPath: sourceOTP.path) || !checkpoints.isEmpty {
                try fm.createDirectory(at: state, withIntermediateDirectories: true)
                copiedState = true
                if fm.fileExists(atPath: sourceOTP.path) { try fm.copyItem(at: sourceOTP, to: otp) }
                if !checkpoints.isEmpty { try save(checkpoints, to: SaveStateStore.metadataURL(for: clone.id)) }
            }
            registry.lock()
            defer { registry.unlock() }
            try save(profiles() + [clone], to: DesktopPaths.profiles)
            return clone
        } catch {
            if copiedOverlay { try? fm.removeItem(at: destination) }
            if copiedState { try? fm.removeItem(at: state) }
            throw error
        }
    }

    func startVM(_ profile: VMProfile, state: VMStatus, args: [String: Any]) throws -> VMStatus {
        try requireStopped(state)
        let overlay = try profile.overlayURL()
        guard let disk = try diskLease(overlay) else { throw Failure("Another VM owns this writable overlay.") }
        // Check orphaned QEMU runs as well as worker-owned runs.
        do {
            defer { try? disk.close() }
            for other in try profiles() where other.id != profile.id && (try? other.overlayURL()) == overlay {
                guard try !status(other).active else { throw Failure("Another VM owns this writable overlay.") }
            }
        }
        let id = UUID()
        let files = RuntimeFiles(control: root.appendingPathComponent("r-\(id)"),
                                 logs: DesktopPaths.logs.appendingPathComponent("\(profile.id)-\(id)"))
        let passthrough = try (args["passthrough"].map {
            try JSONDecoder().decode([LaunchPassthrough].self, from: JSONSerialization.data(withJSONObject: $0))
        }) ?? []
        var effective = profile
        if let apCPUs = args["apCPUs"] as? Int { effective.apCPUs = apCPUs }
        if let micom = args["micom"] as? Bool { effective.micom = micom }
        if let debugger = args["debugger"] as? Bool { effective.debugger = debugger }
        if let paused = args["startPaused"] as? Bool {
            effective.startPaused = paused
            if paused && args["debugger"] == nil { effective.debugger = true }
        }
        if args["startPaused"] as? Bool == true && !effective.debugger {
            throw Failure("Pause at reset requires the debugger in this profile.")
        }
        try validateProfile(effective)
        let plan = WorkerPlan(id: id, profile: effective, files: files, runtime: runtime, bootROM: try bootROM(),
                              restore: args["restore"] as? String, passthrough: passthrough)
        let url = planURL(profile.id)
        try fm.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try fm.createDirectory(at: files.logs, withIntermediateDirectories: true,
                               attributes: [.posixPermissions: 0o700])
        try save(plan, to: url)
        do {
            let worker = try spawnSupervisor(executable, arguments: ["worker", url.path],
                                             log: files.logs.appendingPathComponent("worker.log"))
            let deadline = ProcessInfo.processInfo.systemUptime + 3
            while worker.isRunning && ProcessInfo.processInfo.systemUptime < deadline {
                guard let available = try workerLease(profile.id) else { break }
                try available.close()
                Thread.sleep(forTimeInterval: 0.01)
            }
        } catch {
            try save(WorkerExit(error: String(describing: error)), to: plan.exit)
            throw error
        }
        return try status(profile)
    }
}

private func decode<T: Decodable>(_ url: URL, as type: T.Type) throws -> T { try decode(url) }
