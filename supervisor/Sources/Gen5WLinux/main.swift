import CLinux
import Foundation
import Gen5WControl
import Gen5WCore
import Gen5WRemote
import Glibc

private let commands: [String: String] = [
    "image build": "ID --update DIR [--size 64|128] [--sest-backup FILE] [--enable-optee] [--skip-navigation-maps] [--tcsb-keys DIR]",
    "image import": "ID FILE_OR_BUNDLE [--reference] [--otp-seed FILE]",
    "image ls": "", "image inspect": "ID", "image rm": "ID",
    "create": "ID --config FILE --image ID", "run": "ID --config FILE --image ID",
    "start": "ID [--snapshot NAME]", "stop": "ID", "ls": "", "inspect": "ID", "rm": "ID",
    "pause": "ID", "resume": "ID", "update": "ID --config FILE", "reset-otp": "ID --yes",
    "snapshot save": "ID NAME", "snapshot restore": "ID NAME", "snapshot rm": "ID NAME",
    "snapshot ls": "ID", "snapshot check": "ID",
    "usb devices": "", "usb attach": "ID PATH [--folder]", "usb attach-host": "ID SPEC", "usb eject": "ID",
    "micom assert-wake": "ID", "micom release-wake": "ID",
    "logs": "ID [--run RUN_ID] [--stream uart0|uart5|uart2|host|micom] [--tail BYTES] [--follow]",
    "console": "ID [--uart 0|5] [--send STRING] [--read-for DURATION]",
    "screenshot": "ID FILE", "registers": "ID", "touch": "ID X Y [--phase down|move|up]",
]
private let groups = ["image", "snapshot", "usb", "micom"]
private let booleanFlags: Set<String> = ["json", "help", "enable-optee", "skip-navigation-maps", "reference", "yes", "folder", "follow"]

struct CLI {
    let command: String
    let json: Bool
    let help: Bool
    let values: [String]
    let options: [String: String]

    init(_ args: [String]) throws {
        var names: [String] = []
        var options: [String: String] = [:]
        var index = 0
        var literal = false
        while index < args.count {
            let arg = args[index]
            index += 1
            if arg == "--" && !literal { literal = true; continue }
            if arg.hasPrefix("-") && !literal {
                let aliases = ["-h": "--help", "-c": "--config", "-f": "--follow"]
                let option = aliases[arg] ?? arg
                guard option.hasPrefix("--") else { throw Failure("Unknown flag \(arg).") }
                let pair = option.dropFirst(2).split(separator: "=", maxSplits: 1, omittingEmptySubsequences: false).map(String.init)
                let key = pair[0]
                if booleanFlags.contains(key) {
                    let value = pair.count == 2 ? pair[1] : "true"
                    guard ["true", "false", "1", "0", "t", "f", "TRUE", "FALSE", "True", "False", "T", "F"].contains(value) else {
                        throw Failure("Invalid Boolean value for --\(key).")
                    }
                    options[key] = ["true", "1", "t"].contains(value.lowercased()) ? "true" : "false"
                } else {
                    if pair.count == 2 { options[key] = pair[1] }
                    else {
                        guard index < args.count else { throw Failure("--\(key) requires a value.") }
                        options[key] = args[index]
                        index += 1
                    }
                }
            } else {
                names.append(arg)
            }
        }
        let explicitHelp = names.first == "help"
        if explicitHelp { names.removeFirst() }
        let count = names.first.map { groups.contains($0) && names.count >= 2 ? 2 : 1 } ?? 0
        command = names.prefix(count).joined(separator: " ")
        values = Array(names.dropFirst(count))
        json = options["json"] == "true"
        help = explicitHelp || options["help"] == "true" || command.isEmpty || groups.contains(command)
        self.options = options
    }

    func flag(_ name: String) -> Bool { options[name] == "true" }

    func required(_ name: String) throws -> String {
        guard let value = options[name], !value.isEmpty else { throw Failure("--\(name) is required.") }
        return value
    }

    var usage: String {
        if command == "usb attach" {
            return "gen5w usb attach ID PATH [--folder] [--json]\n"
                + "--folder attaches a writable FAT32 drive. Keep the folder exclusive to the guest until eject.\n"
        }
        if let syntax = commands[command] { return "gen5w \(command) \(syntax) [--json]\n" }
        let scoped = command.isEmpty ? commands.keys.sorted() : commands.keys.filter { $0.hasPrefix(command + " ") }.sorted()
        return "Gen5W emulator supervisor\nUsage: gen5w <command> [--json]\n\n" +
            (command.isEmpty ? "  mcp  Run the MCP server over stdio\n  vm   Manage the same VMs using the shared command interface\n" : "") +
            scoped.map { "  \($0) \(commands[$0]!)" }.joined(separator: "\n") + "\n"
    }

    var usesSupervisor: Bool {
        !help && commands[command] != nil && !command.hasPrefix("image ") &&
            command != "logs" && command != "console" && command != "usb devices"
    }

    func execute(store selected: Store? = nil, cwd: URL? = nil, waits: VMWaits? = nil) throws -> Any? {
        guard command.isEmpty || groups.contains(command) || commands[command] != nil else {
            throw Failure("Unknown command \(command).")
        }
        if help { return json ? ["description": "Gen5W emulator supervisor", "usage": usage] : usage }
        let syntax = commands[command]!
        let positionals = syntax.split(separator: " ").prefix { !$0.hasPrefix("--") && !$0.hasPrefix("[") }.count
        guard values.count == positionals else { throw Failure("Usage: \(usage.trimmingCharacters(in: .newlines))") }
        for option in options.keys where option != "json" && option != "help" {
            guard syntax.components(separatedBy: CharacterSet(charactersIn: " []")).contains("--" + option) else {
                throw Failure("Unknown flag --\(option) for \(command).")
            }
        }
        let store = try selected ?? Store()
        func absolute(_ path: String) -> String {
            URL(fileURLWithPath: path, relativeTo: cwd).standardizedFileURL.path
        }
        let id = values.first ?? ""
        let reference = ["id": id]
        switch command {
        case "image import":
            return try jsonObject(store.importImage(id, path: values[1], seed: options["otp-seed"], reference: flag("reference")))
        case "image build":
            let update = try required("update")
            guard let sizeValue = Int(options["size"] ?? "128"),
                  let diskSize = FirmwareBuild.DiskSize(rawValue: sizeValue) else {
                throw Failure("--size must be 64 or 128.")
            }
            let credentials = try readCredentials()
            return try jsonObject(store.buildImage(id, update: update, keys: options["tcsb-keys"],
                                                   diskSize: diskSize, enableOPTEE: flag("enable-optee"),
                                                   sestBackup: options["sest-backup"],
                                                   skipMaps: flag("skip-navigation-maps"), credentials: credentials))
        case "image ls":
            let images = try store.ids("images").map(store.image)
            if json { return try jsonObject(images) }
            return (["ID\tFORMAT\tVIRTUAL BYTES\tCREATED"] + images.map { "\($0.id)\t\($0.format)\t\($0.virtual_size)\t\($0.created)" })
                .joined(separator: "\n") + "\n"
        case "image inspect":
            return try jsonObject(store.image(id))
        case "image rm":
            try store.removeImage(id)
            return reference
        case "create", "run":
            let vm = try store.createVM(id, image: required("image"), config: absolute(required("config")))
            if command == "create" { return try store.status(vm) }
            do { return try store.start(id, restore: nil) }
            catch { throw Failure("VM \(id) was created, but could not start: \(error)") }
        case "start":
            return try store.start(id, restore: options["snapshot"].flatMap { $0.isEmpty ? nil : $0 })
        case "stop":
            try store.stop(id) { waits?.interrupt(id, reason: "user_stop") }
            return ["id": id, "status": "stopped"]
        case "inspect":
            return try store.status(store.vm(id))
        case "ls":
            let vms = try store.ids("vms").map { try store.status(store.vm($0)) }
            if json { return vms }
            return (["ID\tIMAGE\tSTATUS\tCREATED"] + vms.map { vm in
                ["id", "image", "status", "created"].compactMap { vm[$0] as? String }.joined(separator: "\t")
            }).joined(separator: "\n") + "\n"
        case "rm":
            try store.removeVM(id, retainFiles: false)
            return reference
        case "update":
            let config = try VMConfig.load(absolute(required("config")))
            try store.stopped(id) { vm in
                guard config.otp_seed == vm.config.otp_seed else {
                    throw Failure("otp_seed is fixed when the VM is created.")
                }
                var updated = vm
                updated.config = config
                try store.validateMicom(updated)
                try writeJSON(updated, to: store.url("vms", id, "vm.json"))
            }
            return reference
        case "reset-otp":
            guard flag("yes") else { throw Failure("Pass --yes to reset this VM's persisted OTP to its seed.") }
            try store.stopped(id) { vm in
                try store.setOTP(vm, image: store.image(vm.image), destination: store.url("vms", id, "OTP.bin"))
            }
            return reference
        case "pause", "resume":
            let state = try store.withQMP(id) { _, _, qmp in
                if command == "resume", waits?.active(id) == true { throw Failure("A diagnostic wait owns this run.") }
                _ = try qmp.command(command == "pause" ? "stop" : "cont")
                if command == "pause" { waits?.interrupt(id, reason: "user_pause") }
                return try GuestControl.status(qmp)
            }
            return ["id": id, "status": state == "prelaunch" ? "paused" : state]
        case "snapshot ls":
            return try store.snapshots(id)
        case "snapshot check":
            return try store.snapshotCapability(id)
        case "snapshot save", "snapshot restore", "snapshot rm":
            try store.snapshotCommand(String(command.dropFirst("snapshot ".count)), id: id, tag: values[1]) {
                if waits?.active(id) == true { throw Failure("A diagnostic wait owns this run.") }
            }
            return ["id": id, "name": values[1]]
        case "usb devices":
            let devices = try USBHostDiscovery.listDevices()
            if json { return try jsonObject(devices) }
            if devices.isEmpty { return "No host USB devices found.\n" }
            return (["ID\tVID:PID\tSPEED\tDEVICE"] + devices.map {
                "\($0.id)\t\($0.vidPid)\t\($0.speed.label)\t\($0.displayName)"
            }).joined(separator: "\n") + "\n"
        case "usb attach":
            let folder = flag("folder")
            let path = try existing(absolute(values[1]), directory: folder)
            try store.withQMP(id, timeout: 15) { _, _, qmp in try GuestControl.attachUSB(qmp, path: path, folder: folder) }
            return reference
        case "usb attach-host":
            return try store.attachHostUSB(id, spec: values[1])
        case "usb eject":
            try store.withQMP(id, timeout: 8) { _, run, qmp in
                try GuestControl.ejectUSB(qmp)
                stopUSBRedirWorker(in: run)
            }
            return reference
        case "micom assert-wake", "micom release-wake":
            try store.withQMP(id) { vm, run, _ in
                guard (run.configuration?["micom_mode"] ?? (vm.config.micom_flash == nil ? nil : "firmware")) == "firmware" else {
                    throw Failure("VM does not have a firmware-backed MICOM.")
                }
                try GuestControl.setWake(command == "micom assert-wake",
                                        state: store.logs(id, run).appendingPathComponent("micom/vehicle-state.json"))
            }
            return reference
        case "registers":
            let text = try store.withQMP(id) { _, _, qmp in try GuestControl.registers(qmp) }
            return textResult(id, text)
        case "touch":
            let phase = options["phase"] ?? "down"
            guard ["down", "move", "up"].contains(phase) else { throw Failure("--phase must be down, move or up.") }
            guard let x = Double(values[1]), let y = Double(values[2]) else { throw Failure("Expected numeric touch coordinates.") }
            try store.withQMP(id) { _, _, qmp in try GuestControl.touch(qmp, x: x, y: y, down: phase != "up") }
            return reference
        case "screenshot":
            let path = URL(fileURLWithPath: absolute(values[1]))
            try store.withQMP(id, timeout: 8) { _, run, qmp in
                let stage = URL(fileURLWithPath: run.socket("screenshot-" + UUID().uuidString))
                defer { try? fm.removeItem(at: stage) }
                _ = try qmp.command("screendump", arguments: ["filename": stage.path, "format": "ppm"])
                try Data(contentsOf: stage).write(to: path, options: .withoutOverwriting)
            }
            return ["id": id, "path": path.path]
        case "logs":
            return try logs(store, id: id)
        case "console":
            return try console(store, id: id)
        default:
            throw Failure("Unknown command \(command).")
        }
    }

    private func logs(_ store: Store, id: String) throws -> Any? {
        let follow = flag("follow")
        guard !follow || !json else { throw Failure("--follow requires text mode.") }
        _ = try store.vm(id)
        guard let selected = try options["run"].flatMap({ $0.isEmpty ? nil : $0 }) ?? store.latest(id)?.id else {
            return textResult(id, "")
        }
        try checkID(selected)
        let stream = options["stream"] ?? "uart0"
        guard ["uart0", "uart5", "uart2", "host", "micom"].contains(stream) else { throw Failure("Invalid log stream.") }
        guard let count = Int(options["tail"] ?? "98304"), count >= 0 else { throw Failure("--tail must be nonnegative.") }
        let path = store.url("vms", id, "runs", selected, stream + ".log")
        if follow {
            let executable = try HostTools.executable("tail").path
            let result = withCArguments([executable, "-c", String(count), "-f", "--", path.path]) {
                execv(executable, $0)
            }
            if result < 0 { throw fileError(executable) }
            return nil
        }
        return try textResult(id, tail(path, count: count))
    }

    private func console(_ store: Store, id: String) throws -> Any? {
        let send = options["send"]
        guard send != nil || !json else { throw Failure("JSON console requires --send.") }
        let uart = options["uart"] ?? "0"
        guard ["0", "5"].contains(uart) else { throw Failure("--uart must be 0 or 5.") }
        let duration = try parseDuration(options["read-for"] ?? "0")
        guard (0...30).contains(duration) else { throw Failure("--read-for must be between 0 and 30s.") }
        let lease = try store.consoleLease(id)
        defer { try? lease.close() }
        let console = try store.withQMP(id, timeout: 3) { _, run, _ in try Console(path: run.socket("uart" + uart)) }
        if let send { return try textResult(id, console.exchange(send, duration: duration)) }
        _ = gen5w_watch_shutdown()
        try console.interactive()
        return nil
    }

    private func textResult(_ id: String, _ text: String) -> Any {
        if json { return ["id": id, "text": text] }
        return text
    }
}

private func parseDuration(_ text: String) throws -> TimeInterval {
    if ["0", "+0", "-0"].contains(text) { return 0 }
    let units: [String: Double] = ["h": 3600, "m": 60, "s": 1, "ms": 1e-3, "us": 1e-6,
                                   "µs": 1e-6, "μs": 1e-6, "ns": 1e-9]
    var remaining = text[...]
    let sign: Double = remaining.first == "-" ? -1 : 1
    if remaining.first == "-" || remaining.first == "+" { remaining = remaining.dropFirst() }
    var duration: Double = 0
    repeat {
        let number = remaining.prefix { $0.isNumber || $0 == "." }
        remaining = remaining.dropFirst(number.count)
        let unit = remaining.prefix { $0.isLetter }
        remaining = remaining.dropFirst(unit.count)
        guard let scale = units[String(unit)], let amount = Double(number) else {
            throw Failure("Invalid duration \(text). Use a value such as 500ms or 2s.")
        }
        duration += scale * amount
    } while !remaining.isEmpty
    return sign * duration
}

private func readCredentials() throws -> Data {
    let input = FileHandle.standardInput
    var bytes = Data()
    while bytes.count < 128, let byte = try input.read(upToCount: 1), !byte.isEmpty, byte.first != 10 {
        bytes.append(byte)
    }
    return bytes
}

private func outputJSON(_ value: Any, pretty: Bool = false) throws {
    var options: JSONSerialization.WritingOptions = [.sortedKeys, .withoutEscapingSlashes]
    if pretty { options.insert(.prettyPrinted) }
    let bytes = try JSONSerialization.data(withJSONObject: value, options: options)
    try FileHandle.standardOutput.write(contentsOf: bytes + Data([10]))
}

private func run(_ args: [String]) throws {
    if args.first == "__child", args.count >= 3, let parent = pid_t(args[1]) {
        let result = withCArguments(Array(args.dropFirst(2))) { gen5w_exec_child($0, parent) }
        throw fileError(args[2], result)
    }
    if args.first == "__run", args.count == 4 {
        _ = gen5w_watch_shutdown()
        try Store(path: args[1]).worker(args[2], qemu: URL(fileURLWithPath: args[3]))
        return
    }
    if args.first == "__usbredir", args.count == 8,
       let bus = UInt8(args[2]), let addr = UInt8(args[3]),
       let vid = UInt16(args[4]), let pid = UInt16(args[5]),
       let speedRaw = UInt8(args[6]) {
        _ = gen5w_watch_shutdown()
        try runUSBRedirWorker(socketPath: args[1], bus: bus, address: addr,
                              vendorID: vid, productID: pid,
                              speed: USBDeviceSpeed(rawValue: speedRaw) ?? .unknown,
                              readyPath: args[7])
        return
    }
    if args.first == "serve", args.count <= 2 {
        try serveLinux(Store(path: args.dropFirst().first))
        return
    }
    if args.first == "mcp", args.count == 1 {
        serveMCP(try Store().supervisorClient)
        return
    }
    if args.first == "vm" {
        try managedCLI(Array(args.dropFirst()), client: Store().supervisorClient)
        return
    }
    let cli = try CLI(args)
    let result: Any?
    if cli.usesSupervisor {
        let client = try Store().supervisorClient
        let request = try VMRequest(.native, arguments: ["arguments": args, "cwd": fm.currentDirectoryPath])
        result = try JSONSerialization.jsonObject(with: client.raw(request, timeout: 630), options: .fragmentsAllowed)
    } else {
        result = try cli.execute()
    }
    if let result, !(result is NSNull) {
        if cli.json { try outputJSON(result) }
        else if let text = result as? String { try FileHandle.standardOutput.write(contentsOf: Data(text.utf8)) }
        else if let reference = result as? [String: String], reference.count <= 2,
                reference.count == 1 || reference["status"] != nil, let id = reference["id"] { print(id) }
        else { try outputJSON(result, pretty: true) }
    }
}

let arguments = Array(CommandLine.arguments.dropFirst())
do {
    try run(arguments)
} catch {
    let message = error is CocoaError ? error.localizedDescription : String(describing: error)
    let json = (try? CLI(arguments).json) ?? arguments.prefix(while: { $0 != "--" }).contains { $0 == "--json" || $0 == "--json=true" }
    if json { try? outputJSON(["error": message]) }
    else { FileHandle.standardError.write(Data((message + "\n").utf8)) }
    exit(1)
}
