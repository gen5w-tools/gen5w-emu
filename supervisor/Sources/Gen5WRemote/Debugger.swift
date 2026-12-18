#if os(macOS)
import Darwin
let diagnosticSendFlags: Int32 = 0
#else
import Glibc
let diagnosticSendFlags = Int32(MSG_NOSIGNAL)
#endif
import Foundation
import Gen5WControl

final class GuestDebugger {
    private let fd: Int32
    private var buffered: [UInt8] = []
    private var packet: [UInt8]? = nil
    private var checksum: [UInt8] = []
    private var collectingChecksum = false

    init(_ path: String) throws {
        fd = try SupervisorSocket.connect(URL(fileURLWithPath: path), timeout: 2)
    }

    deinit { SupervisorSocket.disconnect(fd) }

    func send(_ bytes: [UInt8]) throws {
        try bytes.withUnsafeBytes { buffer in
            var offset = 0
            while offset < buffer.count {
                let sent = socketSend(fd, buffer.baseAddress!.advanced(by: offset), buffer.count - offset)
                if sent < 0 && errno == EINTR { continue }
                guard sent > 0 else { throw Failure("Cannot write to the guest debugger.") }
                offset += sent
            }
        }
    }

    package func begin(_ command: String) throws {
        let bytes = Array(command.utf8)
        let sum = bytes.reduce(UInt8(0), &+)
        try send([36] + bytes + Array(String(format: "#%02x", sum).utf8))
    }

    func response(milliseconds: Int32) throws -> String? {
        let deadline = ProcessInfo.processInfo.systemUptime + Double(milliseconds) / 1000
        while true {
            if !buffered.isEmpty {
                let bytes = buffered
                buffered = []
                for (i, byte) in bytes.enumerated() {
                    if byte == 36 && !collectingChecksum {
                        packet = []
                        continue
                    }
                    guard packet != nil else {
                        if byte == 45 { throw Failure("Guest debugger rejected the packet checksum.") }
                        continue
                    }
                    if collectingChecksum {
                        checksum.append(byte)
                        guard checksum.count == 2 else { continue }
                        let payload = packet!
                        packet = nil
                        collectingChecksum = false
                        let actual = UInt8(String(decoding: checksum, as: UTF8.self), radix: 16)
                        checksum = []
                        guard actual == payload.reduce(UInt8(0), &+) else { throw Failure("Guest debugger checksum mismatch.") }
                        try send([43])
                        buffered = Array(bytes.dropFirst(i + 1))
                        return String(decoding: payload, as: UTF8.self)
                    }
                    if byte == 35 { collectingChecksum = true }
                    else { packet!.append(byte) }
                    guard packet!.count < 64 * 1024 else { throw Failure("Guest debugger packet exceeds its limit.") }
                }
            }
            let remaining = deadline - ProcessInfo.processInfo.systemUptime
            guard remaining > 0 else { return nil }
            var descriptor = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            let ready = poll(&descriptor, 1, Int32(ceil(remaining * 1000)))
            if ready < 0 && errno == EINTR { continue }
            if ready == 0 { return nil }
            guard ready > 0 else { throw Failure("Cannot poll the guest debugger.") }
            var bytes = [UInt8](repeating: 0, count: 4096)
            let count = recv(fd, &bytes, bytes.count, 0)
            guard count > 0 else { throw Failure("Guest debugger disconnected.") }
            buffered = Array(bytes.prefix(count))
        }
    }

    func command(_ text: String) throws -> String {
        try begin(text)
        guard let result = try response(milliseconds: 2000) else { throw Failure("Guest debugger response timed out.") }
        return result
    }

    func requireOK(_ text: String) throws {
        guard try command(text) == "OK" else { throw Failure("The guest debugger refused \(text).") }
    }
}

package final class VMWaits: @unchecked Sendable {
    private struct Wait {
        let token: UUID
        var reason: String?
    }
    private let lock = NSLock()
    private var waits: [String: Wait] = [:]
    package init() {}

    private var earlyCancellations = Set<UUID>()

    package func begin(_ id: String, token: UUID) throws {
        try lock.withLock {
            guard waits[id] == nil else { throw Failure("A diagnostic wait already owns this VM.") }
            waits[id] = Wait(token: token, reason: earlyCancellations.remove(token) == nil ? nil : "cancelled")
        }
    }

    package func end(_ id: String) { lock.withLock { waits[id] = nil } }
    package func active(_ id: String) -> Bool { lock.withLock { waits[id] != nil } }
    package func reason(_ id: String) -> String? { lock.withLock { waits[id]?.reason } }
    package func interrupt(_ id: String, reason: String, token: UUID? = nil) {
        lock.withLock {
            if let token, waits[id]?.token != token {
                if earlyCancellations.count >= 128 { earlyCancellations.removeFirst() }
                earlyCancellations.insert(token)
                return
            }
            guard waits[id]?.reason == nil else { return }
            waits[id]?.reason = reason
        }
    }
}

private func socketSend(_ fd: Int32, _ data: UnsafeRawPointer, _ count: Int) -> Int {
    send(fd, data, count, diagnosticSendFlags)
}
