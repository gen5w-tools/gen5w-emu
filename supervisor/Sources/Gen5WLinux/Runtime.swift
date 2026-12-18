import CLinux
import Foundation
import Gen5WControl
import Gen5WCore
import Gen5WRemote
import Glibc
import Synchronization

struct RunRecord: Codable {
    let id: String
    let control: String
    let started: String
    let snapshot: String?
    let runtime_sha256: String?
    let rom_sha256: String?
    let configuration: [String: String]?
    var effectiveConfig: VMConfig? = nil
    var overlayPath: String? = nil

    func socket(_ name: String) -> String { control + "/" + name }

    var identity: SaveStateMetadata? {
        guard let runtime_sha256, let rom_sha256, let configuration,
              !runtime_sha256.isEmpty, !rom_sha256.isEmpty else { return nil }
        let creation = ISO8601DateFormatter().date(from: started)?.timeIntervalSince1970 ?? 0
        return SaveStateMetadata(created: Int64(creation),
                                 runtimeSHA256: runtime_sha256, romSHA256: rom_sha256,
                                 configuration: configuration, overlayPath: overlayPath)
    }
}

struct RunExit: Codable {
    let ended: String
    let error: String?
}

func withCArguments<T>(_ argv: [String], _ work: (UnsafeMutablePointer<UnsafeMutablePointer<CChar>?>) throws -> T) rethrows -> T {
    var pointers = argv.map { strdup($0) }
    defer { pointers.forEach { free($0) } }
    pointers.append(nil)
    return try pointers.withUnsafeMutableBufferPointer { try work($0.baseAddress!) }
}

func runningBinary() -> String {
    URL(fileURLWithPath: "/proc/self/exe").resolvingSymlinksInPath().path
}

func uptime() -> TimeInterval { ProcessInfo.processInfo.systemUptime }

func tail(_ url: URL, count: Int) throws -> String {
    let handle = try FileHandle(forReadingFrom: url)
    defer { try? handle.close() }
    let end = try handle.seekToEnd()
    try handle.seek(toOffset: end - min(end, UInt64(count)))
    return String(decoding: try handle.read(upToCount: count) ?? Data(), as: UTF8.self)
}

extension Store {
    func latest(_ id: String) throws -> RunRecord? {
        let path = url("vms", id, "latest.json")
        return fm.fileExists(atPath: path.path) ? try readJSON(path) : nil
    }

    func status(_ vm: VMRecord) throws -> [String: Any] {
        var result = try jsonObject(vm) as! [String: Any]
        result["status"] = "stopped"
        guard let run = try latest(vm.id) else { return result }
        let logDir = logs(vm.id, run)
        result["run"] = run.id
        result["started"] = run.started
        result["log_dir"] = logDir.path
        let stopping = fm.fileExists(atPath: logDir.appendingPathComponent("stop-requested").path)
        guard try live(vm.id) else {
            let path = logDir.appendingPathComponent("exit.json")
            let error: String?
            if fm.fileExists(atPath: path.path) {
                error = try readJSON(path, as: RunExit.self).error.flatMap { $0.isEmpty ? nil : $0 }
            } else {
                error = "VM worker exited without recording a result"
            }
            if let error {
                result["status"] = "failed"
                result["error"] = error
            }
            return result
        }
        do {
            let client = try QMPClient(run.socket("qmp"), timeout: 1)
            let state = try GuestControl.status(client)
            result["qemu_status"] = state
            result["status"] = stopping ? "stopping" : normalizedStatus(state)
            var endpoints = ["qmp": run.socket("qmp"), "uart0": run.socket("uart0"), "uart5": run.socket("uart5")]
            let config = run.effectiveConfig ?? vm.config
            if config.debugger { endpoints["gdb"] = run.socket("gdb") }
            if config.vnc { endpoints["vnc"] = run.socket("vnc") }
            if let socket = try? GuestControl.adb(client) { endpoints["adb"] = socket.address }
            if (try? GuestControl.hasUSBAttached(client)) == true {
                result["usb"] = fm.fileExists(atPath: run.socket("usb-redir.pid")) ? "passthrough" : "storage"
            }
            result["endpoints"] = endpoints
        } catch {
            result["status"] = stopping ? "stopping" :
                (fm.fileExists(atPath: logDir.appendingPathComponent("ready").path) ? "unreachable" : "starting")
            result["error"] = String(describing: error)
        }
        return result
    }

    func withQMP<T>(_ id: String, timeout: TimeInterval = 5, expected: String? = nil,
                    _ action: (VMRecord, RunRecord, QMPClient) throws -> T) throws -> T {
        try locked(id) {
            let vm = try vm(id)
            let latest = try latest(id)
            try validateRun(latest, expected: expected)
            guard try live(id), let run = latest else { throw Failure("VM \(id) is stopped.") }
            let client = try QMPClient(run.socket("qmp"), timeout: 3)
            client.setTimeout(timeout)
            return try action(vm, run, client)
        }
    }

    func requestStop(_ id: String, expected: String? = nil, beforeStop: () -> Void = {}) throws -> Bool {
        try locked(id) {
            _ = try vm(id)
            let run = try latest(id)
            try validateRun(run, expected: expected)
            guard try live(id), let run else { return false }
            beforeStop()
            try Data().write(to: logs(id, run).appendingPathComponent("stop-requested"), options: .atomic)
            // Workers already live during a supervisor upgrade may predate the stop marker.
            if run.effectiveConfig == nil { stopLegacyWorker(run) }
            return true
        }
    }

    func stopLegacyWorker(_ run: RunRecord) {
        if let qmp = try? QMPClient(run.socket("qmp"), timeout: 0.5) { _ = try? qmp.command("quit") }
    }

    func stop(_ id: String, beforeStop: () -> Void = {}) throws {
        let run = try latest(id)
        guard try requestStop(id, expected: run?.id, beforeStop: beforeStop) else { throw Failure("VM \(id) is stopped.") }
        let deadline = uptime() + 15
        while try live(id), try latest(id)?.id == run?.id {
            guard uptime() < deadline else { throw Failure("VM did not stop before the deadline.") }
            Thread.sleep(forTimeInterval: 0.06)
        }
    }

    func start(_ id: String, restore: String?, overrides: [String: Any] = [:],
               expected: String? = nil, waitUntilReady: Bool = true) throws -> [String: Any] {
        let (vm, run, logPath) = try locked(id) { () -> (VMRecord, RunRecord, URL) in
            var vm = try self.vm(id)
            try validateRun(latest(id), expected: expected)
            try vm.config.applyOverrides(overrides)
            try validateMicom(vm)
            let lease: FileHandle
            do { lease = try self.lease(id) } catch is LeaseBusy { throw Failure("VM \(id) is already active.") }
            defer { try? lease.close() }
            let image = try image(vm.image)
            let base = imagePath(image)
            let qemu = try HostTools.executable("qemu-system-aarch64")
            let tool = try HostTools.executable("qemu-img")
            let rom = try HostTools.resolveBootROM(override: vm.config.rom, qemu: qemu)
            let otp = url("vms", id, "OTP.bin")
            try sizedFile(rom, size: 128 * 1024)
            try sizedFile(otp, size: 64 * 1024)
            let info = try MachineImage.inspect(tool, base)
            try info.validateStandalone()
            guard info.format == image.format, info.virtualSize == image.virtual_size else {
                throw Failure("Image \(image.id) no longer matches the registered format or size.")
            }
            let overlay = try validatedOverlay(vm, base: base)
            let diskLock = try diskLease(overlay)
            defer { try? diskLock.close() }
            try MachineImage.prepareOverlay(overlay, backing: base, using: tool, relativeBacking: true)
            let identity = try checkpointIdentity(vm, qemu: qemu)
            if let restore {
                try GuestControl.validateSnapshotName(restore)
                guard try offlineSnapshots(overlay, qemu: tool).contains(where: { $0["name"] as? String == restore }) else {
                    throw Failure("Checkpoint \(restore) does not exist in VM \(id).")
                }
                try validateRestore(vm, tag: restore, identity: identity)
            }

            let runID = UUID().uuidString
            let control = "/tmp/g5w-" + UUID().uuidString
            let run = RunRecord(id: runID, control: control, started: timestamp(), snapshot: restore,
                                runtime_sha256: identity.runtimeSHA256, rom_sha256: identity.romSHA256,
                                configuration: identity.configuration, effectiveConfig: vm.config, overlayPath: overlay.path)
            let logDir = logs(id, run)
            try directory(logDir)
            try directory(URL(fileURLWithPath: control))
            var launched = false
            defer { if !launched { try? fm.removeItem(atPath: control) } }
            let logPath = logDir.appendingPathComponent("host.log")
            let logFD = open(logPath.path, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0o600)
            guard logFD >= 0 else { throw fileError(logPath.path) }
            defer { _ = close(logFD) }
            try writeJSON(run, to: url("vms", id, "latest.json"))
            var pid: pid_t = 0
            let result = withCArguments([runningBinary(), "__run", home.path, id, qemu.path]) {
                gen5w_spawn_worker($0, lease.fileDescriptor, diskLock.fileDescriptor, logFD, &pid)
            }
            guard result == 0 else {
                let failure = fileError("Start VM worker", result)
                try writeJSON(RunExit(ended: timestamp(), error: failure.description), to: logDir.appendingPathComponent("exit.json"))
                throw failure
            }
            launched = true
            return (vm, run, logPath)
        }
        guard waitUntilReady else { return try status(vm) }
        let logDir = logs(id, run)
        let timeout: TimeInterval = restore != nil ? 600 : (run.configuration?["micom_mode"] == "firmware" ? 150 : 60)
        let deadline = uptime() + timeout
        do {
            while !fm.fileExists(atPath: logDir.appendingPathComponent("ready").path) {
                if let exit = try? readJSON(logDir.appendingPathComponent("exit.json"), as: RunExit.self) {
                    throw Failure(exit.error ?? "QEMU exited before it became ready.")
                }
                guard uptime() < deadline, try live(id), gen5w_should_shutdown() == 0 else {
                    throw Failure("QEMU did not become ready.")
                }
                Thread.sleep(forTimeInterval: 0.06)
            }
        } catch {
            _ = try? requestStop(id, expected: run.id)
            let details = (try? tail(logPath, count: 4096))?.trimmingCharacters(in: .whitespacesAndNewlines)
            let message = details.flatMap { $0.isEmpty ? nil : $0 } ?? String(describing: error)
            throw Failure("QEMU startup failed: \(message) (see \(logPath.path))")
        }
        return try status(vm)
    }

    func worker(_ id: String, qemu binary: URL) throws {
        guard fcntl(3, F_SETFD, FD_CLOEXEC) == 0, fcntl(4, F_SETFD, FD_CLOEXEC) == 0 else {
            throw fileError("Worker lease")
        }
        defer { _ = close(3); _ = close(4) }
        guard let run = try latest(id) else { throw Failure("VM has no launch record.") }
        let logDir = logs(id, run)
        let micomDir = logDir.appendingPathComponent("micom")
        let exitPath = logDir.appendingPathComponent("exit.json")
        defer { try? fm.removeItem(atPath: run.control) }
        let stopping = logDir.appendingPathComponent("stop-requested")
        func stopRequested() -> Bool {
            gen5w_should_shutdown() != 0 || fm.fileExists(atPath: stopping.path)
        }
        do {
            var vm = try self.vm(id)
            vm.config = run.effectiveConfig ?? vm.config
            let c = vm.config
            let flash = micomFlash(vm)
            let help = String(decoding: try MachineImage.run(binary, ["-machine", "\(QEMUMachine.name),help"]), as: UTF8.self)
            guard help.contains("r5-otp-persistent") else { throw Failure("The QEMU runtime lacks persistent per-VM OTP support.") }
            if c.microphone_source != nil && !help.contains("microphone-audiodev=") {
                throw Failure("Rebuild the QEMU runtime to enable I2S microphone input.")
            }
            if c.rear_camera?.requiresCameraOption == true && !help.contains("rear-camera-image=") {
                throw Failure("Rebuild the QEMU runtime to configure the rear camera.")
            }
            let rom = try HostTools.resolveBootROM(override: c.rom, qemu: binary)
            let arguments = c.machine(firmwareMicom: flash != nil).arguments(rom: rom, otp: url("vms", id, "OTP.bin"),
                overlay: overlay(vm), control: URL(fileURLWithPath: run.control), logs: logDir,
                micomOutput: micomDir, vnc: c.vnc ? run.socket("vnc") : nil, adb: help.contains("usb-adb-chardev="),
                debugger: c.debugger, paused: c.start_paused, restore: run.snapshot)
                + ["-D", logDir.appendingPathComponent("trace.log").path]
            let qemu = child(binary, arguments)
            var micom: Process?
            defer {
                stopUSBRedirWorker(in: run)
                terminate(qemu)
                if let micom { terminate(micom) }
            }
            let toMicom = Pipe()
            let fromMicom = Pipe()
            if let flash {
                try directory(micomDir)
                let log = logDir.appendingPathComponent("micom.log")
                try Data().write(to: log, options: .withoutOverwriting)
                let output = try FileHandle(forWritingTo: log)
                defer { try? output.close() }
                let firmware = MicomCompanion(flash: flash,
                    vehicleEvents: c.micom_vehicle_events.map { URL(fileURLWithPath: $0) },
                    adcSample: c.micom_adc_sample)
                let peer = child(try HostTools.executable("gen5w-micom"), firmware.arguments(output: micomDir))
                peer.standardInput = toMicom
                peer.standardOutput = fromMicom
                peer.standardError = output
                try peer.run()
                micom = peer
                try MicomCompanion.waitForUART(peer, output: micomDir, log: log) {
                    stopRequested()
                }
                qemu.standardInput = fromMicom
                qemu.standardOutput = toMicom
            }
            guard !stopRequested() else {
                try writeJSON(RunExit(ended: timestamp(), error: nil), to: exitPath)
                return
            }
            try qemu.run()
            // Close only the parent's copies. The children own their redirected ends.
            for pipe in [toMicom, fromMicom] {
                try? pipe.fileHandleForReading.close()
                try? pipe.fileHandleForWriting.close()
            }
            var ready = false
            while qemu.isRunning && !stopRequested() {
                if micom?.isRunning == false {
                    Thread.sleep(forTimeInterval: 0.25)
                    if qemu.isRunning { throw Failure("MICOM companion exited while QEMU was running.") }
                    break
                }
                if !ready,
                   let state = try? GuestControl.status(QMPClient(run.socket("qmp"), timeout: 0.5)), state != "restore-vm" {
                    try Data().write(to: logDir.appendingPathComponent("ready"), options: .withoutOverwriting)
                    ready = true
                }
                Thread.sleep(forTimeInterval: 0.06)
            }
            if stopRequested(), qemu.isRunning {
                if let qmp = try? QMPClient(run.socket("qmp"), timeout: 2), (try? qmp.command("quit")) != nil {
                    let deadline = uptime() + 5
                    while qemu.isRunning && uptime() < deadline { Thread.sleep(forTimeInterval: 0.05) }
                }
                terminate(qemu)
            }
            if !stopRequested(), qemu.terminationStatus != 0 {
                throw Failure("QEMU exited with status \(qemu.terminationStatus).")
            }
            try writeJSON(RunExit(ended: timestamp(), error: nil), to: exitPath)
        } catch {
            let message = stopRequested() ? nil : String(describing: error)
            try writeJSON(RunExit(ended: timestamp(), error: message), to: exitPath)
            if message != nil { throw error }
        }
    }

    func attachHostUSB(_ id: String, spec: String) throws -> [String: Any] {
        let device = try USBHostDiscovery.resolveDevice(spec)
        return try withQMP(id, timeout: 15) { _, run, qmp in
            if try GuestControl.hasUSBAttached(qmp) {
                throw Failure("Eject the currently attached USB device before attaching another.")
            }
            stopUSBRedirWorker(in: run)
            let socketPath = run.socket("usb-redir")
            let pidPath = run.socket("usb-redir.pid")
            let readyPath = run.socket("usb-redir.ready")
            try? fm.removeItem(atPath: socketPath)
            try? fm.removeItem(atPath: pidPath)
            try? fm.removeItem(atPath: readyPath)

            let worker = Process()
            worker.executableURL = URL(fileURLWithPath: runningBinary())
            worker.arguments = [
                "__usbredir", socketPath,
                String(device.bus), String(device.address),
                String(device.vendorID), String(device.productID),
                String(device.speed.rawValue), readyPath,
            ]
            worker.standardInput = FileHandle.nullDevice
            worker.standardOutput = FileHandle.nullDevice
            worker.standardError = FileHandle.nullDevice
            try worker.run()
            try Data("\(worker.processIdentifier)\n".utf8).write(to: URL(fileURLWithPath: pidPath), options: .atomic)

            let deadline = uptime() + 5
            while uptime() < deadline {
                if fm.fileExists(atPath: readyPath), fm.fileExists(atPath: socketPath) {
                    break
                }
                if !worker.isRunning {
                    let err = (try? String(contentsOfFile: readyPath, encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines)
                    try? fm.removeItem(atPath: pidPath)
                    try? fm.removeItem(atPath: readyPath)
                    throw Failure(err?.isEmpty == false ? err! : "USB redirection worker exited unexpectedly.")
                }
                Thread.sleep(forTimeInterval: 0.05)
            }
            guard fm.fileExists(atPath: socketPath) else {
                _ = kill(worker.processIdentifier, SIGTERM)
                try? fm.removeItem(atPath: pidPath)
                try? fm.removeItem(atPath: readyPath)
                throw Failure("Timed out waiting for USB redirection socket.")
            }
            do {
                try GuestControl.attachPassthroughUSB(qmp, socketPath: socketPath, speed: device.speed)
            } catch {
                stopUSBRedirWorker(in: run)
                throw error
            }
            return [
                "id": id,
                "device": device.displayName,
                "vid_pid": device.vidPid,
                "speed": device.speed.label,
                "bus": device.speed.targetBus,
            ]
        }
    }
}

func stopUSBRedirWorker(in run: RunRecord) {
    let pidPath = run.socket("usb-redir.pid")
    if let text = try? String(contentsOfFile: pidPath, encoding: .utf8),
       let pid = Int32(text.trimmingCharacters(in: .whitespacesAndNewlines)), pid > 0 {
        _ = kill(pid, SIGTERM)
        let deadline = uptime() + 2
        while uptime() < deadline, kill(pid, 0) == 0 {
            Thread.sleep(forTimeInterval: 0.05)
        }
        if kill(pid, 0) == 0 {
            _ = kill(pid, SIGKILL)
        }
    }
    try? FileManager.default.removeItem(atPath: pidPath)
    try? FileManager.default.removeItem(atPath: run.socket("usb-redir.ready"))
    try? FileManager.default.removeItem(atPath: run.socket("usb-redir"))
}

func runUSBRedirWorker(socketPath: String, bus: UInt8, address: UInt8,
                       vendorID: UInt16, productID: UInt16,
                       speed: USBDeviceSpeed, readyPath: String) throws {
    let dev = HostUSBDeviceInfo(
        bus: bus, address: address, port: 0, speed: speed,
        vendorID: vendorID, productID: productID, bcdDevice: 0, deviceClass: 0,
        manufacturer: "", product: "", serial: ""
    )
    let disconnected = Atomic(false)

    do {
        let server = try LibUSBRedirServer(socketPath: socketPath, device: dev) { _ in
            disconnected.store(true, ordering: .relaxed)
        }
        defer { server.stop() }
        try Data("ok\n".utf8).write(to: URL(fileURLWithPath: readyPath), options: .atomic)
        while gen5w_should_shutdown() == 0 && !disconnected.load(ordering: .relaxed) {
            Thread.sleep(forTimeInterval: 0.1)
        }
    } catch {
        try? Data(String(describing: error).utf8).write(to: URL(fileURLWithPath: readyPath), options: .atomic)
        throw error
    }
}

private func child(_ binary: URL, _ arguments: [String]) -> Process {
    let child = Process()
    child.executableURL = URL(fileURLWithPath: runningBinary())
    child.arguments = ["__child", String(getpid()), binary.path] + arguments
    child.standardInput = FileHandle.nullDevice
    return child
}

private func terminate(_ child: Process) {
    guard child.isRunning else { return }
    child.terminate()
    let deadline = uptime() + 5
    while child.isRunning && uptime() < deadline { Thread.sleep(forTimeInterval: 0.05) }
    if child.isRunning { _ = kill(child.processIdentifier, SIGKILL) }
    child.waitUntilExit()
}

func normalizedStatus(_ qemu: String) -> String {
    ["prelaunch", "debug", "restore-vm", "suspended"].contains(qemu) ? "paused" : qemu
}

extension Store {
    func diagnosticFiles(_ id: String, _ run: RunRecord) -> DiagnosticFiles {
        let logs = logs(id, run)
        let hostLog = logs.appendingPathComponent("host.log")
        return DiagnosticFiles(control: URL(fileURLWithPath: run.control), logs: logs, hostLog: hostLog,
                               micomOutput: logs.appendingPathComponent("micom"),
                               traceFile: run.effectiveConfig == nil ? hostLog : nil)
    }

    func diagnosticRun(_ vm: VMRecord, _ run: RunRecord) -> DiagnosticRun {
        let config = run.effectiveConfig ?? vm.config
        return DiagnosticRun(id: run.id, apCPUs: config.cpus, debugger: config.debugger, files: diagnosticFiles(vm.id, run))
    }
}

extension VMConfig {
    mutating func applyOverrides(_ overrides: [String: Any]) throws {
        if overrides["apCPUs"] != nil {
            cpus = try boundedInt(overrides, "apCPUs", default: cpus, range: 1...4)
        }
        if let value = overrides["micom"] as? Bool { micom = value }
        if let value = overrides["debugger"] as? Bool { debugger = value }
        if let value = overrides["startPaused"] as? Bool {
            start_paused = value
            if value && overrides["debugger"] == nil { debugger = true }
            if value && !debugger { throw Failure("Pause at reset requires the debugger in this profile.") }
        }
    }
}

func validateRun(_ run: RunRecord?, expected: String?) throws {
    if let expected, run?.id.caseInsensitiveCompare(expected) != .orderedSame {
        throw Failure("The run ID is stale. Refresh the VM state.")
    }
}
