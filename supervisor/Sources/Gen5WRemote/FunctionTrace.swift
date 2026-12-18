import Foundation
import Gen5WControl
import Gen5WCore

/// A32 kernel entry/return correlation for one guest build.
final class FunctionTrace {
    private struct Function {
        let name: String
        let instruction: String
        let ioctl: Bool
    }

    private struct TaskIdentity: Codable, Equatable {
        let address: UInt64
        let pid: UInt64
        let tgid: UInt64
        let comm: String
    }

    private struct Call {
        let id: Int
        let name: String
        let task: TaskIdentity
        let stack: UInt64
        let returnPC: UInt64
        let buffer: (address: UInt64, size: Int)?
    }

    private let debugger: GuestDebugger
    private let functions: [UInt64: Function]
    private let offsets: [String: UInt64]
    private let limit: Int
    private let output: URL
    private let file: FileHandle
    private let kernelSHA: String
    private var entered = 0
    private var returned = 0
    private var pending: [Call] = []
    private(set) var breakpoints = Set<UInt64>()

    init(_ plan: DiagnosticRun, debugger: GuestDebugger, profile: [String: Any]) throws {
        self.debugger = debugger
        limit = try boundedInt(profile, "maxCalls", default: 100, range: 1...1024)
        let image = try DiagnosticPath.resolve(requiredString(profile, "kernelImage"))
        let size = try image.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
        guard (1...268_435_456).contains(size) else { throw Failure("The A32 observer requires a kernel image up to 256 MiB.") }
        kernelSHA = try Checkpoint.fileSHA256(image)
        guard try kernelSHA == requiredString(profile, "kernelSHA256").lowercased() else {
            throw Failure("The kernel image does not match the observer profile's SHA-256.")
        }
        guard let definitions = profile["functions"] as? [[String: Any]], (1...32).contains(definitions.count),
              let layout = profile["taskLayout"] as? [String: UInt64],
              let taskOffset = layout["threadInfoTask"], taskOffset <= 8192 - 4,
              ["pid", "tgid", "comm"].allSatisfy({ layout[$0].map { $0 < 65536 } == true }) else {
            throw Failure("Provide 1–32 A32 functions and bounded task layout offsets.")
        }
        offsets = layout
        var parsed: [UInt64: Function] = [:]
        for item in definitions {
            let address = try hexAddress(item, "address")
            let name = try requiredString(item, "name")
            let hex = try requiredString(item, "instructionHex").lowercased()
            guard (0xc0000000...0xfffffffc).contains(address), address % 4 == 0,
                  hex.utf8.count == 8, UInt32(hex, radix: 16) != nil, parsed[address] == nil,
                  name.utf8.count <= 128 else {
                throw Failure("Provide unique, aligned A32 kernel addresses and four-byte entry fingerprints.")
            }
            parsed[address] = Function(name: name, instruction: hex, ioctl: item["ioctl"] as? Bool ?? false)
        }
        functions = parsed
        let directory = plan.files.logs.appendingPathComponent("artifacts")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        output = directory.appendingPathComponent("a32-\(UUID().uuidString).jsonl")
        try Data().write(to: output, options: .withoutOverwriting)
        file = try FileHandle(forWritingTo: output)
    }

    deinit {
        for pc in breakpoints { try? debugger.requireOK("z1,\(String(pc, radix: 16)),4") }
        try? file.close()
    }

    func sync() throws {
        var wanted = Set(pending.map(\.returnPC))
        if entered < limit { wanted.formUnion(functions.keys) }
        for pc in breakpoints.subtracting(wanted).sorted() { try disarm(pc) }
        for pc in wanted.subtracting(breakpoints).sorted() {
            try debugger.requireOK("Z1,\(String(pc, radix: 16)),4")
            breakpoints.insert(pc)
        }
    }

    func disarm(_ pc: UInt64) throws {
        try debugger.requireOK("z1,\(String(pc, radix: 16)),4")
        breakpoints.remove(pc)
    }

    private func read(_ address: UInt64, count: Int) throws -> String {
        let reply = try debugger.command("m\(String(address, radix: 16)),\(String(count, radix: 16))").lowercased()
        guard reply.utf8.count == count * 2, reply.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else {
            throw Failure("The A32 observer could not read 0x\(String(address, radix: 16)).")
        }
        return reply
    }

    private func bytes(_ address: UInt64, count: Int) throws -> Data {
        let hex = Array(try read(address, count: count).utf8)
        return Data(stride(from: 0, to: hex.count, by: 2).map { offset in
            let first = hex[offset]
            let second = hex[offset + 1]
            return ((first <= 57 ? first - 48 : first - 87) << 4) | (second <= 57 ? second - 48 : second - 87)
        })
    }

    private func word(_ address: UInt64) throws -> UInt64 {
        let data = try bytes(address, count: 4)
        return UInt64(data.withUnsafeBytes { UInt32(littleEndian: $0.loadUnaligned(as: UInt32.self)) })
    }

    private func task(_ sp: UInt64) throws -> TaskIdentity {
        guard sp >= 0xc0000000 else { throw Failure("The A32 observer requires a kernel stack.") }
        let address = try word((sp & ~UInt64(8191)) + offsets["threadInfoTask"]!)
        guard address >= 0xc0000000, address <= 0xffffffff - 65536 else {
            throw Failure("The A32 task pointer does not match the kernel profile.")
        }
        let comm = try bytes(address + offsets["comm"]!, count: 16)
        return try TaskIdentity(address: address, pid: word(address + offsets["pid"]!),
                                tgid: word(address + offsets["tgid"]!),
                                comm: String(decoding: comm.prefix(while: { $0 != 0 }), as: UTF8.self))
    }

    private func emit(_ data: [String: Any], buffer: (address: UInt64, size: Int)?) throws {
        var event = data
        if let buffer {
            var details: [String: Any] = ["address": buffer.address, "size": buffer.size]
            do { details["hex"] = try read(buffer.address, count: buffer.size) }
            catch { details["error"] = String(describing: error) }
            event["buffer"] = details
        }
        try file.write(contentsOf: JSONSerialization.data(withJSONObject: event, options: [.sortedKeys]) + Data([10]))
    }

    func record(_ bank: [String: UInt64], cpu: Int) throws {
        guard (0..<16).allSatisfy({ bank["R\($0)"] != nil }), let psr = bank["PSR"], psr & 0x3f == 0x13,
              let pc = bank["R15"], let sp = bank["R13"], let lr = bank["R14"], let r0 = bank["R0"] else {
            throw Failure("The A32 observer requires ARM SVC mode and a complete register bank.")
        }
        let identity = try task(sp)
        let common: [String: Any] = ["task": try jsonObject(identity), "pc": pc, "sp": sp, "cpu": cpu]
        if let index = pending.lastIndex(where: { $0.returnPC == pc && $0.stack == sp && $0.task == identity }) {
            let call = pending.remove(at: index)
            returned += 1
            try emit(common.merging([
                "event": "return", "call": call.id, "name": call.name,
                "r0": r0, "result": Int32(bitPattern: UInt32(truncatingIfNeeded: r0)),
            ], uniquingKeysWith: { _, new in new }), buffer: call.buffer)
        }
        if entered < limit, let function = functions[pc] {
            guard try read(pc, count: 4) == function.instruction else {
                throw Failure("The A32 entry instruction for \(function.name) does not match the pinned profile.")
            }
            guard lr >= 0xc0000000, lr <= 0xfffffffc, lr % 4 == 0 else {
                throw Failure("The A32 observer requires an aligned kernel return address.")
            }
            entered += 1
            let size = function.ioctl ? min(Int((bank["R1"]! >> 16) & 0x3fff), 256) : 0
            let buffer = size > 0 ? (bank["R2"]!, size) : nil
            pending.append(Call(id: entered, name: function.name, task: identity, stack: sp, returnPC: lr, buffer: buffer))
            try emit(common.merging([
                "event": "entry", "call": entered, "name": function.name, "lr": lr,
                "args": (0..<4).map { bank["R\($0)"]! }, "instructionHex": function.instruction,
            ], uniquingKeysWith: { _, new in new }), buffer: buffer)
        }
    }

    var complete: Bool { entered == limit && pending.isEmpty }

    func evidence() throws -> [String: Any] {
        [
            "kernelSHA256": kernelSHA, "entries": entered, "returns": returned, "pending": pending.count,
            "artifact": artifact(output, data: try Data(contentsOf: output)),
        ]
    }
}
