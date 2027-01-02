import Foundation
import Gen5WControl
import Testing
@testable import Gen5WCore

@Test func selectsBundledMicomDefaultAndVariants() throws {
    let fm = FileManager.default
    let bundle = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    defer { try? fm.removeItem(at: bundle) }
    let ca = try #require(MicomCompanion.variantFlashPath(in: bundle, variant: "ca/cvev"))
    let us = try #require(MicomCompanion.variantFlashPath(in: bundle, variant: "us/cvev"))
    for flash in [ca, us] {
        try fm.createDirectory(at: flash.deletingLastPathComponent(), withIntermediateDirectories: true)
        try Data([1]).write(to: flash)
    }
    #expect(MicomCompanion.bundledVariants(in: bundle) == ["ca/cvev", "us/cvev"])
    #expect(MicomCompanion.bundledFlash(in: bundle) == ca)
    #expect(MicomCompanion.bundledFlash(in: bundle, variant: "us/cvev") == us)
    #expect(MicomCompanion.bundledFlash(in: bundle, variant: "../cvev") == nil)

    let primary = MicomCompanion.bundledFlashPath(bundle)
    try Data([2]).write(to: primary)
    #expect(MicomCompanion.bundledFlash(in: bundle) == primary)
}

@Test func gptMirrorsFollowResizedPartitions() throws {
    func table(partitions: [(name: String, first: UInt64, last: UInt64)]) -> Data {
        var bytes = Data(count: 17_408)
        bytes[510] = 0x55
        bytes[511] = 0xAA
        for (index, byte) in [0x45, 0x46, 0x49, 0x20, 0x50, 0x41, 0x52, 0x54].enumerated() {
            bytes[512 + index] = UInt8(byte)
        }
        func put32(_ offset: Int, _ value: UInt32) {
            bytes[offset] = UInt8(value & 0xFF)
            bytes[offset + 1] = UInt8((value >> 8) & 0xFF)
            bytes[offset + 2] = UInt8((value >> 16) & 0xFF)
            bytes[offset + 3] = UInt8((value >> 24) & 0xFF)
        }
        func put64(_ offset: Int, _ value: UInt64) {
            put32(offset, UInt32(value & 0xFFFF_FFFF))
            put32(offset + 4, UInt32(value >> 32))
        }
        put32(512 + 80, 128)
        put32(512 + 84, 128)
        for (i, part) in partitions.enumerated() {
            let base = 1024 + i * 128
            bytes[base] = 0x01
            put64(base + 32, part.first)
            put64(base + 40, part.last)
            for (j, unit) in part.name.utf16.enumerated() {
                put32(base + 56 + j * 2, UInt32(unit) & 0xFFFF)
            }
        }
        return bytes
    }
    let lba: UInt64 = 512
    let stockgpt = try MachineImage.parseGPTTable(table(partitions: [
        ("boot", 204834, 235553),
        ("recovery", 6854690, 6920225),
        ("splash", 6920226, 6952993),
        ("recovery_mirror", 50020386, 50085921),
        ("splash_mirror", 50085922, 50118689),
        ("boot_mirror", 50118690, 50151457),
    ]))
    // The pinned fallback constants must match the stock GPT.
    #expect(stockgpt["boot"]?.offset == 104_875_008)
    #expect(stockgpt["boot"]?.count == 15 * 1_048_576)
    #expect(stockgpt["recovery"]?.offset == 3_509_601_280)
    #expect(stockgpt["recovery"]?.count == 32 * 1_048_576)
    #expect(stockgpt["splash"]?.offset == 3_543_155_712)
    #expect(stockgpt["splash"]?.count == 16 * 1_048_576)
    #expect(stockgpt["boot_mirror"]?.offset == 25_660_769_280)
    #expect(stockgpt["recovery_mirror"]?.offset == 25_610_437_632)
    #expect(stockgpt["splash_mirror"]?.offset == 25_643_992_064)
    // A resized layout (system enlarged by 1M sectors, later partitions
    // shifted) must parse to shifted offsets instead of the pinned ones.
    let shift: UInt64 = 1_048_576
    let resized = try MachineImage.parseGPTTable(table(partitions: [
        ("boot", 204834, 235553),
        ("recovery", 6854690 + shift, 6920225 + shift),
        ("splash", 6920226 + shift, 6952993 + shift),
        ("recovery_mirror", 50020386 + shift, 50085921 + shift),
        ("splash_mirror", 50085922 + shift, 50118689 + shift),
        ("boot_mirror", 50118690 + shift, 50151457 + shift),
    ]))
    #expect(resized["boot"]?.offset == 104_875_008)
    #expect(resized["recovery"]?.offset == 3_509_601_280 + Int(shift) * Int(lba))
    #expect(resized["splash"]?.offset == 3_543_155_712 + Int(shift) * Int(lba))
    #expect(resized["boot_mirror"]?.offset == 25_660_769_280 + Int(shift) * Int(lba))
    #expect(resized["recovery_mirror"]?.offset == 25_610_437_632 + Int(shift) * Int(lba))
    #expect(resized["splash_mirror"]?.offset == 25_643_992_064 + Int(shift) * Int(lba))
    // Corrupt tables must throw so callers fall back to the pinned layout.
    var bad = table(partitions: [("boot", 204834, 235553)])
    bad[512] = 0x00
    #expect(throws: Failure.self) { try MachineImage.parseGPTTable(bad) }
}

@Test func standaloneImageValidationRejectsBackingChain() throws {
    let size = 2 * MachineImage.bootAreaSize + 25_676_497_920
    let chained = try JSONDecoder().decode(MachineImageInfo.self, from: Data("""
        {"format":"qcow2","virtual-size":\(size),"backing-filename":"untrusted-base.qcow2"}
        """.utf8))
    #expect(throws: Failure.self) { try chained.validateStandalone() }
    let standalone = try JSONDecoder().decode(MachineImageInfo.self, from: Data("""
        {"format":"qcow2","virtual-size":\(size)}
        """.utf8))
    try standalone.validateStandalone()
}

@Test func crc32MatchesKnownVector() throws {
    #expect(MachineImage.crc32(Data("123456789".utf8)) == 0xCBF4_3926)
}

@Test func programmaticGPTProducesCoherentVariants() throws {
    func validate(_ disk: FirmwareBuild.GPT) throws {
        #expect(disk.primary.count == 17_408)
        #expect(disk.backup.count == 16_896)
        #expect(disk.primary.suffix(16_384) == disk.backup.prefix(16_384))
        for header in [disk.primary.subdata(in: 512..<1024), disk.backup.suffix(512)] {
            var copy = Data(header)
            let expected: UInt32 = copy.le(16)
            copy.put(UInt32(0), at: 16)
            #expect(MachineImage.crc32(copy.prefix(92)) == expected)
            let entries = Data(header == disk.primary.subdata(in: 512..<1024)
                               ? disk.primary.suffix(16_384) : disk.backup.prefix(16_384))
            #expect(MachineImage.crc32(entries) == header.le(88) as UInt32)
        }
        let ordered = disk.parts.values.sorted { $0.offset < $1.offset }
        var cursor = 34 * 512
        for part in ordered {
            #expect(part.offset == cursor)
            cursor += part.count
        }
        #expect((0...1).contains((disk.size - 33 * 512 - cursor) / 512))
        let backupTable = disk.primary.prefix(512) + disk.backup.suffix(512) + disk.backup.prefix(16_384)
        #expect(try MachineImage.parseGPTTable(backupTable) == disk.parts)
    }

    for layout in FirmwareBuild.PartitionLayout.allCases {
        let small = try FirmwareBuild.newGPT(layout: layout, diskSize: .gb64)
        let large = try FirmwareBuild.newGPT(layout: layout, diskSize: .gb128)
        try validate(small)
        try validate(large)
        #expect(small.size == 63_652_758_016)
        #expect(large.size == 127_305_515_008)
        #expect(small.parts["navi"]?.count == small.parts["navi2"]?.count)
        #expect(large.parts["navi"]?.count == large.parts["navi2"]?.count)
        let navigationDelta = large.parts["navi"]!.count - small.parts["navi"]!.count
        #expect(abs(navigationDelta - (large.size - small.size) / 2) <= 512)
        #expect(small.parts["reseved"]?.count == large.parts["reseved"]?.count)
        for (name, part) in small.parts where !["navi", "navi2"].contains(name) {
            #expect(large.parts[name]?.count == part.count)
        }
        #expect((small.parts["sest"] != nil) == (layout == .secure))
        #expect((small.parts["securedata"] != nil) == (layout == .secure))
        #expect((small.parts["metadata"] != nil) == (layout == .secure))
    }
}

@Test func programmaticGPTMatchesCapturedReferenceExtents() throws {
    let nonSecure = try FirmwareBuild.newGPT(layout: .nonSecure, diskSize: .gb128)
    #expect(nonSecure.parts.count == 27)
    #expect(nonSecure.parts["system"] == MachineImage.PartitionExtent(offset: 235_554 * 512, count: 4_194_304 * 512))
    #expect(nonSecure.parts["upgrade"]?.count == 31_457_280 * 512)
    #expect(nonSecure.parts["vr1"]?.count == 6_717_440 * 512)
    #expect(nonSecure.parts["vr2"]?.count == 4_194_304 * 512)
    #expect(nonSecure.parts["oem_data"]?.count == 6_291_456 * 512)
    #expect(nonSecure.parts["navi"] == MachineImage.PartitionExtent(offset: 57_491_490 * 512, count: 92_274_688 * 512))
    #expect(nonSecure.parts["reseved"] == MachineImage.PartitionExtent(offset: 242_042_914 * 512, count: 6_600_637 * 512))

    let secure = try FirmwareBuild.newGPT(layout: .secure, diskSize: .gb64)
    #expect(secure.parts.count == 31)
    #expect(secure.parts["system"] == MachineImage.PartitionExtent(offset: 235_554 * 512, count: 4_603_904 * 512))
    #expect(secure.parts["upgrade"]?.count == 15_728_640 * 512)
    #expect(secure.parts["vr1"]?.count == 3_145_728 * 512)
    #expect(secure.parts["vr2"]?.count == 1_048_576 * 512)
    #expect(secure.parts["oem_data"]?.count == 2_097_152 * 512)
    #expect(secure.parts["navi"] == MachineImage.PartitionExtent(offset: 31_260_706 * 512, count: 44_883_968 * 512))
    #expect(secure.parts["sest"] == MachineImage.PartitionExtent(offset: 123_127_842 * 512, count: 131_072 * 512))
    #expect(secure.parts["sest_backup"] == MachineImage.PartitionExtent(offset: 123_258_914 * 512, count: 131_072 * 512))
    #expect(secure.parts["reseved"] == MachineImage.PartitionExtent(offset: 123_521_058 * 512, count: 800_701 * 512))
}

@Test func sestBackupMustBeRaw64MiBExt4Image() throws {
    var image = Data(count: 64 * 1024 * 1024)
    image[0x438] = 0x53
    image[0x439] = 0xef
    try FirmwareBuild.validateSestBackup(image)
    #expect(throws: Failure.self) {
        try FirmwareBuild.validateSestBackup(image.prefix(1024))
    }
    image[0x438] = 0
    #expect(throws: Failure.self) {
        try FirmwareBuild.validateSestBackup(image)
    }
}

@Test func opteeDescriptorUsesDocumentedSealAndSetsBL32() throws {

    var original = Data(count: 0x200)
    original.replaceSubrange(0x1f0..<0x200, with: try TCSB.sealOPTEEDescriptor(original))
    #expect(try TCSB.sealOPTEEDescriptor(original).map { String(format: "%02x", $0) }.joined() == "0bdaf7fb50e198f32c2a8ba25483c22c")
    let derived = try TCSB.enableOPTEEDescriptor(original)
    #expect(original == Data(repeating: 0, count: 0x1f0) + original.suffix(16))
    #expect(derived[0x1c] == 0)
    #expect(derived[0x1d] == 0)
    #expect(derived[0x1e] == 1)
    #expect(derived[0x1f] == 0)
    #expect(try TCSB.sealOPTEEDescriptor(derived) == derived.suffix(16))
    // Already-enabled stock descriptors retain their behavior and bytes.
    #expect(try TCSB.enableOPTEEDescriptor(derived) == derived)
    var boot = Data(count: MachineImage.bootAreaSize)
    boot.replaceSubrange(0x3f000..<0x3f200, with: derived)
    #expect(try TCSB.opteeEnabled(in: boot))
    #expect(try TCSB.enableOPTEEBoot(boot) == boot)
}

@Test func opteeDescriptorRepacksTCSBWithOTPKeys() throws {
    let apKey = Data(1...16)
    let rootPublic = Data(0..<64)
    var otp = Data(count: 0x10000)
    otp.replaceSubrange(0x14b0..<0x14c0, with: apKey)
    otp.replaceSubrange(0x1940..<0x1980, with: rootPublic)

    var plain = Data((0..<0x200).map { UInt8(($0 * 7) & 0xff) })
    var flags = UInt32(0x123).littleEndian
    plain.replaceSubrange(0x1c..<0x20, with: Data(bytes: &flags, count: 4))
    plain.replaceSubrange(0x1f0..<0x200,
                          with: try TCSB.sealOPTEEDescriptor(plain, key: rootPublic.prefix(16)))
    var wrapped = try TCSB.tccCrypt(plain.prefix(0x180), key: apKey)
    wrapped.append(plain.suffix(0x80))

    let derived = try TCSB.enableOPTEEDescriptor(wrapped, otp: otp)
    #expect(derived != wrapped)
    let unpacked = try TCSB.unpackOPTEEDescriptor(derived, otp: otp)
    #expect(unpacked.wrapped)
    #expect(unpacked.descriptor[0x1c] == 0x23)
    #expect(unpacked.descriptor[0x1d] == 1)
    #expect(unpacked.descriptor[0x1e] == 1)
    #expect(unpacked.descriptor[0x1f] == 0)
    #expect(try TCSB.sealOPTEEDescriptor(unpacked.descriptor,
                                         key: rootPublic.prefix(16)) == unpacked.descriptor.suffix(16))
    #expect(try TCSB.tccCrypt(derived.prefix(0x180), key: apKey, decrypt: true) == unpacked.descriptor.prefix(0x180))
}

@Test func opteeDescriptorRecoversFreshTCSBAPPublicKey() throws {
    let apKey = Data(1...16)
    let apPublicPrefix = Data(16..<32)
    var otp = Data(count: 0x10000)
    otp.replaceSubrange(0x14b0..<0x14c0, with: apKey)
    otp.replaceSubrange(0x1940..<0x1980, with: Data(0..<64))
    var plain = Data(count: 0x200)
    plain.replaceSubrange(0x1f0..<0x200,
                          with: try TCSB.sealOPTEEDescriptor(plain, key: apPublicPrefix))
    var wrapped = try TCSB.tccCrypt(plain.prefix(0x180), key: apKey)
    wrapped.append(plain.suffix(0x80))
    // Deterministic factory KEY PACKAGES known-answer vector.
    // Its body binds AP public prefix 10...1f to AP AES key 01...10.
    let package = Data(base64Encoded: "S0VZIFBBQ0tBR0VTAAABAAf+73Th1QNukA7uEY6UkpOJz4QIJQv4xKyaRIZTZLg37wC3RinBU9sJsCYYctTaGWAVEhLh8Uacrw4HaatbM39N3qFcGkm1DWlgOlC6bdphvgm7sNGI6Deyrl8TZPNdcd8DF/2RGn5ee8nM+nvg5V8ReCwovqWla+JuHNnc3knk6UT4QL7q6MM5qbrtwH0gZSvHN4LlXLUQB0wrxhOasr6hVS1UStG0A8ydBCfK6EDc+nz49Irgb6pT8+nAWHX4lDH5zQrDQ6gjvSoWD899dS/JuJ5tOMZIibp8csfiClaqKH5hNiggnNL65Kz9eXtzFiziDGtuJyJvFj6yfk2TKGX8QLx9Wkpeg5M6Zb14U7mW9znoD919z7E8y9IxgQUBmyB4j6UwB4KBKVi6KD7g244fU8TCM1SHzDeHc22dO04X+pAb/qLKPm3ux/OZvhLP/iIuiDBsBQRfzFYfPFNr2m2PHhlmr3JSYt/K5s9NA1Xw////////////////////////////////////////////////////////////////AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")!

    let decoded = try TCSB.tccDescramble(package.subdata(in: 16..<384))
    #expect(decoded.subdata(in: 256..<272) == apKey)
    #expect(decoded.subdata(in: 192..<208) == apPublicPrefix)
    let derived = try TCSB.enableOPTEEDescriptor(wrapped, otp: otp, keyPackage: package)
    let unpacked = try TCSB.unpackOPTEEDescriptor(derived, otp: otp, keyPackage: package)
    #expect(unpacked.sealKeySource == "factory-keypackage-ap-public")
    #expect(unpacked.descriptor[0x1e] == 1)
    #expect(try TCSB.sealOPTEEDescriptor(unpacked.descriptor,
                                         key: apPublicPrefix) == unpacked.descriptor.suffix(16))
    let knownAnswer = try TCSB.tccCrypt(Data(count: 16), key: Data(0..<16)).map {
        String(format: "%02x", $0)
    }.joined()
    #expect(knownAnswer == "892185f0a353aa0512906a899efef8d4")
}

@Test func opteeDescriptorRejectsUnavailableAPPublicSealKey() throws {
    let apKey = Data(1...16)
    var otp = Data(count: 0x10000)
    otp.replaceSubrange(0x14b0..<0x14c0, with: apKey)
    otp.replaceSubrange(0x1940..<0x1980, with: Data(0..<64))
    var plain = Data(count: 0x200)
    plain.replaceSubrange(0x1f0..<0x200,
                          with: try TCSB.sealOPTEEDescriptor(plain, key: Data(16..<32)))
    var wrapped = try TCSB.tccCrypt(plain.prefix(0x180), key: apKey)
    wrapped.append(plain.suffix(0x80))
    #expect(throws: Failure.self) {
        _ = try TCSB.enableOPTEEDescriptor(wrapped, otp: otp)
    }
}

@Test func generatesAndValidatesTCSBKeyset() throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("gen5w-tcsb-keys-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: root) }
    let directory = try TCSBKeyset.generate(at: root.appendingPathComponent("TCSB-Keys"))
    try TCSBKeyset.validate(directory)
    var aesKeys = Set<Data>()
    for name in TCSBKeyset.classes {
        let classDirectory = directory.appendingPathComponent(name)
        let pem = try String(contentsOf: classDirectory.appendingPathComponent("signkey.pem"), encoding: .utf8)
        #expect(pem.contains("-----BEGIN EC PRIVATE KEY-----"))
        let aes = try Data(contentsOf: classDirectory.appendingPathComponent("enckey.bin"))
        #expect(aes.count == 16)
        aesKeys.insert(aes)
        #if !os(Windows)
        let attributes = try FileManager.default.attributesOfItem(atPath: classDirectory.appendingPathComponent("enckey.bin").path)
        #expect((attributes[.posixPermissions] as? NSNumber)?.intValue == 0o600)
        #endif
    }
    #expect(aesKeys.count == TCSBKeyset.classes.count)
    #expect(FileManager.default.fileExists(atPath: directory.appendingPathComponent("tcsb-keyset.json").path))
    #expect(throws: Failure.self) {
        try TCSBKeyset.generate(at: directory)
    }
}

@Test func updateDecryptionSpansChunks() throws {
    let key = Data(0..<16)
    let iv = Data(key.reversed())
    let first = Data(repeating: 97, count: FirmwareBuild.chunkSize)
    let last = Data("last chunk".utf8)
    let padding = Data(repeating: 6, count: 6)
    let cipher = try TCSB.aesCrypt(first + last + padding, key: key, iv: iv)
    var offset = 0
    var recovered = Data()
    let checksum = try FirmwareBuild.decrypt(count: cipher.count, key: key, iv: iv, read: { count in
        defer { offset += count }
        return cipher.subdata(in: offset..<offset + count)
    }, write: { recovered.append($0) })
    #expect(recovered == first + last)
    #expect(checksum == "62de8b8eab6da692fd92d77d9a48f60bc859d982084e0afc43a50789")
}

@Test func sourcePreflightVerifiesCredentialsAndDetectsStockOPTEE() throws {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("gen5w-source-\(UUID().uuidString)", isDirectory: true)
    let staging = root.appendingPathComponent("staging", isDirectory: true)
    let encrypted = staging.appendingPathComponent("enc_system", isDirectory: true)
    try fm.createDirectory(at: encrypted, withIntermediateDirectories: true)
    defer { try? fm.removeItem(at: root) }

    let tar = try HostTools.executable("tar")
    let system = root.appendingPathComponent("new_system_package_ECOHMC.IND.test.tar")
    let extra = root.appendingPathComponent("new_extra_package_ECOHMC.IND.test.tar")
    let software = root.appendingPathComponent("sw_backup.tar")
    try Data([0]).write(to: extra)
    try Data([0]).write(to: software)
    let key = Data(0..<16)
    let iv = Data(key.reversed())
    let input = Data("\(key.hex):\(iv.hex)".utf8)
    let wrongIV = Data("\(key.hex):\(key.hex)".utf8)

    for enabled in [false, true] {
        var bootloader = Data("ANDROID@TCSBLBS_".utf8) + Data(count: 496)
        for index in 0..<9 {
            bootloader.put(UInt64(bootloader.count), at: 0x20 + 16 * index)
            bootloader.put(UInt64(512), at: 0x28 + 16 * index)
            var segment = Data(count: 512)
            if index == 4 {
                segment[0x1e] = enabled ? 1 : 0
                segment.replaceSubrange(0x1f0..<0x200, with: try TCSB.sealOPTEEDescriptor(segment))
            }
            bootloader.append(segment)
        }
        let cipher = try TCSB.aesCrypt(bootloader + Data(repeating: 16, count: 16), key: key, iv: iv)
        let digest = try FirmwareBuild.decrypt(count: cipher.count, key: key, iv: iv, read: { _ in cipher }, write: { _ in })
        try cipher.write(to: encrypted.appendingPathComponent("enc_lk.rom"))
        try Data(": lk.rom:\(digest)\n".utf8).write(to: staging.appendingPathComponent("update.info"))
        _ = try MachineImage.run(tar, ["-cf", system.path, "-C", staging.path, "update.info", "enc_system"])

        #expect(try FirmwareBuild.inspectSource(package: root, credentials: input) == enabled)
        #expect(throws: Failure.self) {
            try FirmwareBuild.inspectSource(package: root, credentials: wrongIV)
        }
        let output = root.appendingPathComponent("image")
        let space = try FirmwareBuild.checkDestination(package: root, output: output, diskSize: .gb64,
                                                       opteeEnabled: enabled, skipNavigationMaps: true)
        // Synthetic navigation is bytes; the fixed term dominates. Pin it near
        // the honest ~6 GiB so a full logical navi partition can never sneak
        // back into the requirement.
        #expect(space.required > 6 * 1024 * 1024 * 1024)
        #expect(space.required < 7 * 1024 * 1024 * 1024)
        #expect(throws: Failure.self) {
            try FirmwareBuild.checkDestination(package: root, output: output, diskSize: .gb64,
                                               opteeEnabled: enabled, skipNavigationMaps: false)
        }
        if enabled {
            #expect(throws: Failure.self) {
                try FirmwareBuild.run(package: root, output: output, credentials: input, diskSize: .gb64,
                                      qemu: tar, ext4: Ext4Formatter(tar))
            }
            #expect(!fm.fileExists(atPath: output.path))
        }
    }
}

@Test func destinationSpaceCoversBothBranchesWithoutRealGigabytes() throws {
    // The sufficiency boundary is pure logic: pin it without touching disk.
    let required = 7_000_000_000
    #expect(FirmwareBuild.DestinationSpace(available: required, required: required).isSufficient)
    #expect(!FirmwareBuild.DestinationSpace(available: required - 1, required: required).isSufficient)
}

@Test func imageBuildRefusesWhenShortWithoutWritingAnything() throws {
    // Negative invariant for the space guard: with zero bytes available the
    // build must refuse cleanly before creating anything, all without
    // cluttering a real volume to prove it.
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("gen5w-space-\(UUID().uuidString)", isDirectory: true)
    let staging = root.appendingPathComponent("staging", isDirectory: true)
    let encrypted = staging.appendingPathComponent("enc_system", isDirectory: true)
    try fm.createDirectory(at: encrypted, withIntermediateDirectories: true)
    defer { try? fm.removeItem(at: root) }

    let tar = try HostTools.executable("tar")
    let system = root.appendingPathComponent("new_system_package_ECOHMC.IND.test.tar")
    let extra = root.appendingPathComponent("new_extra_package_ECOHMC.IND.test.tar")
    let software = root.appendingPathComponent("sw_backup.tar")
    try Data([0]).write(to: extra)
    try Data([0]).write(to: software)
    let key = Data(0..<16)
    let iv = Data(key.reversed())
    let input = Data("\(key.hex):\(iv.hex)".utf8)

    var bootloader = Data("ANDROID@TCSBLBS_".utf8) + Data(count: 496)
    for index in 0..<9 {
        bootloader.put(UInt64(bootloader.count), at: 0x20 + 16 * index)
        bootloader.put(UInt64(512), at: 0x28 + 16 * index)
        var segment = Data(count: 512)
        if index == 4 {
            segment.replaceSubrange(0x1f0..<0x200, with: try TCSB.sealOPTEEDescriptor(segment))
        }
        bootloader.append(segment)
    }
    let cipher = try TCSB.aesCrypt(bootloader + Data(repeating: 16, count: 16), key: key, iv: iv)
    try cipher.write(to: encrypted.appendingPathComponent("enc_lk.rom"))
    let digest = try FirmwareBuild.decrypt(count: cipher.count, key: key, iv: iv, read: { _ in cipher }, write: { _ in })
    try Data(": lk.rom:\(digest)\n".utf8).write(to: staging.appendingPathComponent("update.info"))
    _ = try MachineImage.run(tar, ["-cf", system.path, "-C", staging.path, "update.info", "enc_system"])

    let output = root.appendingPathComponent("image")
    let starved = try FirmwareBuild.checkDestination(package: root, output: output, diskSize: .gb64,
                                                     opteeEnabled: false, skipNavigationMaps: true, available: 0)
    #expect(!starved.isSufficient)
    let ample = try FirmwareBuild.checkDestination(package: root, output: output, diskSize: .gb64,
                                                   opteeEnabled: false, skipNavigationMaps: true,
                                                   available: Int.max)
    #expect(ample.isSufficient)
    #expect(ample.required == starved.required)

    do {
        try FirmwareBuild.run(package: root, output: output, credentials: input, diskSize: .gb64,
                              qemu: tar, ext4: Ext4Formatter(tar), skipNavigationMaps: true, availableSpace: 0)
        Issue.record("expected the space guard to refuse the build")
    } catch let failure as Failure {
        #expect(failure.description.contains("GiB free"))
    }
    #expect(!fm.fileExists(atPath: output.path))
}
