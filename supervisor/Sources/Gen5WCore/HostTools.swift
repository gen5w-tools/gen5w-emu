import Foundation
import Gen5WControl

public enum HostTools {
    public static func executable(_ name: String) throws -> URL {
        let path = ProcessInfo.processInfo.environment["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"
        for directory in path.components(separatedBy: ":") {
            let url = URL(fileURLWithPath: directory.isEmpty ? "." : directory).appendingPathComponent(name)
            if FileManager.default.isExecutableFile(atPath: url.path) { return url.standardizedFileURL }
        }
        throw Failure("Required executable \(name) was not found on PATH.")
    }

    /// Resolve the bundled non-secure boot stub beside QEMU, or an explicit
    /// custom R5 ROM. The selected file is also the checkpoint identity input.
    public static func resolveBootROM(override: String, qemu: URL) throws -> URL {
        if !override.isEmpty {
            guard override.hasPrefix("/") else {
                throw Failure("The custom R5 boot ROM path must be absolute.")
            }
            return URL(fileURLWithPath: override).resolvingSymlinksInPath()
        }
        return qemu.resolvingSymlinksInPath().deletingLastPathComponent()
            .appendingPathComponent("bootrom_r5.bin").resolvingSymlinksInPath()
    }

    static func relativePath(_ destination: URL, from directory: URL) -> String {
        let folder = directory.standardizedFileURL.pathComponents
        let target = destination.standardizedFileURL.pathComponents
        let common = zip(folder, target).prefix { $0 == $1 }.count
        return (Array(repeating: "..", count: folder.count - common) + target.dropFirst(common)).joined(separator: "/")
    }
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
        if let tree { args += ["-d", tree.path] }
        args += [image.path, String(blocks)]
        var environment: [String: String]?
        if let configuration {
            environment = ProcessInfo.processInfo.environment
            environment?["MKE2FS_CONFIG"] = configuration.path
        }
        _ = try MachineImage.run(executable, args, environment: environment)
    }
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
