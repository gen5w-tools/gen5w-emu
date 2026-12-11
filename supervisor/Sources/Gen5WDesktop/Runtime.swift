import Darwin
import Foundation
import Gen5WControl
import CoreGraphics
import Gen5WCore

struct RuntimeFiles: Sendable {
    let control: URL
    let logs: URL
    var micomProcess: Process? = nil

    var streamsDisplay = false
    var usbADB = false
    // Identity of the machine that actually launched this process. App settings
    // and development PATH overrides may change while the VM remains active.
    var saveState: SaveStateMetadata?

    var display: String { control.appendingPathComponent("display").path }
    var qmp: String { control.appendingPathComponent("qmp").path }
    var inputQMP: String { control.appendingPathComponent("input-qmp").path }
    var gdb: String { control.appendingPathComponent("gdb").path }
    var usbRedir: String { control.appendingPathComponent("usb-redir").path }
    func usbRedir(index: Int) -> String { control.appendingPathComponent("usb-redir-\(index)").path }
    var console: String { consoleSocket(.ap) }

    func consoleSocket(_ channel: UART) -> String {
        control.appendingPathComponent("uart\(channel.rawValue)").path
    }
    var micomOutput: URL { logs.appendingPathComponent("MICOM", isDirectory: true) }
    var hostLog: URL { logs.appendingPathComponent("qemu.log") }

    func uart(_ channel: UART) -> URL { logs.appendingPathComponent(channel.filename) }
}

enum Core {
    static func launch(_ profile: VMProfile, runtime: URL = DesktopPaths.runtime, bootROM: String,
                       restore: String? = nil, passthrough: [LaunchPassthrough] = []) throws -> (Process, RuntimeFiles) {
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
        if profile.microphoneSource != nil && !options.contains("microphone-audiodev=") {
            throw Failure("Rebuild the QEMU runtime to enable I2S microphone input.")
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
        var files = RuntimeFiles(control: control, logs: logs)
        files.saveState = try saveStateMetadata(profile, runtime: runtime, bootROM: bootROM)
        let help = try runTool(binary, ["-help"])
        files.streamsDisplay = String(decoding: help, as: UTF8.self)
            .split(whereSeparator: \.isNewline).contains { $0.hasPrefix("-vnc ") }
        files.usbADB = supportsUSBADB
        try fm.createDirectory(at: control, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        do {
            try fm.createDirectory(at: logs, withIntermediateDirectories: true)
            let process = Process()
            process.executableURL = binary
            process.currentDirectoryURL = runtime
            process.arguments = arguments(profile, rom: rom, otp: otp,
                                          bootSize: MachineImage.bootAreaSize, overlay: overlay, files: files,
                                          restore: restore, passthrough: passthrough)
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
            try? fm.removeItem(at: control)
            throw error
        }
    }

    static func machine(_ profile: VMProfile) -> QEMUMachine {
        QEMUMachine(cpus: profile.apCPUs, consoleGPIO: profile.consoleGPIO,
                    displayStrap: profile.displayStrap, micom: profile.micom,
                    firmwareMicom: profile.selectedMicomFlash != nil,
                    engineType: profile.micomEngineType, pauseTZC: profile.pauseTZCViolation ?? false,
                    copyOnRead: profile.copyOnRead ?? true, audioPath: profile.audioPath,
                    audioInputs: profile.audioInputs, audioRate: profile.audioRate, audioBackend: "coreaudio",
                    microphoneSource: profile.microphoneSource,
                    boardADC: profile.boardADC, gps: profile.gps,
                    micomVehicleCode: profile.micomVehicleCode ?? 0xbd,
                    micomCountryCode: profile.micomCountryCode ?? 0x06, micomADCSample: profile.micomADCSample ?? 512,
                    micomVariant: profile.micomVariant)
    }

    static func arguments(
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

    static func prepareOTP(_ profile: VMProfile, root: URL = DesktopPaths.vmState) throws -> URL {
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

    static func resetOTP(_ profile: VMProfile, root: URL = DesktopPaths.vmState) throws {
        let url = DesktopPaths.otp(for: profile.id, root: root)
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        let seed = profile.otp.isEmpty ? nil : try VMProfile.file(profile.otp)
        try MachineImage.writeOTP(to: url, seed: seed)
    }

    static func runTool(_ tool: URL, _ args: [String]) throws -> Data { try MachineImage.run(tool, args) }

    static func tail(_ url: URL, limit: UInt64 = 96 * 1024) throws -> String {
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

struct USBMedium: Sendable {
    let path: String
    let folder: Bool
}

actor RuntimeControl {
    let files: RuntimeFiles
    private var inputClient: QMPClient?

    init(_ files: RuntimeFiles) { self.files = files }

    func setMicomWakeInputs(_ enabled: Bool) throws {
        guard files.micomProcess?.isRunning == true else { throw Failure("MICOM firmware is offline.") }
        let path = files.micomOutput.appendingPathComponent("vehicle-state.json")
        try GuestControl.setWake(enabled, state: path)
    }

    func status() throws -> String {
        try GuestControl.status(QMPClient(files.qmp, timeout: 2))
    }

    func powerOff() throws {
        _ = try QMPClient(files.qmp, timeout: 3).command("quit")
    }

    func registers() throws -> String {
        try GuestControl.registers(QMPClient(files.qmp, timeout: 3))
    }

    func setPaused(_ pause: Bool) throws {
        _ = try QMPClient(files.qmp, timeout: 3).command(pause ? "stop" : "cont")
    }

    func usbADB() throws -> USBADBSocket? {
        guard files.usbADB else { return nil }
        return try GuestControl.adb(QMPClient(files.qmp, timeout: 2))
    }

    func snapshot(named tag: String, restore: Bool) throws {
        try GuestControl.snapshot(QMPClient(files.qmp, timeout: 600), tag: tag, restore: restore)
    }

    func sendTouch(_ touch: GuestTouch) throws {
        // The main monitor accepts one connection at a time. Keep the touch
        // session on its own monitor so VM controls can still connect.
        do {
            let client = try inputClient ?? QMPClient(files.inputQMP, timeout: 2)
            try GuestControl.touch(client, x: touch.x, y: touch.y, down: touch.phase != .up, timeout: 2)
            inputClient = client
        } catch {
            // A failed acknowledgement leaves delivery uncertain. Reconnect
            // for the next event without replaying a possibly delivered one.
            inputClient = nil
            throw error
        }
    }

    func frame() async throws -> CGImage {
        // Feed QEMU's PPM stream directly into memory to avoid writing each frame to the SSD.
        let target = files.control.appendingPathComponent("frame-\(UUID().uuidString)")
        guard mkfifo(target.path, 0o600) == 0 else { throw Failure("Cannot create the display pipe.") }
        defer { try? FileManager.default.removeItem(at: target) }
        let reader = open(target.path, O_RDONLY | O_NONBLOCK | O_CLOEXEC)
        guard reader >= 0 else { throw Failure("Cannot open the display pipe for reading.") }
        // Keep the reader from seeing EOF before QEMU has opened its end.
        let writer = open(target.path, O_WRONLY | O_NONBLOCK | O_CLOEXEC)
        guard writer >= 0 else {
            close(reader)
            throw Failure("Cannot open the display pipe for writing.")
        }
        let stream = Task.detached { try Self.readFrame(reader) }
        do {
            let client = try QMPClient(files.qmp, timeout: 2)
            _ = try client.command("screendump", arguments: ["filename": target.path])
        } catch {
            try? FileManager.default.removeItem(at: target)
            close(writer)
            _ = await stream.result
            throw error
        }
        close(writer)
        return try Self.decodeFrame(await stream.value)
    }

    private static func readFrame(_ fd: Int32) throws -> Data {
        defer { close(fd) }
        var image = Data()
        var buffer = [UInt8](repeating: 0, count: 32 * 1024)
        let deadline = ProcessInfo.processInfo.systemUptime + 4
        while ProcessInfo.processInfo.systemUptime < deadline {
            var descriptor = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            let result = poll(&descriptor, 1, 250)
            if result < 0 && errno == EINTR { continue }
            guard result >= 0 else { break }
            // Darwin can report no poll event after the final FIFO writer closes.
            // A nonblocking read still distinguishes EOF from an idle writer.
            let count = Darwin.read(fd, &buffer, buffer.count)
            if count == 0 { return image }
            if count < 0 && [EAGAIN, EINTR].contains(errno) { continue }
            guard count > 0, image.count + count <= 32 * 1024 * 1024 else { break }
            image.append(contentsOf: buffer.prefix(count))
        }
        throw Failure("Could not read a complete QEMU display frame (\(image.count) bytes).")
    }

    static func decodeFrame(_ data: Data) throws -> CGImage {
        // QEMU writes a P6 header, split into magic, dimensions and maximum value.
        var cursor = data.startIndex
        var header: [Substring] = []
        for _ in 0..<3 {
            guard let end = data[cursor...].prefix(80).firstIndex(of: 10) else {
                throw Failure("Incomplete QEMU display frame.")
            }
            header += String(decoding: data[cursor..<end], as: UTF8.self).split(separator: " ")
            cursor = end + 1
        }
        guard header.count == 4, header[0] == "P6", header[3] == "255",
              let width = Int(header[1]), let height = Int(header[2]),
              (1...8192).contains(width), (1...8192).contains(height),
              data.count - cursor == ((width * 3 + 3) & ~3) * height,
              let provider = CGDataProvider(data: Data(data[cursor...]) as CFData),
              let image = CGImage(width: width, height: height, bitsPerComponent: 8, bitsPerPixel: 24,
                                  bytesPerRow: (width * 3 + 3) & ~3, space: CGColorSpaceCreateDeviceRGB(),
                                  bitmapInfo: [], provider: provider, decode: nil,
                                  shouldInterpolate: true, intent: .defaultIntent) else {
            throw Failure("Unsupported QEMU display frame.")
        }
        return image
    }

    func attachUSB(_ medium: USBMedium) throws {
        let url = try medium.folder ? VMProfile.directory(medium.path) : VMProfile.file(medium.path)
        let client = try QMPClient(files.qmp, timeout: 8)
        try GuestControl.ejectStorage(client)
        try GuestControl.attachUSB(client, path: url, folder: medium.folder)
    }

    func attachPassthroughUSB(socketPath: String, speed: USBDeviceSpeed) throws {
        let client = try QMPClient(files.qmp, timeout: 8)
        try GuestControl.attachPassthroughUSB(client, socketPath: socketPath, speed: speed)
    }

    func attachPassthroughUSB(socketPath: String, speed: USBDeviceSpeed,
                              chardevID: String, deviceID: String, port: String) throws {
        let client = try QMPClient(files.qmp, timeout: 8)
        try GuestControl.attachPassthroughUSB(client, socketPath: socketPath, speed: speed,
                                              chardevID: chardevID, deviceID: deviceID, port: port)
    }

    func detachUSB() throws {
        try GuestControl.ejectUSB(QMPClient(files.qmp, timeout: 5))
    }

    func detachStorage() throws {
        try GuestControl.ejectStorage(QMPClient(files.qmp, timeout: 5))
    }

    func detachPassthrough(chardevID: String, deviceID: String) throws {
        try GuestControl.ejectPassthrough(QMPClient(files.qmp, timeout: 5), chardevID: chardevID, deviceID: deviceID)
    }
}
