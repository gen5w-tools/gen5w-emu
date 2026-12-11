import Crypto
import Foundation
import Gen5WControl

extension TCSB {
    private static let marker = Data(repeating: 0xff, count: 48)
    private static let zeroKey = Data(count: 16)

    static func manufacturingSettings(_ template: Data) throws -> Data {
        guard template.count >= 0x1200, template.count % 512 == 0 else {
            throw Failure("Invalid settings image size.")
        }
        var image = template
        let page = 0xa00..<0xc00
        let trigger = Data([1]) + Data(count: 511)
        guard image[page] == Data(count: 512) || image[page] == trigger else {
            throw Failure("Refusing to overwrite a nonempty manufacturing-trigger page.")
        }
        image.replaceSubrange(page, with: trigger)
        return image
    }

    private static func prepareBL1(_ record: Data, root: TCSBKeyset.Key) throws -> Data {
        guard record.count >= 0xc0, record.count % 16 == 0,
              try seal(record) == record.suffix(16) else { throw Failure("Invalid stock BL1 record.") }
        let end = record.count
        let region = end - 0xc0
        let rootSealKey = root.point.prefix(16)
        var normalized = record
        normalized.replaceSubrange(region..<region + 0x40, with: Data(count: 0x40))
        normalized.replaceSubrange(end - 0x40..<end - 16, with: marker)
        let tag = try seal(normalized, key: rootSealKey)

        var output = record
        output.replaceSubrange(region..<region + 0x40, with: marker + tag)
        output.replaceSubrange(end - 0x40..<end, with: Data(count: 48) + tag)
        let adjust = end - 0x30
        var state = Data(stride(from: 0, to: 16, by: 4).flatMap { tag[$0..<$0 + 4].reversed() })
        for offset in stride(from: end - 32, to: adjust, by: -16) {
            let decrypted = try aesCrypt(state, key: zeroKey, decrypt: true)
            state = Data(zip(decrypted, output[offset..<offset + 16]).map(^))
        }
        let chain = try aesCrypt(output.prefix(adjust), key: zeroKey).suffix(16)
        let decrypted = try aesCrypt(state, key: zeroKey, decrypt: true)
        output.replaceSubrange(adjust..<adjust + 16, with: zip(chain, decrypted).map(^))
        var converted = output
        converted.replaceSubrange(end - 0x40..<end, with: output[region..<region + 0x40])
        converted.replaceSubrange(region..<region + 0x40, with: Data(count: 0x40))
        guard try seal(output) == tag, try seal(converted, key: rootSealKey) == tag else {
            throw Failure("Could not verify prepared BL1 seals.")
        }
        return output
    }

    private static func wrapRecord(_ record: Data, key: TCSBKeyset.Key) throws -> Data {
        guard record.count >= 0xc0, record.count % 16 == 0 else { throw Failure("Invalid TCSB record size.") }
        let payload = record.dropLast(0x80)
        var trailer = Data(record.suffix(0x80))
        let sealKey = key.point.prefix(16)
        guard try seal(record) == trailer.suffix(16) else {
            throw Failure("TCSB provisioning requires an input record with a valid stock zero-key seal.")
        }
        trailer.replaceSubrange(0x40..<0x70, with: marker)
        trailer.replaceSubrange(0x70..<0x80, with: try seal(payload + trailer, key: sealKey))
        return try tccCrypt(payload, key: key.aes) + trailer
    }

    private static func scramble(_ data: Data) throws -> Data {
        let key = SymmetricKey(size: .bits128).withUnsafeBytes { Data($0) }
        let originalIV = SymmetricKey(size: .bits128).withUnsafeBytes { Data($0) }
        let size = data.count - 32
        let tail = size % 16 == 0 ? 16 : size % 16
        let finalOffset = size - tail
        var content = try aesCrypt(data.prefix(finalOffset), key: key, iv: originalIV)
        let previous = content.suffix(16)
        let input = Data(zip(data[finalOffset..<size], previous).map(^)) + previous.dropFirst(tail)
        content.replaceSubrange(finalOffset - 16..<finalOffset, with: try aesCrypt(input, key: key))
        content.append(previous.prefix(tail))
        var wrap = Data(count: 16)
        for (index, value) in content.enumerated() { wrap[index % 16] ^= value }
        let wrappedIV = try aesCrypt(originalIV, key: wrap, decrypt: true)
        let wrappedKey = try aesCrypt(key, key: Data(wrap.map { ~$0 }), decrypt: true)
        return content + wrappedIV + wrappedKey
    }

    private static func keyPackage(_ keys: [String: TCSBKeyset.Key]) throws -> Data {
        let root = keys["rootkey"]!
        var plain = Data("KEY PACKAGES".utf8) + Data(count: 436)
        for (index, name) in ["mckey", "tckey", "apkey"].enumerated() {
            let key = keys[name]!
            let offset = 16 + 96 * index
            plain.replaceSubrange(offset..<offset + 80, with: key.point + key.aes)
            plain.put(UInt32(0), at: offset + 80)
        }
        let signature = try root.signer.signature(for: plain)
        guard root.signer.publicKey.isValidSignature(signature, for: plain) else {
            throw Failure("Could not verify generated TCSB signature.")
        }
        plain.put(UInt32(0x10080), at: 12)
        plain.replaceSubrange(0x140..<0x190, with: root.point + root.aes)
        plain.append(signature.rawRepresentation)
        let body = try scramble(plain.subdata(in: 16..<448))
        plain.put(UInt32(0), at: 12)
        plain.replaceSubrange(0x130..<0x1c0, with: Data(count: 0x90))
        plain.replaceSubrange(448..<496, with: marker)
        let tag = try seal(plain, key: root.point.prefix(16))
        var package = plain.prefix(16) + body + marker + tag
        package.put(UInt32(0x10000), at: 12)
        return package
    }

    private static func descriptor(id: UInt32, bytes: UInt32) -> Data {
        var trailer = Data(count: 0x80)
        for (index, value) in [1, 0, 0, id, bytes].enumerated() {
            trailer.put(UInt32(index + 1), at: index * 8)
            trailer.put(value, at: index * 8 + 4)
        }
        return trailer
    }

    static func wrapAndroid(_ image: Data, key: TCSBKeyset.Key) throws -> Data {
        guard !image.isEmpty, image.count % 64 == 0, let count = UInt32(exactly: image.count),
              let recordCount = UInt32(exactly: image.count + 0x80) else {
            throw Failure("Android image must be nonempty, 64-byte aligned and fit in its container.")
        }
        func wrap(_ data: Data, size: UInt32) throws -> Data {
            var trailer = descriptor(id: 16, bytes: size)
            trailer.replaceSubrange(0x40..<0x70, with: marker)
            trailer.replaceSubrange(0x70..<0x80, with: try seal(data + trailer, key: key.point.prefix(16)))
            return try tccCrypt(data, key: key.aes) + trailer
        }
        var header = Data("ANDROID@KERN".utf8) + Data(count: 52)
        header.put(recordCount, at: 12)
        var inner = Data(count: 0x140)
        inner.put(recordCount, at: 0)
        return try header + wrap(inner, size: 0x140) + wrap(image, size: count)
    }

    static func prepare(_ image: FirmwareBuild.BootRegions, keys: [String: TCSBKeyset.Key]) throws -> (boot: Data, secure: Data, otp: Data, receipt: [String: Any]) {
        var boot = image.boot
        var secure = image.secure
        var records: [[String: Any]] = []
        for (index, offset) in [(7, 0), (8, 0x200)] {
            let length = image.lengths[index]
            let range = offset..<offset + length
            boot.replaceSubrange(range, with: try prepareBL1(boot.subdata(in: range), root: keys["rootkey"]!))
            records.append(["image_id": index - 6, "offset": String(format: "0x%x", offset),
                            "bytes": length, "key_class": "rootkey", "stage": "initial-BL1"])
        }
        func wrap(_ data: inout Data, offset: Int, length: Int, id: Int, name: String) throws {
            guard offset + length <= data.count else { throw Failure("Truncated TCSB record \(id).") }
            let range = offset..<offset + length
            let wrapped = try wrapRecord(data.subdata(in: range), key: keys[name]!)
            data.replaceSubrange(range, with: wrapped)
            records.append(["image_id": id, "offset": String(format: "0x%x", offset),
                            "bytes": length, "key_class": name, "already_wrapped": false,
                            "sha256": Data(SHA256.hash(data: wrapped)).hex])
        }
        for (index, offset, id, name) in [(0, 0x20000, 1, "tckey"), (1, 0x20200, 2, "tckey"),
                                         (4, 0x3f000, 8, "apkey"), (5, 0x3f400, 9, "apkey"),
                                         (6, 0x3f800, 10, "apkey")] {
            try wrap(&boot, offset: offset, length: image.lengths[index], id: id, name: name)
        }
        for (offset, length, id) in [(0, 0x1000, 4), (0x1000, 0x2200, 5),
                                     (0x3200, 0xf400, 3), (0x12600, 0x65c00, 6)] {
            try wrap(&secure, offset: offset, length: length, id: id, name: "tckey")
        }
        let package = try keyPackage(keys)
        let slot = boot.subdata(in: 0x3e000..<0x3e400)
        guard try seal(slot) == slot.suffix(16) else { throw Failure("Invalid stock KEY PACKAGES seal.") }
        var replacement = package + Data(count: 0x180) + descriptor(id: 7, bytes: 512)
        replacement.replaceSubrange(0x3f0..<0x400, with: try seal(replacement))
        boot.replaceSubrange(0x3e000..<0x3e400, with: replacement)
        var otp = Data(count: 65_536)
        for (name, offset) in [("mckey", 0x1490), ("apkey", 0x14b0), ("rootkey", 0x14d0)] {
            otp.replaceSubrange(offset..<offset + 16, with: keys[name]!.aes)
        }
        for offset in [0x1940, 0x1980] {
            otp.replaceSubrange(offset..<offset + 64, with: keys["rootkey"]!.point)
        }
        otp.put(UInt32(0x08000000), at: 0x18)
        return (boot, secure, otp, [
            "format": "factory-0xff-cbc-mac-v1", "keypackage_sha256": Data(SHA256.hash(data: package)).hex,
            "images": records, "already_wrapped": false,
            "boot_sha256": Data(SHA256.hash(data: boot)).hex,
            "secure_sha256": Data(SHA256.hash(data: secure)).hex,
            "native_manufacturing_required": true,
        ])
    }
}
