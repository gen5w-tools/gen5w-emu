import CoreGraphics
import Darwin
import Foundation
import Gen5WControl
import zlib

/// Receives lossless RFB framebuffer updates over the VM's private Unix socket.
final class DisplayStream {
    static func frames(at path: String) -> AsyncThrowingStream<CGImage, Error> {
        AsyncThrowingStream(bufferingPolicy: .bufferingNewest(1)) { continuation in
            let worker = Task.detached {
                do {
                    try DisplayStream(path).receive { continuation.yield($0) }
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in worker.cancel() }
        }
    }

    private let fd: Int32
    private var width = 0
    private var height = 0
    private var pixels = Data()
    private let colorSpace = CGColorSpaceCreateDeviceRGB()
    private let failure = Failure("The QEMU display stream disconnected or sent an invalid update.")

    private init(_ path: String) throws {
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        address.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
        let bytes = Array(path.utf8) + [0]
        guard bytes.count <= MemoryLayout.size(ofValue: address.sun_path) else { throw failure }
        withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: bytes) }
        fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { throw failure }
        do {
            var noSignal: Int32 = 1
            guard fcntl(fd, F_SETFD, FD_CLOEXEC) == 0,
                  fcntl(fd, F_SETFL, O_NONBLOCK) == 0,
                  setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSignal, socklen_t(MemoryLayout<Int32>.size)) == 0
            else { throw failure }
            let connected = withUnsafePointer(to: &address) {
                $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    Darwin.connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
                }
            }
            // The local QEMU listener accepts immediately. Retry from the view if it is starting.
            guard connected == 0 else { throw failure }
        } catch {
            close(fd)
            throw error
        }
    }

    deinit { close(fd) }

    private func receive(_ publish: (CGImage) -> Void) throws {
        let version = Data("RFB 003.008\n".utf8)
        guard try read(12) == version else { throw failure }
        try write(version)
        let count = Int(try read(1)[0])
        guard count > 0, try read(count).contains(1) else { throw failure }
        try write(Data([1])) // No authentication inside the private, owner-only directory.
        guard try read(4) == Data(repeating: 0, count: 4) else { throw failure }
        try write(Data([1])) // Shared session.
        let screen = try read(24)
        try resize(width: Self.u16(screen, 0), height: Self.u16(screen, 2))
        let nameLength = Self.u32(screen, 20)
        guard nameLength <= 4096 else { throw failure }
        _ = try read(Int(nameLength))

        // Little-endian XRGB8888, with 8-bit RGB channels at shifts 16, 8 and 0.
        try write(Data([0, 0, 0, 0, 32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 16, 8, 0, 0, 0, 0]))
        let inflater = try RFBZlib()
        try write(Data([2, 0, 0, 4,
                        0, 0, 0, 6,       // Zlib, lossless.
                        0, 0, 0, 0,       // Raw fallback.
                        255, 255, 255, 1, // Compression level 1.
                        255, 255, 255, 33])) // DesktopSize.
        try requestUpdate(incremental: false)
        while true {
            switch try read(1)[0] {
            case 0:
                let header = try read(3)
                var resized = false
                var changed = false
                for _ in 0..<Self.u16(header, 1) {
                    let rect = try read(12)
                    let x = Self.u16(rect, 0), y = Self.u16(rect, 2)
                    let w = Self.u16(rect, 4), h = Self.u16(rect, 6)
                    let encoding = Self.u32(rect, 8)
                    switch encoding {
                    case 0, 6:
                        guard x + w <= width, y + h <= height, w > 0, h > 0 else { throw failure }
                        let rowBytes = w * 4
                        let byteCount = rowBytes * h
                        let region: Data
                        if encoding == 6 {
                            let length = Int(Self.u32(try read(4), 0))
                            guard length > 0, length <= byteCount + byteCount / 8 + 64 else { throw failure }
                            region = try inflater.decode(try read(length), size: byteCount)
                        } else {
                            region = try read(byteCount)
                        }
                        if x == 0, y == 0, w == width, h == height {
                            pixels = region
                        } else {
                            pixels.withUnsafeMutableBytes { (dst: UnsafeMutableRawBufferPointer) in
                                region.withUnsafeBytes { (src: UnsafeRawBufferPointer) in
                                    for row in 0..<h {
                                        let offset = ((y + row) * width + x) * 4
                                        dst.baseAddress!.advanced(by: offset).copyMemory(
                                            from: src.baseAddress!.advanced(by: row * rowBytes), byteCount: rowBytes)
                                    }
                                }
                            }
                        }
                        changed = true
                    case 0xffffff21:
                        try resize(width: w, height: h)
                        resized = true
                        changed = false
                    default:
                        throw failure
                    }
                }
                if changed {
                    guard let provider = CGDataProvider(data: pixels as CFData),
                          let image = CGImage(width: width, height: height, bitsPerComponent: 8,
                                              bitsPerPixel: 32, bytesPerRow: width * 4,
                                              space: colorSpace,
                                              bitmapInfo: [.byteOrder32Little, CGBitmapInfo(rawValue: CGImageAlphaInfo.noneSkipFirst.rawValue)],
                                              provider: provider, decode: nil, shouldInterpolate: true,
                                              intent: .defaultIntent) else { throw failure }
                    publish(image)
                }
                try requestUpdate(incremental: !resized)
            case 2: // Bell.
                continue
            case 3: // Clipboard text.
                let length = Self.u32(try read(7), 3)
                guard length <= 1024 * 1024 else { throw failure }
                _ = try read(Int(length))
            default:
                throw failure
            }
        }
    }

    private func resize(width: Int, height: Int) throws {
        guard (1...4096).contains(width), (1...4096).contains(height) else { throw failure }
        self.width = width
        self.height = height
        pixels = Data(count: width * height * 4)
    }

    private func requestUpdate(incremental: Bool) throws {
        try write(Data([3, incremental ? 1 : 0, 0, 0, 0, 0,
                        UInt8(width >> 8), UInt8(truncatingIfNeeded: width),
                        UInt8(height >> 8), UInt8(truncatingIfNeeded: height)]))
    }

    private static func u16(_ data: Data, _ offset: Int) -> Int {
        Int(data[offset]) << 8 | Int(data[offset + 1])
    }

    private static func u32(_ data: Data, _ offset: Int) -> UInt32 {
        UInt32(u16(data, offset)) << 16 | UInt32(u16(data, offset + 2))
    }

    private func read(_ count: Int) throws -> Data {
        var data = Data(count: count)
        try data.withUnsafeMutableBytes { (bytes: UnsafeMutableRawBufferPointer) in
            var offset = 0
            while offset < count {
                try ready(Int16(POLLIN))
                let n = Darwin.read(fd, bytes.baseAddress!.advanced(by: offset), count - offset)
                if n < 0 && (errno == EINTR || errno == EAGAIN) { continue }
                guard n > 0 else { throw failure }
                offset += n
            }
        }
        return data
    }

    private func write(_ data: Data) throws {
        try data.withUnsafeBytes { (bytes: UnsafeRawBufferPointer) in
            var offset = 0
            while offset < bytes.count {
                try ready(Int16(POLLOUT))
                let n = Darwin.write(fd, bytes.baseAddress!.advanced(by: offset), bytes.count - offset)
                if n < 0 && (errno == EINTR || errno == EAGAIN) { continue }
                guard n > 0 else { throw failure }
                offset += n
            }
        }
    }

    private func ready(_ events: Int16) throws {
        while true {
            try Task.checkCancellation()
            var descriptor = pollfd(fd: fd, events: events, revents: 0)
            let result = poll(&descriptor, 1, 250)
            if result == 0 || (result < 0 && errno == EINTR) { continue }
            guard result > 0, descriptor.revents & events != 0 else { throw failure }
            return
        }
    }
}

// RFB uses one zlib stream for the lifetime of the connection, including
// across Raw rectangles and DesktopSize changes.
final class RFBZlib {
    private var stream = z_stream()

    init() throws {
        guard inflateInit_(&stream, ZLIB_VERSION, Int32(MemoryLayout<z_stream>.size)) == Z_OK else {
            throw Failure("Cannot initialize QEMU display decompression.")
        }
    }

    deinit { inflateEnd(&stream) }

    func decode(_ compressed: Data, size: Int) throws -> Data {
        // Leave room to consume the flush marker after the final pixel and
        // reject output that exceeds the declared rectangle.
        var pixels = Data(count: size + 1)
        let status = pixels.withUnsafeMutableBytes { (output: UnsafeMutableRawBufferPointer) in
            compressed.withUnsafeBytes { (input: UnsafeRawBufferPointer) in
                stream.next_in = UnsafeMutablePointer(mutating: input.bindMemory(to: UInt8.self).baseAddress)
                stream.avail_in = UInt32(input.count)
                stream.next_out = output.bindMemory(to: UInt8.self).baseAddress
                stream.avail_out = UInt32(output.count)
                defer {
                    stream.next_in = nil
                    stream.next_out = nil
                }
                return inflate(&stream, Z_SYNC_FLUSH)
            }
        }
        guard status == Z_OK, stream.avail_in == 0, stream.avail_out == 1 else {
            throw Failure("Invalid compressed QEMU display rectangle.")
        }
        pixels.removeLast()
        return pixels
    }
}
