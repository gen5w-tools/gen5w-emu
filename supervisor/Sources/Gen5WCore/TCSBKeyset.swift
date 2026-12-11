import Foundation
import Gen5WControl
import Crypto

public enum TCSBKeyset {
    public static let classes = ["rootkey", "mckey", "tckey", "apkey"]

    struct Key {
        let signer: P256.Signing.PrivateKey
        let aes: Data
        var point: Data { Data(signer.publicKey.x963Representation.dropFirst()) }
    }

    static func load(_ directory: URL) throws -> [String: Key] {
        try Dictionary(uniqueKeysWithValues: classes.map { name in
            let folder = directory.appendingPathComponent(name)
            let pem = try String(contentsOf: folder.appendingPathComponent("signkey.pem"), encoding: .utf8)
            let aes = try Data(contentsOf: folder.appendingPathComponent("enckey.bin"))
            guard aes.count == 16 else { throw Failure("\(name)/enckey.bin must contain 16 bytes.") }
            guard let signer = try? P256.Signing.PrivateKey(pemRepresentation: pem) else {
                throw Failure("\(name)/signkey.pem must contain a P-256 private key.")
            }
            return (name, Key(signer: signer, aes: aes))
        })
    }

    public static func validate(_ directory: URL) throws { _ = try load(directory) }

    public static func generate(at directory: URL) throws -> URL {
        let keys = Dictionary(uniqueKeysWithValues: classes.map { name in
            let aes = SymmetricKey(size: .bits128).withUnsafeBytes { Data($0) }
            return (name, Key(signer: P256.Signing.PrivateKey(), aes: aes))
        })
        try save(keys, at: directory)
        return directory
    }

    static func save(_ keys: [String: Key], at directory: URL) throws {
        let fm = FileManager.default
        guard !fm.fileExists(atPath: directory.path) else {
            throw Failure("The TCSB keyset destination already exists.")
        }
        let parent = directory.deletingLastPathComponent()
        try fm.createDirectory(at: parent, withIntermediateDirectories: true)
        let stage = parent.appendingPathComponent(".gen5w-keys-" + UUID().uuidString)
        try fm.createDirectory(at: stage, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        defer { try? fm.removeItem(at: stage) }
        var receipt: [String: Any] = [
            "format": "gen5w-tcsb-keyset-v1",
            "classes": classes,
            "public_points": [:] as [String: String],
        ]
        var publicPoints: [String: String] = [:]
        for name in classes {
            let key = keys[name]!
            let publicPoint = key.signer.publicKey.x963Representation
            let der = ecPrivateKeyDER(scalar: key.signer.rawRepresentation, publicPoint: publicPoint)
            let classDirectory = stage.appendingPathComponent(name, isDirectory: true)
            try fm.createDirectory(at: classDirectory, withIntermediateDirectories: false,
                                   attributes: [.posixPermissions: 0o700])
            try writeSecret(Data(pem(der).utf8), to: classDirectory.appendingPathComponent("signkey.pem"))
            try writeSecret(key.aes, to: classDirectory.appendingPathComponent("enckey.bin"))
            publicPoints[name] = publicPoint.map { String(format: "%02x", $0) }.joined()
        }
        receipt["public_points"] = publicPoints
        let metadata = try JSONSerialization.data(withJSONObject: receipt, options: [.prettyPrinted, .sortedKeys])
        try metadata.write(to: stage.appendingPathComponent("tcsb-keyset.json"), options: .withoutOverwriting)
        try validate(stage)
        try fm.moveItem(at: stage, to: directory)
    }

    private static func writeSecret(_ data: Data, to url: URL) throws {
        try data.write(to: url, options: .withoutOverwriting)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
    }

    private static func der(_ tag: UInt8, _ content: Data) -> Data {
        var result = Data([tag])
        let count = content.count
        if count < 0x80 {
            result.append(UInt8(count))
        } else if count <= 0xff {
            result.append(contentsOf: [0x81, UInt8(count)])
        } else {
            result.append(0x82)
            result.append(UInt8((count >> 8) & 0xff))
            result.append(UInt8(count & 0xff))
        }
        result.append(content)
        return result
    }

    private static func ecPrivateKeyDER(scalar: Data, publicPoint: Data) -> Data {
        var body = der(0x02, Data([1]))
        body.append(der(0x04, scalar))
        // secp256r1 / prime256v1, included for broad OpenSSL compatibility.
        body.append(der(0xa0, der(0x06, Data([0x2a, 0x86, 0x48, 0xce, 0x3d, 0x03, 0x01, 0x07]))))
        body.append(der(0xa1, der(0x03, Data([0]) + publicPoint)))
        return der(0x30, body)
    }

    private static func pem(_ der: Data) -> String {
        let encoded = der.base64EncodedString()
        var lines = ["-----BEGIN EC PRIVATE KEY-----"]
        for start in stride(from: 0, to: encoded.count, by: 64) {
            let lower = encoded.index(encoded.startIndex, offsetBy: start)
            let upper = encoded.index(lower, offsetBy: min(64, encoded.distance(from: lower, to: encoded.endIndex)))
            lines.append(String(encoded[lower..<upper]))
        }
        lines.append("-----END EC PRIVATE KEY-----")
        return lines.joined(separator: "\n") + "\n"
    }
}
