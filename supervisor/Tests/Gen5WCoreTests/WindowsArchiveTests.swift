#if os(Windows)
import Foundation
import Gen5WControl
import Testing
import WinSDK
@testable import Gen5WCore

@Test func windowsTarExtractsUnicodePathsAcrossReadChunks() throws {
    try withArchiveDirectory { folder in
        let root = folder.appendingPathComponent("output", isDirectory: true)
        let name = "지도 🗺.bin"
        var payload = Data(repeating: 0x41, count: 1024 * 1024)
        payload.append(0x42)
        let archive = try openWindowsTar(tarMember("navi_backup/\(name)", payload: payload), in: folder)
        var budget = payload.count
        try archive.unpack(into: root, prefix: "navi_backup", budget: &budget)
        #expect(try Data(contentsOf: root.appendingPathComponent(name)) == payload)
        #expect(budget == 0)
    }
}

@Test func windowsTarRejectsLinksEvenWhenAHardLinkHasData() throws {
    try withArchiveDirectory { folder in
        let root = folder.appendingPathComponent("output", isDirectory: true)
        let target = tarMember("navi_backup/지도", payload: Data([0x41]))
        let pax = tarMember("PaxHeader", type: "x", payload: Data("15 comment=pax\n".utf8))
        let hardlink = tarMember("navi_backup/hard", type: "1", link: "navi_backup/지도", payload: Data([0x42]))
        let symlink = tarMember("navi_backup/soft", type: "2", link: "지도")
        for (name, member) in [("hard", pax + hardlink), ("soft", symlink)] {
            let archive = try openWindowsTar(target + member, in: folder)
            var budget = 4096
            #expect(throws: Failure.self) { try archive.unpack(into: root, prefix: "navi_backup", budget: &budget) }
            #expect(try Data(contentsOf: root.appendingPathComponent("지도")) == Data([0x41]))
            #expect(!FileManager.default.fileExists(atPath: root.appendingPathComponent(name).path))
            try FileManager.default.removeItem(at: root)
        }
    }
}

@Test func windowsTarRejectsSparseMembersWithinTheByteBudget() throws {
    try withArchiveDirectory { folder in
        let root = folder.appendingPathComponent("output", isDirectory: true)
        let metadata = Data("22 GNU.sparse.size=16\n27 GNU.sparse.map=8,1,16,0\n".utf8)
        let pax = tarMember("PaxHeader", type: "x", payload: metadata)
        let archive = try openWindowsTar(pax + tarMember("navi_backup/sparse", payload: Data([0x41])), in: folder)
        var budget = 16
        #expect(throws: Failure.self) { try archive.unpack(into: root, prefix: "navi_backup", budget: &budget) }
        #expect(!FileManager.default.fileExists(atPath: root.path))
    }
}

@Test func windowsTarRejectsSizesAboveFourGiBBeforeWriting() throws {
    try withArchiveDirectory { folder in
        let root = folder.appendingPathComponent("output", isDirectory: true)
        let member = tarMember("navi_backup/oversized", payload: Data([0x41]), declaredSize: 0x1_0000_0001)
        let archive = try openWindowsTar(member, in: folder)
        var budget = 4096
        #expect(throws: Failure.self) { try archive.unpack(into: root, prefix: "navi_backup", budget: &budget) }
        #expect(!FileManager.default.fileExists(atPath: root.path))
    }
}

@Test func windowsTarDoesNotWriteThroughADirectoryJunction() throws {
    try withArchiveDirectory { folder in
        let fm = FileManager.default
        let root = folder.appendingPathComponent("output", isDirectory: true)
        let outside = folder.appendingPathComponent("outside")
        let junction = root.appendingPathComponent("linked")
        try fm.createDirectory(at: root, withIntermediateDirectories: false)
        try fm.createDirectory(at: outside, withIntermediateDirectories: false)
        let systemRoot = try #require(ProcessInfo.processInfo.environment.first {
            $0.key.caseInsensitiveCompare("SystemRoot") == .orderedSame
        }?.value)
        let cmd = URL(fileURLWithPath: systemRoot).appendingPathComponent("System32/cmd.exe")
        let paths = [junction, outside].map { HostTools.path($0).replacingOccurrences(of: "/", with: "\\") }
        _ = try MachineImage.run(cmd, ["/d", "/c", "mklink", "/j"] + paths)
        defer { _ = HostTools.withWindowsPath(junction) { RemoveDirectoryW($0) } }

        let archive = try openWindowsTar(tarMember("navi_backup/linked/map", payload: Data([0x41])), in: folder)
        var budget = 4096
        #expect(throws: Failure.self) { try archive.unpack(into: root, prefix: "navi_backup", budget: &budget) }
        #expect(try fm.contentsOfDirectory(atPath: outside.path).isEmpty)
    }
}

private func withArchiveDirectory(_ body: (URL) throws -> Void) throws {
    let fm = FileManager.default
    let folder = fm.temporaryDirectory.appendingPathComponent("Gen5W archive \(UUID().uuidString)", isDirectory: true)
    try fm.createDirectory(at: folder, withIntermediateDirectories: false)
    defer { try? fm.removeItem(at: folder) }
    try body(folder)
}

private func openWindowsTar(_ members: Data, in folder: URL) throws -> FirmwareArchive {
    let url = folder.appendingPathComponent("펌웨어 😀.tar")
    try (members + Data(count: 1024)).write(to: url)
    return try FirmwareArchive(url)
}

private func tarMember(_ name: String, type: String = "0", link: String = "", payload: Data = Data(),
                       declaredSize: Int? = nil) -> Data {
    var header = Data(count: 512)
    func field(_ offset: Int, _ value: String) {
        header.replaceSubrange(offset..<offset + value.utf8.count, with: value.utf8)
    }
    field(0, name)
    field(100, "0000644\0")
    field(108, "0000000\0")
    field(116, "0000000\0")
    field(124, String(format: "%011llo", UInt64(declaredSize ?? payload.count)) + "\0")
    field(136, "00000000000\0")
    field(148, "        ")
    field(156, type)
    field(157, link)
    field(257, "ustar\0" + "00")
    field(148, String(format: "%06o", header.reduce(UInt32(0)) { $0 + UInt32($1) }) + "\0 ")
    header.append(payload)
    header.append(Data(count: (512 - payload.count % 512) % 512))
    return header
}
#endif
