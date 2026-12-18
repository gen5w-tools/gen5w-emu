import Foundation
import Gen5WControl

private struct TraceBudget: Codable {
    var events: Set<String>
    let deadline: Date
    let endOffset: UInt64
}

extension DiagnosticHost {
    private func traceBudget(_ plan: DiagnosticRun) throws -> TraceBudget? {
        let url = plan.files.logs.appendingPathComponent("trace-budget.json")
        return fm.fileExists(atPath: url.path) ? try decode(url) : nil
    }

    func configureTrace(_ plan: DiagnosticRun, qmp: QMPClient, action: String, args: [String: Any]) throws -> Data {
        let query = args["event"] as? String ?? "*"
        guard query.utf8.count <= 128 else { throw Failure("Trace event selector is too long.") }
        let events = try qmp.command("trace-event-get-state", arguments: ["name": query]) as? [[String: Any]] ?? []
        if action == "list" { return try JSONSerialization.data(withJSONObject: events) }
        guard action == "enable" || action == "disable", args["event"] != nil else {
            throw Failure("Provide enable or disable and a trace selector.")
        }
        let names = Set(events.compactMap { $0["state"] as? String == "unavailable" ? nil : $0["name"] as? String })
        guard (1...24).contains(names.count) else { throw Failure("Select 1–24 available trace events.") }
        let url = plan.files.logs.appendingPathComponent("trace-budget.json")
        let existing = try traceBudget(plan)
        if action == "enable" {
            let seconds = try boundedInt(args, "seconds", default: 60, range: 1...120)
            let bytes = try boundedInt(args, "maxBytes", default: 16 * 1024 * 1024, range: 1_024...32 * 1024 * 1024)
            let combined = (existing?.events ?? []).union(names)
            guard combined.count <= 24 else { throw Failure("Disable existing events before enabling more than 24.") }
            let deadline = min(existing?.deadline ?? .distantFuture, Date().addingTimeInterval(Double(seconds)))
            let start = cursor(plan.files.traceLog)
            let endOffset = min(existing?.endOffset ?? .max, start + UInt64(bytes))
            let budget = TraceBudget(events: combined, deadline: deadline, endOffset: endOffset)
            try save(budget, to: url)
            for event in names.sorted() {
                _ = try qmp.command("trace-event-set-state", arguments: ["name": event, "enable": true])
            }
            return try JSONSerialization.data(withJSONObject: [
                "events": combined.sorted(), "seconds": seconds, "endCursor": endOffset, "cursor": start,
            ])
        }
        for event in names.sorted() {
            _ = try qmp.command("trace-event-set-state", arguments: ["name": event, "enable": false])
        }
        if var budget = existing {
            budget.events.subtract(names)
            if budget.events.isEmpty { try fm.removeItem(at: url) }
            else { try save(budget, to: url) }
        }
        return try jsonData(["disabled": names.sorted()])
    }

    package func enforceTraceBudget(_ plan: DiagnosticRun?) throws {
        guard let plan, let budget = try traceBudget(plan), Date() >= budget.deadline ||
            cursor(plan.files.traceLog) >= budget.endOffset else { return }
        let qmp = try QMPClient(plan.files.qmp, timeout: 2)
        for event in budget.events.sorted() {
            _ = try qmp.command("trace-event-set-state", arguments: ["name": event, "enable": false])
        }
        try fm.removeItem(at: plan.files.logs.appendingPathComponent("trace-budget.json"))
    }
}
