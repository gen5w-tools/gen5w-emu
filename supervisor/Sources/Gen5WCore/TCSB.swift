import Crypto
import CryptoExtras
import Foundation
import Gen5WControl

public enum TCSB {
    static func aesCrypt(_ input: Data, key: Data, iv: Data = Data(count: 16),
                         decrypt: Bool = false) throws -> Data {
        guard key.count == 16, input.count % 16 == 0 else { throw Failure("Invalid AES-128 CBC input.") }
        if input.isEmpty { return Data() }
        let key = SymmetricKey(data: key)
        let iv = try AES._CBC.IV(ivBytes: iv)
        if decrypt {
            return try AES._CBC.decrypt(input, using: key, iv: iv, noPadding: true)
        }
        return try AES._CBC.encrypt(input, using: key, iv: iv, noPadding: true)
    }

    private static let descriptorRange = 0x3f000..<0x3f200
    private static let tcsbTrailerSize = 0x80
    private static let otpAPKeyOffset = 0x14b0
    private static let otpRootPublicOffset = 0x1940
    private static let otpRootPublicMirrorOffset = 0x1980
    private static let keyPackageRange = 0x3e000..<0x3e200
    private static let factoryBodyRange = 16..<384
    private static let factoryAPPublicRange = 192..<256
    private static let factoryAPAESRange = 256..<272

    public static func sealOPTEEDescriptor(_ descriptor: Data, key: Data = Data(count: 16)) throws -> Data {
        guard descriptor.count == 0x200 else { throw Failure("Invalid OP-TEE descriptor size.") }
        return try seal(descriptor, key: key)
    }

    static func seal(_ record: Data, key: Data = Data(count: 16)) throws -> Data {
        guard record.count >= 32 else { throw Failure("Invalid TCSB record size.") }
        let encrypted = try aesCrypt(record.dropLast(16), key: key)
        let last = Data(encrypted.suffix(16))
        var tag = Data()
        for offset in stride(from: 0, to: 16, by: 4) {
            tag.append(contentsOf: last.subdata(in: offset..<offset + 4).reversed())
        }
        return tag
    }

    public static func tccCrypt(_ input: Data, key: Data, decrypt: Bool = false) throws -> Data {
        guard let length = UInt32(exactly: input.count) else {
            throw Failure("TCC record is too large.")
        }
        let reversedKey = Data(key.reversed())
        var ivInput = Data(count: 16)
        ivInput.put(length, at: 12)
        let iv = try aesCrypt(ivInput, key: reversedKey)
        return try aesCrypt(input, key: reversedKey, iv: iv, decrypt: decrypt)
    }

    public static func tccDescramble(_ data: Data) throws -> Data {
        guard data.count > 48 else { throw Failure("Invalid TCC factory container size.") }
        let content = data.prefix(data.count - 32)
        let wrappedIV = data.subdata(in: data.count - 32..<data.count - 16)
        let wrappedKey = data.suffix(16)
        var wrap = [UInt8](repeating: 0, count: 16)
        for (index, value) in content.enumerated() { wrap[index % 16] ^= value }
        var iv = try aesCrypt(wrappedIV, key: Data(wrap))
        let complementedWrap = Data(wrap.map { $0 ^ 0xff })
        let key = try aesCrypt(wrappedKey, key: complementedWrap)
        let tail = content.count % 16 == 0 ? 16 : content.count % 16
        let finalOffset = content.count - tail
        var output = Data(count: content.count)
        for offset in stride(from: 0, to: finalOffset - 16, by: 16) {
            let block = try aesCrypt(content.subdata(in: offset..<offset + 16),
                                     key: key, decrypt: true)
            output.replaceSubrange(offset..<offset + 16,
                                   with: Data(zip(block, iv).map { $0 ^ $1 }))
            iv = content.subdata(in: offset..<offset + 16)
        }
        let finalInput = try aesCrypt(content.subdata(in: finalOffset - 16..<finalOffset),
                                      key: key, decrypt: true)
        var previous = content.subdata(in: finalOffset..<finalOffset + tail)
        previous.append(finalInput.suffix(16 - tail))
        let block = try aesCrypt(previous, key: key, decrypt: true)
        output.replaceSubrange(finalOffset - 16..<finalOffset,
                               with: Data(zip(block, iv).map { $0 ^ $1 }))
        output.replaceSubrange(finalOffset..<finalOffset + tail,
                               with: Data(zip(finalInput.prefix(tail), previous.prefix(tail)).map { $0 ^ $1 }))
        return output
    }

    private static func factoryAPPublic(_ package: Data?, apKey: Data) throws -> Data? {
        guard let package, package.count == 0x200,
              package.prefix(12) == Data("KEY PACKAGES".utf8),
              package[12] == 0, package[13] == 0, package[14] == 1, package[15] == 0,
              package.subdata(in: 384..<432) == Data(repeating: 0xff, count: 0x30) else {
            return nil
        }
        let body = try tccDescramble(package.subdata(in: factoryBodyRange))
        guard body.subdata(in: factoryAPAESRange) == apKey else { return nil }
        let publicKey = body.subdata(in: factoryAPPublicRange)
        return publicKey.contains(where: { $0 != 0 }) ? publicKey : nil
    }

    public static func unpackOPTEEDescriptor(
        _ original: Data, otp: Data? = nil, keyPackage: Data? = nil
    ) throws -> (descriptor: Data, sealKey: Data, wrapped: Bool, sealKeySource: String) {
        guard original.count == 0x200 else {
            throw Failure("The main boot descriptor has an invalid size.")
        }
        if try sealOPTEEDescriptor(original) == original.suffix(16) {
            return (original, Data(count: 16), false, "zero-key")
        }
        guard let otp, otp.count == 0x10000 else {
            throw Failure("The main boot descriptor has an invalid stock seal. A 64 KiB OTP image is required to unwrap a TCSB descriptor.")
        }
        let apKey = otp.subdata(in: otpAPKeyOffset..<otpAPKeyOffset + 16)
        var rootPublic = otp.subdata(in: otpRootPublicOffset..<otpRootPublicOffset + 64)
        if rootPublic.prefix(16).allSatisfy({ $0 == 0 }) {
            rootPublic = otp.subdata(in: otpRootPublicMirrorOffset..<otpRootPublicMirrorOffset + 64)
        }
        guard apKey.contains(where: { $0 != 0 }) else {
            throw Failure("The OTP image lacks the AP AES key required for TCSB OP-TEE conversion.")
        }
        var descriptor = try tccCrypt(original.prefix(0x180), key: apKey, decrypt: true)
        descriptor.append(original.suffix(tcsbTrailerSize))
        let sealKey = rootPublic.prefix(16)
        if sealKey.contains(where: { $0 != 0 }),
           try sealOPTEEDescriptor(descriptor, key: sealKey) == original.suffix(16) {
            return (descriptor, sealKey, true, "otp-root-public")
        }
        if let apPublic = try factoryAPPublic(keyPackage, apKey: apKey),
           try sealOPTEEDescriptor(descriptor, key: apPublic.prefix(16)) == original.suffix(16) {
            return (descriptor, apPublic.prefix(16), true, "factory-keypackage-ap-public")
        }
        throw Failure("OTP can decrypt the TCSB descriptor, but neither its root verification public key nor a matching factory KEY PACKAGES AP public key matches the seal. OTP alone does not contain the AP public key.")
    }

    public static func enableOPTEEDescriptor(_ original: Data, otp: Data? = nil,
                                      keyPackage: Data? = nil) throws -> Data {
        let unpacked = try unpackOPTEEDescriptor(original, otp: otp, keyPackage: keyPackage)
        var descriptor = unpacked.descriptor
        let flagBytes = descriptor.subdata(in: 0x1c..<0x20)
        let oldFlags = UInt32(flagBytes[0]) | UInt32(flagBytes[1]) << 8 |
                       UInt32(flagBytes[2]) << 16 | UInt32(flagBytes[3]) << 24
        let newFlags = oldFlags | 0x10000
        var littleFlags = newFlags.littleEndian
        descriptor.replaceSubrange(0x1c..<0x20, with: Data(bytes: &littleFlags, count: 4))
        descriptor.replaceSubrange(0x1f0..<0x200,
                                   with: try sealOPTEEDescriptor(descriptor, key: unpacked.sealKey))
        guard try sealOPTEEDescriptor(descriptor, key: unpacked.sealKey) == descriptor.suffix(16) else {
            throw Failure("The updated OP-TEE descriptor failed seal verification.")
        }
        guard unpacked.wrapped else { return descriptor }
        let apKey = otp!.subdata(in: otpAPKeyOffset..<otpAPKeyOffset + 16)
        var wrapped = try tccCrypt(descriptor.prefix(0x180), key: apKey)
        wrapped.append(descriptor.suffix(tcsbTrailerSize))
        let verified = try unpackOPTEEDescriptor(wrapped, otp: otp, keyPackage: keyPackage)
        guard verified.descriptor == descriptor else {
            throw Failure("The rewrapped OP-TEE descriptor failed round-trip verification.")
        }
        return wrapped
    }

    static func enableOPTEEBoot(_ image: Data, otp: Data? = nil) throws -> Data {
        guard image.count >= descriptorRange.upperBound else {
            throw Failure("The boot partition is too small to contain the main descriptor.")
        }
        let original = image.subdata(in: descriptorRange)
        let keyPackage = image.subdata(in: keyPackageRange)
        var derived = image
        derived.replaceSubrange(descriptorRange,
                                with: try enableOPTEEDescriptor(original, otp: otp,
                                                                keyPackage: keyPackage))
        return derived
    }

    static func opteeEnabled(in image: Data, otp: Data? = nil) throws -> Bool {
        guard image.count >= descriptorRange.upperBound else {
            throw Failure("The boot partition is too small to contain the main descriptor.")
        }
        let descriptor = try unpackOPTEEDescriptor(
            image.subdata(in: descriptorRange), otp: otp,
            keyPackage: image.subdata(in: keyPackageRange)).descriptor
        let flags: UInt32 = descriptor.le(0x1c)
        return flags & 0x10000 != 0
    }

}
