#if os(Windows)
import Foundation
import Testing
import WinSDK
@testable import Gen5WCore

private let ext4Tools: URL = {
    if let runtime = ProcessInfo.processInfo.environment["GEN5W_QEMU_DIR"], !runtime.isEmpty {
        return URL(fileURLWithPath: runtime).appendingPathComponent("ext4", isDirectory: true)
    }
    return URL(fileURLWithPath: #filePath)
        .deletingLastPathComponent().deletingLastPathComponent()
        .deletingLastPathComponent().deletingLastPathComponent()
        .appendingPathComponent(".build/windows-runtime/ext4", isDirectory: true)
}()

@Test(.enabled(if: FileManager.default.fileExists(atPath: ext4Tools.appendingPathComponent("bin/mke2fs.exe").path),
               "Bundled Windows ext4 tools are not installed"))
func windowsFormatterCreatesPopulatedAndroidExt4OnSparseDisk() throws {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("Gen5W 한글, \(UUID())", isDirectory: true)
    let tree = root.appendingPathComponent("source 한글", isDirectory: true)
    let maps = tree.appendingPathComponent("navi/maps", isDirectory: true)
    try fm.createDirectory(at: maps, withIntermediateDirectories: true)
    defer { try? fm.removeItem(at: root) }
    let payload = Data("Android ext4 fixture\n".utf8) + Data([0, 255])
    try payload.write(to: maps.appendingPathComponent("payload.bin"))
    let image = root.appendingPathComponent("disk 한글.img")
    let blocks = 4096
    try Ext4Formatter(ext4Tools.appendingPathComponent("bin/mke2fs.exe"),
                      configuration: ext4Tools.appendingPathComponent("etc/mke2fs.conf"))
        .make(at: image, label: "navi", blocks: blocks, tree: tree)

    let attributes = try fm.attributesOfItem(atPath: image.path)
    #expect((attributes[.size] as? NSNumber)?.intValue == blocks * 4096)
    let flags = HostTools.withWindowsPath(image) { GetFileAttributesW($0) }
    #expect(flags != INVALID_FILE_ATTRIBUTES && flags & DWORD(FILE_ATTRIBUTE_SPARSE_FILE) != 0)

    let imagePath = try HostTools.cygwinPath(image)
    var environment = ProcessInfo.processInfo.environment.filter { $0.key.caseInsensitiveCompare("LC_ALL") != .orderedSame }
    environment["LC_ALL"] = "C.UTF-8"
    func tool(_ name: String, _ args: [String]) throws -> String {
        let data = try MachineImage.run(ext4Tools.appendingPathComponent("bin/\(name).exe"), args + [imagePath],
                                        environment: environment)
        return String(decoding: data, as: UTF8.self)
    }
    let header = try tool("dumpe2fs", ["-h"])
    let features = try #require(header.split(whereSeparator: \.isNewline).first { $0.hasPrefix("Filesystem features:") })
    #expect(Set(features.split(whereSeparator: \.isWhitespace).dropFirst(2).map(String.init)) ==
            Set(["has_journal", "extent", "filetype", "dir_index", "sparse_super", "large_file", "extra_isize"]))
    #expect(header.range(of: #"(?m)^Block size:\s+4096\b"#, options: .regularExpression) != nil)
    #expect(header.range(of: #"(?m)^Filesystem volume name:\s+navi\b"#, options: .regularExpression) != nil)

    for path in ["/", "/navi", "/navi/maps", "/navi/maps/payload.bin"] {
        let entry = try tool("debugfs", ["-R", "stat \(path)"])
        #expect(entry.range(of: #"User:\s+0\s+Group:\s+0\b"#, options: .regularExpression) != nil)
        let mode = path.hasSuffix(".bin") ? #"Mode:\s+0(?:644|755)\b"# : #"Mode:\s+0755\b"#
        #expect(entry.range(of: mode, options: .regularExpression) != nil)
    }
    let restored = root.appendingPathComponent("payload.out")
    let restoredPath = try HostTools.cygwinPath(restored)
    _ = try tool("debugfs", ["-R", "dump /navi/maps/payload.bin \"\(restoredPath)\""])
    #expect(try Data(contentsOf: restored) == payload)
}
#endif
