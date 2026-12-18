import Gen5WService
import AppKit
import Darwin
import GhosttyTerminal
import SwiftUI

/// Keeps Ghostty's output callback connected to the current console socket.
private final class UARTInputRelay: @unchecked Sendable {
    private let lock = NSLock()
    private var cable: UARTCable?

    func replace(with cable: UARTCable?) {
        lock.lock()
        self.cable = cable
        lock.unlock()
    }

    func send(_ data: Data) {
        lock.lock()
        let cable = cable
        lock.unlock()
        cable?.send(data)
    }
}

enum UARTLogEvent: Sendable, Equatable {
    case reset(Data)
    case appended(Data)
}

/// Incremental read of a QEMU chardev logfile. The first pull keeps the tail, then only new bytes.
struct UARTLogReader: Sendable {
    var limit: UInt64
    private var offset: UInt64 = 0

    init(limit: UInt64 = 256 * 1024) { self.limit = limit }

    mutating func pull(from url: URL) throws -> UARTLogEvent? {
        guard FileManager.default.fileExists(atPath: url.path) else { return nil }
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }
        let end = try handle.seekToEnd()
        var kind: UARTLogEvent = .appended(Data())
        if end < offset {
            offset = 0
            kind = .reset(Data())
        }
        if offset == 0, end > limit {
            var start = end - limit
            try handle.seek(toOffset: start)
            let probe = try handle.read(upToCount: Int(min(1024, end - start))) ?? Data()
            if let newline = probe.firstIndex(of: 10) {
                start += UInt64(newline + 1 - probe.startIndex)
            }
            offset = start
        }
        guard end > offset else {
            if case .reset = kind { return .reset(Data()) }
            return nil
        }
        let count = Int(min(end - offset, 64 * 1024))
        try handle.seek(toOffset: offset)
        let data = try handle.read(upToCount: count) ?? Data()
        guard !data.isEmpty else { return nil }
        offset += UInt64(data.count)
        switch kind {
        case .reset: return .reset(data)
        case .appended: return .appended(data)
        }
    }
}

/// One client of a QEMU socket chardev. Reads are discarded: the logfile is the transcript,
/// and an unread socket would stall guest UART transmission.
final class UARTCable: @unchecked Sendable {
    private let path: String
    private let queue = DispatchQueue(label: "gen5w.uart.cable")
    private var fd: Int32 = -1
    private var reader: DispatchSourceRead?
    private var stopped = false
    private var pending = Data()
    private var connectedFlag = false
    private let stateLock = NSLock()

    init(path: String) { self.path = path }

    var isConnected: Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        return connectedFlag
    }

    func start() {
        queue.async { [weak self] in
            guard let self, !self.stopped else { return }
            self.connect()
        }
    }

    func stop() {
        queue.sync { [self] in
            stopped = true
            pending.removeAll()
            teardown()
        }
    }

    func send(_ data: Data) {
        guard !data.isEmpty else { return }
        queue.async { [weak self] in
            guard let self, !self.stopped else { return }
            self.pending.append(data)
            if self.pending.count > 64 * 1024 {
                self.pending.removeFirst(self.pending.count - 64 * 1024)
            }
            self.flush()
        }
    }

    private func connect() {
        guard !stopped, fd < 0 else { return }
        guard let opened = openSocket() else {
            scheduleConnect()
            return
        }
        fd = opened
        setConnected(true)
        let source = DispatchSource.makeReadSource(fileDescriptor: opened, queue: queue)
        source.setEventHandler { [weak self] in self?.drain() }
        source.setCancelHandler { close(opened) }
        reader = source
        source.resume()
        drain()
        flush()
    }

    private func openSocket() -> Int32? {
        let opened = socket(AF_UNIX, SOCK_STREAM, 0)
        guard opened >= 0 else { return nil }
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        address.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
        let bytes = Array(path.utf8) + [UInt8(0)]
        guard bytes.count <= MemoryLayout.size(ofValue: address.sun_path) else {
            close(opened)
            return nil
        }
        withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: bytes) }
        guard fcntl(opened, F_SETFD, FD_CLOEXEC) == 0 else {
            close(opened)
            return nil
        }
        var noSignal: Int32 = 1
        _ = setsockopt(opened, SOL_SOCKET, SO_NOSIGPIPE, &noSignal, socklen_t(MemoryLayout.size(ofValue: noSignal)))
        let connected = withUnsafePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.connect(opened, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard connected == 0 else {
            close(opened)
            return nil
        }
        let flags = fcntl(opened, F_GETFL)
        guard flags >= 0, fcntl(opened, F_SETFL, flags | O_NONBLOCK) == 0 else {
            close(opened)
            return nil
        }
        return opened
    }

    private func scheduleConnect() {
        queue.asyncAfter(deadline: .now() + .milliseconds(250)) { [weak self] in
            guard let self, !self.stopped else { return }
            self.connect()
        }
    }

    private func teardown() {
        setConnected(false)
        let source = reader
        reader = nil
        fd = -1
        source?.cancel()
    }

    private func reconnect() {
        teardown()
        scheduleConnect()
    }

    private func drain() {
        guard fd >= 0 else { return }
        var buffer = [UInt8](repeating: 0, count: 16 * 1024)
        while fd >= 0 {
            let count = Darwin.read(fd, &buffer, buffer.count)
            if count > 0 { continue }
            if count < 0 && errno == EINTR { continue }
            if count < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) { return }
            reconnect()
            return
        }
    }

    private func flush() {
        guard fd >= 0 else { return }
        while !pending.isEmpty, fd >= 0 {
            let count = pending.withUnsafeBytes { raw -> Int in
                guard let base = raw.baseAddress else { return 0 }
                return Darwin.write(fd, base, raw.count)
            }
            if count > 0 {
                pending.removeFirst(count)
                continue
            }
            if count < 0 && errno == EINTR { continue }
            if count < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) {
                var descriptor = pollfd(fd: fd, events: Int16(POLLOUT), revents: 0)
                if poll(&descriptor, 1, 100) > 0 { continue }
                return
            }
            reconnect()
            return
        }
    }

    private func setConnected(_ value: Bool) {
        stateLock.lock()
        connectedFlag = value
        stateLock.unlock()
    }
}

@MainActor
final class UARTTerminal: ObservableObject {
    let session: InMemoryTerminalSession
    let viewState: TerminalViewState
    @Published private(set) var connected = false
    @Published private(set) var hasOutput = false

    private let input: UARTInputRelay
    private var cable: UARTCable?
    private var generation = 0

    init() {
        let input = UARTInputRelay()
        self.input = input
        session = InMemoryTerminalSession(
            write: { data in input.send(data) },
            resize: { _ in }
        )
        viewState = TerminalViewState(controller: .shared)
        viewState.configuration = TerminalSurfaceOptions(
            backend: .inMemory(session),
            fontSize: 12
        )
    }

    func clear() {
        generation += 1
        resetTerminal()
    }

    func follow(log: URL) async {
        generation += 1
        let generation = generation
        resetTerminal()
        let stream = AsyncStream<UARTLogEvent> { continuation in
            let task = Task.detached {
                var reader = UARTLogReader()
                while !Task.isCancelled {
                    if let event = try? reader.pull(from: log) {
                        continuation.yield(event)
                    }
                    try? await Task.sleep(for: .milliseconds(40))
                }
                continuation.finish()
            }
            continuation.onTermination = { _ in task.cancel() }
        }
        var replay = true
        for await event in stream {
            if Task.isCancelled || generation != self.generation { break }
            switch event {
            case .reset(let data):
                resetTerminal()
                replay = true
                if !data.isEmpty {
                    session.receiveReplay(data)
                    hasOutput = true
                    replay = false
                }
            case .appended(let data):
                guard !data.isEmpty else { continue }
                if replay {
                    session.receiveReplay(data)
                    replay = false
                } else {
                    session.receive(data)
                }
                hasOutput = true
            }
        }
    }

    func attach(_ path: String?) async {
        cable?.stop()
        input.replace(with: nil)
        cable = nil
        connected = false
        guard let path else { return }
        let cable = UARTCable(path: path)
        self.cable = cable
        input.replace(with: cable)
        cable.start()
        defer {
            cable.stop()
            if self.cable === cable {
                input.replace(with: nil)
                self.cable = nil
                connected = false
            }
        }
        while !Task.isCancelled {
            let value = cable.isConnected
            if connected != value { connected = value }
            try? await Task.sleep(for: .milliseconds(150))
        }
    }

    private func resetTerminal() {
        session.discardPendingOutput()
        viewState.performBindingAction("clear_screen")
        session.receiveReplay(Data([0x1b, 0x63])) // RIS: reset the complete terminal state.
        hasOutput = false
    }
}
