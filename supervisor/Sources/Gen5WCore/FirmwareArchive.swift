import CFirmware
import Foundation
import Gen5WControl

final class FirmwareArchive {
    struct Entry {
        let name: String
        let size: Int
        let type: Int
        let hardlink: Bool
        var regular: Bool { type == 0o100000 && !hardlink }
        var directory: Bool { type == 0o040000 }
    }

    private let handle: OpaquePointer
    private let url: URL

    init(_ url: URL) throws {
        guard let handle = archive_read_new() else { throw Failure("Could not allocate a tar reader.") }
        guard archive_read_support_format_tar(handle) == 0,
              archive_read_open_filename(handle, url.path, 1024 * 1024) == 0 else {
            let detail = archive_error_string(handle).map { String(cString: $0) } ?? "invalid tar archive"
            archive_read_free(handle)
            throw Failure("\(url.lastPathComponent): \(detail)")
        }
        self.handle = handle
        self.url = url
    }

    deinit { archive_read_free(handle) }

    private func failure() -> Failure {
        let detail = archive_error_string(handle).map { String(cString: $0) } ?? "invalid tar archive"
        return Failure("\(url.lastPathComponent): \(detail)")
    }

    func next() throws -> Entry? {
        var entry: OpaquePointer?
        let status = archive_read_next_header(handle, &entry)
        if status == 1 { return nil }
        guard status == 0, let entry, let path = archive_entry_pathname(entry),
              let name = String(validatingCString: path),
              let size = Int(exactly: archive_entry_size(entry)) else { throw failure() }
        return Entry(name: name, size: size, type: Int(archive_entry_filetype(entry)),
                     hardlink: archive_entry_hardlink(entry) != nil)
    }

    func read(_ count: Int) throws -> Data {
        var data = Data(count: count)
        var offset = 0
        while offset < count {
            let length = data.withUnsafeMutableBytes {
                archive_read_data(handle, $0.baseAddress!.advanced(by: offset), count - offset)
            }
            guard length > 0 else { throw failure() }
            offset += length
        }
        return data
    }

    func copy(_ size: Int, to url: URL) throws {
        try Data().write(to: url, options: .withoutOverwriting)
        let output = try FileHandle(forWritingTo: url)
        defer { try? output.close() }
        var remaining = size
        while remaining > 0 {
            let count = min(remaining, 1024 * 1024)
            try output.write(contentsOf: read(count))
            remaining -= count
        }
        try output.synchronize()
    }

    func withMember<T>(_ name: String, limit: Int, read: (Int) throws -> T) throws -> T {
        var result: T?
        while let entry = try next() {
            let path = entry.name.hasPrefix("./") ? String(entry.name.dropFirst(2)) : entry.name
            guard path == name else { continue }
            guard result == nil, entry.regular, entry.size > 0, entry.size <= limit else {
                throw Failure("Ambiguous, invalid or oversized tar member \(name).")
            }
            result = try read(entry.size)
        }
        guard let result else { throw Failure("Missing tar member \(name).") }
        return result
    }

    func unpack(into root: URL, prefix: String, budget: inout Int) throws {
        let fm = FileManager.default
        while let entry = try next() {
            let parts = entry.name.split(separator: "/").filter { $0 != "." }
            guard !entry.name.hasPrefix("/"), !parts.contains("..") else {
                throw Failure("Unsafe path in firmware archive.")
            }
            guard parts.first == Substring(prefix), parts.last?.hasPrefix("._") != true else { continue }
            let target = parts.dropFirst().reduce(root) { $0.appendingPathComponent(String($1)) }
            if entry.directory {
                try fm.createDirectory(at: target, withIntermediateDirectories: true)
            } else {
                guard target != root, entry.regular, entry.size >= 0, entry.size <= budget else {
                    throw Failure("Unsupported entry or capacity exceeded in firmware archive.")
                }
                budget -= entry.size
                try fm.createDirectory(at: target.deletingLastPathComponent(), withIntermediateDirectories: true)
                try copy(entry.size, to: target)
            }
        }
    }
}
