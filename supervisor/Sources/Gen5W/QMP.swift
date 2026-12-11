import Foundation
import Gen5WControl

// Keep the lock when stopped so another launch cannot invalidate that observation.
func stoppedLock(_ root: URL) throws -> BundleLock? {
    do { return try BundleLock(root) }
    catch is BundleBusy { return nil }
}

func control(_ root: URL, action: String) throws {
    let manifest = try readManifest(root)
    if let lock = try stoppedLock(root) {
        defer { withExtendedLifetime(lock) {} }
        if action == "reset" { throw Failure("cannot reset a stopped bundle") }
        if action == "status" {
            let data = try JSONSerialization.data(withJSONObject:
                ["id": manifest.id, "state": "stopped", "scope": manifest.kind], options: [.sortedKeys])
            FileHandle.standardOutput.write(data + Data([10]))
        } else {
            try emit(["event": "runtime-stopped", "alreadyStopped": true,
                      "consistency": "unknown", "scope": manifest.kind])
        }
        return
    }
    let client = try QMPClient(root.appendingPathComponent("execution/qmp.sock").path)
    switch action {
    case "status":
        guard let status = try client.command("query-status") as? [String: Any],
              let state = status["status"] as? String else { throw Failure("invalid QMP status") }
        let data = try JSONSerialization.data(withJSONObject:
            ["id": manifest.id, "state": state, "scope": manifest.kind], options: [.sortedKeys])
        FileHandle.standardOutput.write(data + Data([10]))
    case "reset":
        _ = try client.command("system_reset")
        try emit(["event": "runtime-reset-requested", "reset": "warm", "scope": manifest.kind])
    case "stop":
        _ = try client.command("quit")
        // An acknowledgement alone does not prove storage writers have stopped.
        let deadline = ProcessInfo.processInfo.systemUptime + 5
        while true {
            if let lock = try stoppedLock(root) {
                defer { withExtendedLifetime(lock) {} }
                try emit(["event": "runtime-stopped", "alreadyStopped": false,
                          "consistency": "forced-power-off", "scope": manifest.kind])
                return
            }
            guard ProcessInfo.processInfo.systemUptime < deadline else {
                throw Failure("QMP quit acknowledged but bundle writer lock is still held")
            }
            Thread.sleep(forTimeInterval: 0.02)
        }
    default: throw Failure("unknown control action")
    }
}
