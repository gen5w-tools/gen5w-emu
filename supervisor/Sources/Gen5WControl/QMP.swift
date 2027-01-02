#if !os(Windows)
import Foundation
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

// A local connection with a bounded transaction deadline.
public final class QMPClient {
    private var fd: Int32
    private var deadline: TimeInterval
    private var buffered = Data()
    private var events: [[String: Any]] = []
    private var nextID = 0
    private let frameLimit = 1024 * 1024

    public init(_ path: String, timeout: TimeInterval = 5) throws {
        deadline = ProcessInfo.processInfo.systemUptime + timeout
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(path.utf8) + [UInt8(0)]
        guard bytes.count <= MemoryLayout.size(ofValue: address.sun_path) else {
            throw Failure("QMP socket path is too long")
        }
        var info = stat()
        guard lstat(path, &info) == 0, info.st_mode & S_IFMT == S_IFSOCK else {
            throw Failure("QMP endpoint is not a local socket; runtime may still be starting")
        }
        withUnsafeMutableBytes(of: &address.sun_path) { target in
            target.copyBytes(from: bytes)
        }
#if canImport(Darwin)
        address.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
        fd = socket(AF_UNIX, SOCK_STREAM, 0)
#else
        fd = socket(AF_UNIX, Int32(SOCK_STREAM.rawValue), 0)
#endif
        guard fd >= 0 else { throw Failure("cannot create QMP socket") }
        do {
            guard fcntl(fd, F_SETFD, FD_CLOEXEC) == 0,
                  fcntl(fd, F_SETFL, O_NONBLOCK) == 0 else { throw Failure("cannot configure QMP socket") }
#if canImport(Darwin)
            var noSignal: Int32 = 1
            guard setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSignal,
                             socklen_t(MemoryLayout.size(ofValue: noSignal))) == 0 else {
                throw Failure("cannot configure QMP signal handling")
            }
#endif
            let result = withUnsafePointer(to: &address) { pointer in
                pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
#if canImport(Darwin)
                    Darwin.connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
#else
                    Glibc.connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
#endif
                }
            }
            if result < 0 {
                guard errno == EINPROGRESS || errno == EAGAIN else { throw Failure("cannot connect to QMP (errno \(errno))") }
                try ready(Int16(POLLOUT))
                var code: Int32 = 0
                var size = socklen_t(MemoryLayout.size(ofValue: code))
                guard getsockopt(fd, SOL_SOCKET, SO_ERROR, &code, &size) == 0, code == 0 else {
                    throw Failure("QMP connection failed")
                }
            }
            try negotiate()
        } catch {
            close(fd)
            fd = -1
            throw error
        }
    }

    deinit { if fd >= 0 { close(fd) } }

    private func ready(_ events: Int16) throws {
        while true {
            let remaining = deadline - ProcessInfo.processInfo.systemUptime
            guard remaining > 0 else { throw Failure("QMP transaction timed out") }
            var descriptor = pollfd(fd: fd, events: events, revents: 0)
            let result = poll(&descriptor, 1, Int32(ceil(remaining * 1000)))
            if result < 0 && errno == EINTR { continue }
            guard result > 0 else { throw Failure("QMP transaction timed out or poll failed") }
            guard descriptor.revents & (events | Int16(POLLHUP)) != 0 else {
                throw Failure("QMP socket failed")
            }
            return
        }
    }

    private func readChunk(_ bytes: UnsafeMutableRawBufferPointer) throws -> Int {
        while true {
            try ready(Int16(POLLIN))
            let count = read(fd, bytes.baseAddress, bytes.count)
            if count < 0 && [EINTR, EAGAIN].contains(errno) { continue }
            return count
        }
    }

    private func writeChunk(_ bytes: UnsafeRawBufferPointer) throws -> Int {
        while true {
            try ready(Int16(POLLOUT))
#if canImport(Darwin)
            let count = send(fd, bytes.baseAddress, bytes.count, 0)
#else
            let count = send(fd, bytes.baseAddress, bytes.count, Int32(MSG_NOSIGNAL))
#endif
            if count < 0 && [EINTR, EAGAIN].contains(errno) { continue }
            return count
        }
    }

    private func negotiate() throws {
        let greeting = try receive()
        guard greeting["QMP"] is [String: Any] else { throw Failure("invalid QMP greeting") }
        _ = try command("qmp_capabilities")
    }

    public func setTimeout(_ timeout: TimeInterval) {
        deadline = ProcessInfo.processInfo.systemUptime + timeout
    }

    private func receive() throws -> [String: Any] {
        while true {
            if let newline = buffered.firstIndex(of: 10) {
                let line = buffered.prefix(upTo: newline)
                buffered.removeSubrange(...newline)
                guard let object = try JSONSerialization.jsonObject(with: line) as? [String: Any] else {
                    throw Failure("invalid QMP response")
                }
                return object
            }
            var bytes = [UInt8](repeating: 0, count: 4096)
            let count = try bytes.withUnsafeMutableBytes { try readChunk($0) }
            guard count > 0 else { throw Failure("QMP closed before command acknowledgement") }
            buffered.append(contentsOf: bytes.prefix(count))
            guard buffered.count <= frameLimit else { throw Failure("QMP response exceeds size limit") }
        }
    }

    // Long-lived callers can give each command a fresh deadline. Multi-command
    // transactions use the original deadline, including time spent connecting.
    public func command(_ name: String, arguments: [String: Any] = [:],
                        timeout: TimeInterval? = nil) throws -> Any {
        let transactionDeadline = deadline
        if let timeout { deadline = ProcessInfo.processInfo.systemUptime + timeout }
        defer { deadline = transactionDeadline }

        nextID += 1
        let id = nextID
        var request: [String: Any] = ["execute": name, "id": id]
        if !arguments.isEmpty { request["arguments"] = arguments }
        let message = try JSONSerialization.data(withJSONObject: request) + Data([10])
        var offset = 0
        while offset < message.count {
            let count = try message.withUnsafeBytes { bytes in
                try writeChunk(UnsafeRawBufferPointer(rebasing: bytes[offset...]))
            }
            guard count > 0 else { throw Failure("QMP write failed") }
            offset += count
        }
        while true {
            let response = try receive()
            if response["event"] != nil {
                if events.count == 64 { events.removeFirst() }
                events.append(response)
                continue
            }
            guard let responseID = response["id"] as? Int, responseID == id else {
                throw Failure("unexpected QMP response ID")
            }
            if let error = response["error"] as? [String: Any] {
                throw Failure("QMP \(name) failed: \(error["desc"] as? String ?? "unknown error")")
            }
            guard let result = response["return"] else { throw Failure("missing QMP result") }
            return result
        }
    }

    public func waitForEvent(_ name: String, matching: ([String: Any]) -> Bool) throws {
        func matches(_ message: [String: Any]) -> Bool {
            message["event"] as? String == name && matching(message["data"] as? [String: Any] ?? [:])
        }
        if let index = events.firstIndex(where: matches) {
            events.remove(at: index)
            return
        }
        while true {
            if matches(try receive()) { return }
        }
    }
}
#endif

public struct Failure: Error, CustomStringConvertible {
    public let description: String
    public init(_ text: String) { description = text }
}
