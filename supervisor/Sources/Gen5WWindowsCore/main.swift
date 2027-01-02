import Foundation
import Gen5WControl
import Gen5WCore
import WinSDK

private struct Request: Decodable {
    enum Operation: String, Decodable {
        case inspectSource, buildImage, inspectImage, prepareStorage, qemuArguments, adbEndpoint
    }

    let operation: Operation
    let runtimeDirectory: String?
    let package: String?
    let output: String?
    let credentials: String?
    let diskSize: Int?
    let includeMaps: Bool?
    let sestBackup: String?
    let image: String?
    let vmDirectory: String?
    let otpSeed: String?
    let rom: String?
    let overlay: String?
    let otp: String?
    let logs: String?
    let audio: Bool?
    let ev6: Bool?
    let gps: GPSConfiguration?
    let adb: Bool?
    let filename: String?
}

private let fm = FileManager.default

private func path(_ value: String?, _ field: String) throws -> URL {
    guard let value, !value.isEmpty, !value.utf8.contains(0) else {
        throw Failure("Supply a valid \(field) path.")
    }
    return URL(fileURLWithPath: value).standardizedFileURL
}

private func requireFile(_ url: URL, size: Int? = nil) throws {
    // URLResourceValues.fileSize overflows for multi-GiB raw images on Windows.
    let attributes = try fm.attributesOfItem(atPath: url.path)
    guard attributes[.type] as? FileAttributeType == .typeRegular,
          let bytes = attributes[.size] as? NSNumber,
          size.map({ bytes.uint64Value == UInt64($0) }) ?? (bytes.uint64Value > 0) else {
        throw Failure("Expected \(size.map { "a \($0)-byte" } ?? "a nonempty") regular file at \(url.path).")
    }
}

private func exists(_ url: URL) -> Bool {
    fm.fileExists(atPath: url.path) || (try? fm.destinationOfSymbolicLink(atPath: url.path)) != nil
}

private func staging(in directory: URL, prefix: String, _ body: (URL) throws -> [String: Any]) throws -> [String: Any] {
    let stage = directory.appendingPathComponent(prefix + UUID().uuidString, isDirectory: true)
    try fm.createDirectory(at: stage, withIntermediateDirectories: false)
    defer { try? fm.removeItem(at: stage) }
    return try body(stage)
}

private func publishNew(_ source: URL, to destination: URL) throws {
    do {
        let handle = try FileHandle(forUpdating: source)
        defer { try? handle.close() }
        try handle.synchronize()
    }
    try HostTools.publish(source, to: destination)
}

private func credentials(_ request: Request) throws -> Data {
    guard let text = request.credentials?.trimmingCharacters(in: .whitespacesAndNewlines),
          text.range(of: #"\A[0-9a-fA-F]{32}:[0-9a-fA-F]{32}\z"#, options: .regularExpression) != nil else {
        throw Failure("Enter the key and IV as 32 hexadecimal characters each, separated by a colon.")
    }
    return Data(text.utf8)
}

private func requireImageFile(_ image: URL) throws {
    try requireFile(image)
    let source = try FileHandle(forReadingFrom: image)
    defer { try? source.close() }
    if let signature = try source.read(upToCount: 4),
       [Data([0x50, 0x4b, 3, 4]), Data([0x50, 0x4b, 5, 6]), Data([0x50, 0x4b, 7, 8])].contains(signature) {
        throw Failure("An update ZIP is not a combined eMMC image.")
    }
}

private func inspectImage(_ image: URL, qemu: URL) throws -> MachineImageInfo {
    try requireImageFile(image)
    let info = try MachineImage.inspect(qemu, image)
    try info.validateStandalone()
    return info
}

private func prepareStorage(_ directory: URL, base: URL, seed: URL?, qemu: URL) throws -> [String: Any] {
    // Tk must hold the VM lock and check its base.json identity before calling.
    let overlay = directory.appendingPathComponent("emmc.qcow2")
    let otp = directory.appendingPathComponent("otp.bin")
    let hasOverlay = exists(overlay), hasOTP = exists(otp)
    let result = ["overlay": overlay.path, "otp": otp.path]
    try requireImageFile(base)
    if hasOTP { try requireFile(otp, size: 65_536) }
    if hasOverlay {
        guard hasOTP else { throw Failure("Existing VM is missing its OTP state; it will not be reset.") }
        try requireFile(overlay)
        try MachineImage.prepareOverlay(overlay, backing: base, using: qemu)
        return result
    }
    func baseState() throws -> [NSObject?] {
        let attributes = try fm.attributesOfItem(atPath: base.path)
        return [FileAttributeKey.size, .modificationDate, .systemNumber, .systemFileNumber]
            .map { attributes[$0] as? NSObject }
    }
    let initial = try baseState()
    if !hasOTP, let seed { try requireFile(seed, size: 65_536) }
    return try staging(in: directory, prefix: ".gen5w-prepare-") { stage in
        let newOverlay = stage.appendingPathComponent("emmc.qcow2")
        let newOTP = stage.appendingPathComponent("otp.bin")
        if !hasOTP { try MachineImage.writeOTP(to: newOTP, seed: seed, replace: false) }
        try MachineImage.prepareOverlay(newOverlay, backing: base, using: qemu)
        guard try baseState() == initial else {
            throw Failure("The base image changed while preparing the VM. Nothing was launched.")
        }
        if !hasOTP { try publishNew(newOTP, to: otp) }
        do {
            try publishNew(newOverlay, to: overlay)
        } catch {
            if !hasOTP { try fm.removeItem(at: otp) }
            throw error
        }
        return result
    }
}

private func perform(_ request: Request, progress: (String) -> Void) throws -> [String: Any] {
    func runtime() throws -> URL { try path(request.runtimeDirectory, "runtimeDirectory") }
    func qemuImg() throws -> URL { try runtime().appendingPathComponent("qemu-img.exe") }
    func base() throws -> URL { try path(request.image, "image").resolvingSymlinksInPath() }

    switch request.operation {
    case .inspectSource:
        let enabled = try FirmwareBuild.inspectSource(package: path(request.package, "package"), credentials: credentials(request))
        return ["opteeEnabled": enabled]
    case .buildImage:
        let output = try path(request.output, "output")
        guard output.pathExtension.lowercased() == "qcow2", !exists(output) else {
            throw Failure("Choose a new .qcow2 filename in an existing destination folder.")
        }
        guard let size = FirmwareBuild.DiskSize(rawValue: request.diskSize ?? 128) else {
            throw Failure("Disk size must be 64 or 128 GB.")
        }
        let input = try credentials(request)
        let package = try path(request.package, "package")
        let sest = try request.sestBackup.map { try path($0, "sestBackup").resolvingSymlinksInPath() }
        let qemu = try qemuImg()
        let ext4 = try runtime().appendingPathComponent("ext4", isDirectory: true)
        let formatter = ext4.appendingPathComponent("bin/mke2fs.exe")
        let config = ext4.appendingPathComponent("etc/mke2fs.conf")
        try requireFile(qemu.resolvingSymlinksInPath())
        try requireFile(formatter.resolvingSymlinksInPath())
        try requireFile(config.resolvingSymlinksInPath())
        return try staging(in: output.deletingLastPathComponent(), prefix: ".gen5w-windows-build-") { stage in
            let bundle = stage.appendingPathComponent("bundle", isDirectory: true)
            // The shared builder owns verification and preserves the source boot chain, including OP-TEE.
            try FirmwareBuild.run(package: package, output: bundle, credentials: input, diskSize: size,
                                  sestBackup: sest, qemu: qemu, ext4: Ext4Formatter(formatter, configuration: config),
                                  skipNavigationMaps: !(request.includeMaps ?? false), progress: progress)
            let disk = bundle.appendingPathComponent("emmc.qcow2")
            let info = try inspectImage(disk, qemu: qemu)
            guard info.format == "qcow2" else { throw Failure("The completed image is not standalone qcow2.") }
            try publishNew(disk, to: output)
            return ["output": output.path]
        }
    case .inspectImage:
        let info = try inspectImage(base(), qemu: qemuImg())
        return ["format": info.format, "virtualSize": info.virtualSize]
    case .prepareStorage:
        let seed = try request.otpSeed.map { try path($0, "otpSeed").resolvingSymlinksInPath() }
        return try prepareStorage(path(request.vmDirectory, "vmDirectory"), base: base(), seed: seed, qemu: qemuImg())
    case .qemuArguments:
        let runtime = try runtime()
        let executable = runtime.appendingPathComponent("qemu-system-aarch64.exe")
        let rom = try request.rom.map { try path($0, "rom") } ?? runtime.appendingPathComponent("bootrom_r5.bin")
        let gps = request.gps ?? GPSConfiguration()
        guard !gps.enabled || gps.isValid else { throw Failure("GPS values are outside the supported range.") }
        try requireFile(executable.resolvingSymlinksInPath())
        try requireFile(rom.resolvingSymlinksInPath())
        let args = QEMUMachine.windowsArguments(rom: rom, otp: try path(request.otp, "otp"),
                                                overlay: try path(request.overlay, "overlay"), logs: try path(request.logs, "logs"),
                                                audio: request.audio ?? false, ev6: request.ev6 ?? false,
                                                gps: gps, adb: request.adb ?? false)
        return ["argv": [executable.path] + args]
    case .adbEndpoint:
        guard let filename = request.filename, let socket = USBADBSocket(filename: filename) else {
            throw Failure("Invalid local USB ADB listener.")
        }
        return ["address": socket.address, "port": socket.port, "connected": socket.connected]
    }
}

private func emit(_ event: [String: Any]) throws {
    var line = try JSONSerialization.data(withJSONObject: event)
    line.append(0x0a)
    try FileHandle.standardOutput.write(contentsOf: line)
}

private func main() -> UInt32 {
    var secrets = [String]()
    func redact(_ text: String) -> String {
        secrets.reduce(text) { $0.replacingOccurrences(of: $1, with: "[redacted]", options: .caseInsensitive) }
    }
    do {
        // One UTF-8 JSON object per invocation; the caller closes stdin after writing it.
        var input = Data()
        while let chunk = try FileHandle.standardInput.read(upToCount: 64 * 1024), !chunk.isEmpty {
            guard input.count + chunk.count <= 1024 * 1024 else { throw Failure("JSON request exceeds 1 MiB.") }
            input.append(chunk)
        }
        guard !input.contains(0), String(data: input, encoding: .utf8) != nil else {
            throw Failure("Request must be UTF-8 JSON.")
        }
        let request = try JSONDecoder().decode(Request.self, from: input)
        if let text = request.credentials {
            secrets = text.split(separator: ":").map { String($0).trimmingCharacters(in: .whitespacesAndNewlines) }
                .filter { !$0.isEmpty }
        }
        let result = try perform(request) { message in
            try? emit(["type": "progress", "message": redact(message)])
        }
        try emit(["type": "result", "result": result])
        return 0
    } catch {
        let message = error is DecodingError ? "Invalid JSON request or unsupported operation." : String(describing: error)
        try? emit(["type": "error", "message": redact(message)])
        return 1
    }
}

ExitProcess(main())
