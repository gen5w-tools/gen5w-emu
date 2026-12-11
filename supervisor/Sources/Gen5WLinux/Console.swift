import CLinux
import Foundation
import Gen5WControl
import Glibc

final class Console {
    private let fd: Int32

    init(path: String) throws {
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(path.utf8) + [0]
        guard bytes.count <= MemoryLayout.size(ofValue: address.sun_path) else {
            throw Failure("UART socket path is too long.")
        }
        withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: bytes) }
        fd = socket(AF_UNIX, Int32(SOCK_STREAM.rawValue) | Int32(SOCK_CLOEXEC.rawValue) | Int32(SOCK_NONBLOCK.rawValue), 0)
        guard fd >= 0 else { throw fileError("UART socket") }
        do {
            let result = withUnsafePointer(to: &address) {
                $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
                }
            }
            if result != 0 {
                guard errno == EINPROGRESS || errno == EAGAIN else { throw fileError(path) }
                guard try ready(POLLOUT, milliseconds: 3000) else { throw Failure("UART connection timed out.") }
                var code: Int32 = 0
                var length = socklen_t(MemoryLayout<Int32>.size)
                guard getsockopt(fd, SOL_SOCKET, SO_ERROR, &code, &length) == 0 else { throw fileError(path) }
                guard code == 0 else { throw fileError(path, code) }
            }
        } catch {
            close(fd)
            throw error
        }
    }

    deinit { close(fd) }

    private func ready(_ events: Int32, milliseconds: Int32) throws -> Bool {
        var descriptor = pollfd(fd: fd, events: Int16(events), revents: 0)
        let count = poll(&descriptor, 1, milliseconds)
        if count < 0 && errno != EINTR { throw fileError("UART poll") }
        return count > 0
    }

    private func sendBytes(_ bytes: Data) throws {
        var offset = 0
        let deadline = uptime() + 3
        while offset < bytes.count {
            let remaining = deadline - uptime()
            guard remaining > 0, try ready(POLLOUT, milliseconds: Int32(ceil(remaining * 1000))) else {
                throw Failure("UART write timed out.")
            }
            let sent = bytes.withUnsafeBytes {
                send(fd, $0.baseAddress!.advanced(by: offset), bytes.count - offset, Int32(MSG_NOSIGNAL))
            }
            if sent < 0 && (errno == EINTR || errno == EAGAIN) { continue }
            guard sent > 0 else { throw fileError("UART write") }
            offset += sent
        }
    }

    func exchange(_ text: String, duration: TimeInterval) throws -> String {
        try sendBytes(Data(text.utf8))
        let deadline = uptime() + duration
        var output = Data()
        var bytes = [UInt8](repeating: 0, count: 4096)
        let limit = 1024 * 1024
        while uptime() < deadline, output.count < limit {
            guard try ready(POLLIN, milliseconds: Int32(max(0, ceil((deadline - uptime()) * 1000)))) else { break }
            let count = recv(fd, &bytes, min(bytes.count, limit - output.count), 0)
            if count < 0 && (errno == EINTR || errno == EAGAIN) { continue }
            guard count >= 0 else { throw fileError("UART read") }
            if count == 0 { break }
            output.append(contentsOf: bytes.prefix(count))
        }
        return String(decoding: output, as: UTF8.self)
    }

    func interactive() throws {
        var original = termios()
        let tty = isatty(STDIN_FILENO) == 1
        if tty {
            guard tcgetattr(STDIN_FILENO, &original) == 0 else { throw fileError("Read terminal settings") }
            var raw = original
            cfmakeraw(&raw)
            guard tcsetattr(STDIN_FILENO, TCSANOW, &raw) == 0 else { throw fileError("Set terminal raw mode") }
            FileHandle.standardError.write(Data("Connected. Press Ctrl-] to detach.\r\n".utf8))
        }
        defer { if tty { _ = tcsetattr(STDIN_FILENO, TCSANOW, &original) } }
        var descriptors = [pollfd(fd: fd, events: Int16(POLLIN), revents: 0),
                           pollfd(fd: STDIN_FILENO, events: Int16(POLLIN), revents: 0)]
        var bytes = [UInt8](repeating: 0, count: 4096)
        while gen5w_should_shutdown() == 0 {
            let result = poll(&descriptors, nfds_t(descriptors.count), 200)
            if result < 0 && errno == EINTR { continue }
            guard result >= 0 else { throw fileError("UART poll") }
            if descriptors[0].revents != 0 {
                let count = recv(fd, &bytes, bytes.count, 0)
                if count == 0 { return }
                if count > 0 { try FileHandle.standardOutput.write(contentsOf: Data(bytes.prefix(count))) }
                else if errno != EAGAIN && errno != EINTR { throw fileError("UART read") }
            }
            if descriptors[1].revents != 0 {
                let count = read(STDIN_FILENO, &bytes, bytes.count)
                if count < 0 && errno == EINTR { continue }
                guard count >= 0 else { throw fileError("Console read") }
                if count == 0 { return }
                let input = bytes.prefix(count)
                let escape = input.firstIndex(of: 0x1d)
                try sendBytes(Data(input.prefix(escape ?? count)))
                if escape != nil { return }
            }
        }
    }
}
