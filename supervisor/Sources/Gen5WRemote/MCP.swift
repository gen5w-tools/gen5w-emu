import CoreFoundation
import Foundation
import Gen5WControl

private struct ToolAction {
    let operation: VMOperation
    let required: [String]
    let optional: [String]
    let needsVM: Bool

    init(_ operation: VMOperation, _ required: [String] = [], optional: [String] = [], needsVM: Bool = true) {
        self.operation = operation
        self.required = required
        self.optional = optional
        self.needsVM = needsVM
    }

    var fields: [String] { (needsVM ? ["vm", "run"] : []) + required + optional }
}

private struct MCPTool {
    let name: String
    let description: String
    let actions: [String: ToolAction]

    var definition: [String: Any] {
        let choice = actions.keys.sorted().map { action -> [String: Any] in
            let shape = actions[action]!
            var properties = Dictionary(uniqueKeysWithValues: shape.fields.map { ($0, schemas[$0]!) })
            properties["action"] = ["type": "string", "const": action]
            return ["type": "object", "properties": properties, "additionalProperties": false,
                    "required": ["action"] + (shape.needsVM ? ["vm"] : []) + shape.required]
        }
        return ["name": name, "description": description, "inputSchema": ["type": "object", "oneOf": choice]]
    }
}

private let address: [String: String] = ["type": "string", "description": "Unsigned decimal or 0x-prefixed hexadecimal address."]
private var captureItem: [String: Any] { [
    "type": "object", "additionalProperties": false, "required": ["kind"],
    "properties": [
        "kind": ["enum": ["registers", "memory", "compare", "disassembly", "device", "display"]],
        "cpu": ["type": "string", "description": "ap0 through ap3, or r5."],
        "address": address, "count": ["type": "integer", "minimum": 1, "maximum": 64],
        "length": ["type": "integer", "minimum": 1, "maximum": 1_048_576],
        "virtual": ["type": "boolean"], "allowMMIO": ["type": "boolean"], "image": ["type": "string"],
        "offset": ["type": "integer", "minimum": 0], "device": ["enum": ["tree", "memory", "irq", "network", "block"]],
    ],
] }

private var schemas: [String: [String: Any]] {
    var fields = Dictionary(uniqueKeysWithValues: [
        "vm", "name", "machineImage", "template", "overlay", "restore", "stream", "contains", "text", "prompt", "event", "path"
    ].map { ($0, ["type": "string"] as [String: Any]) })
    fields["run"] = ["type": "string", "description": "Expected run ID. Rejects commands against a new boot."]
    for field in ["micom", "debugger", "startPaused", "folder", "down"] { fields[field] = ["type": "boolean"] }
    for field in ["cursor", "seconds", "limit", "apCPUs", "maxBytes"] { fields[field] = ["type": "integer", "minimum": 0] }
    for field in ["x", "y"] { fields[field] = ["type": "number", "minimum": 0, "maximum": 1] }
    fields["items"] = ["type": "array", "items": captureItem, "minItems": 1, "maxItems": 16]
    fields["capture"] = fields["items"]
    fields["condition"] = [
        "type": "object", "required": ["kind"], "additionalProperties": false,
        "properties": [
            "kind": ["enum": ["pc", "uart", "trace", "stopped", "gpu"]],
            "phase": ["enum": ["start", "completion", "fault"]],
            "slot": ["type": "integer", "minimum": 0, "maximum": 2],
            "pageLimit": ["type": "integer", "minimum": 1, "maximum": 2048],
            "cpu": ["type": "string"], "address": address, "stream": ["enum": ["ap", "r5", "micom", "host", "trace"]],
            "cursor": ["type": "integer", "minimum": 0], "contains": ["type": "string"],
            "hits": ["type": "integer", "minimum": 1, "maximum": 10000],
            "register": ["type": "object", "required": ["name", "equals"],
                         "properties": ["name": ["type": "string"], "equals": address, "mask": address]],
        ],
    ]
    fields["cpu"] = ["type": "string"]
    fields["kernelImage"] = ["type": "string"]
    fields["kernelSHA256"] = ["type": "string", "pattern": "^[0-9a-fA-F]{64}$"]
    fields["maxCalls"] = ["type": "integer", "minimum": 1, "maximum": 1024]
    fields["taskLayout"] = [
        "type": "object", "required": ["threadInfoTask", "pid", "tgid", "comm"],
        "additionalProperties": false,
        "properties": Dictionary(uniqueKeysWithValues: ["threadInfoTask", "pid", "tgid", "comm"].map {
            ($0, ["type": "integer", "minimum": 0] as [String: Any])
        }),
    ]
    fields["functions"] = [
        "type": "array", "minItems": 1, "maxItems": 32,
        "items": ["type": "object", "required": ["address", "name", "instructionHex"],
                  "additionalProperties": false, "properties": ["address": address, "name": ["type": "string"],
                      "instructionHex": ["type": "string", "pattern": "^[0-9a-fA-F]{8}$"], "ioctl": ["type": "boolean"]]],
    ]
    return fields
}

private func valid(_ value: Any, for schema: [String: Any]) -> Bool {
    if let choices = schema["enum"] as? [String] {
        return (value as? String).map(choices.contains) == true
    }
    switch schema["type"] as? String {
    case "string":
        guard let text = value as? String else { return false }
        guard let pattern = schema["pattern"] as? String else { return true }
        return text.range(of: pattern, options: .regularExpression) != nil
    case "boolean":
        guard let number = value as? NSNumber else { return false }
        return CFGetTypeID(number) == CFBooleanGetTypeID()
    case "integer", "number":
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID() else { return false }
        if schema["type"] as? String == "integer", (value as? Int) == nil && (value as? UInt64) == nil { return false }
        let amount = number.doubleValue
        return amount.isFinite && amount >= (schema["minimum"] as? Double ?? -.infinity) &&
            amount <= (schema["maximum"] as? Double ?? .infinity)
    case "array":
        guard let values = value as? [Any], values.count >= (schema["minItems"] as? Int ?? 0),
              values.count <= (schema["maxItems"] as? Int ?? Int.max) else { return false }
        return values.allSatisfy { valid($0, for: schema["items"] as? [String: Any] ?? [:]) }
    case "object":
        guard let fields = value as? [String: Any],
              (schema["required"] as? [String] ?? []).allSatisfy({ fields[$0] != nil }) else { return false }
        let properties = schema["properties"] as? [String: [String: Any]] ?? [:]
        return fields.allSatisfy { field in
            if let shape = properties[field.key] { return valid(field.value, for: shape) }
            return schema["additionalProperties"] as? Bool != false
        }
    default:
        return true
    }
}

private let mcpTools: [MCPTool] = [
    MCPTool(name: "vm_session", description: "Manage the same VM library that the desktop and CLI use. VM selectors are IDs or unique names.", actions: [
        "list": ToolAction(.list, needsVM: false),
        "inspect": ToolAction(.inspect), "attach": ToolAction(.inspect),
        "create": ToolAction(.create, ["name"], optional: ["machineImage", "template", "overlay", "apCPUs", "micom", "debugger", "startPaused"], needsVM: false),
        "start": ToolAction(.start, optional: ["restore", "apCPUs", "micom", "debugger", "startPaused"]),
        "stop": ToolAction(.stop), "fork": ToolAction(.fork, ["name"]), "delete": ToolAction(.delete),
    ]),
    MCPTool(name: "vm_run_until", description: "Pause, resume, step, or wait for a PC, GPU boundary, UART/trace marker, or paused state. A wait pauses on timeout and returns its stop receipt and requested captures.", actions: [
        "pause": ToolAction(.pause), "resume": ToolAction(.resume),
        "step": ToolAction(.runUntil, optional: ["cpu", "seconds", "capture"]),
        "run": ToolAction(.runUntil, ["condition"], optional: ["seconds", "capture"]),
        "wait": ToolAction(.runUntil, ["condition"], optional: ["seconds", "capture"]),
    ]),
    MCPTool(name: "vm_inspect", description: "Capture registers, disassembly, display, device topology, or bounded stopped-VM memory and compare it with an image slice.", actions: [
        "capture": ToolAction(.capture, ["items"]),
    ]),
    MCPTool(name: "vm_observe", description: "Discover or toggle QEMU trace events, or correlate entries and returns for a pinned A32 kernel build.", actions: [
        "list": ToolAction(.observe, optional: ["event"]), "enable": ToolAction(.observe, ["event"], optional: ["seconds", "maxBytes"]),
        "disable": ToolAction(.observe, ["event"]),
        "a32": ToolAction(.runUntil, ["kernelImage", "kernelSHA256", "taskLayout", "functions"],
                          optional: ["maxCalls", "seconds", "capture"]),
    ]),
    MCPTool(name: "vm_read", description: "Read AP, R5, MICOM, host, or trace output by byte cursor. An omitted cursor reads the tail.", actions: [
        "read": ToolAction(.read, optional: ["stream", "cursor", "limit", "contains"]),
    ]),
    MCPTool(name: "vm_console", description: "Send bytes to a UART or run a shell command after the expected guest prompt. Shell returns a bounded transcript and exit status.", actions: [
        "send": ToolAction(.console, ["text"], optional: ["stream"]),
        "shell": ToolAction(.console, ["text", "prompt"], optional: ["stream", "seconds", "limit"]),
    ]),
    MCPTool(name: "vm_checkpoint", description: "List, check, save, and restore compatible VM checkpoints.", actions: [
        "list": ToolAction(.checkpoint), "check": ToolAction(.checkpoint, ["name"]),
        "save": ToolAction(.checkpoint, ["name"]), "restore": ToolAction(.checkpoint, ["name"]),
    ]),
    MCPTool(name: "vm_peripheral", description: "Connect virtual USB storage, query USB ADB, or send normalized touch input.", actions: [
        "attach": ToolAction(.peripheral, ["path"], optional: ["folder"]), "eject": ToolAction(.peripheral),
        "adb": ToolAction(.peripheral), "touch": ToolAction(.peripheral, ["x", "y"], optional: ["down"]),
    ]),
]

private final class MCPConnection: @unchecked Sendable {
    private let lock = NSLock()
    private var active = Set<String>()
    private var cancelled = Set<String>()
    private var waits: [String: (vm: String, token: UUID)] = [:]
    private var protocolVersion: String?
    private let client: SupervisorClient

    init(_ client: SupervisorClient) { self.client = client }

    private func write(_ response: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: response) else { return }
        FileHandle.standardOutput.write(data + Data([10]))
    }

    func fail(_ id: Any, code: Int, message: String) {
        lock.withLock { write(["jsonrpc": "2.0", "id": id, "error": ["code": code, "message": message]]) }
    }

    func receive(_ data: Data) {
        guard let request = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            fail(NSNull(), code: -32700, message: "Invalid JSON.")
            return
        }
        let method = request["method"] as? String
        guard request["jsonrpc"] as? String == "2.0", let method else {
            fail(request["id"] ?? NSNull(), code: -32600, message: "Invalid JSON-RPC request.")
            return
        }
        let params = request["params"] as? [String: Any] ?? [:]
        if method == "notifications/cancelled", let id = params["requestId"], let key = requestKey(id) {
            cancel(key)
            return
        }
        guard let id = request["id"], let key = requestKey(id) else { return }
        let result: Any
        switch method {
        case "initialize":
            let offered = params["protocolVersion"] as? String ?? ""
            let version = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"].contains(offered) ? offered : "2025-11-25"
            lock.withLock { protocolVersion = version }
            result = ["protocolVersion": version, "capabilities": ["tools": [String: Bool]()],
                      "serverInfo": ["name": "gen5w", "version": "1.0.0"]]
        case "ping": result = [String: String]()
        case "tools/list":
            result = ["tools": mcpTools.map(\.definition)]
        case "tools/call":
            let response = call(params, key: key)
            lock.withLock {
                waits[key] = nil
                active.remove(key)
                guard cancelled.remove(key) == nil else { return }
                write(["jsonrpc": "2.0", "id": id, "result": response])
            }
            return
        default:
            fail(id, code: -32601, message: "Method not found.")
            return
        }
        lock.withLock { write(["jsonrpc": "2.0", "id": id, "result": result]) }
    }

    private func requestKey(_ id: Any) -> String? {
        if let id = id as? String { return "string:" + id }
        if let id = id as? NSNumber { return "number:" + id.stringValue }
        return nil
    }

    func register(_ id: Any) {
        if let key = requestKey(id) { _ = lock.withLock { active.insert(key) } }
    }

    private func cancel(_ key: String) {
        let wait = lock.withLock {
            guard active.contains(key) else { return nil as (vm: String, token: UUID)? }
            cancelled.insert(key)
            return waits[key]
        }
        if let wait {
            _ = try? client.raw(VMRequest(.cancelWait, vm: wait.vm, arguments: ["waitID": wait.token.uuidString]), timeout: 5)
        }
    }

    private func call(_ parameters: [String: Any], key: String) -> [String: Any] {
        do {
            guard lock.withLock({ protocolVersion != nil }) else { throw Failure("Initialize the MCP session first.") }
            guard !lock.withLock({ cancelled.contains(key) }) else { throw Failure("Request cancelled.") }
            guard let name = parameters["name"] as? String, let tool = mcpTools.first(where: { $0.name == name }),
                  var args = parameters["arguments"] as? [String: Any], let action = args["action"] as? String,
                  let shape = tool.actions[action] else { throw Failure("Unknown tool or action.") }
            let fields = Set(shape.fields + ["action"])
            guard Set(args.keys).isSubset(of: fields), shape.required.allSatisfy({ args[$0] != nil && !(args[$0] is NSNull) }) else {
                throw Failure("Tool arguments do not match the selected action.")
            }
            let definitions = schemas
            for field in shape.fields {
                if let value = args[field], let definition = definitions[field], !valid(value, for: definition) {
                    throw Failure("Invalid value for \(field).")
                }
            }
            let vm = args.removeValue(forKey: "vm") as? String
            if shape.needsVM && (vm == nil || vm?.isEmpty == true) { throw Failure("Provide a VM name or ID.") }
            let run = try takeRunID(from: &args)
            if shape.operation == .runUntil, let vm {
                let token = UUID()
                args["waitID"] = token.uuidString
                if action == "step" { args["condition"] = ["kind": "step", "cpu": args.removeValue(forKey: "cpu") ?? "ap0"] }
                if action == "a32" {
                    var condition: [String: Any] = ["kind": "a32"]
                    for field in ["kernelImage", "kernelSHA256", "taskLayout", "functions", "maxCalls"] {
                        condition[field] = args.removeValue(forKey: field)
                    }
                    args["condition"] = condition
                    args["action"] = "run"
                }
                try lock.withLock {
                    guard !cancelled.contains(key) else { throw Failure("Request cancelled.") }
                    waits[key] = (vm, token)
                }
            }
            let raw = try client.raw(VMRequest(shape.operation, vm: vm, expectedRun: run, arguments: args), timeout: 630)
            let value = try JSONSerialization.jsonObject(with: raw, options: .fragmentsAllowed)
            let returnsVM = tool.name == "vm_session" ||
                (tool.name == "vm_checkpoint" && (value as? [String: Any])?["profile"] != nil)
            let result = returnsVM ? sessionOutput(value) : value
            let encoded = try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys, .fragmentsAllowed])
            var reply: [String: Any] = ["content": [["type": "text", "text": String(decoding: encoded, as: UTF8.self)]]]
            if lock.withLock({ ["2025-11-25", "2025-06-18"].contains(protocolVersion ?? "") }) {
                reply["structuredContent"] = result as? [String: Any] ?? ["items": result]
            }
            return reply
        } catch {
            return ["isError": true, "content": [["type": "text", "text": String(describing: error)]]]
        }
    }

    private func sessionOutput(_ object: Any) -> Any {
        guard var result = object as? [String: Any] else { return object }
        if let rows = result["vms"] as? [[String: Any]] { result["vms"] = rows.map(sessionOutput) }
        let files = result.removeValue(forKey: "files") as? [String: Any]
        if let profile = (result["effectiveProfile"] ?? result["profile"]) as? [String: Any] {
            let cpus = profile["apCPUs"] as? Int ?? 4
            result["cpus"] = (0..<cpus).map { "ap\($0)" } + ["r5"]
            result["streams"] = ["ap", "r5", "host", "trace"] + (files?["firmwareMicom"] as? Bool == true ? ["micom"] : [])
            result["features"] = ["debugger": profile["debugger"] as? Bool ?? false, "usbADB": files?["usbADB"] as? Bool ?? false]
            if let logs = files?["logs"] as? String { result["logs"] = URL(string: logs)?.path }
            if let identity = files?["saveState"] { result["launchIdentity"] = identity }
        }
        return result
    }
}

package func serveMCP(_ client: SupervisorClient) {
    let connection = MCPConnection(client)
    let work = DispatchGroup()
    let slots = DispatchSemaphore(value: 16)
    while let line = readLine() {
        let data = Data(line.utf8)
        guard data.count <= 1_048_576 else { connection.fail(NSNull(), code: -32600, message: "Request is too large."); continue }
        let request = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        if request?["jsonrpc"] as? String == "2.0", request?["method"] as? String == "tools/call",
           let id = request?["id"] {
            guard slots.wait(timeout: .now()) == .success else {
                connection.fail(id, code: -32000, message: "Too many concurrent tool calls.")
                continue
            }
            connection.register(id)
            DispatchQueue.global().async(group: work) {
                defer { slots.signal() }
                connection.receive(data)
            }
        } else {
            connection.receive(data)
        }
    }
    work.wait()
}
