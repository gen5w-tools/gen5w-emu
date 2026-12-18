import Foundation
import Gen5WControl

struct GPUObservation {
    let path: String
    let phase: String

    init(_ plan: DiagnosticRun, args: [String: Any]) throws {
        phase = try requiredString(args, "phase")
        guard ["start", "completion", "fault"].contains(phase) else { throw Failure("Choose start, completion, or fault.") }
        let slot = try boundedInt(args, "slot", default: 0, range: 0...2)
        let hits = try boundedInt(args, "hits", default: 1, range: 1...10_000)
        let pages = try boundedInt(args, "pageLimit", default: 1024, range: 1...2048)
        let qmp = try QMPClient(plan.files.qmp, timeout: 4)
        let parent = "/machine/unattached"
        let devices = try qmp.command("qom-list", arguments: ["path": parent]) as? [[String: Any]] ?? []
        guard let name = devices.first(where: {
            $0["type"] as? String == "child<gen5w-tcc803x-gpu-identity-status-storage>"
        })?["name"] as? String else { throw Failure("The runtime has no Gen5W GPU model.") }
        path = parent + "/" + name
        do {
            _ = try qmp.command("qom-set", arguments: [
                "path": path, "property": "observe-job", "value": "\(phase):\(slot):\(hits):\(pages)",
            ])
        } catch {
            throw Failure("The runtime could not arm a GPU observer. Build QEMU from this checkout. \(error)")
        }
    }

    func disarm(_ plan: DiagnosticRun) throws {
        let qmp = try QMPClient(plan.files.qmp, timeout: 2)
        _ = try qmp.command("qom-set", arguments: ["path": path, "property": "observe-job", "value": "off"])
    }

    func receipt(_ plan: DiagnosticRun) throws -> [String: Any]? {
        let qmp = try QMPClient(plan.files.qmp, timeout: 3)
        guard let text = try qmp.command("qom-get", arguments: ["path": path, "property": "observed-job"]) as? String,
              !text.isEmpty else { return nil }
        guard var receipt = try JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any],
              let count = receipt.removeValue(forKey: "pages") as? Int, (0...2048).contains(count) else {
            throw Failure("The GPU model returned an invalid observation.")
        }
        let directory = plan.files.logs.appendingPathComponent("artifacts/gpu-" + UUID().uuidString)
        let pagesDir = directory.appendingPathComponent("gpu-job-memory")
        let fm = FileManager.default
        try fm.createDirectory(at: pagesDir, withIntermediateDirectories: true)
        var preserve = false
        defer { if !preserve { try? fm.removeItem(at: directory) } }
        var pages: [[String: Any]] = []
        let encodedHeader = receipt.removeValue(forKey: "header") as? String ?? ""
        let header = Data(base64Encoded: encodedHeader) ?? Data()
        if header.count == 32 {
            receipt["header_hex"] = header.map { String(format: "%02x", $0) }.joined()
            receipt["decoded_header"] = ["type": Int(header[16] >> 1)]
        }
        qmp.setTimeout(12)
        for offset in stride(from: 0, to: count, by: 32) {
            _ = try qmp.command("qom-set", arguments: ["path": path, "property": "observed-pages", "value": String(offset)])
            guard let payload = try qmp.command("qom-get", arguments: ["path": path, "property": "observed-pages"]) as? String,
                  let batch = try JSONSerialization.jsonObject(with: Data(payload.utf8)) as? [[String: String]],
                  batch.count == min(32, count - offset) else { throw Failure("The GPU page batch is incomplete.") }
            for page in batch {
                guard let address = page["pa"], address.hasPrefix("0x"), let pa = UInt64(address.dropFirst(2), radix: 16),
                      pa % 4096 == 0, let bytes = page["data"].flatMap({ Data(base64Encoded: $0) }), bytes.count == 4096 else {
                    throw Failure("The GPU model returned an invalid capture page.")
                }
                let name = String(format: "%010llx.bin", pa)
                try bytes.write(to: pagesDir.appendingPathComponent(name), options: .withoutOverwriting)
                pages.append(["pa": address, "file": "gpu-job-memory/" + name, "bytes": bytes.count, "sha256": digest(bytes)])
            }
        }
        receipt["phase"] = phase
        receipt["schema_version"] = 2
        receipt["run"] = plan.id
        receipt["memory_pages"] = pages
        receipt["coverage"] = phase == "start" ? "descriptor" :
            (receipt["truncated"] as? Bool == true ? "truncated" : "submission_accesses")
        let path = directory.appendingPathComponent("gpu-job.json")
        let data = try JSONSerialization.data(withJSONObject: receipt, options: [.prettyPrinted, .sortedKeys])
        try data.write(to: path, options: .atomic)
        preserve = true
        receipt.removeValue(forKey: "memory_pages")
        receipt["pageCount"] = count
        receipt["artifact"] = artifact(path, data: data)
        return receipt
    }
}
