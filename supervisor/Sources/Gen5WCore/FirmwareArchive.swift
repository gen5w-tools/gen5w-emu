import CFirmware
import Foundation
import Gen5WControl
#if os(Windows)
import WinSDK
#endif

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
        func open() -> Int32 {
            #if os(Windows)
            let status = archive_read_set_format_option(handle, "tar", "hdrcharset", "UTF-8")
            guard status == 0 else { return status }
            return HostTools.withWindowsPath(url) { archive_read_open_filename_w(handle, $0, 1024 * 1024) }
            #else
            return archive_read_open_filename(handle, url.path, 1024 * 1024)
            #endif
        }
        guard archive_read_support_format_tar(handle) == 0, open() == 0 else {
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
        guard status == 0, let entry, let size = Int(exactly: archive_entry_size(entry)) else { throw failure() }
        #if os(Windows)
        guard let path = archive_entry_pathname_utf8(entry), let name = String(validatingCString: path) else { throw failure() }
        try Self.validateWindowsName(name)
        guard archive_entry_sparse_count(entry) == 0 else { throw Failure("Sparse tar entries are not supported.") }
        let hardlink = archive_entry_hardlink(entry) != nil || archive_entry_hardlink_w(entry) != nil
        #else
        guard let path = archive_entry_pathname(entry), let name = String(validatingCString: path) else { throw failure() }
        let hardlink = archive_entry_hardlink(entry) != nil
        #endif
        return Entry(name: name, size: size, type: Int(archive_entry_filetype(entry)), hardlink: hardlink)
    }

    func read(_ count: Int) throws -> Data {
        var data = Data(count: count)
        var offset = 0
        while offset < count {
            let length = data.withUnsafeMutableBytes {
                Int(archive_read_data(handle, $0.baseAddress!.advanced(by: offset), count - offset))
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

    #if os(Windows)
    private static func validateWindowsName(_ name: String) throws {
        func safe(_ part: Substring) -> Bool {
            if part == "." { return true }
            guard part.last != ".", part.last != " ", part.utf16.count <= 255,
                  !part.unicodeScalars.contains(where: { $0.value < 32 || "\\:<>\"|?*".unicodeScalars.contains($0) }) else { return false }
            let base = part.prefix(while: { $0 != "." }).trimmingCharacters(in: .whitespaces).uppercased()
            switch base {
            case "CON", "CONIN$", "CONOUT$", "PRN", "AUX", "NUL": return false
            default:
                return !(base.count == 4 && (base.hasPrefix("COM") || base.hasPrefix("LPT")) &&
                         base.last.map { "123456789¹²³".contains($0) } == true)
            }
        }
        guard !name.isEmpty, !name.hasPrefix("/"), name.split(separator: "/").allSatisfy(safe) else {
            throw Failure("Unsafe Windows path in firmware archive.")
        }
    }

    static func ensureWindowsDirectory(at url: URL) throws {
        try HostTools.withWindowsPath(url) { path in
            if CreateDirectoryW(path, nil) { return }
            let error = GetLastError()
            guard error == ERROR_ALREADY_EXISTS else {
                throw Failure("Could not create firmware directory \(url.lastPathComponent) (Win32 \(error)).")
            }
            // An existing directory must be the exact long name, not a case/8.3 alias or a junction.
            var info = WIN32_FIND_DATAW()
            let handle = FindFirstFileW(path, &info)
            guard handle != INVALID_HANDLE_VALUE else {
                throw Failure("Could not inspect firmware directory \(url.lastPathComponent).")
            }
            defer { FindClose(handle) }
            let actual = withUnsafeBytes(of: &info.cFileName) {
                String(decodingCString: $0.bindMemory(to: WCHAR.self).baseAddress!, as: UTF16.self)
            }
            let mask = DWORD(FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT)
            guard info.dwFileAttributes & mask == DWORD(FILE_ATTRIBUTE_DIRECTORY),
                  actual.utf16.elementsEqual(url.lastPathComponent.utf16) else {
                throw Failure("Alias or conflicting directory in firmware archive: \(url.lastPathComponent).")
            }
        }
    }
    #endif

    func unpack(into root: URL, prefix: String, budget: inout Int) throws {
        #if !os(Windows)
        let fm = FileManager.default
        #endif
        while let entry = try next() {
            let parts = entry.name.split(separator: "/").filter { $0 != "." }
            guard !entry.name.hasPrefix("/"), !parts.contains("..") else {
                throw Failure("Unsafe path in firmware archive.")
            }
            guard parts.first == Substring(prefix), parts.last?.hasPrefix("._") != true else { continue }
            #if os(Windows)
            guard !entry.hardlink else { throw Failure("Hard links are not supported in firmware archives.") }
            let relative = parts.dropFirst()
            guard entry.directory || (!relative.isEmpty && entry.regular && entry.size >= 0 && entry.size <= budget) else {
                throw Failure("Unsupported entry or capacity exceeded in firmware archive.")
            }
            var directory = root
            try Self.ensureWindowsDirectory(at: directory)
            for component in entry.directory ? relative : relative.dropLast() {
                directory = directory.appendingPathComponent(String(component), isDirectory: true)
                try Self.ensureWindowsDirectory(at: directory)
            }
            if !entry.directory, let file = relative.last {
                budget -= entry.size
                try copy(entry.size, to: directory.appendingPathComponent(String(file)))
            }
            #else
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
            #endif
        }
    }
}
