import Foundation
import Gen5WControl
#if os(Windows)
import WinSDK
#endif

public struct MachineImageInfo: Decodable {
    public let format: String
    public let virtualSize: UInt64
    let fullBackingFilename: String?
    let backingFilename: String?
    let backingFilenameFormat: String?
    let externalDataFile: Bool?
    let formatSpecific: FormatSpecific?

    struct FormatSpecific: Decodable {
        let data: FormatData
        struct FormatData: Decodable {
            let dataFile: String?
            enum CodingKeys: String, CodingKey { case dataFile = "data-file" }
        }
    }

    enum CodingKeys: String, CodingKey {
        case format
        case virtualSize = "virtual-size"
        case backingFilename = "backing-filename"
        case fullBackingFilename = "full-backing-filename"
        case backingFilenameFormat = "backing-filename-format"
        case externalDataFile = "data-file"
        case formatSpecific = "format-specific"
    }
    public func validateStandalone() throws {
        guard ["raw", "qcow2"].contains(format), backingFilename == nil, fullBackingFilename == nil,
              formatSpecific?.data.dataFile == nil, externalDataFile != true else {
            throw Failure("Expected a self-contained raw or qcow2 combined eMMC image.")
        }
        guard virtualSize >= UInt64(2 * MachineImage.bootAreaSize + 25_676_497_920) else {
            throw Failure("Image is too small for the combined eMMC layout.")
        }
    }

}

private struct MapEntry: Decodable {
    let start: UInt64
    let length: UInt64
    let data: Bool
}

public enum MachineImage {
    public static func writeOTP(to destination: URL, seed: URL?, replace: Bool = true) throws {
        let data = try seed.map { try Data(contentsOf: $0) } ?? Data(count: 65_536)
        try writeOTP(data, to: destination, replace: replace)
    }

    static func writeOTP(_ data: Data, to destination: URL, replace: Bool) throws {
        guard data.count == 65_536 else { throw Failure("The OTP seed must be 64 KiB.") }
        let stage = destination.deletingLastPathComponent().appendingPathComponent(".otp-" + UUID().uuidString)
        let fm = FileManager.default
        #if os(Windows)
        let handle = try HostTools.withPrivateSecurity(directory: false) { attributes in
            try HostTools.withWindowsPath(stage) {
                let file = CreateFileW($0, DWORD(GENERIC_WRITE), 0, attributes, DWORD(CREATE_NEW),
                                       DWORD(FILE_ATTRIBUTE_NORMAL), nil)
                guard file != INVALID_HANDLE_VALUE else {
                    throw Failure("Could not stage the OTP state (Win32 \(GetLastError())).")
                }
                return file
            }
        }
        defer { try? fm.removeItem(at: stage) }
        do {
            defer { CloseHandle(handle) }
            var written: DWORD = 0
            guard data.withUnsafeBytes({ WriteFile(handle, $0.baseAddress, DWORD($0.count), &written, nil) }),
                  written == DWORD(data.count), FlushFileBuffers(handle) else {
                throw Failure("Could not write the staged OTP state (Win32 \(GetLastError())).")
            }
        }
        try HostTools.publish(stage, to: destination, replace: replace)
        #else
        defer { try? fm.removeItem(at: stage) }
        guard fm.createFile(atPath: stage.path, contents: data, attributes: [.posixPermissions: 0o600]) else {
            throw Failure("Could not stage the OTP state.")
        }
        if replace {
            guard rename(stage.path, destination.path) == 0 else { throw Failure("Could not publish the OTP state.") }
        } else {
            try fm.linkItem(at: stage, to: destination)
        }
        #endif
    }

    // The combined QEMU convention is boot0, boot1, then the complete GPT
    // user area. The pinned partition layout below is only a fallback: mirror
    // locations are derived from the base image's GPT so resized layouts
    // (e.g. an enlarged system partition) materialize the correct regions.
    public static let bootAreaSize = 33_030_144
    private static let userBootOffset = 104_875_008
    private static let userRecoveryOffset = 3_509_601_280
    private static let userSplashOffset = 3_543_155_712
    private static let userBootMirrorOffset = 25_660_769_280
    private static let userRecoveryMirrorOffset = 25_610_437_632
    private static let userSplashMirrorOffset = 25_643_992_064

    private struct Region {
        let source: Int
        let destination: Int
        let count: Int
    }

    private static var mirrors: [Region] {
        let user = 2 * bootAreaSize
        return [
            Region(source: 0, destination: bootAreaSize, count: bootAreaSize),
            Region(source: user + userBootOffset, destination: user + userBootMirrorOffset, count: 15 * 1_048_576),
            Region(source: user + userRecoveryOffset, destination: user + userRecoveryMirrorOffset, count: 32 * 1_048_576),
            Region(source: user + userSplashOffset, destination: user + userSplashMirrorOffset, count: 16 * 1_048_576),
        ]
    }

    /// Mirror regions derived from the base image's GPT user area.
    /// Falls back to the pinned NEEV layout when the GPT cannot be read.
    private static func overlayMirrors(tool: URL, backing: URL, format: String) -> [Region] {
        let user = 2 * bootAreaSize
        guard let parts = try? gptPartitions(tool: tool, backing: backing, format: format) else {
            return mirrors
        }
        var regions = [Region(source: 0, destination: bootAreaSize, count: bootAreaSize)]
        for (source, mirror) in [("boot", "boot_mirror"), ("recovery", "recovery_mirror"), ("splash", "splash_mirror")] {
            guard let src = parts[source], let dst = parts[mirror],
                  src.count > 0, dst.count >= src.count else {
                return mirrors
            }
            regions.append(Region(source: user + src.offset, destination: user + dst.offset, count: src.count))
        }
        return regions
    }

    public struct PartitionExtent: Equatable {
        public let offset: Int
        public let count: Int
    }

    /// IEEE CRC-32 used for GPT header and entry-array checksums.
    private static let crcTable: [UInt32] = {
        var table = [UInt32](repeating: 0, count: 256)
        for i in 0..<256 {
            var value = UInt32(i)
            for _ in 0..<8 {
                value = value & 1 == 1 ? 0xEDB88320 ^ (value >> 1) : value >> 1
            }
            table[i] = value
        }
        return table
    }()

    public static func crc32(_ data: Data) -> UInt32 {
        var checksum: UInt32 = 0xFFFF_FFFF
        for byte in data {
            checksum = crcTable[Int((checksum ^ UInt32(byte)) & 0xFF)] ^ (checksum >> 8)
        }
        return checksum ^ 0xFFFF_FFFF
    }

    /// Read the GPT user-area partition table by name. Offsets and sizes are
    /// user-area-relative bytes (add `2 * bootAreaSize` for absolute offsets).
    private static func gptPartitions(tool: URL, backing: URL, format: String) throws -> [String: PartitionExtent] {
        let user = 2 * bootAreaSize
        // Protective MBR (512) + header (512) + 128 entries of 128 bytes.
        let table = try readForTesting(tool, source: backing, format: format, offset: user, count: 17_408)
        return try parseGPTTable(table)
    }

    /// Pure GPT user-area table parser, separated for unit testing.
    /// `table` is the 17,408 bytes starting at the user area (protective MBR,
    /// header, 128 entries). Returns user-area-relative byte extents by name.
    public static func parseGPTTable(_ table: Data) throws -> [String: PartitionExtent] {
        guard table.count == 17_408,
              table[510] == 0x55, table[511] == 0xAA,
              table[512] == 0x45, table[513] == 0x46, table[514] == 0x49, table[515] == 0x20,
              table[516] == 0x50, table[517] == 0x41, table[518] == 0x52, table[519] == 0x54 else {
            throw Failure("The eMMC machine image GPT header is invalid.")
        }
        func le32(_ offset: Int) -> UInt32 {
            UInt32(table[offset]) | UInt32(table[offset + 1]) << 8 |
            UInt32(table[offset + 2]) << 16 | UInt32(table[offset + 3]) << 24
        }
        func le64(_ offset: Int) -> UInt64 {
            UInt64(le32(offset)) | UInt64(le32(offset + 4)) << 32
        }
        let entryCount = Int(le32(512 + 80))
        let entrySize = Int(le32(512 + 84))
        guard entryCount == 128, entrySize == 128 else {
            throw Failure("The eMMC machine image GPT entries have an unexpected geometry.")
        }
        var parts: [String: PartitionExtent] = [:]
        for i in 0..<entryCount {
            let base = 1024 + i * entrySize
            guard table[base..<base + 16].contains(where: { $0 != 0 }) else { continue }
            let first = le64(base + 32)
            let last = le64(base + 40)
            guard last >= first else { throw Failure("The eMMC machine image GPT entry is inverted.") }
            let nameData = table[base + 56..<base + 56 + 72]
            let units = stride(from: 0, to: nameData.count, by: 2).map {
                UInt16(nameData[nameData.startIndex + $0]) | UInt16(nameData[nameData.startIndex + $0 + 1]) << 8
            }
            let name = String(decoding: units.prefix(while: { $0 != 0 }), as: UTF16.self)
            guard !name.isEmpty else { continue }
            guard last < UInt64(Int.max / 512) else { throw Failure("GPT entry is out of range.") }
            let offset = Int(first) * 512
            let count = Int(last - first + 1) * 512
            guard offset >= 0, count > 0 else { throw Failure("The eMMC machine image GPT entry is out of range.") }
            parts[name] = PartitionExtent(offset: offset, count: count)
        }
        return parts
    }

    public static func prepareOverlay(_ overlay: URL, backing: URL, using tool: URL,
                               relativeBacking: Bool = false) throws {
        let info = try inspect(tool, backing)
        try info.validateStandalone()
        guard ["raw", "qcow2"].contains(info.format), info.virtualSize > UInt64(2 * bootAreaSize), info.virtualSize <= UInt64(Int.max) else {
            throw Failure("The eMMC machine image must contain two boot areas followed by the user area.")
        }
        let fm = FileManager.default
        if !fm.fileExists(atPath: overlay.path) {
            let stage = overlay.deletingLastPathComponent().appendingPathComponent(".gen5w-\(UUID().uuidString).qcow2")
            defer { try? fm.removeItem(at: stage) }
            let backingPath = relativeBacking ? HostTools.relativePath(backing, from: overlay.deletingLastPathComponent()) : HostTools.path(backing)
            _ = try run(tool, ["create", "-f", "qcow2", "-F", info.format, "-b", backingPath, HostTools.path(stage)])
            // Materialize every mirror before first boot. Thereafter all regions
            // are independent qcow2 state and all writes remain in this VM.
            // Locations come from the base image GPT so resized partition
            // layouts land on the correct mirrors; the pinned NEEV layout is
            // only a fallback when the GPT cannot be read.
            for region in overlayMirrors(tool: tool, backing: backing, format: info.format) where try !mirrorPresent(tool, backing: backing, format: info.format, region: region) {
                try copyRegion(tool, source: backing, sourceFormat: info.format,
                               sourceOffset: region.source, destination: stage,
                               destinationOffset: region.destination, count: region.count)
            }
            #if os(Windows)
            try HostTools.publish(stage, to: overlay)
            #else
            try fm.moveItem(at: stage, to: overlay)
            #endif
            return
        }

        let overlayInfo = try inspect(tool, overlay.resolvingSymlinksInPath())
        #if os(Windows)
        let recordedBacking = overlayInfo.fullBackingFilename.flatMap { path in
            HostTools.isWindowsDrivePath(path) ? URL(fileURLWithPath: path).standardizedFileURL.resolvingSymlinksInPath() : nil
        }
        let matchesBacking = recordedBacking == backing.standardizedFileURL.resolvingSymlinksInPath()
        #else
        let matchesBacking = overlayInfo.fullBackingFilename.map {
            URL(fileURLWithPath: $0).standardizedFileURL.resolvingSymlinksInPath()
        } == backing
        #endif
        guard overlayInfo.format == "qcow2", overlayInfo.virtualSize == info.virtualSize,
              overlayInfo.backingFilenameFormat == info.format, matchesBacking,
              overlayInfo.formatSpecific?.data.dataFile == nil, overlayInfo.externalDataFile != true else {
            throw Failure("The existing overlay is not a standalone qcow2 overlay of the selected eMMC machine image. Choose a new path or the matching base.")
        }
    }

    public static func readForTesting(_ tool: URL, source: URL, format: String, offset: Int, count: Int) throws -> Data {
        let destination = FileManager.default.temporaryDirectory.appendingPathComponent("gen5w-read-\(UUID().uuidString).raw")
        defer { try? FileManager.default.removeItem(at: destination) }
        let padded = (count + 511) & ~511
        try readRegion(tool, source: source, sourceFormat: format, offset: offset, count: padded, destination: destination)
        return try Data(contentsOf: destination).prefix(count)
    }

    private static func mirrorPresent(_ tool: URL, backing: URL, format: String, region: Region) throws -> Bool {
        // Raw images have no allocation map, so their mirror regions are
        // always materialized in the writable overlay.
        guard format == "qcow2" else { return false }
        let entries = try JSONDecoder().decode([MapEntry].self, from: run(tool, ["map", "--output=json", HostTools.path(backing)]))
        let start = UInt64(region.destination), end = start + UInt64(region.count)
        return entries.contains { entry in
            entry.data && entry.start < end && entry.start + entry.length > start
        }
    }

    public static func inspect(_ tool: URL, _ disk: URL) throws -> MachineImageInfo {
        try JSONDecoder().decode(MachineImageInfo.self, from: run(tool, ["info", "--output=json", HostTools.path(disk)]))
    }

    private static func readRegion(_ tool: URL, source: URL, sourceFormat: String,
                                   offset: Int, count: Int, destination: URL) throws {
        let fm = FileManager.default
        if !fm.fileExists(atPath: destination.path) {
            _ = fm.createFile(atPath: destination.path, contents: Data())
        }
        let handle = try FileHandle(forWritingTo: destination)
        try handle.truncate(atOffset: UInt64(count))
        try handle.close()
        let sourceOptions = imageOptions(source, format: sourceFormat, offset: offset, count: count)
        let destinationOptions = imageOptions(destination, format: "raw", offset: 0, count: count)
        _ = try run(tool, ["convert", "-n", "--image-opts", sourceOptions,
                           "--target-image-opts", destinationOptions])
    }

    static func copyRegion(_ tool: URL, source: URL, sourceFormat: String, sourceOffset: Int,
                                   destination: URL, destinationOffset: Int, count: Int) throws {
        let sourceOptions = imageOptions(source, format: sourceFormat, offset: sourceOffset, count: count)
        let destinationOptions = imageOptions(destination, format: "qcow2", offset: destinationOffset, count: count)
        _ = try run(tool, ["convert", "-n", "--image-opts", sourceOptions,
                           "--target-image-opts", destinationOptions])
    }

    static func imageOptions(_ url: URL, format: String, offset: Int, count: Int) -> String {
        let escaped = HostTools.path(url).replacingOccurrences(of: ",", with: ",,")
        return "driver=raw,offset=\(offset),size=\(count),file.driver=\(format),file.file.driver=file,file.file.filename=\(escaped)"
    }

    public static func run(_ tool: URL, _ args: [String], environment: [String: String]? = nil) throws -> Data {
        let executable = try HostTools.requireExecutable(tool)
        let process = Process()
        let pipe = Pipe()
        process.executableURL = executable
        process.arguments = args
        process.environment = environment
        process.standardOutput = pipe
        process.standardError = pipe
        #if os(Windows)
        // Passing a real FileHandle lets Foundation mark it inheritable for CreateProcessW.
        process.standardInput = try FileHandle(forReadingFrom: URL(fileURLWithPath: "NUL", isDirectory: false))
        #else
        process.standardInput = FileHandle.nullDevice
        #endif
        try process.run()
        let data = try pipe.fileHandleForReading.readToEnd() ?? Data()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else {
            throw Failure("\(executable.lastPathComponent): \(String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines))")
        }
        return data
    }
}
