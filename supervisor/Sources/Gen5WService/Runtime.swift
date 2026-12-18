import Gen5WRemote
import Darwin
import Foundation
import Gen5WControl
import Gen5WCore

package struct RuntimeFiles: Codable, Sendable {
    package let control: URL
    package let logs: URL
    package var micomProcess: Process? = nil
    package var firmwareMicom = false

    private enum CodingKeys: String, CodingKey {
        case control, logs, streamsDisplay, usbADB, saveState, firmwareMicom
    }

    package init(control: URL, logs: URL) {
        self.control = control
        self.logs = logs
    }

    package var streamsDisplay = false
    package var usbADB = false
    // Identity of the machine that actually launched this process. App settings
    // and development PATH overrides may change while the VM remains active.
    package var saveState: SaveStateMetadata?

    package var display: String { control.appendingPathComponent("display").path }
    package var qmp: String { control.appendingPathComponent("qmp").path }
    package var inputQMP: String { control.appendingPathComponent("input-qmp").path }
    package var gdb: String { control.appendingPathComponent("gdb").path }
    package var usbRedir: String { control.appendingPathComponent("usb-redir").path }
    package func usbRedir(index: Int) -> String { control.appendingPathComponent("usb-redir-\(index)").path }
    package var console: String { consoleSocket(.ap) }

    package func consoleSocket(_ channel: UART) -> String {
        control.appendingPathComponent("uart\(channel.rawValue)").path
    }
    package var micomOutput: URL { logs.appendingPathComponent("MICOM", isDirectory: true) }
    var traceLog: URL { logs.appendingPathComponent("trace.log") }
    var diagnostic: DiagnosticFiles {
        DiagnosticFiles(control: control, logs: logs, hostLog: hostLog, micomOutput: micomOutput)
    }

    package var hostLog: URL { logs.appendingPathComponent("qemu.log") }

    package func uart(_ channel: UART) -> URL { logs.appendingPathComponent(channel.filename) }
}

package enum Core {
    package static func launch(_ profile: VMProfile, runtime: URL = DesktopPaths.runtime, bootROM: String,
                       restore: String? = nil, passthrough: [LaunchPassthrough] = [],
                       plannedFiles: RuntimeFiles? = nil) throws -> (Process, RuntimeFiles) {
        try profile.validateAudioAndStraps()
        let fm = FileManager.default
        let binary = runtime.appendingPathComponent("qemu-system-aarch64")
        let imageTool = runtime.appendingPathComponent("qemu-img")
        guard [binary, imageTool].allSatisfy({ fm.isExecutableFile(atPath: $0.path) }) else {
            throw Failure("QEMU is missing from \(runtime.path). Rebuild the app with supervisor/macOS/build-app.sh so the runtime is bundled, or set GEN5W_QEMU_DIR to a QEMU build directory.")
        }
        let machineHelp = try runTool(binary, ["-machine", "gen5w-tcc803x-v1,help"])
        guard String(decoding: machineHelp, as: UTF8.self).contains("r5-otp-persistent") else {
            throw Failure("The QEMU runtime lacks persistent per-VM OTP support. Rebuild it from this checkout before starting a VM.")
        }
        let options = String(decoding: machineHelp, as: UTF8.self)
        let supportsUSBADB = options.contains("usb-adb-chardev=")
        if profile.fastMode && !options.contains("fast-mode=") {
            throw Failure("Rebuild the QEMU runtime to enable Fast Mode.")
        }
        if profile.microphoneSource != nil && !options.contains("microphone-audiodev=") {
            throw Failure("Rebuild the QEMU runtime to enable I2S microphone input.")
        }
        if let camera = profile.rearCamera, camera.requiresCameraOption {
            guard options.contains("rear-camera-image=") else {
                throw Failure("Rebuild the QEMU runtime to configure the rear camera.")
            }
            if let image = camera.imagePath { _ = try VMProfile.file(image) }
        }
        guard (1...4).contains(profile.apCPUs), ["high", "low", "unmodeled"].contains(profile.consoleGPIO) else {
            throw Failure("Choose one to four A53 cores and a valid console GPIO setting.")
        }
        let micom = try MicomFirmware(profile)
        if micom != nil {
            let help = try runTool(binary, ["-device", "gen5w-tcc803x-micom-bsp-test,help"])
            guard String(decoding: help, as: UTF8.self).split(whereSeparator: \.isNewline)
                .contains(where: { $0.trimmingCharacters(in: .whitespaces).hasPrefix("gpio-chardev=") }) else {
                throw Failure("The QEMU runtime in \(runtime.path) lacks the MICOM GPIO connection. Rebuild it from this checkout before starting a firmware-backed VM.")
            }
        }
        guard (0...5).contains(profile.micomEngineType ?? 1) else {
            throw Failure("Choose a valid BSP engine type.")
        }
        let rom = try HostTools.resolveBootROM(override: bootROM, qemu: binary)
        guard try size(rom) == 128 * 1024 else {
            throw Failure(bootROM.isEmpty
                ? "The bundled R5 boot stub is missing or not 128 KiB. Rebuild the runtime from this checkout, or choose a custom R5 boot ROM in App Settings."
                : "The custom R5 boot ROM must be a readable 128 KiB image.")
        }
        guard !profile.machineImage.isEmpty else {
            throw Failure("Choose a combined eMMC machine image in VM Settings → Disks before starting this VM.")
        }
        let machine = try VMProfile.file(profile.machineImage)
        let overlay = try profile.overlayURL()
        let otp = try prepareOTP(profile)
        guard ![rom, machine, otp].contains(overlay) else {
            throw Failure("Choose an overlay path separate from the firmware, machine image and OTP.")
        }

        let available = try overlay.deletingLastPathComponent()
            .resourceValues(forKeys: [.volumeAvailableCapacityKey]).volumeAvailableCapacity
        if let available, available < 2 * 1024 * 1024 * 1024 {
            throw Failure("The overlay volume has less than 2 GiB free. Choose a volume with room for guest writes.")
        }
        try MachineImage.prepareOverlay(overlay, backing: machine, using: imageTool)
        if let restore {
            try validateLaunchRestore(named: restore, profile: profile, runtime: runtime, bootROM: bootROM)
        }
        let control = URL(fileURLWithPath: "/tmp/g5w-\(UUID().uuidString)", isDirectory: true)
        let logs = DesktopPaths.logs
            .appendingPathComponent("\(profile.id.uuidString)-\(UUID().uuidString)", isDirectory: true)
        var files = plannedFiles ?? RuntimeFiles(control: control, logs: logs)
        files.saveState = try saveStateMetadata(profile, runtime: runtime, bootROM: bootROM)
        let help = try runTool(binary, ["-help"])
        files.streamsDisplay = String(decoding: help, as: UTF8.self)
            .split(whereSeparator: \.isNewline).contains { $0.hasPrefix("-vnc ") }
        files.usbADB = supportsUSBADB
        files.firmwareMicom = micom != nil
        try fm.createDirectory(at: files.control, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        do {
            try fm.createDirectory(at: files.logs, withIntermediateDirectories: true)
            let process = Process()
            process.executableURL = binary
            process.currentDirectoryURL = runtime
            process.arguments = arguments(profile, rom: rom, otp: otp,
                                          bootSize: MachineImage.bootAreaSize, overlay: overlay, files: files,
                                          restore: restore, passthrough: passthrough) + ["-D", files.traceLog.path]
            try Data().write(to: files.hostLog, options: .withoutOverwriting)
            let host = try FileHandle(forWritingTo: files.hostLog)
            defer { try? host.close() }
            process.standardError = host
            if let micom {
                let toMicom = Pipe()
                let fromMicom = Pipe()
                let child = try micom.launch(in: files, runtime: runtime, input: toMicom, output: fromMicom)
                files.micomProcess = child
                process.standardOutput = toMicom
                process.standardInput = fromMicom
            } else {
                process.standardOutput = host
                process.standardInput = FileHandle.nullDevice
            }
            try process.run()
            return (process, files)
        } catch {
            if let child = files.micomProcess, child.isRunning { child.terminate() }
            try? fm.removeItem(at: files.control)
            throw error
        }
    }

    package static func machine(_ profile: VMProfile) -> QEMUMachine {
        QEMUMachine(cpus: profile.apCPUs, consoleGPIO: profile.consoleGPIO,
                    displayStrap: profile.displayStrap, micom: profile.micom,
                    firmwareMicom: profile.selectedMicomFlash != nil,
                    engineType: profile.micomEngineType, pauseTZC: profile.pauseTZCViolation ?? false,
                    copyOnRead: profile.copyOnRead ?? true, audioPath: profile.audioPath,
                    audioInputs: profile.audioInputs, audioRate: profile.audioRate, audioBackend: "coreaudio",
                    microphoneSource: profile.microphoneSource,
                    rearCamera: profile.rearCamera ?? RearCameraConfiguration(),
                    boardADC: profile.boardADC, gps: profile.gps,
                    micomVehicleCode: profile.micomVehicleCode ?? 0xbd,
                    micomCountryCode: profile.micomCountryCode ?? 0x06, micomADCSample: profile.micomADCSample ?? 512,
                    micomVariant: profile.micomVariant, fastMode: profile.fastMode)
    }

    package static func arguments(
        _ profile: VMProfile, rom: URL, otp: URL, bootSize: Int,
        overlay: URL, files: RuntimeFiles, restore: String? = nil,
        passthrough: [LaunchPassthrough] = []
    ) -> [String] {
        machine(profile).arguments(
            rom: rom, otp: otp, bootSize: bootSize, overlay: overlay, control: files.control, logs: files.logs,
            micomOutput: files.micomOutput, vnc: files.streamsDisplay ? files.display : nil,
            inputQMP: files.inputQMP, adb: files.usbADB, debugger: profile.debugger,
            paused: profile.debugger && profile.startPaused, restore: restore, passthrough: passthrough)
    }

    private static func size(_ url: URL) throws -> Int {
        try url.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
    }

    package static func prepareOTP(_ profile: VMProfile, root: URL = DesktopPaths.vmState) throws -> URL {
        let url = DesktopPaths.otp(for: profile.id, root: root)
        let fm = FileManager.default
        if fm.fileExists(atPath: url.path) {
            guard try size(url) == 64 * 1024 else {
                throw Failure("The profile OTP is not 64 KiB. Reset it explicitly in VM Settings → Hardware.")
            }
            return url
        }
        try fm.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        let seed = profile.otp.isEmpty ? nil : try VMProfile.file(profile.otp)
        try MachineImage.writeOTP(to: url, seed: seed, replace: false)
        return url
    }

    package static func resetOTP(_ profile: VMProfile, root: URL = DesktopPaths.vmState) throws {
        let url = DesktopPaths.otp(for: profile.id, root: root)
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        let seed = profile.otp.isEmpty ? nil : try VMProfile.file(profile.otp)
        try MachineImage.writeOTP(to: url, seed: seed)
    }

    package static func runTool(_ tool: URL, _ args: [String]) throws -> Data { try MachineImage.run(tool, args) }

    package static func tail(_ url: URL, limit: UInt64 = 96 * 1024) throws -> String {
        let file = try FileHandle(forReadingFrom: url)
        defer { try? file.close() }
        let end = try file.seekToEnd()
        if end > limit { try file.seek(toOffset: end - limit) }
        else { try file.seek(toOffset: 0) }
        let data = try file.read(upToCount: Int(limit)) ?? Data()
        return String(decoding: data, as: UTF8.self)
            .replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
    }
}

