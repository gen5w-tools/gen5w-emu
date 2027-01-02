#if os(Windows)
import Foundation
import Gen5WControl
import Testing
@testable import Gen5WCore

@Test func windowsROMRequiresAFullyQualifiedDrivePath() throws {
    let qemu = URL(fileURLWithPath: "C:/Gen5W Tools, test/qemu-system-aarch64.exe")
    for invalid in ["C:bootrom.bin", "C:", #"\bootrom.bin"#, "/bootrom.bin", "bootrom.bin"] {
        #expect(throws: Failure.self) { try HostTools.resolveBootROM(override: invalid, qemu: qemu) }
    }
    for absolute in ["D:/ROM images, test/custom.bin", #"D:\ROM images, test\custom.bin"#] {
        let rom = try HostTools.resolveBootROM(override: absolute, qemu: qemu)
        #expect(HostTools.path(rom) == "D:/ROM images, test/custom.bin")
    }
}

@Test func windowsPATHAndBundledHelpersFindNativeExecutables() throws {
    let root = try #require(ProcessInfo.processInfo.environment.first {
        $0.key.caseInsensitiveCompare("SystemRoot") == .orderedSame
    }?.value)
    let source = URL(fileURLWithPath: root).appendingPathComponent("System32/cmd.exe")
    try withWindowsTestDirectory { folder in
        let qemu = folder.appendingPathComponent("qemu-system-aarch64.exe")
        try FileManager.default.copyItem(at: source, to: qemu)
        let path = "\(HostTools.path(folder.appendingPathComponent("missing")));\"\(HostTools.path(folder))\""
        for name in ["qemu-img", "qemu-io"] {
            let binary = folder.appendingPathComponent("\(name).exe")
            try FileManager.default.copyItem(at: source, to: binary)
            #expect(try HostTools.executable(name, path: path) == binary.standardizedFileURL)
            #expect(try HostTools.executable(HostTools.path(binary.deletingPathExtension())) == binary.standardizedFileURL)
            let sibling = try HostTools.siblingExecutable(name, beside: qemu)
            #expect(HostTools.path(sibling).caseInsensitiveCompare(HostTools.path(binary)) == .orderedSame)
        }
    }
}

@Test func windowsQEMUAndCygwinKeepTheSameLiteralPath() throws {
    let image = URL(fileURLWithPath: #"D:\Images and disks\base,é.raw"#)
    let folder = URL(fileURLWithPath: "D:/Images and disks/VM", isDirectory: true)
    let otherDrive = URL(fileURLWithPath: "C:/Images and disks/VM", isDirectory: true)
    #expect(HostTools.relativePath(image, from: folder) == "../base,é.raw")
    #expect(HostTools.relativePath(image, from: otherDrive) == "D:/Images and disks/base,é.raw")
    #expect(MachineImage.imageOptions(image, format: "raw", offset: 0, count: 512)
        .hasSuffix("file.file.filename=D:/Images and disks/base,,é.raw"))
    #expect(try HostTools.cygwinPath(image) == "/cygdrive/d/Images and disks/base,é.raw")
}

@Test func windowsImagePublicationLeavesBothFilesIntactOnCollision() throws {
    try withWindowsTestDirectory { folder in
        let fm = FileManager.default
        let stage = folder.appendingPathComponent("staging", isDirectory: true)
        try fm.createDirectory(at: stage, withIntermediateDirectories: false)
        let source = stage.appendingPathComponent("emmc.qcow2")
        let destination = folder.appendingPathComponent("disk, é.qcow2")
        let original = Data([1])
        let prepared = Data([2])
        try original.write(to: destination)
        try prepared.write(to: source)

        #expect(throws: Failure.self) { try HostTools.publish(source, to: destination) }
        #expect(try Data(contentsOf: destination) == original)
        #expect(try Data(contentsOf: source) == prepared)

        try fm.removeItem(at: destination)
        try HostTools.publish(source, to: destination)
        #expect(try Data(contentsOf: destination) == prepared)
        #expect(!fm.fileExists(atPath: source.path))
    }
}

@Test func windowsOTPRefusesToClobberAndCanReplaceExplicitly() throws {
    try withWindowsTestDirectory { folder in
        let otp = folder.appendingPathComponent("OTP, state.bin")
        let old = Data(repeating: 0x0a, count: 65_536)
        let new = Data(repeating: 0x1a, count: 65_536)
        try MachineImage.writeOTP(old, to: otp, replace: false)
        #expect(throws: Failure.self) { try MachineImage.writeOTP(new, to: otp, replace: false) }
        #expect(try Data(contentsOf: otp) == old)
        try MachineImage.writeOTP(new, to: otp, replace: true)
        #expect(try Data(contentsOf: otp) == new)
        #expect(try FileManager.default.contentsOfDirectory(atPath: folder.path) == ["OTP, state.bin"])
    }
}

@Test func windowsTarRejectsDeviceNamesStreamsAndPathAliases() throws {
    try withWindowsTestDirectory { folder in
        let archive = folder.appendingPathComponent("navigation, é.tar")
        let root = folder.appendingPathComponent("navi", isDirectory: true)
        for name in ["navi_backup/NUL.txt", "navi_backup/nul .txt", "navi_backup/COM1/map",
                     "navi_backup/file:stream", #"navi_backup\..\outside"#, "navi_backup/dir./map",
                     "navi_backup/dir /map", "navi_backup/../outside", "C:/navi_backup/map"] {
            try windowsTar([name]).write(to: archive)
            var budget = 4096
            #expect(throws: Failure.self) { try FirmwareArchive(archive).unpack(into: root, prefix: "navi_backup", budget: &budget) }
        }

        try windowsTar(["navi_backup/Maps/지도, first", "navi_backup/maps/second"]).write(to: archive)
        var budget = 4096
        #expect(throws: Failure.self) { try FirmwareArchive(archive).unpack(into: root, prefix: "navi_backup", budget: &budget) }
        #expect(try Data(contentsOf: root.appendingPathComponent("Maps/지도, first")) == Data([0x41]))
        #expect(!FileManager.default.fileExists(atPath: root.appendingPathComponent("Maps/second").path))
    }
}

@Test func cygwinExt4PublishesGuestIDsAndModesWithoutChangingReservedInodes() throws {
    try withWindowsTestDirectory { folder in
        let image = folder.appendingPathComponent("populated.ext4")
        var bytes = Data(count: 16 * 4096)
        bytes.put(UInt32(16), at: 1024 + 4)
        bytes.put(UInt32(2), at: 1024 + 0x18)
        bytes.put(UInt32(32_768), at: 1024 + 0x20)
        bytes.put(UInt32(16), at: 1024 + 0x28)
        bytes.put(UInt16(0xef53), at: 1024 + 0x38)
        bytes.put(UInt32(11), at: 1024 + 0x54)
        bytes.put(UInt16(128), at: 1024 + 0x58)
        bytes.put(UInt32(3), at: 4096 + 4)
        bytes.put(UInt32(4), at: 4096 + 8)
        bytes[3 * 4096] = 0x82 // Root and reserved journal.
        bytes[3 * 4096 + 1] = 0x04 // Inode 11.
        let root = 4 * 4096 + 128
        let journal = 4 * 4096 + 7 * 128
        let file = 4 * 4096 + 10 * 128
        bytes.put(UInt16(0o40770), at: root)
        bytes.put(UInt16(0o100600), at: journal)
        bytes.put(UInt16(0o100660), at: file)
        for offset in [root, file] {
            for field in [2, 0x18, 0x78, 0x7a] { bytes.put(UInt16(1001), at: offset + field) }
        }
        try bytes.write(to: image)

        try Ext4Formatter.publishGuestInodes(in: image, blocks: 16)

        let published = try Data(contentsOf: image)
        #expect((published.le(root) as UInt16) == 0o40755)
        #expect((published.le(file) as UInt16) == 0o100644)
        for offset in [root, file] {
            for field in [2, 0x18, 0x78, 0x7a] { #expect((published.le(offset + field) as UInt16) == 0) }
        }
        #expect(published[journal..<journal + 128] == bytes[journal..<journal + 128])
    }
}

private func withWindowsTestDirectory(_ body: (URL) throws -> Void) throws {
    let fm = FileManager.default
    let folder = fm.temporaryDirectory.appendingPathComponent("Gen5W test, \(UUID().uuidString)", isDirectory: true)
    try fm.createDirectory(at: folder, withIntermediateDirectories: false)
    defer { try? fm.removeItem(at: folder) }
    try body(folder)
}

private func windowsTar(_ names: [String]) -> Data {
    var tar = Data()
    for name in names {
        var header = Data(count: 512)
        func field(_ offset: Int, _ value: String) {
            header.replaceSubrange(offset..<offset + value.utf8.count, with: value.utf8)
        }
        field(0, name)
        field(100, "0000644\0")
        field(108, "0000000\0")
        field(116, "0000000\0")
        field(124, "00000000001\0")
        field(136, "00000000000\0")
        field(148, "        ")
        field(156, "0")
        field(257, "ustar\0" + "00")
        field(148, String(format: "%06o", header.reduce(UInt32(0)) { $0 + UInt32($1) }) + "\0 ")
        tar.append(header)
        tar.append(0x41)
        tar.append(Data(count: 511))
    }
    tar.append(Data(count: 1024))
    return tar
}
#endif
