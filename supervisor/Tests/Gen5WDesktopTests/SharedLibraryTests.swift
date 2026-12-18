import Gen5WRemote
import Foundation
import Gen5WControl
import Gen5WService
import Testing
@testable import Gen5WDesktop

@Test @MainActor func desktopFollowsSupervisorLifecycle() async throws {
    let env = ProcessInfo.processInfo.environment
    guard let helper = env["GEN5W_SHARED_TEST_CLI"],
          let root = env["GEN5W_SUPERVISOR_HOME"],
          env["GEN5W_SUPERVISOR_DIR"] != nil, env["GEN5W_QEMU_DIR"] != nil else { return }
    let fm = FileManager.default
    try fm.createDirectory(atPath: root, withIntermediateDirectories: true)
    let base = URL(fileURLWithPath: root).appendingPathComponent(UUID().uuidString + ".raw")
    try Data().write(to: base, options: .withoutOverwriting)
    let file = try FileHandle(forWritingTo: base)
    try file.truncate(atOffset: 32 * 1024 * 1024 * 1024)
    try file.close()

    let client = SupervisorClient(executable: URL(fileURLWithPath: helper))
    let desktop = VMLibrary(supervisor: client)
    let created: VMStatus = try await Task.detached {
        try client.call(VMRequest(.create, arguments: [
            "name": "Shared lifecycle test", "machineImage": base.path,
            "debugger": true, "startPaused": true, "micom": false,
        ]))
    }.value
    let id = created.profile.id
    let selector = id.uuidString
    defer {
        _ = try? client.raw(VMRequest(.stop, vm: selector))
    }

    try await observe { desktop.profiles.contains { $0.id == id } }
    let launched: VMStatus = try await Task.detached { try client.call(VMRequest(.start, vm: selector)) }.value
    let run = try #require(launched.run)
    try await observe { desktop.sessions[id]?.ready == true && desktop.sessions[id]?.paused == true }
    let reopened = VMLibrary(supervisor: client)
    try await observe { reopened.sessions[id]?.run == run }

    let control = try #require(reopened.sessions[id]?.control)
    try await control.setPaused(false)
    try await observe { desktop.sessions[id]?.status == "running" }
    try await control.setPaused(true)
    let paused: VMStatus = try client.call(VMRequest(.inspect, vm: selector))
    #expect(paused.status == "paused")
    #expect(paused.run == run)

    var alias = created.profile
    alias.id = UUID()
    alias.name = "Conflicting overlay"
    _ = try client.raw(VMRequest(.create, arguments: ["profile": jsonObject(alias)]))
    #expect(throws: Failure.self) {
        try client.raw(VMRequest(.start, vm: alias.id.uuidString))
    }
    _ = try client.raw(VMRequest(.delete, vm: alias.id.uuidString))

    let session = try #require(reopened.sessions[id])
    reopened.powerOff(session)
    try await observe { desktop.sessions[id] == nil && reopened.sessions[id] == nil }
    let forked: VMStatus = try client.call(VMRequest(.fork, vm: selector, arguments: ["name": "Fork"]))
    try await observe { desktop.profiles.contains { $0.id == forked.profile.id } }
    #expect(forked.profile.overlay != created.profile.overlay)
    _ = try client.raw(VMRequest(.delete, vm: selector))
    _ = try client.raw(VMRequest(.delete, vm: forked.profile.id.uuidString))
    try await observe { !desktop.profiles.contains { $0.id == id || $0.id == forked.profile.id } }
}

@MainActor private func observe(_ condition: () -> Bool) async throws {
    let deadline = ContinuousClock.now.advanced(by: .seconds(12))
    while !condition() {
        guard ContinuousClock.now < deadline else {
            throw Failure("The desktop did not receive the expected supervisor state.")
        }
        try await Task.sleep(for: .milliseconds(50))
    }
}
