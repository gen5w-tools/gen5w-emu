import CFirmware
import Foundation
import Gen5WControl
#if os(Windows)
import WinSDK
#endif

public enum FirmwareBuild {
    static let chunkSize = 16_777_088

    struct BootRegions {
        let boot: Data
        let secure: Data
        let lengths: [Int]
    }

    static func bootRegions(_ container: Data) throws -> BootRegions {
        guard container.count >= 512, container.starts(with: "ANDROID@TCSBLBS_".utf8) else {
            throw Failure("Unsupported update bootloader container.")
        }
        let bootSize = MachineImage.bootAreaSize
        let slots: [(Int?, Int)] = [(0x20000, 0x200), (0x20200, 0x1de00), (nil, 100 * 1024 * 1024),
                                    (0x3e000, 0x1000), (0x3f000, 0x400), (0x3f400, 0x400),
                                    (0x3f800, bootSize - 0x3f800), (0, 0x200), (0x200, 0x1fe00)]
        var boot = Data(count: bootSize)
        var secure = Data()
        var lengths = [Int]()
        for (index, slot) in slots.enumerated() {
            let offset = 0x20 + 16 * index
            let start: UInt64 = container.le(offset)
            let size: UInt64 = container.le(offset + 8)
            guard start >= 512, start % 512 == 0, size > 0, size <= slot.1,
                  start <= container.count, size <= UInt64(container.count) - start else {
                throw Failure("Invalid update bootloader segment.")
            }
            let count = Int(size)
            let contents = container.subdata(in: Int(start)..<Int(start) + count)
            if let location = slot.0 {
                boot.replaceSubrange(location..<location + count, with: contents)
            } else {
                secure = contents
            }
            lengths.append(count)
        }
        return BootRegions(boot: boot, secure: secure, lengths: lengths)
    }

    private static func sha224(_ data: Data) -> Data {
        var hash = Data(count: 28)
        hash.withUnsafeMutableBytes { result in
            data.withUnsafeBytes { gen5w_sha224($0.baseAddress, $0.count, result.bindMemory(to: UInt8.self).baseAddress!) }
        }
        return hash
    }

    private static func credentials(_ text: Data) throws -> (key: Data, iv: Data) {
        let line = String(decoding: text, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        guard line.range(of: "^[a-fA-F0-9]{32}:[a-fA-F0-9]{32}$", options: .regularExpression) != nil else {
            throw Failure("Enter the key and IV as 32 hexadecimal characters each.")
        }
        func decode(_ field: Substring) -> Data {
            let bytes = Array(field.utf8)
            return Data(stride(from: 0, to: bytes.count, by: 2).map {
                UInt8(String(decoding: bytes[$0..<$0 + 2], as: UTF8.self), radix: 16)!
            })
        }
        let fields = line.split(separator: ":")
        return (decode(fields[0]), decode(fields[1]))
    }

    static func decrypt(count: Int, key: Data, iv: Data, read: (Int) throws -> Data,
                        write: (Data) throws -> Void) throws -> String {
        guard count > 0, count % 16 == 0 else { throw Failure("Invalid AES-CBC payload.") }
        var remaining = count
        var chain = iv
        var digests = Data()
        while remaining > 0 {
            let length = min(remaining, chunkSize)
            let ciphertext = try read(length)
            var plaintext = try TCSB.aesCrypt(ciphertext, key: key, iv: chain, decrypt: true)
            chain = ciphertext.suffix(16)
            remaining -= length
            if remaining == 0 {
                guard let padding = plaintext.last, (1...16).contains(padding),
                      plaintext.suffix(Int(padding)).allSatisfy({ $0 == padding }) else {
                    throw Failure("Decryption failed. Check the key and IV.")
                }
                plaintext.removeLast(Int(padding))
            }
            if !plaintext.isEmpty {
                digests.append(sha224(plaintext))
                try write(plaintext)
            }
        }
        return sha224(digests).hex
    }

    private struct Update {
        let system: URL
        let extra: URL
        let navigation: [URL]
        let navigationBytes: Int

        init(_ folder: URL, skipMaps: Bool) throws {
            let fm = FileManager.default
            func files(_ dir: URL) throws -> [URL] {
                #if os(Windows)
                return try fm.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil)
                #else
                return try fm.contentsOfDirectory(at: dir, includingPropertiesForKeys: [.isDirectoryKey, .isRegularFileKey])
                #endif
            }
            func isDirectory(_ dir: URL) -> Bool {
                #if os(Windows)
                return FirmwareBuild.isWindowsDirectory(dir)
                #else
                return (try? dir.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true
                #endif
            }
            func candidates(_ files: [URL]) -> [URL] {
                files.filter { $0.lastPathComponent.hasPrefix("new_system_package_") && $0.pathExtension == "tar" }
            }
            let direct = try files(folder)
            var packages = candidates(direct)
            if packages.isEmpty {
                for dir in direct where isDirectory(dir) {
                    packages += candidates(try files(dir))
                }
            }
            guard packages.count == 1, let system = packages.first else {
                throw Failure("Choose a Gen5W update folder with one new system package.")
            }
            let parent = system.deletingLastPathComponent()
            let extra = parent.appendingPathComponent("new_extra_" + system.lastPathComponent.dropFirst("new_system_".count))
            let software = parent.appendingPathComponent("sw_backup.tar")
            let maps = try files(parent).filter {
                $0.lastPathComponent.range(of: #"^navi_backup\.tar[1-9][0-9]*$"#, options: .regularExpression) != nil
            }.sorted { $0.lastPathComponent < $1.lastPathComponent }
            let selected = skipMaps ? [] : maps
            guard skipMaps || !maps.isEmpty else { throw Failure("The navigation archive is missing.") }
            var sizes: [URL: Int] = [:]
            for archive in [system, extra, software] + selected {
                guard let size = try? Self.fileSize(archive) else {
                    throw Failure("Archive \(archive.lastPathComponent) is missing or unreadable.")
                }
                sizes[archive] = size
            }
            self.system = system
            self.extra = extra
            navigation = [software] + selected
            var total = 0
            for archive in navigation {
                let (next, overflow) = total.addingReportingOverflow(sizes[archive]!)
                guard !overflow else { throw Failure("Navigation archive size exceeds supported capacity.") }
                total = next
            }
            navigationBytes = total
        }

        static func fileSize(_ url: URL) throws -> Int {
            #if os(Windows)
            let values = try FileManager.default.attributesOfItem(atPath: url.resolvingSymlinksInPath().path)
            let regular = values[.type] as? FileAttributeType == .typeRegular
            let count = (values[.size] as? NSNumber).flatMap { Int(exactly: $0.uint64Value) }
            #else
            let values = try url.resolvingSymlinksInPath().resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey])
            let regular = values.isRegularFile == true
            let count = values.fileSize
            #endif
            guard regular, let count else { throw Failure("Expected a regular file at \(url.path).") }
            return count
        }
    }

    static func validateSestBackup(_ data: Data) throws {
        guard data.count == 64 * 1024 * 1024 else {
            throw Failure("sest_backup.img must be exactly 64 MiB.")
        }
        // ext4 superblock magic, little-endian 0xef53 at offset 0x438.
        guard data[0x438] == 0x53, data[0x439] == 0xef else {
            throw Failure("sest_backup.img must be a raw ext4 partition image.")
        }
    }

    public static func validateSestBackup(at url: URL) throws {
        _ = try readSestBackup(url)
    }

    private static func readSestBackup(_ url: URL) throws -> Data {
        guard try Update.fileSize(url) == 64 * 1024 * 1024 else {
            throw Failure("sest_backup.img must be exactly 64 MiB.")
        }
        let data = try Data(contentsOf: url)
        try validateSestBackup(data)
        return data
    }

    private static func payloadManifest(_ update: Update) throws -> String {
        let archive = try FirmwareArchive(update.system)
        return try archive.withMember("update.info", limit: 1024 * 1024) { count in
            guard let text = String(data: try archive.read(count), encoding: .utf8) else {
                throw Failure("Invalid update.info encoding.")
            }
            return text
        }
    }

    private static func verifiedPayload(_ name: String, update: Update, manifest: String, limit: Int,
                                        key: Data, iv: Data, write: (Data) throws -> Void) throws {
        let archive = try FirmwareArchive(update.system)
        let digest = try archive.withMember("enc_system/enc_" + name, limit: limit + 16) { count in
            try decrypt(count: count, key: key, iv: iv, read: archive.read, write: write)
        }
        let prefix = ": \(name):"
        let hashes = manifest.components(separatedBy: .newlines).filter { $0.hasPrefix(prefix) }
            .map { $0.dropFirst(prefix.count).trimmingCharacters(in: .whitespaces) }
        guard hashes == [digest] else {
            throw Failure("Package verification failed for \(name). Check the update files, key and IV.")
        }
    }

    private static func sourceBoot(_ update: Update, manifest: String, key: Data, iv: Data) throws -> BootRegions {
        var payload = Data()
        try verifiedPayload("lk.rom", update: update, manifest: manifest, limit: 100 * 1024 * 1024,
                            key: key, iv: iv) { payload.append($0) }
        return try bootRegions(payload)
    }

    static func packMicom(from system: URL, manifest: String, key: Data, iv: Data, into bundle: URL) throws {
        let memberName = "enc_micom_sw.bin"
        let digestPrefix = ": micom_sw.bin:"
        var section = ""
        var expected: [String: String] = [:]
        var defaultMember: String?
        for line in manifest.components(separatedBy: .newlines) {
            if line.hasPrefix("./") { section = String(line.dropFirst(2)) }
            guard line.hasPrefix(digestPrefix) else { continue }
            let digest = String(line.dropFirst(digestPrefix.count)).trimmingCharacters(in: .whitespaces)
            let member = "enc_\(section)/\(memberName)"
            guard section.range(of: #"\Amicom/[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+\z"#, options: .regularExpression) != nil,
                  digest.range(of: #"\A[0-9a-f]{56}\z"#, options: .regularExpression) != nil,
                  expected.updateValue(digest, forKey: member) == nil else {
                throw Failure("Invalid MICOM entry in update.info.")
            }
            if defaultMember == nil { defaultMember = member }
        }

        let root = MicomCompanion.bundleDirectory(bundle)
        #if !os(Windows)
        let fm = FileManager.default
        #endif
        let archive = try FirmwareArchive(system)
        while let entry = try archive.next() {
            let path = entry.name.hasPrefix("./") ? String(entry.name.dropFirst(2)) : entry.name
            guard path.hasPrefix("enc_micom/"), path.hasSuffix("/" + memberName) else { continue }
            guard entry.regular, entry.size > 0, entry.size <= MicomCompanion.flashSize + 16,
                  let expectedDigest = expected.removeValue(forKey: path) else {
                throw Failure("Unexpected, duplicate or invalid MICOM payload \(path).")
            }
            var plaintext = Data()
            let digest = try decrypt(count: entry.size, key: key, iv: iv, read: archive.read) {
                plaintext.append($0)
            }
            guard digest == expectedDigest else {
                throw Failure("Package verification failed for \(path). Check the update files, key and IV.")
            }
            let flash = try MicomCompanion.packFlash(plaintext)
            let variant = String(path.dropFirst("enc_micom/".count).dropLast(memberName.count + 1))
            #if os(Windows)
            try FirmwareArchive.ensureWindowsDirectory(at: root)
            var directory = root
            for part in variant.split(separator: "/") {
                directory = directory.appendingPathComponent(String(part), isDirectory: true)
                try FirmwareArchive.ensureWindowsDirectory(at: directory)
            }
            #else
            let directory = root.appendingPathComponent(variant, isDirectory: true)
            try fm.createDirectory(at: directory, withIntermediateDirectories: true)
            #endif
            try flash.write(to: directory.appendingPathComponent("flash.bin"), options: .withoutOverwriting)

            if path == defaultMember {
                try flash.write(to: MicomCompanion.bundledFlashPath(bundle), options: .withoutOverwriting)
            }
        }
        guard expected.isEmpty else {
            throw Failure("Missing MICOM payloads: \(expected.keys.sorted().joined(separator: ", ")).")
        }
    }

    public static func inspectSource(package: URL, credentials input: Data) throws -> Bool {
        let (key, iv) = try credentials(input)
        let update = try Update(package, skipMaps: true)
        let boot = try sourceBoot(update, manifest: payloadManifest(update), key: key, iv: iv).boot
        return try TCSB.opteeEnabled(in: boot)
    }

    public struct DestinationSpace: Sendable {
        public let available: Int
        public let required: Int
        public var isSufficient: Bool { available >= required }
    }

    public static func checkDestination(package: URL, output: URL, diskSize: DiskSize,
                                        opteeEnabled: Bool, skipNavigationMaps: Bool,
                                        available: Int? = nil) throws -> DestinationSpace {
        let update = try Update(package, skipMaps: skipNavigationMaps)
        let disk = try newGPT(layout: opteeEnabled ? .secure : .nonSecure, diskSize: diskSize)
        return try destinationSpace(output, update: update, disk: disk, available: available)
    }

    private static func destinationSpace(_ output: URL, update: Update, disk: GPT,
                                          available: Int? = nil) throws -> DestinationSpace {
        let fm = FileManager.default
        let parent = output.deletingLastPathComponent()
        #if os(Windows)
        guard HostTools.isWindowsDrivePath(HostTools.path(output)) else {
            throw Failure("Choose a destination on a local Windows drive.")
        }
        let directory = isWindowsDirectory(parent)
        #else
        let directory = try parent.resourceValues(forKeys: [.isDirectoryKey]).isDirectory == true
        #endif
        guard directory, fm.isWritableFile(atPath: parent.path) else {
            throw Failure("Choose a writable destination folder.")
        }
        try validateDestination(output)
        let gib = 1024 * 1024 * 1024
        // The builder materializes one partition image at a time as a sparse
        // raw payload: only mkfs metadata is real (inode tables at the default
        // 16 KiB ratio are ~1/64 of the partition, plus bitmaps and journal),
        // so size the fixed term at 1/64 of the largest populated partition
        // plus 6 GiB of headroom for the thin qcow2, MICOM/OTP sidecars and
        // raw probes. Unpacked update trees stay fully counted through
        // navigationBytes so large OEM packages remain protected.
        let fixed = disk.parts["navi"]!.count / 64 + 6 * gib
        guard update.navigationBytes <= (Int.max - fixed - gib) / 2 else {
            throw Failure("Navigation archive size exceeds supported capacity.")
        }
        let required = 2 * update.navigationBytes + fixed
        // Tests inject available to cover both branches without real gigabytes;
        // production always measures the destination filesystem.
        let measured: Int
        if let available {
            measured = available
        } else {
            #if os(Windows)
            var free = ULARGE_INTEGER()
            guard HostTools.withWindowsPath(parent, { GetDiskFreeSpaceExW($0, &free, nil, nil) }) else {
                throw Failure("Could not determine free space in the destination folder (Win32 \(GetLastError())).")
            }
            measured = Int(clamping: free.QuadPart)
            #else
            guard let size = try fm.attributesOfFileSystem(forPath: parent.path)[.systemFreeSize] as? NSNumber else {
                throw Failure("Could not determine free space in the destination folder.")
            }
            measured = size.intValue
            #endif
        }
        return DestinationSpace(available: measured, required: required)
    }

    #if os(Windows)
    private static func isWindowsDirectory(_ url: URL) -> Bool {
        var directory: ObjCBool = false
        return FileManager.default.fileExists(atPath: url.path, isDirectory: &directory) && directory.boolValue
    }
    #endif

    public enum BootChain: Sendable {
        case zeroKey
        case generateKeyset
        case existingKeyset(URL)
    }

    public static func run(package: URL, output: URL, credentials input: Data,
                           diskSize: DiskSize, enableOPTEE: Bool = false, sestBackup: URL? = nil,
                           qemu: URL, ext4: Ext4Formatter, bootChain: BootChain = .zeroKey,
                           skipNavigationMaps: Bool = false,
                           progress: (String) -> Void = { _ in },
                           availableSpace: Int? = nil) throws {
        let (key, iv) = try credentials(input)
        let update = try Update(package, skipMaps: skipNavigationMaps)
        let manifest = try payloadManifest(update)
        progress("Verifying the update bootloader…")
        var regions = try sourceBoot(update, manifest: manifest, key: key, iv: iv)
        let sourceOPTEE = try TCSB.opteeEnabled(in: regions.boot)
        let optee = sourceOPTEE || enableOPTEE
        let sestBackupData: Data?
        if optee {
            guard let sestBackup else {
                throw Failure("OP-TEE requires a raw 64 MiB sest_backup.img containing the factory TA certificates.")
            }
            sestBackupData = try readSestBackup(sestBackup)
        } else {
            guard sestBackup == nil else { throw Failure("sest_backup.img requires OP-TEE.") }
            sestBackupData = nil
        }
        if enableOPTEE && !sourceOPTEE {
            progress("Enabling OP-TEE in the boot descriptor…")
            regions = BootRegions(boot: try TCSB.enableOPTEEBoot(regions.boot),
                                  secure: regions.secure, lengths: regions.lengths)
        }

        let disk = try newGPT(layout: optee ? .secure : .nonSecure, diskSize: diskSize)
        let space = try destinationSpace(output, update: update, disk: disk, available: availableSpace)
        let gib = 1024 * 1024 * 1024
        guard space.isSufficient else {
            throw Failure("Choose a destination with at least \((space.required + gib - 1) / gib) GiB free.")
        }
        func partition(_ name: String) throws -> MachineImage.PartitionExtent {
            guard let part = disk.parts[name] else { throw Failure("GPT is missing the \(name) partition.") }
            return part
        }
        let fm = FileManager.default
        let parent = output.deletingLastPathComponent()
        let work = parent.appendingPathComponent(".gen5w-build-\(UUID().uuidString)", isDirectory: true)
        #if os(Windows)
        try HostTools.withPrivateSecurity(directory: true) { attributes in
            try HostTools.withWindowsPath(work) {
                guard CreateDirectoryW($0, attributes) else {
                    throw Failure("Could not create a private firmware staging folder (Win32 \(GetLastError())).")
                }
            }
        }
        #else
        try fm.createDirectory(at: work, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        #endif
        defer { try? fm.removeItem(at: work) }
        let bundle = work.appendingPathComponent("image", isDirectory: true)
        try fm.createDirectory(at: bundle, withIntermediateDirectories: false)
        progress("Verifying and packing MICOM firmware…")
        try packMicom(from: update.system, manifest: manifest, key: key, iv: iv, into: bundle)
        let card = bundle.appendingPathComponent("emmc.qcow2")
        let payload = work.appendingPathComponent("payload")
        let user = 2 * MachineImage.bootAreaSize

        func install(_ offset: Int, _ capacity: Int, source: URL = payload) throws {
            let size = try Update.fileSize(source)
            guard size > 0, size <= capacity else { throw Failure("Payload exceeds its partition.") }
            let target = MachineImage.imageOptions(card, format: "qcow2", offset: offset, count: capacity)
            _ = try MachineImage.run(qemu, ["convert", "-n", "-f", "raw", "--target-image-opts", HostTools.path(source), target])
        }
        func installPartition(_ name: String) throws {
            let part = try partition(name)
            try install(user + part.offset, part.count)
        }
        func filesystem(_ name: String, tree: URL? = nil) throws {
            progress("Creating \(name) filesystem")
            // Empty filesystems must span their whole GPT partition. A fixed
            // 64 MiB image inside a 1 GiB /data (or a multi-GiB upgrade,
            // oem_data, navi2, ...) leaves the guest with a tiny filesystem
            // and unusable trailing sectors.
            let blocks = try partition(name).count / 4096
            try ext4.make(at: payload, label: name, blocks: blocks, tree: tree)
            try installPartition(name)
            try fm.removeItem(at: payload)
        }

        _ = try MachineImage.run(qemu, ["create", "-f", "qcow2", HostTools.path(card), String(user + disk.size)])
        for (offset, data) in [(0, disk.primary), (disk.size - disk.backup.count, disk.backup)] {
            try data.write(to: payload)
            try install(user + offset, data.count)
        }
        let keysetDirectory = bundle.appendingPathComponent("TCSB-Keys", isDirectory: true)
        let keys: [String: TCSBKeyset.Key]?
        switch bootChain {
        case .zeroKey:
            keys = nil
        case .generateKeyset:
            keys = try TCSBKeyset.load(TCSBKeyset.generate(at: keysetDirectory))
        case .existingKeyset(let source):
            let selected = try TCSBKeyset.load(source)
            try TCSBKeyset.save(selected, at: keysetDirectory)
            keys = selected
        }

        let boot: Data
        let secure: Data
        if let keys {
            progress("Provisioning the boot chain…")
            let prepared = try TCSB.prepare(regions, keys: keys)
            boot = prepared.boot
            secure = prepared.secure
            try MachineImage.writeOTP(prepared.otp, to: bundle.appendingPathComponent("OTP.bin"), replace: false)

            let template = Data(count: try partition("settings").count)
            try TCSB.manufacturingSettings(template).write(to: payload)
            try installPartition("settings")
            var receipt = prepared.receipt
            receipt["settings"] = ["attempt_secure_offset": "0xa00", "secure_error_offset": "0x1000",
                                   "source": "blank"]
            let json = try JSONSerialization.data(withJSONObject: receipt, options: [.prettyPrinted, .sortedKeys])
            try (json + Data([10])).write(to: bundle.appendingPathComponent("tcsb-provisioning.json"))
        } else {
            boot = regions.boot
            secure = regions.secure
        }
        try boot.write(to: payload)
        try install(0, boot.count)
        try secure.write(to: payload)
        try installPartition("secure")

        for (name, target) in [("boot.img", "boot"), ("recovery.img", "recovery"), ("splash.img", "splash"),
                               ("device_tree.dtb", "dtb"), ("system.ext4", "system")] {
            progress("Verifying and installing \(name)…")
            try Data().write(to: payload)
            let capacity = try partition(target).count
            do {
                let handle = try FileHandle(forWritingTo: payload)
                defer { try? handle.close() }
                try verifiedPayload(name, update: update, manifest: manifest, limit: capacity,
                                    key: key, iv: iv, write: handle.write(contentsOf:))
            }
            if let keys, name == "boot.img" || name == "recovery.img" {
                let image = try Data(contentsOf: payload)
                try TCSB.wrapAndroid(image, key: keys["apkey"]!).write(to: payload)
            }
            try installPartition(target)
        }
        try fm.removeItem(at: payload)
        if let sestBackupData {
            progress("Installing factory TA certificates from sest_backup.img")
            try sestBackupData.write(to: payload)
            try installPartition("sest_backup")
            try fm.removeItem(at: payload)
        }

        let tree = work.appendingPathComponent("tree", isDirectory: true)
        func populate(_ name: String, _ body: (inout Int) throws -> Void) throws {
            try fm.createDirectory(at: tree, withIntermediateDirectories: false)
            var budget = try partition(name).count
            try body(&budget)
            try filesystem(name, tree: tree)
            try fm.removeItem(at: tree)
        }
        try populate("vr1") { budget in
            try FirmwareArchive(update.extra).unpack(into: tree.appendingPathComponent("vr1"), prefix: "vr1", budget: &budget)
        }
        try populate("vr2") { budget in
            let archive = try FirmwareArchive(update.system)
            let voice = work.appendingPathComponent("vr2.tar")
            try archive.withMember("vr/VR2_PACKAGE.tar", limit: budget) { try archive.copy($0, to: voice) }
            try FirmwareArchive(voice).unpack(into: tree.appendingPathComponent("vr2"), prefix: "vr2_backup", budget: &budget)
            try fm.removeItem(at: voice)
        }
        try populate("navi") { budget in
            #if os(Windows)
            // Match the Windows supervisor's /storage/navi/navi layout.
            let navigation = tree.appendingPathComponent("navi", isDirectory: true)
            #else
            let navigation = tree
            #endif
            for path in update.navigation {
                progress("Importing \(path.lastPathComponent)")
                try FirmwareArchive(path).unpack(into: navigation, prefix: "navi_backup", budget: &budget)
            }
        }
        for name in ["data", "cache", "upgrade", "navi2", "oem_data", "log",
                     "securedata", "sest"] where disk.parts[name] != nil {
            try filesystem(name)
        }
        progress("Checking the completed disk…")
        _ = try MachineImage.run(qemu, ["check", "-f", "qcow2", HostTools.path(card)])
        try validateDestination(output)
        #if os(Windows)
        try HostTools.publish(bundle, to: output)
        #else
        try fm.moveItem(at: bundle, to: output)
        #endif
    }

    private static func validateDestination(_ output: URL) throws {
        #if os(Windows)
        // GetFileAttributesW also sees a symlink whose target is missing.
        let occupied = HostTools.withWindowsPath(output) { GetFileAttributesW($0) != INVALID_FILE_ATTRIBUTES }
        #else
        let fm = FileManager.default
        let occupied = fm.fileExists(atPath: output.path) || (try? fm.destinationOfSymbolicLink(atPath: output.path)) != nil
        #endif
        if occupied {
            throw Failure("An item named \(output.lastPathComponent) already exists. Choose another name or folder.")
        }
    }
}
