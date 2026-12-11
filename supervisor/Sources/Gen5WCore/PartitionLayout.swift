import Foundation
import Gen5WControl

extension FirmwareBuild {
    public enum PartitionLayout: String, CaseIterable, Identifiable, Sendable {
        case nonSecure = "non-secure"
        case secure

        public var id: String { rawValue }
        public var displayName: String {
            switch self {
            case .nonSecure: "Non-secure VM"
            case .secure: "Secure boot"
            }
        }
    }

    public enum DiskSize: Int, CaseIterable, Identifiable, Sendable {
        case gb64 = 64
        case gb128 = 128

        public var id: Int { rawValue }
        public var displayName: String { "\(rawValue) GB" }

        // Exact eMMC user-area sector counts from the captured 64 GB and
        // 128 GB devices. These are GB-class capacities, not 64/128 GiB.
        var sectors: UInt64 {
            switch self {
            case .gb64: 124_321_793
            case .gb128: 248_643_584
            }
        }
    }

    struct GPT {
        let size: Int
        let parts: [String: MachineImage.PartitionExtent]
        let primary: Data
        let backup: Data
    }

    /// Generate the contiguous GPT used by a new base image. Layout-specific
    /// partition sizes remain fixed across capacities. The capacity delta is
    /// split equally between navi and navi2, preserving the layout's reseved
    /// tail and reproducing both measured source layouts exactly.
    static func newGPT(layout: PartitionLayout, diskSize: DiskSize) throws -> GPT {
        let mib = UInt64(2048)
        var sizes: [String: UInt64] = [
            "secure": 100 * mib,
            "boot": 15 * mib,
            "system": (layout == .secure ? 2248 : 2048) * mib,
            "data": 1024 * mib,
            "cache": 160 * mib,
            "recovery": 32 * mib,
            "splash": 16 * mib,
            "kpanic": 4 * mib,
            "misc": 4 * mib,
            "settings": 4 * mib,
            "dtb": 5 * mib,
            "telesecurity": 16 * mib,
            "telesecurity_backup": 16 * mib,
            "snapshot": 192 * mib,
            "qb_data": 100 * mib,
            "upgrade": (layout == .secure ? 7680 : 15360) * mib,
            "vr1": (layout == .secure ? 1536 : 3280) * mib,
            "vr2": (layout == .secure ? 512 : 2048) * mib,
            "recovery_mirror": 32 * mib,
            "splash_mirror": 16 * mib,
            "boot_mirror": 16 * mib,
            "oem_data": (layout == .secure ? 1024 : 3072) * mib,
            "log": 512 * mib,
            "tcc": mib,
            "reseved": layout == .secure ? 800_701 : 6_600_637,
        ]
        var order = [
            "secure", "boot", "system", "data", "cache", "recovery", "splash",
            "kpanic", "misc", "settings", "dtb", "telesecurity",
            "telesecurity_backup", "snapshot", "qb_data", "upgrade", "vr1", "vr2",
            "recovery_mirror", "splash_mirror", "boot_mirror", "oem_data", "log",
            "navi", "navi2", "tcc",
        ]
        if layout == .secure {
            sizes["securedata"] = 1024 * mib
            sizes["sest"] = 64 * mib
            sizes["sest_backup"] = 64 * mib
            sizes["metadata"] = 64 * mib
            order += ["securedata", "sest", "sest_backup", "metadata"]
        }
        order.append("reseved")

        // LBA 0...33 hold the protective MBR and primary GPT. The final 33
        // sectors hold the backup entries and header.
        let fixed = order.reduce(UInt64(0)) { partial, name in
            ["navi", "navi2"].contains(name) ? partial : partial + sizes[name]!
        }
        let overhead = UInt64(67)
        guard diskSize.sectors > overhead + fixed,
              diskSize.sectors - overhead - fixed >= 2 * mib else {
            throw Failure("The selected eMMC capacity is too small for its partition layout.")
        }
        let navigation = (diskSize.sectors - overhead - fixed) / 2
        guard navigation > 0 else { throw Failure("The navigation partitions are too small.") }
        sizes["navi"] = navigation
        sizes["navi2"] = navigation

        func guid() -> Data {
            let bytes = withUnsafeBytes(of: UUID().uuid) { Array($0) }
            return Data([bytes[3], bytes[2], bytes[1], bytes[0], bytes[5], bytes[4], bytes[7], bytes[6]] + bytes[8...])
        }
        let linuxFilesystem: [UInt8] = [
            0xAF, 0x3D, 0xC6, 0x0F, 0x83, 0x84, 0x72, 0x47,
            0x8E, 0x79, 0x3D, 0x69, 0xD8, 0x47, 0x7D, 0xE4,
        ]
        var entries = Data(count: 128 * 128)
        var first = UInt64(34)
        for (index, name) in order.enumerated() {
            let count = sizes[name]!
            let base = index * 128
            entries.replaceSubrange(base..<base + 16, with: linuxFilesystem)
            entries.replaceSubrange(base + 16..<base + 32, with: guid())
            entries.put(first, at: base + 32)
            entries.put(first + count - 1, at: base + 40)
            entries.put(UInt64(0), at: base + 48)
            for (character, unit) in name.utf16.enumerated() {
                entries.put(unit, at: base + 56 + character * 2)
            }
            first += count
        }
        // Odd remaining capacity leaves one unallocated usable sector before
        // the backup GPT, matching the captured 64 GB geometry.
        guard first == diskSize.sectors - 33 || first == diskSize.sectors - 34 else {
            throw Failure("The generated GPT does not fill the eMMC user area.")
        }

        var mbr = Data(count: 512)
        mbr[446 + 4] = 0xEE
        mbr.put(UInt32(1), at: 446 + 8)
        mbr.put(UInt32(min(diskSize.sectors - 1, UInt64(UInt32.max))), at: 446 + 12)
        mbr[510] = 0x55
        mbr[511] = 0xAA

        let entriesCRC = MachineImage.crc32(entries)
        let diskGUID = guid()
        func header(current: UInt64, alternate: UInt64, table: UInt64) -> Data {
            var result = Data(count: 512)
            result.replaceSubrange(0..<8, with: Data("EFI PART".utf8))
            result.put(UInt32(0x0001_0000), at: 8)
            result.put(UInt32(92), at: 12)
            result.put(UInt32(0), at: 16)
            result.put(UInt32(0), at: 20)
            result.put(current, at: 24)
            result.put(alternate, at: 32)
            result.put(UInt64(34), at: 40)
            result.put(diskSize.sectors - 34, at: 48)
            result.replaceSubrange(56..<72, with: diskGUID)
            result.put(table, at: 72)
            result.put(UInt32(128), at: 80)
            result.put(UInt32(128), at: 84)
            result.put(entriesCRC, at: 88)
            result.put(MachineImage.crc32(result.prefix(92)), at: 16)
            return result
        }
        let end = diskSize.sectors - 1
        let primary = mbr + header(current: 1, alternate: end, table: 2) + entries
        let backup = entries + header(current: end, alternate: 1, table: end - 32)
        let table = primary.prefix(17_408)
        return GPT(size: Int(diskSize.sectors) * 512,
                   parts: try MachineImage.parseGPTTable(table), primary: primary, backup: backup)
    }
}
