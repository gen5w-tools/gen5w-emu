import Foundation
import Gen5WControl
import Gen5WCore
import Gen5WRemote
import Glibc
import Yams

let fm = FileManager.default

struct ImageRecord: Codable {
    let id: String
    let format: String
    let virtual_size: UInt64
    let source: String?
    let otp_seed: Bool
    let created: String
}

struct VMRecord: Codable {
    let id: String
    let image: String
    let created: String
    var config: VMConfig
    var name: String?
    var overlay: String?

    var displayName: String { name ?? id }
}

struct VMConfig: Codable {
    var rom = ""
    var otp_seed: String?
    var cpus = 4
    var display_strap = true
    var console_gpio = "high"
    var micom = true
    var micom_diagnostic_peer: Bool?
    var micom_variant: String?
    var micom_flash: String?
    var micom_vehicle_events: String?
    var micom_adc_sample: Int?
    var micom_engine_type = 1
    var micom_vehicle_code: UInt8?
    var micom_country_code: UInt8?
    var board_adc: BoardADC?
    var gps = GPSConfiguration()
    var audio_path: AudioPath?
    var audio_inputs: AudioInputs?
    var audio_rate: Int?
    var audio_backend: String?
    var microphone_source: String?
    var rear_camera: RearCameraConfiguration?
    var debugger = false
    var start_paused = false
    var pause_tzc_violation = false
    var vnc = false
    var copy_on_read: Bool? = true

    func machine(firmwareMicom: Bool = false) -> QEMUMachine {
        let environment = ProcessInfo.processInfo.environment
        let runtime = environment["XDG_RUNTIME_DIR"] ?? "/run/user/\(getuid())"
        // PipeWire's PulseAudio service provides the same socket without pulseaudio's PID file.
        let server = environment["PULSE_SERVER"].flatMap { $0.isEmpty ? nil : $0 }
            ?? "unix:\(runtime)/pulse/native"
        return QEMUMachine(cpus: cpus, consoleGPIO: console_gpio, displayStrap: display_strap,
                    micom: micom, firmwareMicom: firmwareMicom, engineType: micom_engine_type,
                    pauseTZC: pause_tzc_violation, copyOnRead: copy_on_read ?? true,
                    audioPath: audio_path ?? .off, audioInputs: audio_inputs ?? .both,
                    audioRate: audio_rate ?? 44100, audioBackend: audio_backend ?? "pa",
                    microphoneSource: microphone_source, pulseServer: server,
                    rearCamera: rear_camera ?? RearCameraConfiguration(),
                    boardADC: board_adc ?? BoardADC(), gps: gps,
                    micomVehicleCode: micom_vehicle_code ?? 0xbd,
                    micomCountryCode: micom_country_code ?? 0x06, micomADCSample: micom_adc_sample ?? 512,
                    micomVariant: micom_variant)
    }

    static func load(_ path: String) throws -> VMConfig {
        let input = URL(fileURLWithPath: path).standardizedFileURL
        let yaml = try String(contentsOf: input, encoding: .utf8)
        guard let fields = try Yams.load(yaml: yaml) as? [String: Any] else {
            throw Failure("Expected one YAML document containing the VM settings.")
        }
        let defaultConfig = VMConfig()
        var defaults = try jsonObject(defaultConfig) as! [String: Any]
        let optional = ["otp_seed", "micom_diagnostic_peer", "micom_variant", "micom_flash", "micom_vehicle_events", "micom_adc_sample",
                        "micom_vehicle_code", "micom_country_code", "board_adc", "audio_path",
                        "audio_inputs", "audio_rate", "audio_backend", "microphone_source", "rear_camera"]
        for (key, value) in fields {
            guard defaults[key] != nil || optional.contains(key) else { throw Failure("Unknown VM option \(key).") }
            if !(value is NSNull) { defaults[key] = value }
        }
        var config = try JSONDecoder().decode(VMConfig.self, from: JSONSerialization.data(withJSONObject: defaults))
        guard (1...4).contains(config.cpus) else { throw Failure("cpus must be between 1 and 4") }
        guard ["high", "low", "unmodeled"].contains(config.console_gpio) else {
            throw Failure("console_gpio must be high, low or unmodeled")
        }
        guard (0...5).contains(config.micom_engine_type) else { throw Failure("micom_engine_type must be between 0 and 5") }
        let machine = config.machine()
        guard machine.boardADC.isValid else { throw Failure("board_adc samples must be between 0 and 4095") }
        guard config.gps.isValid else {
            throw Failure("gps coordinates, altitude, speed_kmh (0...1000), or course (0..<360) are out of range")
        }
        guard (8000...192000).contains(machine.audioRate) else { throw Failure("audio_rate must be between 8000 and 192000") }
        guard ["pa", "none"].contains(machine.audioBackend) else { throw Failure("audio_backend must be pa or none") }
        let base = input.deletingLastPathComponent()
        func optionalPath(_ path: String?) throws -> String? {
            guard let path, !path.isEmpty else { return nil }
            return try existing(path, relativeTo: base).path
        }
        if !config.rom.isEmpty {
            config.rom = try existing(config.rom, relativeTo: base).path
            try sizedFile(URL(fileURLWithPath: config.rom), size: 128 * 1024)
        }
        if let image = config.rear_camera?.imagePath {
            config.rear_camera?.image = try existing(image, relativeTo: base).path
        }
        config.otp_seed = try optionalPath(config.otp_seed)
        if let seed = config.otp_seed { try sizedFile(URL(fileURLWithPath: seed), size: 64 * 1024) }
        config.micom_flash = try optionalPath(config.micom_flash)
        config.micom_vehicle_events = try optionalPath(config.micom_vehicle_events)
        if let sample = config.micom_adc_sample, !(0...1023).contains(sample) {
            throw Failure("micom_adc_sample must be between 0 and 1023")
        }
        return config
    }
}

func timestamp() -> String { ISO8601DateFormatter().string(from: Date()) }

func jsonObject(_ value: some Encodable) throws -> Any {
    try JSONSerialization.jsonObject(with: JSONEncoder().encode(value), options: .fragmentsAllowed)
}

func readJSON<T: Decodable>(_ url: URL, as type: T.Type = T.self) throws -> T {
    try JSONDecoder().decode(type, from: Data(contentsOf: url))
}

func writeJSON(_ value: some Encodable, to url: URL) throws {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]
    try (encoder.encode(value) + Data([10])).write(to: url, options: .atomic)
}

func existing(_ path: String, relativeTo base: URL? = nil, directory: Bool = false) throws -> URL {
    let url = URL(fileURLWithPath: path, relativeTo: base).standardizedFileURL.resolvingSymlinksInPath()
    let values = try url.resourceValues(forKeys: [.isDirectoryKey, .isRegularFileKey])
    guard directory ? values.isDirectory == true : values.isRegularFile == true else {
        throw Failure("Unexpected file type at \(url.path)")
    }
    return url
}

func sizedFile(_ url: URL, size: Int) throws {
    let values = try url.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey])
    guard values.isRegularFile == true, values.fileSize == size else {
        throw Failure("\(url.path) must be a regular \(size)-byte file")
    }
}

func directory(_ path: URL, parents: Bool = false) throws {
    try fm.createDirectory(at: path, withIntermediateDirectories: parents, attributes: [.posixPermissions: 0o700])
}

func checkID(_ id: String) throws {
    guard id.range(of: #"\A[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\z"#, options: .regularExpression) != nil else {
        throw Failure("Invalid ID \(id). Use 1–64 letters, digits, dots, underscores or hyphens, starting with a letter or digit.")
    }
}

func fileError(_ path: String, _ code: Int32 = errno) -> Failure {
    Failure("\(path): \(String(cString: strerror(code)))")
}

struct LeaseBusy: Error {}

func lock(_ path: URL, nonblocking: Bool = false) throws -> FileHandle {
    let descriptor = open(path.path, O_CREAT | O_RDWR | O_CLOEXEC, 0o600)
    guard descriptor >= 0 else { throw fileError(path.path) }
    let handle = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
    guard flock(descriptor, LOCK_EX | (nonblocking ? LOCK_NB : 0)) == 0 else {
        if nonblocking && errno == EWOULDBLOCK { throw LeaseBusy() }
        throw fileError(path.path)
    }
    return handle
}

struct Store {
    let home: URL

    init(path: String? = nil) throws {
        let env = ProcessInfo.processInfo.environment
        let local = env["XDG_DATA_HOME"].flatMap { $0.isEmpty ? nil : $0 } ?? fm.homeDirectoryForCurrentUser.appendingPathComponent(".local/share").path
        let configured = path ?? env["GEN5W_HOME"].flatMap { $0.isEmpty ? nil : $0 } ?? local + "/gen5w"
        home = URL(fileURLWithPath: configured, isDirectory: true).standardizedFileURL.resolvingSymlinksInPath()
        for name in ["images", "vms", "locks"] { try directory(url(name), parents: true) }
    }

    func url(_ parts: String...) -> URL { parts.reduce(home) { $0.appendingPathComponent($1) } }
    func logs(_ id: String, _ run: RunRecord) -> URL { url("vms", id, "runs", run.id) }

    func image(_ id: String) throws -> ImageRecord {
        try checkID(id)
        let file = url("images", id, "image.json")
        guard fm.fileExists(atPath: file.path) else { throw Failure("Image \(id) does not exist.") }
        return try readJSON(file)
    }

    func vm(_ id: String) throws -> VMRecord {
        try checkID(id)
        let file = url("vms", id, "vm.json")
        guard fm.fileExists(atPath: file.path) else { throw Failure("VM \(id) does not exist.") }
        return try readJSON(file)
    }

    func ids(_ group: String) throws -> [String] {
        try fm.contentsOfDirectory(at: url(group), includingPropertiesForKeys: [.isDirectoryKey])
            .filter { (try? checkID($0.lastPathComponent)) != nil && (try? $0.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true }
            .map(\.lastPathComponent).sorted()
    }

    func locked<T>(_ id: String, _ action: () throws -> T) throws -> T {
        try checkID(id)
        let handle = try lock(url("locks", "vm-" + id))
        defer { try? handle.close() }
        return try action()
    }

    func stopped<T>(_ id: String, _ action: (VMRecord) throws -> T) throws -> T {
        try locked(id) {
            let vm = try vm(id)
            guard try !live(id) else { throw Failure("Stop VM \(id) first.") }
            return try action(vm)
        }
    }

    func lease(_ id: String) throws -> FileHandle { try lock(url("locks", "live-" + id), nonblocking: true) }

    func live(_ id: String) throws -> Bool {
        do {
            try lease(id).close()
            return false
        } catch is LeaseBusy {
            return true
        }
    }

    func imagePath(_ image: ImageRecord) -> URL {
        if let source = image.source, !source.isEmpty { return URL(fileURLWithPath: source) }
        return url("images", image.id, "emmc")
    }

    func micomFlash(_ vm: VMRecord) -> URL? {
        guard vm.config.micom, vm.config.micom_diagnostic_peer != true else { return nil }
        let bundled = MicomCompanion.bundledFlash(in: url("images", vm.image), variant: vm.config.micom_variant)
        if vm.config.micom_variant != nil { return bundled }
        return bundled ?? vm.config.micom_flash.map { URL(fileURLWithPath: $0) }
    }

    func validateMicom(_ vm: VMRecord) throws {
        let config = vm.config
        guard config.micom else { return }
        let firmware = micomFlash(vm) != nil
        if config.micom_diagnostic_peer != true, let variant = config.micom_variant, !firmware {
            throw Failure("The base image does not contain MICOM variant \(variant).")
        }
        let firmwareOptions = config.micom_flash != nil || config.micom_vehicle_events != nil || config.micom_adc_sample != nil
        if config.micom_diagnostic_peer != true && !firmware && firmwareOptions {
            throw Failure("MICOM firmware options require an enabled VM with supported MICOM flash.")
        }
        if (config.micom_vehicle_code != nil || config.micom_country_code != nil) && firmware {
            throw Failure("BSP vehicle and country codes require the identity-only MICOM peer")
        }
    }

    func stageImage(_ id: String) throws -> URL {
        try checkID(id)
        guard !fm.fileExists(atPath: url("images", id).path) else { throw Failure("Image \(id) already exists.") }
        let stage = url("images", ".build-" + UUID().uuidString)
        try directory(stage)
        return stage
    }

    func publishImage(_ id: String, stage: URL, source: URL?, qemu: URL) throws -> ImageRecord {
        let card = stage.appendingPathComponent("emmc")
        let info = try MachineImage.inspect(qemu, source ?? card)
        try info.validateStandalone()
        let seed = stage.appendingPathComponent("OTP.bin")
        let hasSeed = fm.fileExists(atPath: seed.path)
        if hasSeed { try sizedFile(seed, size: 64 * 1024) }
        let record = ImageRecord(id: id, format: info.format, virtual_size: info.virtualSize,
                                 source: source?.path, otp_seed: hasSeed, created: timestamp())
        if source == nil { try fm.setAttributes([.posixPermissions: 0o400], ofItemAtPath: card.path) }
        try writeJSON(record, to: stage.appendingPathComponent("image.json"))
        let registry = try lock(url("locks", "registry"))
        defer { try? registry.close() }
        try fm.moveItem(at: stage, to: url("images", id))
        return record
    }

    private func copyMicomBundle(from source: URL, to destination: URL) throws {
        try directory(destination)
        // macOS can leave AppleDouble files on external volumes.
        for name in try fm.contentsOfDirectory(atPath: source.path) where !name.hasPrefix(".") {
            let input = source.appendingPathComponent(name)
            let output = destination.appendingPathComponent(name)
            let type = try input.resourceValues(forKeys: [.isDirectoryKey, .isRegularFileKey])
            if type.isDirectory == true {
                try copyMicomBundle(from: input, to: output)
            } else if type.isRegularFile == true {
                try fm.copyItem(at: input, to: output)
            }
        }
    }

    func importImage(_ id: String, path: String, seed: String?, reference: Bool) throws -> ImageRecord {
        let input = URL(fileURLWithPath: path).standardizedFileURL.resolvingSymlinksInPath()
        let bundle = try input.resourceValues(forKeys: [.isDirectoryKey]).isDirectory == true ? input : nil
        let source = try existing(bundle?.appendingPathComponent("emmc.qcow2").path ?? path)
        if reference && (source.path == home.path || source.path.hasPrefix(home.path + "/")) {
            throw Failure("Reference an image outside the managed data directory.")
        }
        let tool = try HostTools.executable("qemu-img")
        let stage = try stageImage(id)
        defer { try? fm.removeItem(at: stage) }
        let info = try MachineImage.inspect(tool, source)
        try info.validateStandalone()
        if !reference {
            _ = try MachineImage.run(HostTools.executable("cp"), ["--sparse=always", "--reflink=auto", "--",
                                           source.path, stage.appendingPathComponent("emmc").path])
        }
        if let bundle {
            let micom = MicomCompanion.bundleDirectory(bundle)
            if fm.fileExists(atPath: micom.path) {
                try copyMicomBundle(from: micom, to: MicomCompanion.bundleDirectory(stage))
            }
        }
        let bundledSeed = bundle?.appendingPathComponent("OTP.bin").path
        if let seed = seed ?? bundledSeed.flatMap({ fm.fileExists(atPath: $0) ? $0 : nil }) {
            let path = try existing(seed)
            try sizedFile(path, size: 64 * 1024)
            try MachineImage.writeOTP(to: stage.appendingPathComponent("OTP.bin"), seed: path)
        }
        return try publishImage(id, stage: stage, source: reference ? source : nil, qemu: tool)
    }

    func buildImage(_ id: String, update: String, keys: String?, diskSize: FirmwareBuild.DiskSize,
                    enableOPTEE: Bool, sestBackup: String?, skipMaps: Bool, credentials: Data) throws -> ImageRecord {
        let stage = try stageImage(id)
        defer { try? fm.removeItem(at: stage) }
        let qemu = try HostTools.executable("qemu-img")
        let bundle = stage.appendingPathComponent("bundle")
        let chain = try keys.map { try FirmwareBuild.BootChain.existingKeyset(existing($0, directory: true)) } ?? .zeroKey
        try FirmwareBuild.run(package: existing(update, directory: true), output: bundle, credentials: credentials,
                              diskSize: diskSize, enableOPTEE: enableOPTEE,
                              sestBackup: sestBackup.map { try existing($0) }, qemu: qemu,
                              ext4: Ext4Formatter(HostTools.executable("mke2fs")), bootChain: chain,
                              skipNavigationMaps: skipMaps) {
            FileHandle.standardError.write(Data(($0 + "\n").utf8))
        }
        for name in try fm.contentsOfDirectory(atPath: bundle.path) {
            try fm.moveItem(at: bundle.appendingPathComponent(name),
                            to: stage.appendingPathComponent(name == "emmc.qcow2" ? "emmc" : name))
        }
        try fm.removeItem(at: bundle)
        return try publishImage(id, stage: stage, source: nil, qemu: qemu)
    }

    func removeImage(_ id: String) throws {
        let registry = try lock(url("locks", "registry"))
        defer { try? registry.close() }
        _ = try image(id)
        for vmID in try ids("vms") where try vm(vmID).image == id {
            throw Failure("Image \(id) is in use by VM \(vmID).")
        }
        try fm.removeItem(at: url("images", id))
    }

    func createVM(_ id: String, image imageID: String, config: String) throws -> VMRecord {
        try createVM(id, image: imageID, config: VMConfig.load(config))
    }

    func createVM(_ id: String, image imageID: String, config: VMConfig,
                  name: String? = nil, overlay: String? = nil) throws -> VMRecord {
        try checkID(id)
        let registry = try lock(url("locks", "registry"))
        defer { try? registry.close() }
        return try locked(id) {
            let image = try image(imageID)
            let vm = VMRecord(id: id, image: imageID, created: timestamp(), config: config, name: name, overlay: overlay)
            guard !fm.fileExists(atPath: url("vms", id).path) else { throw Failure("VM \(id) already exists.") }
            try validateMicom(vm)
            if overlay != nil { _ = try validatedOverlay(vm, base: imagePath(image)) }
            let stage = url("vms", ".create-" + UUID().uuidString)
            try directory(stage)
            defer { try? fm.removeItem(at: stage) }
            try directory(stage.appendingPathComponent("runs"))
            try setOTP(vm, image: image, destination: stage.appendingPathComponent("OTP.bin"))
            try writeJSON(vm, to: stage.appendingPathComponent("vm.json"))
            try fm.moveItem(at: stage, to: url("vms", id))
            return vm
        }
    }

    func overlay(_ vm: VMRecord) -> URL {
        let path = vm.overlay.map { URL(fileURLWithPath: $0) } ?? url("vms", vm.id, "emmc.qcow2")
        return path.standardizedFileURL.resolvingSymlinksInPath()
    }

    func validatedOverlay(_ vm: VMRecord, base: URL) throws -> URL {
        let path = overlay(vm)
        guard path != base.resolvingSymlinksInPath(), !path.path.hasPrefix(url("images").path + "/") else {
            throw Failure("Choose a writable overlay separate from registered base images.")
        }
        _ = try existing(path.deletingLastPathComponent().path, directory: true)
        return path
    }

    func consoleLease(_ id: String) throws -> FileHandle {
        try checkID(id)
        do { return try lock(url("locks", "console-" + id), nonblocking: true) }
        catch is LeaseBusy { throw Failure("A console exchange is already in progress.") }
    }

    func diskLease(_ path: URL) throws -> FileHandle {
        let key = digest(Data(path.path.utf8))
        do { return try lock(url("locks", "disk-" + key), nonblocking: true) }
        catch is LeaseBusy { throw Failure("Another VM owns this writable eMMC overlay.") }
    }

    func removeVM(_ id: String, retainFiles: Bool, expected: String? = nil) throws {
        let registry = try lock(url("locks", "registry"))
        defer { try? registry.close() }
        try stopped(id) { _ in
            try validateRun(latest(id), expected: expected)
            if retainFiles {
                try directory(url("removed-vms"), parents: true)
                try fm.moveItem(at: url("vms", id), to: url("removed-vms", id + "-" + UUID().uuidString))
            } else {
                try fm.removeItem(at: url("vms", id))
            }
        }
    }

    func forkVM(_ id: String, name: String, expected: String? = nil) throws -> VMRecord {
        let registry = try lock(url("locks", "registry"))
        defer { try? registry.close() }
        return try stopped(id) { source in
            try validateRun(latest(id), expected: expected)
            let sourceOverlay = overlay(source)
            let disk = try diskLease(sourceOverlay)
            defer { try? disk.close() }
            let child = VMRecord(id: UUID().uuidString, image: source.image, created: timestamp(),
                                 config: source.config, name: name)
            let stage = url("vms", ".fork-" + UUID().uuidString)
            try directory(stage)
            defer { try? fm.removeItem(at: stage) }
            try directory(stage.appendingPathComponent("runs"))
            try fm.copyItem(at: url("vms", id, "OTP.bin"), to: stage.appendingPathComponent("OTP.bin"))
            let metadata = url("vms", id, "snapshots.json")
            if fm.fileExists(atPath: metadata.path),
               var snapshots: [String: SaveStateMetadata] = try readJSON(metadata, as: Optional<[String: SaveStateMetadata]>.self) {
                for tag in Array(snapshots.keys) where snapshots[tag]?.overlayPath == sourceOverlay.path {
                    snapshots[tag]?.overlayPath = overlay(child).path
                }
                try writeJSON(snapshots, to: stage.appendingPathComponent("snapshots.json"))
            }
            if fm.fileExists(atPath: sourceOverlay.path) {
                let image = try image(source.image)
                let qemu = try HostTools.executable("qemu-img")
                try MachineImage.prepareOverlay(sourceOverlay, backing: imagePath(image), using: qemu)
                let destination = stage.appendingPathComponent("emmc.qcow2")
                _ = try MachineImage.run(HostTools.executable("cp"), [
                    "--sparse=always", "--reflink=auto", "--", sourceOverlay.path, destination.path,
                ])
                // The copied header can contain a path relative to an external
                // directory. Rewrite just the backing reference to the same image.
                _ = try MachineImage.run(qemu, [
                    "rebase", "-u", "-F", image.format, "-b", imagePath(image).path, destination.path,
                ])
            }
            try writeJSON(child, to: stage.appendingPathComponent("vm.json"))
            try fm.moveItem(at: stage, to: url("vms", child.id))
            return child
        }
    }

    func setOTP(_ vm: VMRecord, image: ImageRecord, destination: URL) throws {
        let seed = vm.config.otp_seed.map { URL(fileURLWithPath: $0) }
            ?? (image.otp_seed ? url("images", image.id, "OTP.bin") : nil)
        try MachineImage.writeOTP(to: destination, seed: seed)
    }
}
