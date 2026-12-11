import Foundation
import Gen5WControl

/// MICOM<->tcc803x frame: ff | hdr[4] | cmd | len[2 BE] | payload | checksum.
///
/// `len` counts payload bytes plus one; the XOR of every byte from the header through
/// the checksum is `0xFF`, so the XOR of the whole frame including the
/// leading `0xFF` is zero. The pre-link `bsp` identity (8 raw bytes) is not
/// an `ff` frame — the decoder counts it as dropped, same as the reference.
struct MicomFrame: Equatable, Sendable {
    var header: Data
    var command: UInt8
    var payload: Data
}

enum MicomFrameCodec {
    static let maxPayload = 512

    static let welcomeRequest = Data([0xff, 0x8a, 0x01, 0x01, 0x01, 0xfb, 0x00, 0x02, 0x01, 0x8c])
    static let welcomeResponse = Data([0xff, 0x4d, 0xc3, 0x00, 0xcd, 0x01, 0x00, 0x02, 0x01, 0xbe])
    static let startupRequest = Data([0xff, 0x8a, 0x01, 0x01, 0x01, 0x01, 0x00, 0x01, 0x74])

    static func checksum(_ bytes: some Sequence<UInt8>) -> UInt8 {
        var x: UInt8 = 0
        for byte in bytes { x ^= byte }
        return ~x
    }

    static func encode(header: Data, command: UInt8, payload: Data = Data()) throws -> Data {
        guard header.count == 4 else {
            throw Failure("MICOM frame header must be 4 bytes, got \(header.count).")
        }
        guard payload.count <= maxPayload else {
            throw Failure("MICOM frame payload too long: \(payload.count).")
        }
        var out = Data([0xff])
        out.append(header)
        out.append(command)
        let length = payload.count + 1
        out.append(UInt8(length >> 8))
        out.append(UInt8(length & 0xff))
        out.append(payload)
        out.append(checksum(out.dropFirst()))
        return out
    }
}

/// Incremental `ff`-frame decoder with resync, mirroring the reference.
/// Non-`ff` bytes, impossible lengths, and checksum failures are counted in
/// `dropped`; a failed candidate resyncs one byte past its `ff` so a frame
/// start inside it is preserved.
struct MicomFrameDecoder: Sendable {
    // Array storage: unlike Data, its integer indices always rebase to zero
    // after removeFirst, so literal subscripts stay valid across resyncs.
    private var bytes: [UInt8] = []
    private(set) var dropped = 0

    var buffer: Data { Data(bytes) }

    mutating func feed(_ data: Data) -> [MicomFrame] {
        bytes.append(contentsOf: data)
        var frames: [MicomFrame] = []
        while true {
            guard let start = bytes.firstIndex(of: 0xff) else {
                dropped += bytes.count
                bytes.removeAll()
                return frames
            }
            dropped += start
            bytes.removeFirst(start)
            guard bytes.count >= 8 else { return frames }
            let n = Int(bytes[6]) * 256 + Int(bytes[7])
            guard n >= 1, n <= MicomFrameCodec.maxPayload + 1 else {
                dropped += 1
                bytes.removeFirst(1)
                continue
            }
            let total = 8 + n
            guard bytes.count >= total else { return frames }
            guard MicomFrameCodec.checksum(bytes[1..<(total - 1)]) == bytes[total - 1] else {
                dropped += 1
                bytes.removeFirst(1)
                continue
            }
            frames.append(MicomFrame(
                header: Data(bytes[1..<5]),
                command: bytes[5],
                payload: Data(bytes[8..<(total - 1)])
            ))
            bytes.removeFirst(total)
        }
    }
}
