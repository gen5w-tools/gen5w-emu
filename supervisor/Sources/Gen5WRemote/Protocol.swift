#if os(macOS)
import Darwin
#else
import Glibc
#endif
import Foundation
import Gen5WControl

package enum VMOperation: String, Codable, Sendable {
    case list, changes, inspect, create, update, delete, fork, resetOTP, rememberUSB, native
    case start, stop, pause, resume, runUntil, cancelWait, read, console, capture, observe, checkpoint, peripheral
}

package struct VMRequest: Codable, Sendable {
    let version = 1
    package let operation: VMOperation
    package var selector: String?
    package var run: String?
    var arguments: Data?

    private enum CodingKeys: String, CodingKey { case version, operation, selector, run, arguments }

    package init(_ operation: VMOperation, vm: String? = nil, run: UUID? = nil,
                 arguments: [String: Any] = [:]) throws {
        try self.init(operation, vm: vm, expectedRun: run?.uuidString, arguments: arguments)
    }

    package init(_ operation: VMOperation, vm: String?, expectedRun: String?,
                 arguments: [String: Any] = [:]) throws {
        self.operation = operation
        selector = vm
        run = expectedRun
        self.arguments = arguments.isEmpty ? nil : try JSONSerialization.data(withJSONObject: arguments)
    }

    package init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        guard try container.decode(Int.self, forKey: .version) == version else {
            throw Failure("Unsupported supervisor protocol version.")
        }
        operation = try container.decode(VMOperation.self, forKey: .operation)
        selector = try container.decodeIfPresent(String.self, forKey: .selector)
        run = try container.decodeIfPresent(String.self, forKey: .run)
        arguments = try container.decodeIfPresent(Data.self, forKey: .arguments)
    }

    package func parameters() throws -> [String: Any] {
        guard let arguments else { return [:] }
        return try JSONSerialization.jsonObject(with: arguments) as? [String: Any] ?? [:]
    }
}

package struct ServiceReply: Codable {
    var value: Data?
    var error: String?

    package init(value: Data? = nil, error: String? = nil) {
        self.value = value
        self.error = error
    }
}

package func jsonData(_ value: some Encodable) throws -> Data {
    let encoder = JSONEncoder()
    encoder.outputFormatting = .sortedKeys
    return try encoder.encode(value)
}

package func jsonObject(_ value: some Encodable) throws -> Any {
    try JSONSerialization.jsonObject(with: jsonData(value))
}

package struct SupervisorClient: Sendable {
    private let executable: URL?
    private let namespace: String?
    private let launchArguments: [String]

    package init(executable: URL? = nil, namespace: String? = nil, launchArguments: [String] = ["serve"]) {
        self.executable = executable
        self.namespace = namespace
        self.launchArguments = launchArguments
    }

    package func raw(_ request: VMRequest, timeout: Int = 30) throws -> Data {
        let root = try SupervisorSocket.runtimeDirectory(namespace: namespace)
        let endpoint = root.appendingPathComponent("control.sock")
        // Only retry connection establishment. An unacknowledged mutation may have committed.
        let fd: Int32
        do {
            fd = try SupervisorSocket.connect(endpoint, timeout: timeout)
        } catch {
            guard let executable else { throw error }
            try spawnSupervisor(executable, arguments: launchArguments, log: root.appendingPathComponent("supervisor.log"))
            let deadline = ProcessInfo.processInfo.systemUptime + 5
            fd = try waitForConnection(endpoint, timeout: timeout, deadline: deadline)
        }
        defer { SupervisorSocket.disconnect(fd) }
        let response = try SupervisorSocket.exchange(fd, data: jsonData(request))
        let reply = try JSONDecoder().decode(ServiceReply.self, from: response)
        if let error = reply.error { throw Failure(error) }
        guard let value = reply.value else { throw Failure("Supervisor returned an empty response.") }
        return value
    }

    private func waitForConnection(_ endpoint: URL, timeout: Int, deadline: TimeInterval) throws -> Int32 {
        while true {
            do { return try SupervisorSocket.connect(endpoint, timeout: timeout) }
            catch {
                guard ProcessInfo.processInfo.systemUptime < deadline else { throw error }
                Thread.sleep(forTimeInterval: 0.05)
            }
        }
    }

    package func call<T: Decodable>(_ request: VMRequest, as: T.Type = T.self, timeout: Int = 30) throws -> T {
        try JSONDecoder().decode(T.self, from: raw(request, timeout: timeout))
    }
}

@discardableResult
package func spawnSupervisor(_ executable: URL, arguments: [String], log: URL) throws -> Process {
    let fd = open(log.path, O_WRONLY | O_APPEND | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0o600)
    guard fd >= 0 else { throw Failure("Cannot open supervisor log at \(log.path).") }
    let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    defer { try? handle.close() }
    let process = Process()
    process.executableURL = executable
    process.arguments = arguments
    process.standardInput = FileHandle.nullDevice
    process.standardOutput = handle
    process.standardError = handle
    process.currentDirectoryURL = URL(fileURLWithPath: "/")
    try process.run()
    return process
}

package func decode<T: Decodable>(_ url: URL) throws -> T {
    try JSONDecoder().decode(T.self, from: Data(contentsOf: url))
}

package func save(_ value: some Encodable, to url: URL) throws {
    try jsonData(value).write(to: url, options: .atomic)
}

