#if !os(Windows)
#if os(macOS)
import Darwin
#else
import Glibc
#endif
import Foundation

/// One length-prefixed JSON request and response per connection.
package enum SupervisorSocket {
    private static let maximum = 16 * 1024 * 1024

    package static func runtimeDirectory(namespace: String? = nil) throws -> URL {
        let environment = ProcessInfo.processInfo.environment
        let fallback = "/tmp/gen5w-user-\(getuid())"
        #if os(macOS)
        let path = environment["GEN5W_SUPERVISOR_DIR"] ?? fallback
        #else
        let path = environment["GEN5W_SUPERVISOR_DIR"] ??
            (environment["XDG_RUNTIME_DIR"].map { $0 + "/gen5w" } ?? fallback)
        #endif
        let root = URL(fileURLWithPath: environment["GEN5W_SUPERVISOR_DIR"] == nil
                       ? path + (namespace.map { "-" + $0 } ?? "") : path, isDirectory: true)
        if mkdir(root.path, 0o700) != 0 && errno != EEXIST { throw failure("create runtime directory") }
        var info = stat()
        guard lstat(root.path, &info) == 0, info.st_mode & S_IFMT == S_IFDIR,
              info.st_uid == getuid(), info.st_mode & 0o077 == 0 else {
            throw Failure("The supervisor runtime directory must be private and owned by this user: \(root.path)")
        }
        return root
    }

    package static func lease(_ url: URL) throws -> FileHandle? {
        let fd = open(url.path, O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else { throw failure("open lease") }
        if flock(fd, LOCK_EX | LOCK_NB) == 0 { return FileHandle(fileDescriptor: fd, closeOnDealloc: true) }
        let code = errno
        close(fd)
        if code == EWOULDBLOCK { return nil }
        throw failure("acquire lease", code)
    }

    package static func recordOwner(_ lease: FileHandle) throws {
        try lease.truncate(atOffset: 0)
        try lease.write(contentsOf: Data("\(getpid())\n".utf8))
    }

    private static func failure(_ context: String, _ code: Int32 = errno) -> Failure {
        Failure("\(context): \(String(cString: strerror(code)))")
    }

    private static func address<T>(_ url: URL, call: (UnsafePointer<sockaddr>, socklen_t) -> T) throws -> T {
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        #if os(macOS)
        address.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
        #endif
        let bytes = Array(url.path.utf8) + [UInt8(0)]
        guard bytes.count <= MemoryLayout.size(ofValue: address.sun_path) else {
            throw Failure("Supervisor socket path is too long: \(url.path)")
        }
        withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: bytes) }
        return withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { call($0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
        }
    }

    private static func configure(_ fd: Int32, timeout: Int) {
        _ = fcntl(fd, F_SETFD, FD_CLOEXEC)
        var duration = timeval(tv_sec: timeout, tv_usec: 0)
        _ = setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &duration, socklen_t(MemoryLayout<timeval>.size))
        _ = setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &duration, socklen_t(MemoryLayout<timeval>.size))
        #if os(macOS)
        var enabled: Int32 = 1
        _ = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &enabled, socklen_t(MemoryLayout<Int32>.size))
        #endif
    }

    package static func connect(_ url: URL, timeout: Int = 30) throws -> Int32 {
        let fd = makeSocket()
        guard fd >= 0 else { throw failure("create socket") }
        configure(fd, timeout: timeout)
        do {
            #if os(macOS)
            let result = try address(url) { Darwin.connect(fd, $0, $1) }
            #else
            let result = try address(url) { Glibc.connect(fd, $0, $1) }
            #endif
            guard result == 0 else { throw failure("connect to \(url.path)") }
            return fd
        } catch {
            close(fd)
            throw error
        }
    }

    private static func makeSocket() -> Int32 {
        #if os(macOS)
        socket(AF_UNIX, SOCK_STREAM, 0)
        #else
        socket(AF_UNIX, Int32(SOCK_STREAM.rawValue) | Int32(SOCK_CLOEXEC.rawValue), 0)
        #endif
    }

    package static func disconnect(_ fd: Int32) { close(fd) }

    package static func exchange(_ fd: Int32, data: Data) throws -> Data {
        try write(fd, data)
        return try read(fd)
    }

    package static func serve(_ url: URL, respond: @escaping @Sendable (Data) -> Data) throws {
        let fd = makeSocket()
        guard fd >= 0 else { throw failure("create listener") }
        defer { close(fd) }
        configure(fd, timeout: 0)
        if unlink(url.path) != 0 && errno != ENOENT { throw failure("replace listener") }
        guard try address(url, call: { bind(fd, $0, $1) }) == 0,
              chmod(url.path, 0o600) == 0, listen(fd, 64) == 0 else { throw failure("listen") }
        let slots = DispatchSemaphore(value: 64)
        while true {
            let connection = accept(fd, nil, nil)
            if connection < 0 && errno == EINTR { continue }
            guard connection >= 0 else { throw failure("accept") }
            configure(connection, timeout: 10)
            guard slots.wait(timeout: .now()) == .success else { close(connection); continue }
            DispatchQueue.global().async {
                defer { close(connection); slots.signal() }
                do { try write(connection, respond(read(connection))) }
                catch { return }
            }
        }
    }

    private static func read(_ fd: Int32, count: Int) throws -> Data {
        var data = Data(count: count)
        try data.withUnsafeMutableBytes { bytes in
            var offset = 0
            while offset < count {
                let size = recv(fd, bytes.baseAddress!.advanced(by: offset), count - offset, 0)
                if size < 0 && errno == EINTR { continue }
                guard size > 0 else { throw Failure("Supervisor connection closed or timed out.") }
                offset += size
            }
        }
        return data
    }

    private static func read(_ fd: Int32) throws -> Data {
        let header = try read(fd, count: 4)
        let count = Int(header.withUnsafeBytes { $0.loadUnaligned(as: UInt32.self).bigEndian })
        guard (1...maximum).contains(count) else { throw Failure("Invalid supervisor message length.") }
        return try read(fd, count: count)
    }

    private static func write(_ fd: Int32, _ data: Data) throws {
        guard (1...maximum).contains(data.count) else { throw Failure("Invalid supervisor message length.") }
        var header = UInt32(data.count).bigEndian
        let frame = withUnsafeBytes(of: &header) { Data($0) } + data
        try frame.withUnsafeBytes { bytes in
            var offset = 0
            while offset < bytes.count {
                #if os(macOS)
                let flags: Int32 = 0
                #else
                let flags = Int32(MSG_NOSIGNAL)
                #endif
                let size = send(fd, bytes.baseAddress!.advanced(by: offset), bytes.count - offset, flags)
                if size < 0 && errno == EINTR { continue }
                guard size > 0 else { throw failure("send supervisor message") }
                offset += size
            }
        }
    }
}
#endif
