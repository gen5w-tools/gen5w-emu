import Foundation
import Gen5WControl
import Gen5WCore

enum DesktopPaths {
    static let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        .appendingPathComponent("Gen5W Emulator", isDirectory: true)
    static let profiles = support.appendingPathComponent("Profiles.json")
    static let appSettings = support.appendingPathComponent("AppSettings.json")
    static let logs = support.appendingPathComponent("Gen5W Logs", isDirectory: true)
    static let virtualMachineStorage = support.appendingPathComponent("Virtual Machines", isDirectory: true)

    /// QEMU and MICOM ship inside the application bundle so the supervisor and
    /// runtime are always the same build. `GEN5W_QEMU_DIR` overrides it for
    /// development against a fresh `scripts/runtime/build.py` output directory;
    /// otherwise the bundled helpers are used. The legacy Application Support
    /// `Runtime` symlink is no longer consulted.
    static var runtime: URL {
        if let override = ProcessInfo.processInfo.environment["GEN5W_QEMU_DIR"], !override.isEmpty {
            return URL(fileURLWithPath: override, isDirectory: true).standardizedFileURL
        }
        return helpers
    }

    static var helpers: URL {
        Bundle.main.bundleURL
            .appendingPathComponent("Contents/Helpers", isDirectory: true)
    }

    static var ext4: Ext4Formatter {
        Ext4Formatter(helpers.appendingPathComponent("mke2fs"),
                      configuration: Bundle.main.url(forResource: "mke2fs", withExtension: "conf"))
    }

    /// Path to the bundled QEMU data directory (keymaps) when present.
    static var runtimeShare: URL {
        runtime.deletingLastPathComponent()
            .appendingPathComponent("share/qemu", isDirectory: true)
    }
    static let vmState = support.appendingPathComponent("VM State", isDirectory: true)

    static func otp(for id: UUID, root: URL = vmState) -> URL {
        root.appendingPathComponent(id.uuidString, isDirectory: true).appendingPathComponent("OTP.bin")
    }
}

struct VMProfile: Codable, Identifiable, Equatable, Sendable {
    var id = UUID()
    var name = "New VM"
    var machineImage = ""
    var overlay = ""
    // A legacy capture seeds the profile-owned OTP once; it is never modified.
    var otp = ""
    /// Remembered host USB devices (Parallels-style). Manual attaches stay
    /// one-boot-only; entries here opt into connect-at-launch and/or
    /// auto-connect when the device is plugged in. Absent at boot means the
    /// VM boots fine without it.
    var usbDevices: [USBRememberedDevice] = []
    var apCPUs = 4
    var micom = true
    var micomDiagnosticPeer: Bool?
    var micomVariant: String?
    var micomFlash: String?
    var micomADCSample: Int?
    var micomVehicleEvents: String?
    var micomEngineType: Int?
    var micomVehicleCode: UInt8?
    var micomCountryCode: UInt8?
    var boardADC = BoardADC()
    var gps = GPSConfiguration()
    var audioPath: AudioPath = .off
    var audioInputs: AudioInputs = .both
    var audioRate = 44100
    var microphoneSource: String?
    var displayStrap = true
    var consoleGPIO = "high"
    var debugger = false
    var startPaused = false
    var pauseTZCViolation: Bool?
    // Host-side block caching: guest reads populate the writable overlay,
    // so repeated boots fault the hot set from the overlay instead of the
    // backing image. Guest-visible state is unchanged. Nil means enabled.
    var copyOnRead: Bool?

    private enum CodingKeys: String, CodingKey {
        case id, name, machineImage, overlay, otp, apCPUs, micom
        case micomDiagnosticPeer, micomVariant, micomFlash, micomADCSample, micomVehicleEvents, micomEngineType
        case displayStrap, consoleGPIO, debugger, startPaused, pauseTZCViolation
        case copyOnRead, boardADC, gps, audioPath, audioInputs, audioRate, microphoneSource, micomVehicleCode, micomCountryCode
        case usbDevices
    }

    init() {}

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        id = try values.decode(UUID.self, forKey: .id)
        name = try values.decode(String.self, forKey: .name)
        machineImage = try values.decodeIfPresent(String.self, forKey: .machineImage) ?? ""
        overlay = try values.decode(String.self, forKey: .overlay)
        otp = try values.decode(String.self, forKey: .otp)
        apCPUs = try values.decode(Int.self, forKey: .apCPUs)
        micom = try values.decode(Bool.self, forKey: .micom)
        micomDiagnosticPeer = try values.decodeIfPresent(Bool.self, forKey: .micomDiagnosticPeer)
        micomVariant = try values.decodeIfPresent(String.self, forKey: .micomVariant)
        micomFlash = try values.decodeIfPresent(String.self, forKey: .micomFlash)
        micomADCSample = try values.decodeIfPresent(Int.self, forKey: .micomADCSample)
        micomVehicleEvents = try values.decodeIfPresent(String.self, forKey: .micomVehicleEvents)
        micomEngineType = try values.decodeIfPresent(Int.self, forKey: .micomEngineType)
        micomVehicleCode = try values.decodeIfPresent(UInt8.self, forKey: .micomVehicleCode)
        micomCountryCode = try values.decodeIfPresent(UInt8.self, forKey: .micomCountryCode)
        boardADC = try values.decodeIfPresent(BoardADC.self, forKey: .boardADC) ?? BoardADC()
        gps = try values.decodeIfPresent(GPSConfiguration.self, forKey: .gps) ?? GPSConfiguration()
        audioPath = try values.decodeIfPresent(AudioPath.self, forKey: .audioPath) ?? .off
        audioInputs = try values.decodeIfPresent(AudioInputs.self, forKey: .audioInputs) ?? .both
        audioRate = try values.decodeIfPresent(Int.self, forKey: .audioRate) ?? 44100
        microphoneSource = try values.decodeIfPresent(String.self, forKey: .microphoneSource)
        displayStrap = try values.decode(Bool.self, forKey: .displayStrap)
        consoleGPIO = try values.decode(String.self, forKey: .consoleGPIO)
        debugger = try values.decode(Bool.self, forKey: .debugger)
        startPaused = try values.decode(Bool.self, forKey: .startPaused)
        pauseTZCViolation = try values.decodeIfPresent(Bool.self, forKey: .pauseTZCViolation)
        copyOnRead = try values.decodeIfPresent(Bool.self, forKey: .copyOnRead)
        usbDevices = try values.decodeIfPresent([USBRememberedDevice].self, forKey: .usbDevices) ?? []
    }

    private var machineImageBundle: URL? {
        guard !machineImage.isEmpty else { return nil }
        let disk = URL(fileURLWithPath: machineImage).standardizedFileURL.resolvingSymlinksInPath()
        return disk.deletingLastPathComponent()
    }

    var bundledMicomFlash: URL? {
        machineImageBundle.flatMap { MicomCompanion.bundledFlash(in: $0, variant: micomVariant) }
    }

    var bundledMicomVariants: [String] {
        machineImageBundle.map(MicomCompanion.bundledVariants(in:)) ?? []
    }

    func validateMicomVariant() throws {
        if micom, micomDiagnosticPeer != true, let micomVariant, bundledMicomFlash == nil {
            throw Failure("The base image does not contain MICOM variant \(micomVariant).")
        }
    }

    var selectedMicomFlash: String? {
        guard micom, micomDiagnosticPeer != true else { return nil }
        if let bundledMicomFlash { return bundledMicomFlash.path }
        guard micomVariant == nil else { return nil }
        guard let micomFlash, !micomFlash.isEmpty else { return nil }
        return micomFlash
    }

    func validateAudioAndStraps() throws {
        guard boardADC.isValid else { throw Failure("Board ADC samples must be between 0 and 4095.") }
        guard gps.isValid else {
            throw Failure("Check GPS coordinates, altitude, speed (0–1000 km/h), and course (0–359.999°).")
        }
        guard (8000...192000).contains(audioRate) else {
            throw Failure("Audio sample rate must be between 8000 and 192000 Hz.")
        }
    }

    static func file(_ path: String) throws -> URL {
        guard path.hasPrefix("/") else { throw Failure("Choose a file using an absolute path.") }
        let url = URL(fileURLWithPath: path).standardizedFileURL.resolvingSymlinksInPath()
        guard (try? url.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true,
              FileManager.default.isReadableFile(atPath: url.path) else {
            throw Failure("Cannot read file at \(path).")
        }
        return url
    }

    static func directory(_ path: String) throws -> URL {
        guard path.hasPrefix("/") else { throw Failure("Choose a folder using an absolute path.") }
        let url = URL(fileURLWithPath: path).standardizedFileURL.resolvingSymlinksInPath()
        guard (try? url.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true else {
            throw Failure("Folder unavailable at \(path).")
        }
        return url
    }


    func overlayURL() throws -> URL {
        guard overlay.hasPrefix("/") else { throw Failure("Choose a location for the writable eMMC overlay.") }
        let url = URL(fileURLWithPath: overlay).standardizedFileURL
        let parent = try Self.directory(url.deletingLastPathComponent().path)
        return parent.appendingPathComponent(url.lastPathComponent).resolvingSymlinksInPath()
    }
}

/// A host USB device remembered by a VM profile. Identity is VID/PID plus an
/// optional serial so bus/address drift across replugs does not matter.
/// Both auto flags default off: manual attaches stay one-boot-only unless the
/// user opts in here.
struct USBRememberedDevice: Codable, Identifiable, Equatable, Sendable {
    var id = UUID()
    var vendorID: UInt16
    var productID: UInt16
    var serial = ""
    var displayName = "USB Device"
    var connectAtLaunch = false
    var autoConnectOnPlug = false

    var vidPid: String { String(format: "%04x:%04x", vendorID, productID) }

    init(vendorID: UInt16, productID: UInt16, serial: String = "",
         displayName: String = "USB Device",
         connectAtLaunch: Bool = false, autoConnectOnPlug: Bool = false) {
        self.vendorID = vendorID
        self.productID = productID
        self.serial = serial
        self.displayName = displayName
        self.connectAtLaunch = connectAtLaunch
        self.autoConnectOnPlug = autoConnectOnPlug
    }
}

enum UART: Int, CaseIterable, Identifiable, Sendable {
    case ap = 0, micomDebug = 2, r5 = 5

    var id: Int { rawValue }
    var label: String {
        switch self {
        case .ap: "A53 UART0 · Boot and Android console"
        case .micomDebug: "MICOM LINFlex2 · Debug console (TX only)"
        case .r5: "R5 UART · Boot ROM and bootloader"
        }
    }
    var filename: String {
        switch self {
        case .micomDebug: "MICOM/uart2-tx.bin"
        case .ap, .r5: "uart\(rawValue).log"
        }
    }
    /// The separate-chip MICOM debug console exists only when the actual
    /// firmware companion produced its TX-only capture, not for QEMU's peer.
    var isReadOnly: Bool { self == .micomDebug }

    static func channels(firmwareMicom: Bool) -> [UART] {
        UART.allCases.filter { $0 != .micomDebug || firmwareMicom }
    }

    static func channels(files: RuntimeFiles?) -> [UART] {
        channels(firmwareMicom: files?.micomProcess != nil)
    }
}
