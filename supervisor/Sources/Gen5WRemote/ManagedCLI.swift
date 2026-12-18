import Foundation
import Gen5WControl

package func managedCLI(_ args: [String], client: SupervisorClient) throws {
    guard let command = args.first, let operation = [
        "ls": VMOperation.list, "inspect": .inspect, "create": .create, "start": .start, "stop": .stop,
        "pause": .pause, "resume": .resume, "fork": .fork, "rm": .delete, "read": .read,
        "capture": .capture, "until": .runUntil, "console": .console,
        "checkpoint": .checkpoint, "peripheral": .peripheral, "observe": .observe,
    ][command] else {
        throw Failure("Usage: gen5w vm ls | create JSON | inspect/start/stop/pause/resume/fork/rm/read/capture/until/console/checkpoint/peripheral/observe VM [JSON]")
    }
    let needsVM = operation != .list && operation != .create
    let values = Array(args.dropFirst())
    let minimum = needsVM || operation == .create ? 1 : 0
    let maximum = operation == .list ? 0 : needsVM ? 2 : 1
    guard (minimum...maximum).contains(values.count) else { throw Failure("Invalid arguments for vm \(command).") }
    let selector = needsVM ? values.first : nil
    let payload = needsVM ? values.dropFirst().first : values.first
    var arguments: [String: Any] = [:]
    if let payload {
        guard let object = try JSONSerialization.jsonObject(with: Data(payload.utf8)) as? [String: Any] else {
            throw Failure("Provide a JSON object for VM arguments.")
        }
        arguments = object
    }
    let run = try takeRunID(from: &arguments)
    if operation == .runUntil, let action = arguments["action"] as? String, action == "pause" || action == "resume" {
        let data = try client.raw(VMRequest(action == "pause" ? .pause : .resume, vm: selector, expectedRun: run))
        FileHandle.standardOutput.write(data + Data([10]))
        return
    }
    let result = try client.raw(VMRequest(operation, vm: selector, expectedRun: run, arguments: arguments), timeout: 630)
    FileHandle.standardOutput.write(result + Data([10]))
}

func takeRunID(from args: inout [String: Any]) throws -> String? {
    guard let raw = args.removeValue(forKey: "run") else { return nil }
    guard let text = raw as? String, (1...128).contains(text.utf8.count) else {
        throw Failure("Invalid run ID.")
    }
    return text
}
