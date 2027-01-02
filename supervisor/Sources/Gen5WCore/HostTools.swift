import Foundation
import Gen5WControl
#if os(Windows)
import WinSDK
import WinSDK.Security
#endif

public enum HostTools {
    public static func executable(_ name: String) throws -> URL {
        let environment = ProcessInfo.processInfo.environment
        #if os(Windows)
        if isWindowsDrivePath(name) { return try requireExecutable(URL(fileURLWithPath: name)) }
        let path = environment.first { $0.key.caseInsensitiveCompare("PATH") == .orderedSame }?.value ?? ""
        #else
        let path = environment["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"
        #endif
        return try executable(name, path: path)
    }

    static func executable(_ name: String, path: String) throws -> URL {
        #if os(Windows)
        guard !name.isEmpty, !name.contains(where: { "/\\:".contains($0) }) else {
            throw Failure("Use an executable name or a fully qualified Windows drive path.")
        }
        let directories = path.components(separatedBy: ";").compactMap { entry -> String? in
            let directory = entry.count >= 2 && entry.first == "\"" && entry.last == "\""
                ? String(entry.dropFirst().dropLast()) : entry
            // Do not turn an empty or drive-relative PATH entry into a search of the current directory.
            return isWindowsDrivePath(directory) ? directory : nil
        }
        #else
        let directories = path.components(separatedBy: ":").map { $0.isEmpty ? "." : $0 }
        #endif
        let fileName = executableName(name)
        for directory in directories {
            let url = URL(fileURLWithPath: directory, isDirectory: true).appendingPathComponent(fileName)
            if FileManager.default.isExecutableFile(atPath: url.path) { return url.standardizedFileURL }
        }
        throw Failure("Required executable \(fileName) was not found on PATH.")
    }

    /// Resolve a runtime helper (for example qemu-img or qemu-io) beside the selected executable.
    public static func siblingExecutable(_ name: String, beside executable: URL) throws -> URL {
        let url = executable.resolvingSymlinksInPath().deletingLastPathComponent()
            .appendingPathComponent(executableName(name))
        return try requireExecutable(url)
    }

    private static func executableName(_ name: String) -> String {
        #if os(Windows)
        return name.lowercased().hasSuffix(".exe") ? name : name + ".exe"
        #else
        return name
        #endif
    }

    static func requireExecutable(_ url: URL) throws -> URL {
        #if os(Windows)
        let name = executableName(url.lastPathComponent)
        let candidate = name == url.lastPathComponent ? url : url.deletingLastPathComponent().appendingPathComponent(name)
        #else
        let candidate = url
        #endif
        guard FileManager.default.isExecutableFile(atPath: candidate.path) else {
            throw Failure("Required executable is missing at \(candidate.path).")
        }
        return candidate.standardizedFileURL
    }

    /// Resolve the bundled non-secure boot stub beside QEMU, or an explicit
    /// custom R5 ROM. The selected file is also the checkpoint identity input.
    public static func resolveBootROM(override: String, qemu: URL) throws -> URL {
        if !override.isEmpty {
            #if os(Windows)
            let absolute = isWindowsDrivePath(override)
            #else
            let absolute = override.hasPrefix("/")
            #endif
            guard absolute else {
                throw Failure("The custom R5 boot ROM path must be absolute.")
            }
            return URL(fileURLWithPath: override).resolvingSymlinksInPath()
        }
        return qemu.resolvingSymlinksInPath().deletingLastPathComponent()
            .appendingPathComponent("bootrom_r5.bin").resolvingSymlinksInPath()
    }

    static func relativePath(_ destination: URL, from directory: URL) -> String {
        #if os(Windows)
        let targetPath = path(destination.standardizedFileURL)
        let folderPath = path(directory.standardizedFileURL)
        guard isWindowsDrivePath(targetPath), isWindowsDrivePath(folderPath),
              targetPath.prefix(2).lowercased() == folderPath.prefix(2).lowercased() else { return targetPath }
        let target = targetPath.dropFirst(3).split(separator: "/")
        let folder = folderPath.dropFirst(3).split(separator: "/")
        let common = zip(folder, target).prefix { $0.utf16.elementsEqual($1.utf16) }.count
        return (Array(repeating: Substring(".."), count: folder.count - common) + target.dropFirst(common)).joined(separator: "/")
        #else
        let folder = directory.standardizedFileURL.pathComponents
        let target = destination.standardizedFileURL.pathComponents
        let common = zip(folder, target).prefix { $0 == $1 }.count
        return (Array(repeating: "..", count: folder.count - common) + target.dropFirst(common)).joined(separator: "/")
        #endif
    }

    static func path(_ url: URL) -> String {
        #if os(Windows)
        return url.path.replacingOccurrences(of: "\\", with: "/")
        #else
        return url.path
        #endif
    }

    #if os(Windows)
    static func isWindowsDrivePath(_ path: String) -> Bool {
        let prefix = path.utf8.prefix(3)
        guard prefix.count == 3 else { return false }
        let letter = prefix[prefix.startIndex] | 0x20
        let colon = prefix[prefix.index(after: prefix.startIndex)]
        return (97...122).contains(letter) && colon == 58 &&
            (prefix.last == 47 || prefix.last == 92) && !path.utf8.contains(0)
    }

    static func cygwinPath(_ url: URL) throws -> String {
        let native = path(url.standardizedFileURL)
        guard isWindowsDrivePath(native) else {
            throw Failure("Windows ext4 tools require a local drive path: \(native)")
        }
        return "/cygdrive/\(native.prefix(1).lowercased())/\(native.dropFirst(3))"
    }

    static func withWindowsPath<T>(_ url: URL, _ body: (UnsafePointer<WCHAR>) throws -> T) rethrows -> T {
        try path(url).replacingOccurrences(of: "/", with: "\\").withCString(encodedAs: UTF16.self, body)
    }

    static func withPrivateSecurity<T>(directory: Bool, _ body: (UnsafeMutablePointer<SECURITY_ATTRIBUTES>) throws -> T) throws -> T {
        // The staging tree and OTP must not inherit a destination granting other users access.
        let inherit = directory ? "OICI" : ""
        let sddl = "D:P(A;\(inherit);FA;;;OW)(A;\(inherit);FA;;;SY)"
        var descriptor: PSECURITY_DESCRIPTOR?
        guard sddl.withCString(encodedAs: UTF16.self, {
            ConvertStringSecurityDescriptorToSecurityDescriptorW($0, 1, &descriptor, nil)
        }), let descriptor else {
            throw Failure("Could not create a private Windows security descriptor (Win32 \(GetLastError())).")
        }
        defer { _ = LocalFree(descriptor) }
        var attributes = SECURITY_ATTRIBUTES(nLength: DWORD(MemoryLayout<SECURITY_ATTRIBUTES>.size),
                                             lpSecurityDescriptor: descriptor, bInheritHandle: false)
        return try body(&attributes)
    }

    package static func publish(_ stage: URL, to destination: URL, replace: Bool = false) throws {
        let flags = DWORD(MOVEFILE_WRITE_THROUGH) | (replace ? DWORD(MOVEFILE_REPLACE_EXISTING) : 0)
        // Both names are on the same filesystem; never fall back to a copy or replace implicitly.
        guard withWindowsPath(stage, { source in
            withWindowsPath(destination) { MoveFileExW(source, $0, flags) }
        }) else {
            throw Failure("Could not publish \(destination.lastPathComponent) (Win32 \(GetLastError())).")
        }
    }
    #endif
}

public struct Ext4Formatter: Sendable {
    private let executable: URL
    private let configuration: URL?

    public init(_ executable: URL, configuration: URL? = nil) {
        self.executable = executable
        self.configuration = configuration
    }

    func make(at image: URL, label: String, blocks: Int, tree: URL? = nil) throws {
        var args = ["-q", "-F", "-t", "ext4", "-b", "4096", "-m", "0",
                    "-O", "none,has_journal,extent,filetype,dir_index,sparse_super,large_file,extra_isize",
                    "-E", "root_owner=0:0", "-L", label]
        #if os(Windows)
        let tool = try HostTools.requireExecutable(executable)
        let config = configuration ?? tool.deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("etc/mke2fs.conf")
        let configPath = try HostTools.cygwinPath(config)
        let configType = try? FileManager.default.attributesOfItem(atPath: config.resolvingSymlinksInPath().path)[.type] as? FileAttributeType
        guard configType == .typeRegular, blocks > 0 else {
            throw Failure("Expected the bundled mke2fs.conf and a positive ext4 block count.")
        }
        if let tree { args += ["-d", try HostTools.cygwinPath(tree)] }
        args += [try HostTools.cygwinPath(image), String(blocks)]
        var environment = ProcessInfo.processInfo.environment.filter {
            $0.key.caseInsensitiveCompare("MKE2FS_CONFIG") != .orderedSame &&
                $0.key.caseInsensitiveCompare("LC_ALL") != .orderedSame
        }
        environment["MKE2FS_CONFIG"] = configPath
        environment["LC_ALL"] = "C.UTF-8"
        try Self.createSparseImage(image, blocks: blocks)
        _ = try MachineImage.run(tool, args, environment: environment)
        if tree != nil { try Self.publishGuestInodes(in: image, blocks: blocks) }
        #else
        if let tree { args += ["-d", tree.path] }
        args += [image.path, String(blocks)]
        var environment: [String: String]?
        if let configuration {
            environment = ProcessInfo.processInfo.environment
            environment?["MKE2FS_CONFIG"] = configuration.path
        }
        _ = try MachineImage.run(executable, args, environment: environment)
        #endif
    }

    #if os(Windows)
    private static func createSparseImage(_ image: URL, blocks: Int) throws {
        guard let count = UInt32(exactly: blocks) else { throw Failure("The ext4 staging image is too large.") }
        let handle = HostTools.withWindowsPath(image) {
            CreateFileW($0, DWORD(GENERIC_WRITE), 0, nil, DWORD(CREATE_NEW), DWORD(FILE_ATTRIBUTE_NORMAL), nil)
        }
        guard handle != INVALID_HANDLE_VALUE else {
            throw Failure("Could not create the ext4 staging image (Win32 \(GetLastError())).")
        }
        defer { CloseHandle(handle) }
        var returned: DWORD = 0
        let setSparse: DWORD = 0x0009_00C4 // FSCTL_SET_SPARSE (function-like SDK macro).
        guard DeviceIoControl(handle, setSparse, nil, 0, nil, 0, &returned, nil) else {
            throw Failure("Use a local Windows filesystem that supports sparse files (Win32 \(GetLastError())).")
        }
        let end = LARGE_INTEGER(QuadPart: Int64(count) * 4096)
        guard SetFilePointerEx(handle, end, nil, DWORD(FILE_BEGIN)), SetEndOfFile(handle) else {
            throw Failure("Could not size the ext4 staging image (Win32 \(GetLastError())).")
        }
    }

    static func publishGuestInodes(in image: URL, blocks: Int) throws {
        let handle = try FileHandle(forUpdating: image)
        defer { try? handle.close() }
        let blockSize = 4096
        let length = try handle.seekToEnd()
        func read(_ offset: Int, _ count: Int) throws -> Data {
            guard UInt64(offset + count) <= length else { throw Failure("Truncated ext4 staging image.") }
            try handle.seek(toOffset: UInt64(offset))
            guard let data = try handle.read(upToCount: count), data.count == count else {
                throw Failure("Truncated ext4 staging image.")
            }
            return data
        }

        // Cygwin -d copies its host ACL-derived IDs/modes. Android needs traversable
        // directories and readable files. This formatter disables inode checksums and 64-bit descriptors.
        let header = try read(1024, 1024)
        let blockCount = Int(header.le(4) as UInt32)
        let inodeSize = Int(header.le(0x58) as UInt16)
        let inodesPerGroup = Int(header.le(0x28) as UInt32)
        let blocksPerGroup = Int(header.le(0x20) as UInt32)
        let firstUserInode = Int(header.le(0x54) as UInt32)
        guard (header.le(0x38) as UInt16) == 0xef53,
              (header.le(0x18) as UInt32) == 2, (header.le(0x14) as UInt32) == 0,
              (1...blocks).contains(blockCount), length >= UInt64(blockCount) * UInt64(blockSize),
              (header.le(0x60) as UInt32) & ~0x42 == 0,
              (header.le(0x64) as UInt32) & ~0x43 == 0,
              (128...blockSize).contains(inodeSize), inodeSize.nonzeroBitCount == 1,
              (1...blockSize * 8).contains(inodesPerGroup),
              (256...blockSize * 8).contains(blocksPerGroup), firstUserInode >= 11 else {
            throw Failure("Unexpected format of the Cygwin ext4 staging image.")
        }
        let groups = (blockCount + blocksPerGroup - 1) / blocksPerGroup
        let descriptors = try read(blockSize, groups * 32)
        for group in 0..<groups {
            let bitmapBlock = Int(descriptors.le(group * 32 + 4) as UInt32)
            let tableBlock = Int(descriptors.le(group * 32 + 8) as UInt32)
            guard (1..<blockCount).contains(bitmapBlock), (1..<blockCount).contains(tableBlock) else {
                throw Failure("Invalid inode table in the ext4 staging image.")
            }
            let bitmap = try read(bitmapBlock * blockSize, (inodesPerGroup + 7) / 8)
            guard let last = bitmap.lastIndex(where: { $0 != 0 }) else { continue }
            let count = min(inodesPerGroup, (last + 1) * 8)
            let tableOffset = tableBlock * blockSize
            var table = try read(tableOffset, count * inodeSize)
            let changed = table.withUnsafeMutableBytes { (bytes: UnsafeMutableRawBufferPointer) in
                var changed = false
                for index in 0..<count where bitmap[index / 8] & (1 << (index % 8)) != 0 {
                    let number = group * inodesPerGroup + index + 1
                    guard number == 2 || number >= firstUserInode else { continue }
                    let offset = index * inodeSize
                    let mode = UInt16(littleEndian: bytes.loadUnaligned(fromByteOffset: offset, as: UInt16.self))
                    let published: UInt16
                    switch mode & 0xf000 {
                    case 0x4000: published = 0o40755
                    case 0x8000: published = mode & 0o111 == 0 ? 0o100644 : 0o100755
                    default: continue
                    }
                    bytes.storeBytes(of: published.littleEndian, toByteOffset: offset, as: UInt16.self)
                    for field in [2, 0x18, 0x78, 0x7a] { // Low and high words of uid/gid.
                        bytes.storeBytes(of: UInt16(0), toByteOffset: offset + field, as: UInt16.self)
                    }
                    changed = true
                }
                return changed
            }
            if changed {
                try handle.seek(toOffset: UInt64(tableOffset))
                try handle.write(contentsOf: table)
            }
        }
        try handle.synchronize()
    }
    #endif
}

extension Data {
    func le<T: FixedWidthInteger>(_ offset: Int, as type: T.Type = T.self) -> T {
        withUnsafeBytes { T(littleEndian: $0.loadUnaligned(fromByteOffset: offset, as: type)) }
    }

    mutating func put<T: FixedWidthInteger>(_ value: T, at offset: Int) {
        replaceSubrange(offset..<offset + MemoryLayout<T>.size,
                        with: Swift.withUnsafeBytes(of: value.littleEndian) { Data($0) })
    }

    var hex: String { map { String(format: "%02x", $0) }.joined() }
}
