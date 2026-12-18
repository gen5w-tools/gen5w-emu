import Gen5WRemote
import CryptoKit
import Darwin
import Foundation
import Gen5WControl
import Gen5WCore

struct WorkerPlan: Codable, Sendable {
    let id: UUID
    let profile: VMProfile
    let files: RuntimeFiles
    let runtime: URL
    let bootROM: String
    let restore: String?
    let passthrough: [LaunchPassthrough]

    var diagnostic: DiagnosticRun {
        DiagnosticRun(id: id.uuidString, apCPUs: profile.apCPUs, debugger: profile.debugger, files: files.diagnostic)
    }

    var media: URL { files.logs.appendingPathComponent("usb-storage.json") }
    var pid: URL { files.logs.appendingPathComponent("qemu.pid.json") }
    var ready: URL { files.logs.appendingPathComponent("runtime.json") }
    var exit: URL { files.logs.appendingPathComponent("exit.json") }
    var stop: URL { files.logs.appendingPathComponent("stop-requested") }
}

struct WorkerExit: Codable {
    var error: String?
}

func workerLease(_ id: UUID) throws -> FileHandle? {
    try SupervisorSocket.lease(SupervisorSocket.runtimeDirectory().appendingPathComponent("live-\(id)"))
}

func diskLease(_ path: URL) throws -> FileHandle? {
    let root = try SupervisorSocket.runtimeDirectory()
    // Hash the canonical path. QEMU's own block layer also checks file identity.
    let digest = SHA256.hash(data: Data(path.path.utf8)).map { String(format: "%02x", $0) }.joined()
    return try SupervisorSocket.lease(root.appendingPathComponent("disk-\(digest)"))
}

package func runWorker(_ planPath: String) throws {
    _ = setsid()
    let planURL = URL(fileURLWithPath: planPath)
    let plan: WorkerPlan = try decode(planURL)
    guard let live = try workerLease(plan.profile.id) else { throw Failure("VM already has a worker.") }
    defer { try? live.close() }
    let current: WorkerPlan = try decode(planURL)
    guard current.id == plan.id else { return }
    let fm = FileManager.default
    var result = WorkerExit()
    defer {
        try? save(result, to: plan.exit)
        try? fm.removeItem(at: plan.files.control)
    }
    do {
        guard let disk = try diskLease(plan.profile.overlayURL()) else {
            throw Failure("Another VM owns this writable eMMC overlay.")
        }
        defer { try? disk.close() }
        if fm.fileExists(atPath: plan.stop.path) { return }
        let (process, files) = try Core.launch(plan.profile, runtime: plan.runtime, bootROM: plan.bootROM,
                                              restore: plan.restore, passthrough: plan.passthrough,
                                              plannedFiles: plan.files)
        defer {
            if process.isRunning { process.terminate(); process.waitUntilExit() }
            if let child = files.micomProcess, child.isRunning { child.terminate(); child.waitUntilExit() }
        }
        try save(process.processIdentifier, to: plan.pid)
        try save(files, to: plan.ready)
        var terminating = false
        while process.isRunning {
            if !terminating && fm.fileExists(atPath: plan.stop.path) {
                terminating = true
                do { _ = try QMPClient(files.qmp, timeout: 2).command("quit") }
                catch { if process.isRunning { process.terminate() } }
            }
            Thread.sleep(forTimeInterval: 0.1)
        }
        if process.terminationStatus != 0 && !terminating {
            result.error = "QEMU exited with status \(process.terminationStatus). See \(files.hostLog.path)."
        }
    } catch {
        result.error = String(describing: error)
    }
}
