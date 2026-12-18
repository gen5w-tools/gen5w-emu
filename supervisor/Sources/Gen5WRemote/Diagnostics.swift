import Crypto
#if os(macOS)
import Darwin
#else
import Glibc
#endif
import Foundation
import Gen5WControl
import Gen5WCore

extension DiagnosticHost {
    func stream(_ files: DiagnosticFiles, _ name: String) throws -> URL {
        switch name {
        case "ap", "uart0": return files.apLog
        case "r5", "uart5": return files.r5Log
        case "micom", "uart2": return files.micomLog
        case "host": return files.hostLog
        case "trace": return files.traceLog
        default: throw Failure("Unknown stream ‘\(name)’.")
        }
    }

    func cursor(_ path: URL) -> UInt64 {
        UInt64((try? path.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0)
    }

    private func readBytes(_ path: URL, offset: UInt64, limit: Int) throws -> Data {
        guard fm.fileExists(atPath: path.path) else { return Data() }
        let file = try FileHandle(forReadingFrom: path)
        defer { try? file.close() }
        try file.seek(toOffset: offset)
        return try file.read(upToCount: limit) ?? Data()
    }

    package func readStream(_ files: DiagnosticFiles, args: [String: Any]) throws -> Data {
        let name = args["stream"] as? String ?? "ap"
        let path = try stream(files, name)
        let size = cursor(path)
        let limit = try boundedInt(args, "limit", default: 16_384, range: 1...262_144)
        let offset = (args["cursor"] as? UInt64) ?? (size > UInt64(limit) ? size - UInt64(limit) : 0)
        guard offset <= size else { throw Failure("Cursor exceeds the stream length.") }
        let bytes = try readBytes(path, offset: offset, limit: limit)
        let text = String(decoding: bytes, as: UTF8.self)
        let filtered = (args["contains"] as? String).map { filter in
            text.split(separator: "\n", omittingEmptySubsequences: false).filter { $0.contains(filter) }.joined(separator: "\n")
        }
        return try JSONSerialization.data(withJSONObject: [
            "stream": name, "cursor": offset, "nextCursor": offset + UInt64(bytes.count), "size": size,
            "text": filtered ?? text, "more": offset + UInt64(bytes.count) < size,
        ])
    }

    package func control(_ operation: VMOperation, plan: DiagnosticRun, args: [String: Any]) throws -> Data {
        switch operation {
        case .capture:
            return try JSONSerialization.data(withJSONObject: capture(plan, args: args))
        case .observe:
            let qmp = try QMPClient(plan.files.qmp, timeout: 3)
            let action = args["action"] as? String ?? "list"
            return try configureTrace(plan, qmp: qmp, action: action, args: args)
        case .peripheral:
            return try peripheral(plan, args: args)
        default: throw Failure("Unsupported VM operation.")
        }
    }

    private func peripheral(_ plan: DiagnosticRun, args: [String: Any]) throws -> Data {
        let action = try requiredString(args, "action")
        let files = plan.files
        let qmp = try QMPClient(files.qmp, timeout: 3)
        qmp.setTimeout(600)
        switch action {
        case "adb":
            guard let socket = try GuestControl.adb(qmp) else { return try jsonData(["available": false]) }
            return try JSONSerialization.data(withJSONObject: ["address": socket.address, "connected": socket.connected])
        case "attach":
            let path = try requiredString(args, "path")
            let folder = args["folder"] as? Bool ?? false
            let media = try DiagnosticPath.resolve(path, directory: folder)
            try GuestControl.ejectStorage(qmp)
            try GuestControl.attachUSB(qmp, path: media, folder: folder)
            try save(VMUSBStorage(path: media.path, folder: folder), to: files.media)
        case "eject":
            try GuestControl.ejectStorage(qmp)
            if fm.fileExists(atPath: files.media.path) { try fm.removeItem(at: files.media) }
        case "attachPassthrough":
            guard let raw = args["speed"] as? UInt8, let speed = USBDeviceSpeed(rawValue: raw) else {
                throw Failure("Provide a supported USB speed.")
            }
            try GuestControl.attachPassthroughUSB(qmp, socketPath: try requiredString(args, "socket"), speed: speed,
                chardevID: try requiredString(args, "chardev"), deviceID: try requiredString(args, "device"),
                port: try requiredString(args, "port"))
        case "detachPassthrough":
            try GuestControl.ejectPassthrough(qmp, chardevID: try requiredString(args, "chardev"),
                                             deviceID: try requiredString(args, "device"))
        case "micomWake":
            try GuestControl.setWake(args["enabled"] as? Bool ?? false,
                                     state: files.micomOutput.appendingPathComponent("vehicle-state.json"))
        case "touch":
            guard let x = args["x"] as? Double, let y = args["y"] as? Double else { throw Failure("Provide x and y.") }
            try GuestControl.touch(qmp, x: x, y: y, down: args["down"] as? Bool ?? true)
        default: throw Failure("Unknown peripheral operation.")
        }
        return try jsonData(["action": action])
    }

    func capture(_ plan: DiagnosticRun, args: [String: Any]) throws -> [String: Any] {
        let requests = (args["items"] as? [[String: Any]]) ?? [args]
        guard (1...16).contains(requests.count) else { throw Failure("Capture between 1 and 16 items.") }
        let qmp = try QMPClient(plan.files.qmp, timeout: 3)
        qmp.setTimeout(15)
        let captures = requests.map { request -> [String: Any] in
            let kind = request["kind"] as? String ?? "registers"
            do { return try captureItem(plan, qmp: qmp, kind: kind, args: request) }
            catch { return ["kind": kind, "error": String(describing: error)] }
        }
        return ["run": plan.id, "items": captures]
    }

    private func captureItem(_ plan: DiagnosticRun, qmp: QMPClient, kind: String, args: [String: Any]) throws -> [String: Any] {
        let files = plan.files
        let cpu = try cpuIndex(plan.apCPUs, args["cpu"] as? String)
        switch kind {
        case "registers":
            let text = try args["all"] as? Bool == true
                ? GuestControl.registers(qmp)
                : monitor(qmp, "info registers", cpu: cpu)
            return ["kind": kind, "text": text]
        case "device":
            let name = try requiredString(args, "device")
            let views = ["tree": "qtree", "memory": "mtree", "irq": "irq", "network": "network", "block": "block"]
            guard let query = views[name] else { throw Failure("Use tree, memory, irq, network, or block.") }
            return ["kind": kind, "device": name, "text": try monitor(qmp, "info \(query)", cpu: cpu)]
        case "disassembly":
            let count = try boundedInt(args, "count", default: 8, range: 1...64)
            let address = try hexAddress(args, "address")
            return ["kind": kind, "text": try monitor(qmp, "x/\(count)i 0x\(String(address, radix: 16))", cpu: cpu)]
        case "memory", "compare", "display":
            if kind != "display" {
                let status = try GuestControl.status(qmp)
                guard status == "paused" || status == "debug" || status == "prelaunch" else {
                    throw Failure("Pause the VM before reading memory.")
                }
            }
            let artifacts = files.logs.appendingPathComponent("artifacts")
            try fm.createDirectory(at: artifacts, withIntermediateDirectories: true)
            let path = artifacts.appendingPathComponent(UUID().uuidString + (kind == "display" ? ".ppm" : ".bin"))
            var preserve = false
            defer { if !preserve { try? fm.removeItem(at: path) } }
            if kind == "display" {
                _ = try qmp.command("screendump", arguments: ["filename": path.path, "format": "ppm"])
            } else {
                let address = try hexAddress(args, "address")
                let length = try boundedInt(args, "length", default: 256, range: 1...1_048_576)
                let virtual = args["virtual"] as? Bool ?? false
                if !virtual && args["allowMMIO"] as? Bool != true {
                    let ram: [Range<UInt64>] = [
                        0x20000000..<0xc0000000, 0x1a0000000..<0x200000000, 0xf0000000..<0xf0040000,
                        0xf1000000..<0xf1040000, 0xc1000000..<0xc1010000, 0x19080000..<0x190a0000,
                    ]
                    let (end, overflow) = address.addingReportingOverflow(UInt64(length))
                    guard !overflow, ram.contains(where: { address >= $0.lowerBound && end <= $0.upperBound }) else {
                        throw Failure("Read lies outside the board's system RAM. CPU-local memory needs virtual addressing. MMIO requires allowMMIO.")
                    }
                }
                var parameters: [String: Any] = ["val": address, "size": length, "filename": path.path]
                if virtual { parameters["cpu-index"] = cpu }
                _ = try qmp.command(virtual ? "memsave" : "pmemsave", arguments: parameters)
            }
            let data = try Data(contentsOf: path)
            var result = artifact(path, data: data)
            result["kind"] = kind
            if kind != "display" { result["previewHex"] = data.prefix(128).map { String(format: "%02x", $0) }.joined() }
            if kind == "compare" {
                let source = try DiagnosticPath.resolve(requiredString(args, "image"))
                let offset = args["offset"] as? UInt64 ?? 0
                let expected = try readBytes(source, offset: offset, limit: data.count)
                guard expected.count == data.count else { throw Failure("The input image slice is shorter than the captured memory.") }
                result["matches"] = data == expected
                result["expectedSHA256"] = digest(expected)
                if let difference = zip(data, expected).enumerated().first(where: { $0.element.0 != $0.element.1 })?.offset { result["firstDifference"] = difference }
            }
            preserve = true
            return result
        default: throw Failure("Unknown capture kind.")
        }
    }

    package func console(_ plan: DiagnosticRun, args: [String: Any]) throws -> Data {
        let action = args["action"] as? String ?? "send"
        guard let text = args["text"] as? String, (1...8192).contains(text.utf8.count), !text.utf8.contains(0) else {
            throw Failure("Provide 1–8192 bytes of UART input.")
        }
        let streamName = args["stream"] as? String ?? "ap"
        guard ["ap", "r5"].contains(streamName) else { throw Failure("Choose the AP or R5 UART.") }
        let file = try stream(plan.files, streamName)
        let limit = try boundedInt(args, "limit", default: 65_536, range: 1...262_144)
        let seconds = try boundedInt(args, "seconds", default: 10, range: 1...30)
        let fd = try SupervisorSocket.connect(URL(fileURLWithPath: streamName == "r5" ? plan.files.r5Socket : plan.files.apSocket), timeout: 2)
        defer { SupervisorSocket.disconnect(fd) }
        let deadline = ProcessInfo.processInfo.systemUptime + Double(seconds)
        let marker = "__GEN5W_" + UUID().uuidString.replacingOccurrences(of: "-", with: "") + "__"
        var buffer = [UInt8](repeating: 0, count: 4096)
        var start = cursor(file)
        let input: String
        switch action {
        case "send":
            input = text
        case "shell":
            let prompt = try requiredString(args, "prompt").trimmingCharacters(in: .whitespacesAndNewlines)
            guard prompt.utf8.count <= 1024 else { throw Failure("The UART prompt is too long.") }
            while true {
                start = cursor(file)
                let tail = try readBytes(file, offset: start > 4096 ? start - 4096 : 0, limit: 4096)
                if String(decoding: tail, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines).hasSuffix(prompt) {
                    break
                }
                guard ProcessInfo.processInfo.systemUptime < deadline else {
                    throw Failure("The UART did not reach the expected shell prompt before the deadline.")
                }
                _ = recv(fd, &buffer, buffer.count, Int32(MSG_DONTWAIT))
                Thread.sleep(forTimeInterval: 0.04)
            }
            let quoted = text.replacingOccurrences(of: "'", with: "'\\''")
            input = "sh -c '\(quoted)'; gen5w_status=$?; echo; echo \(marker)$gen5w_status\n"
        default:
            throw Failure("Unknown console operation.")
        }
        try Array(input.utf8).withUnsafeBytes { bytes in
            var offset = 0
            while offset < bytes.count {
                let count = send(fd, bytes.baseAddress!.advanced(by: offset), bytes.count - offset, diagnosticSendFlags)
                if count < 0 && errno == EINTR { continue }
                guard count > 0 else { throw Failure("The UART did not accept the full input.") }
                offset += count
            }
        }
        guard action == "shell" else { return try jsonData(["sent": input.utf8.count]) }
        let receiptPattern = try NSRegularExpression(pattern: "(?m)^\(marker)([0-9]{1,3})(?=\\r*\\n|\\[)")
        var transcript = Data()
        var position = start
        var exitCode: Int?
        while ProcessInfo.processInfo.systemUptime < deadline {
            let count = recv(fd, &buffer, buffer.count, Int32(MSG_DONTWAIT))
            if count == 0 { break }
            let bytes = try readBytes(file, offset: position, limit: min(16_384, limit - transcript.count))
            position += UInt64(bytes.count)
            transcript += bytes
            if !bytes.isEmpty {
                let text = String(decoding: transcript, as: UTF8.self)
                if let receipt = receiptPattern.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)),
                   let code = Range(receipt.range(at: 1), in: text) {
                    exitCode = Int(text[code])
                    break
                }
            }
            if transcript.count >= limit { break }
            Thread.sleep(forTimeInterval: 0.04)
        }
        return try JSONSerialization.data(withJSONObject: [
            "transcript": String(decoding: transcript, as: UTF8.self), "exitStatus": exitCode.map { $0 as Any } ?? NSNull(),
            "reason": exitCode != nil ? "exited" : (transcript.count >= limit ? "output_limit" : "incomplete"),
            "nextCursor": position,
        ])
    }

    package func runUntil(_ id: String, expected: String?, args: [String: Any]) throws -> Data {
        let seconds = try boundedInt(args, "seconds", default: 20, range: 1...120)
        let mode = args["action"] as? String ?? "run"
        guard ["run", "wait", "step"].contains(mode) else { throw Failure("Unknown execution operation.") }
        let condition = args["condition"] as? [String: Any] ?? [:]
        let kind = condition["kind"] as? String ?? (mode == "step" ? "step" : "stopped")
        guard ["pc", "step", "a32", "gpu", "uart", "trace", "stopped"].contains(kind) else { throw Failure("Unknown stop condition.") }
        guard !(mode == "wait" && ["pc", "step", "a32"].contains(kind)) else { throw Failure("Use run or step for a debugger stop.") }
        let token = (args["waitID"] as? String).flatMap(UUID.init(uuidString:)) ?? UUID()
        let hits = try boundedInt(condition, "hits", default: 1, range: 1...10000)
        let plan = try withDiagnosticVM(id) { state in
            try state.validate(expected: expected)
            let plan = try state.requireLiveRun()
            try waits.begin(id, token: token)
            return plan
        }
        defer { waits.end(id) }
        let gpu = kind == "gpu" ? try withDiagnosticVM(id) { _ in try GPUObservation(plan, args: condition) } : nil
        defer {
            if let gpu { try? withDiagnosticVM(id) { _ in try gpu.disarm(plan) } }
        }
        let deadline = ProcessInfo.processInfo.systemUptime + Double(seconds)
        var reason = "deadline"
        var matched = false
        var evidence: [String: Any] = [:]
        if ["pc", "step", "a32"].contains(kind) {
            let output = try debugUntil(id, plan: plan, mode: kind, args: condition, hits: hits, deadline: deadline)
            evidence = output
            reason = output["reason"] as? String ?? reason
            matched = output["matched"] as? Bool ?? false
        } else {
            let name = kind == "trace" ? "trace" : (condition["stream"] as? String ?? "ap")
            let path = try stream(plan.files, name)
            var position = condition["cursor"] as? UInt64 ?? cursor(path)
            let marker = ["stopped", "gpu"].contains(kind) ? [] : Array(try requiredString(condition, "contains").utf8)
            guard marker.count <= 4096 else { throw Failure("Stop marker exceeds its limit.") }
            var trailing = Data()
            var remaining = hits
            try withDiagnosticVM(id) { _ in
                if mode == "run", waits.reason(id) == nil {
                    _ = try QMPClient(plan.files.qmp, timeout: 3).command("cont")
                }
            }
            while ProcessInfo.processInfo.systemUptime < deadline, waits.reason(id) == nil {
                if !marker.isEmpty {
                    let chunk = try readBytes(path, offset: position, limit: 65_536)
                    position += UInt64(chunk.count)
                    trailing += chunk
                    while let range = trailing.range(of: Data(marker)) {
                        remaining -= 1
                        trailing.removeSubrange(trailing.startIndex..<range.upperBound)
                        if remaining == 0 { break }
                    }
                    if remaining == 0 {
                        matched = true
                        reason = kind == "trace" ? "trace_observed" : "uart_observed"
                        evidence = ["stream": name, "cursor": position, "contains": String(decoding: marker, as: UTF8.self)]
                        break
                    }
                    trailing = Data(trailing.suffix(marker.count - 1))
                }
                let state = try withDiagnosticVM(id) { $0 }
                if !state.active || state.run?.id != plan.id {
                    reason = "vm_exited"
                    break
                }
                if state.status == "paused" {
                    reason = "vm_paused"
                    matched = kind == "stopped"
                    break
                }
                Thread.sleep(forTimeInterval: 0.07)
            }
        }
        return try withDiagnosticVM(id) { original in
            var status = original.status
            if let interrupted = waits.reason(id) { reason = interrupted; matched = false }
            if gpu != nil, status == "paused", original.run?.id == plan.id, let receipt = try gpu?.receipt(plan) {
                if waits.reason(id) == nil {
                    reason = "gpu_boundary"
                    matched = true
                }
                evidence["gpu"] = receipt
            }
            if original.active, original.run?.id == plan.id, status == "running", reason != "user_stop" {
                _ = try QMPClient(plan.files.qmp, timeout: 3).command("stop")
                status = "paused"
            }
            var result: [String: Any] = [
                "run": plan.id, "stop": UUID().uuidString, "reason": reason, "matched": matched,
                "status": status, "evidence": evidence,
                "cursors": ["ap": cursor(plan.files.apLog), "r5": cursor(plan.files.r5Log),
                            "host": cursor(plan.files.hostLog), "trace": cursor(try stream(plan.files, "trace"))],
            ]
            if let capturePlan = args["capture"] as? [[String: Any]], status == "paused", original.run?.id == plan.id {
                result["capture"] = try capture(plan, args: ["items": capturePlan])
            }
            return try JSONSerialization.data(withJSONObject: result)
        }
    }

    private func debugUntil(_ id: String, plan: DiagnosticRun, mode: String, args: [String: Any], hits: Int,
                            deadline: TimeInterval) throws -> [String: Any] {
        guard plan.debugger else { throw Failure("Enable the VM debugger and start a new run.") }
        let cpu = try cpuIndex(plan.apCPUs, args["cpu"] as? String)
        let target = mode == "pc" ? try hexAddress(args, "address") : nil
        let predicate = args["register"] as? [String: Any]
        let register = try predicate.map { try normalizeRegister(requiredString($0, "name")) }
        let value = try predicate.map { try hexAddress($0, "equals") }
        let mask = try predicate.flatMap { $0["mask"] == nil ? nil : try hexAddress($0, "mask") } ?? UInt64.max
        try withDiagnosticVM(id) { _ in
            guard waits.reason(id) == nil else { return }
            _ = try QMPClient(plan.files.qmp, timeout: 3).command("stop")
        }
        // GDB must own its socket before any breakpoint is armed or guest execution resumes.
        let debugger = try GuestDebugger(plan.files.gdb)
        let thread = String(cpu + 1, radix: 16)
        let tracer = mode == "a32" ? try FunctionTrace(plan, debugger: debugger, profile: args) : nil
        let breakpoint = target.map { "1,\(String($0, radix: 16)),4" }
        var armed = false
        var running = false
        defer {
            if running {
                try? debugger.send([3])
                _ = try? debugger.response(milliseconds: 1500)
            }
            if armed, let breakpoint { try? debugger.requireOK("z" + breakpoint) }
        }
        try debugger.requireOK("Hg" + thread)
        try tracer?.sync()
        if let breakpoint {
            try debugger.requireOK("Z" + breakpoint)
            armed = true
        }
        var remaining = hits
        var last: [String: Any] = [:]
        var command = mode == "step" ? "vCont;s:" + thread : "c"
        while ProcessInfo.processInfo.systemUptime < deadline, waits.reason(id) == nil {
            var started = false
            try withDiagnosticVM(id) { _ in
                guard waits.reason(id) == nil else { return }
                try debugger.begin(command)
                started = true
                running = true
            }
            if !started { break }
            var packet: String?
            while ProcessInfo.processInfo.systemUptime < deadline, waits.reason(id) == nil {
                if let response = try debugger.response(milliseconds: 100) { packet = response; break }
            }
            guard let packet else { break }
            running = false
            guard packet.hasPrefix("T") || packet.hasPrefix("S") else {
                throw Failure("Guest debugger reported \(packet).")
            }
            let stoppedThread = packet.dropFirst(3).split(separator: ";").first(where: { $0.hasPrefix("thread:") })
                .map { String($0.dropFirst("thread:".count)) }
            let stoppedCPU = stoppedThread.flatMap { Int($0, radix: 16) }.map { $0 - 1 } ?? cpu
            let actualCPU = (0...plan.apCPUs).contains(stoppedCPU) ? stoppedCPU : cpu
            let actualThread = String(actualCPU + 1, radix: 16)
            let text = try withDiagnosticVM(id) { _ in
                try monitor(QMPClient(plan.files.qmp, timeout: 3), "info registers", cpu: actualCPU)
            }
            let registers = registerBank(text)
            let pc = registers["R15"] ?? registers["PC"]
            last = ["cpu": actualCPU, "registers": text, "packet": packet]
            if let pc { last["pc"] = "0x" + String(pc, radix: 16) }
            if let tracer {
                guard actualCPU < plan.apCPUs, let pc, tracer.breakpoints.contains(pc) else {
                    last["reason"] = "debug_stop"
                    last["functionTrace"] = try tracer.evidence()
                    return last
                }
                try debugger.requireOK("Hg" + actualThread)
                try tracer.record(registers, cpu: actualCPU)
                if tracer.complete {
                    last["reason"] = "observer_complete"
                    last["matched"] = true
                    last["functionTrace"] = try tracer.evidence()
                    return last
                }
                try tracer.disarm(pc)
            } else {
                let predicateMatches = register.map { name in
                    registers[name].map { $0 & mask } == value.map { $0 & mask }
                } ?? true
                if mode == "step" || (actualCPU == cpu && pc == target && predicateMatches) {
                    remaining -= 1
                    if remaining == 0 {
                        last["reason"] = mode == "step" ? "step" : "breakpoint"
                        last["matched"] = true
                        return last
                    }
                }
                guard pc == target, let breakpoint else {
                    last["reason"] = "debug_stop"
                    return last
                }
                try debugger.requireOK("z" + breakpoint)
                armed = false
            }
            // Execute the original instruction once before arming the same PC again.
            try withDiagnosticVM(id) { _ in
                guard waits.reason(id) == nil else { return }
                try debugger.begin("vCont;s:" + actualThread)
                running = true
            }
            guard running else { break }
            while ProcessInfo.processInfo.systemUptime < deadline, waits.reason(id) == nil {
                if try debugger.response(milliseconds: 100) != nil { running = false; break }
            }
            guard !running, waits.reason(id) == nil else { break }
            if let tracer { try tracer.sync() }
            if let breakpoint {
                try debugger.requireOK("Z" + breakpoint)
                armed = true
            }
            command = "c"
        }
        if let tracer { last["functionTrace"] = try tracer.evidence() }
        return last
    }
}

package func boundedInt(_ args: [String: Any], _ key: String, default defaultValue: Int, range: ClosedRange<Int>) throws -> Int {
    guard let raw = args[key] else { return defaultValue }
    guard let value = raw as? Int, range.contains(value) else { throw Failure("\(key) must be in \(range).") }
    return value
}

func hexAddress(_ args: [String: Any], _ key: String) throws -> UInt64 {
    if let text = args[key] as? String {
        let hex = text.lowercased().hasPrefix("0x")
        if let value = UInt64(hex ? String(text.dropFirst(2)) : text, radix: hex ? 16 : 10) { return value }
    } else if let value = args[key] as? UInt64 { return value }
    throw Failure("Provide an unsigned address for \(key), such as 0x20000000.")
}

func cpuIndex(_ apCPUs: Int, _ name: String?) throws -> Int {
    switch name ?? "ap0" {
    case "r5": return apCPUs
    case "ap0", "ap1", "ap2", "ap3":
        if let last = name?.last, let index = last.wholeNumberValue, index < apCPUs { return index }
        if name == nil || name == "ap0" { return 0 }
        fallthrough
    default: throw Failure("Choose a configured AP core or r5.")
    }
}

func monitor(_ qmp: QMPClient, _ text: String, cpu: Int) throws -> String {
    guard let result = try qmp.command("human-monitor-command", arguments: ["command-line": text, "cpu-index": cpu]) as? String else {
        throw Failure("QEMU returned an invalid monitor reply.")
    }
    return result
}

private func normalizeRegister(_ name: String) -> String {
    let name = name.uppercased()
    if let prefix = name.first, ["R", "X", "W"].contains(prefix), let number = Int(name.dropFirst()) {
        return "\(prefix)\(number)"
    }
    return name
}

func registerBank(_ text: String) -> [String: UInt64] {
    let expression = /\b([A-Z][A-Z0-9]*)=([0-9a-fA-F]+)\b/
    return Dictionary(text.matches(of: expression).compactMap { match in
        UInt64(match.2, radix: 16).map { (normalizeRegister(String(match.1)), $0) }
    }, uniquingKeysWith: { first, _ in first })
}

package func digest(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }

func artifact(_ path: URL, data: Data) -> [String: Any] {
    ["path": path.path, "bytes": data.count, "sha256": digest(data)]
}

package func requiredString(_ args: [String: Any], _ key: String) throws -> String {
    guard let value = args[key] as? String, !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
        throw Failure("Provide \(key).")
    }
    return value
}

package func checkpointBlockers(_ qmp: QMPClient) throws -> [String] {
    var blockers = [String]()
    if try GuestControl.hasUSBAttached(qmp) { blockers.append("Eject attached USB devices.") }
    if try GuestControl.adb(qmp)?.connected == true { blockers.append("Disconnect USB ADB.") }
    let migration = try? qmp.command("query-migrate") as? [String: Any]
    blockers += migration?["blocked-reasons"] as? [String] ?? []
    return blockers
}
