import Foundation

public enum AudioPath: String, Codable, CaseIterable, Sendable {
    case off, `internal`, external
}

public enum AudioInputs: String, Codable, CaseIterable, Sendable {
    case both, i2s, spdif

    var mask: Int {
        switch self {
        case .both: 3
        case .i2s: 1
        case .spdif: 2
        }
    }
}

public struct RearCameraConfiguration: Codable, Equatable, Sendable {
    public enum Source: String, Codable, CaseIterable, Sendable {
        case image, device, off
    }

    public var source: Source
    public var image: String?
    public var device: String?

    public init(source: Source = .image, image: String? = nil, device: String? = nil) {
        self.source = source
        self.image = image
        self.device = device
    }

    public var imagePath: String? {
        guard source == .image, let image, !image.isEmpty else { return nil }
        return image
    }

    public var requiresCameraOption: Bool { source != .image || imagePath != nil }
}

public struct GPSConfiguration: Codable, Equatable, Sendable {
    public var enabled = false
    public var latitude = 37.5665
    public var longitude = 126.9780
    public var altitude = 38.0
    public var speedKMH = 0.0
    public var course = 0.0

    public init() {}

    private enum CodingKeys: String, CodingKey {
        case enabled, latitude, longitude, altitude, course
        case speedKMH = "speed_kmh"
    }

    public init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        enabled = try values.decodeIfPresent(Bool.self, forKey: .enabled) ?? false
        latitude = try values.decodeIfPresent(Double.self, forKey: .latitude) ?? 37.5665
        longitude = try values.decodeIfPresent(Double.self, forKey: .longitude) ?? 126.9780
        altitude = try values.decodeIfPresent(Double.self, forKey: .altitude) ?? 38.0
        speedKMH = try values.decodeIfPresent(Double.self, forKey: .speedKMH) ?? 0.0
        course = try values.decodeIfPresent(Double.self, forKey: .course) ?? 0.0
    }

    public var isValid: Bool {
        latitude.isFinite && longitude.isFinite && altitude.isFinite &&
        speedKMH.isFinite && course.isFinite &&
        (-90...90).contains(latitude) && (-180...180).contains(longitude) &&
        (-1000...100000).contains(altitude) && (0...1000).contains(speedKMH) &&
        (0..<360).contains(course)
    }
}

public struct BoardADC: Codable, Equatable, Sendable {
    public var main: UInt16?
    public var hw: UInt16?
    public var lcd: UInt16?
    public var bt: UInt16?

    public init(main: UInt16? = nil, hw: UInt16? = nil, lcd: UInt16? = nil, bt: UInt16? = nil) {
        self.main = main
        self.hw = hw
        self.lcd = lcd
        self.bt = bt
    }

    var overrides: [(String, UInt16)] {
        [("main", main, 0xba9), ("hw", hw, 0xba7), ("lcd", lcd, 0xb05), ("bt", bt, 0x176)]
            .compactMap { name, sample, defaultSample in
                guard let sample, sample != defaultSample else { return nil }
                return (name, sample)
            }
    }

    public var isValid: Bool { overrides.allSatisfy { $0.1 <= 4095 } }
}

/// A USB redirection device to attach at QEMU launch time, backed by an
/// already-listening supervisor socket. Missing at boot means the VM boots
/// fine without it.
public struct LaunchPassthrough: Codable, Sendable {
    public let socketPath: String
    public let chardevID: String
    public let deviceID: String
    public let bus: String
    public let port: String

    public init(socketPath: String, chardevID: String, deviceID: String, bus: String, port: String) {
        self.socketPath = socketPath
        self.chardevID = chardevID
        self.deviceID = deviceID
        self.bus = bus
        self.port = port
    }
}

public struct QEMUMachine: Sendable {
    public static let name = "gen5w-tcc803x-v1"
    public static let emmc = "gen5w-emmc-state"

    public let cpus: Int
    public let fastMode: Bool
    public let consoleGPIO: String
    public let displayStrap: Bool
    public let micom: Bool
    public let firmwareMicom: Bool
    public let engineType: Int?
    public let pauseTZC: Bool
    public let copyOnRead: Bool
    public let audioPath: AudioPath
    public let audioInputs: AudioInputs
    public let audioRate: Int
    public let audioBackend: String
    public let microphoneSource: String?
    public let rearCamera: RearCameraConfiguration
    public let pulseServer: String?
    public let boardADC: BoardADC
    public let gps: GPSConfiguration
    public let micomVehicleCode: UInt8
    public let micomCountryCode: UInt8
    public let micomADCSample: Int
    public let micomVariant: String?

    public init(cpus: Int, consoleGPIO: String, displayStrap: Bool, micom: Bool, firmwareMicom: Bool,
                engineType: Int?, pauseTZC: Bool, copyOnRead: Bool,
                audioPath: AudioPath = .off, audioInputs: AudioInputs = .both,
                audioRate: Int = 44100, audioBackend: String = "none",
                microphoneSource: String? = nil, pulseServer: String? = nil,
                rearCamera: RearCameraConfiguration = RearCameraConfiguration(),
                boardADC: BoardADC = BoardADC(),
                gps: GPSConfiguration = GPSConfiguration(),
                micomVehicleCode: UInt8 = 0xbd, micomCountryCode: UInt8 = 0x06,
                micomADCSample: Int = 512, micomVariant: String? = nil, fastMode: Bool = false) {
        self.cpus = cpus
        self.fastMode = fastMode
        self.consoleGPIO = consoleGPIO
        self.displayStrap = displayStrap
        self.micom = micom
        self.firmwareMicom = firmwareMicom
        self.engineType = engineType
        self.pauseTZC = pauseTZC
        self.copyOnRead = copyOnRead
        self.audioPath = audioPath
        self.audioInputs = audioInputs
        self.audioRate = audioRate
        self.audioBackend = audioBackend
        self.microphoneSource = microphoneSource
        self.rearCamera = rearCamera
        self.pulseServer = pulseServer
        self.boardADC = boardADC
        self.gps = gps
        self.micomVehicleCode = micomVehicleCode
        self.micomCountryCode = micomCountryCode
        self.micomADCSample = micomADCSample
        self.micomVariant = micomVariant
    }

    public static func option(_ value: String) -> String { value.replacingOccurrences(of: ",", with: ",,") }

    public var checkpointConfiguration: [String: String] {
        let diagnostic = micom && !firmwareMicom
        var settings = [
            "ap_cpus": String(cpus), "console_gpio": consoleGPIO, "diagnostic_psci": "false",
            "display_strap": String(displayStrap), "micom": String(micom),
            "micom_engine_type": diagnostic ? String(engineType ?? 1) : "not-applicable",
            "micom_mode": micom ? (diagnostic ? "diagnostic-peer" : "firmware") : "disabled",
            "pause_tzc_violation": String(pauseTZC),
        ]
        if audioPath != .off || microphoneSource != nil {
            settings["audio_path"] = audioPath.rawValue
            settings["audio_rate"] = String(audioRate)
        }
        if rearCamera.source == .off { settings["rear_camera"] = "off" }
        if gps.enabled {
            settings["gps"] = "true"
            settings["gps_latitude"] = String(gps.latitude)
            settings["gps_longitude"] = String(gps.longitude)
            settings["gps_altitude"] = String(gps.altitude)
            settings["gps_speed_kmh"] = String(gps.speedKMH)
            settings["gps_course"] = String(gps.course)
        }
        for (strap, sample) in boardADC.overrides {
            settings["board_adc_\(strap)"] = String(sample)
        }
        if diagnostic && micomVehicleCode != 0xbd {
            settings["micom_vehicle_code"] = String(micomVehicleCode)
        }
        if diagnostic && micomCountryCode != 0x06 {
            settings["micom_country_code"] = String(micomCountryCode)
        }
        if micom && firmwareMicom && micomADCSample != 512 {
            settings["micom_adc_sample"] = String(micomADCSample)
        }
        if micom && firmwareMicom { settings["micom_variant"] = micomVariant }
        return settings
    }

    public func arguments(rom: URL, otp: URL, bootSize: Int = MachineImage.bootAreaSize,
                          overlay: URL, control: URL, logs: URL, micomOutput: URL,
                          vnc: String? = nil, inputQMP: String? = nil, adb: Bool,
                          debugger: Bool, paused: Bool, restore: String? = nil,
                          passthrough: [LaunchPassthrough] = []) -> [String] {
        launchArguments(rom: rom, otp: otp, bootSize: bootSize, overlay: overlay, control: control,
                        logs: logs, micomOutput: micomOutput, vnc: vnc, inputQMP: inputQMP, adb: adb,
                        debugger: debugger, paused: paused, restore: restore, passthrough: passthrough)
    }

    public static func windowsArguments(rom: URL, otp: URL, overlay: URL, logs: URL,
                                        audio: Bool = false, ev6: Bool = false,
                                        gps: GPSConfiguration = GPSConfiguration(), adb: Bool = false) -> [String] {
        let machine = Self(cpus: 4, consoleGPIO: "high", displayStrap: true, micom: true,
                           firmwareMicom: false, engineType: 1, pauseTZC: false, copyOnRead: true,
                           audioPath: audio ? .internal : .off, audioBackend: "sdl", gps: gps,
                           micomVehicleCode: ev6 ? 204 : 0xbd, micomCountryCode: ev6 ? 1 : 0x06)
        return machine.launchArguments(rom: rom, otp: otp, overlay: overlay, control: nil, logs: logs, adb: adb)
    }

    private func launchArguments(rom: URL, otp: URL, bootSize: Int = MachineImage.bootAreaSize,
                                 overlay: URL, control: URL?, logs: URL, micomOutput: URL? = nil,
                                 vnc: String? = nil, inputQMP: String? = nil, adb: Bool,
                                 debugger: Bool = false, paused: Bool = false, restore: String? = nil,
                                 passthrough: [LaunchPassthrough] = []) -> [String] {
        // The Windows launcher owns the QMP pipes, not a Unix socket.
        let windows = control == nil
        let option = Self.option
        func onOff(_ value: Bool) -> String { value ? "on" : "off" }
        var machine = [
            Self.name, "r5-rom=\(option(rom.path))", "r5-boot-size=\(bootSize)",
            "diagnostic-gpc25=\(consoleGPIO)", "display-strap=\(onOff(displayStrap))",
            "diagnostic-micom=\(onOff(micom))", "pause-tzc-violation=\(onOff(pauseTZC))",
            "r5-otp=\(option(otp.path))", "r5-otp-persistent=on"
        ]
#if os(macOS) && arch(arm64)
        if fastMode { machine.append("fast-mode=on") }
#endif
        if audioPath != .off {
            machine += [
                "audio-path=\(audioPath.rawValue)",
                "audio-inputs=\(audioInputs.mask)", "audio-audiodev=gen5w-audio",
            ]
        }
        if windows && audioPath == .off { machine.append("audio-path=off") }
        if microphoneSource != nil { machine.append("microphone-audiodev=gen5w-microphone") }
        if audioPath != .off || microphoneSource != nil { machine.append("audio-rate=\(audioRate)") }
        switch rearCamera.source {
        case .image:
            if let path = rearCamera.imagePath {
                machine.append("rear-camera-image=\(option(path))")
            }
        case .device:
            machine.append("rear-camera-device=\(option(rearCamera.device ?? ""))")
        case .off:
            machine.append("rear-camera=off")
        }
        if gps.enabled {
            machine += [
                "gps=on", "gps-latitude=\(gps.latitude)",
                "gps-longitude=\(gps.longitude)", "gps-altitude=\(gps.altitude)",
                "gps-speed-kmh=\(gps.speedKMH)", "gps-course=\(gps.course)",
            ]
        }
        for (strap, sample) in boardADC.overrides {
            machine.append("board-adc-\(strap)=\(sample)")
        }
        if adb { machine.append("usb-adb-chardev=gen5w-adb") }
        let qmp = control.map { "unix:\($0.appendingPathComponent("qmp").path),server=on,wait=off" } ?? "stdio"
        var args = [
            "-M", machine.joined(separator: ","), "-smp", String(cpus + 2), "-m", "4G",
            "-accel", windows ? "tcg,thread=multi,tb-size=512" : "tcg,thread=multi", "-nodefaults", "-nic", "none",
            "-display", windows ? "sdl,gl=off,show-cursor=on" : "none", "-monitor", "none", "-qmp", qmp,
            "-global", "emmc.gen5w-partition-writes=on",
            "-drive", "if=none,id=gen5w-enumeration,node-name=\(Self.emmc),format=qcow2"
                + (copyOnRead ? ",copy-on-read=on" : "") + ",file=\(option(overlay.path))",
        ]
        let pulseOption = pulseServer.map { ",server=\(option($0))" } ?? ""
        if audioPath != .off {
            let options = windows ? ",in.voices=0" : (audioBackend == "pa" ? pulseOption : "")
            args += ["-audiodev", "\(option(audioBackend)),id=gen5w-audio\(options)"]
        }
        if let source = microphoneSource {
            let coreAudio = audioBackend == "coreaudio"
            let driver = coreAudio ? "coreaudio" : "pa"
            let inputOption = coreAudio ? "in-device" : "in.name"
            var backend = "\(driver),id=gen5w-microphone,timer-period=2000,in.fixed-settings=off"
            if !coreAudio { backend += pulseOption }
            if !source.isEmpty { backend += ",\(inputOption)=\(option(source))" }
            args += ["-audiodev", backend]
        }
        if let inputQMP { args += ["-qmp", "unix:\(inputQMP),server=on,wait=off"] }
        if let vnc { args += ["-vnc", "unix:\(vnc)"] }
        if adb {
            args += ["-chardev", "socket,id=gen5w-adb,host=127.0.0.1,port=0,server=on,wait=off,nodelay=on"]
        }
        if firmwareMicom, let micomOutput {
            args += [
                "-chardev", "stdio,id=micom,signal=off,logfile=\(option(logs.appendingPathComponent("uart2.log").path))",
                "-chardev", "file,id=micom-gpio,path=\(option(micomOutput.appendingPathComponent("ap-request.gpio").path))",
                "-global", "gen5w-tcc803x-micom-bsp-test.gpio-chardev=micom-gpio",
            ]
        } else if micom {
            if windows { args += ["-global", "gen5w-tcc803x-micom-bsp-test.vehicle-peer=on"] }
            if let engineType {
                args += ["-global", "gen5w-tcc803x-micom-bsp-test.engine-type=\(engineType)"]
            }
            if micomVehicleCode != 0xbd {
                args += ["-global", "gen5w-tcc803x-micom-bsp-test.vehicle-code=\(micomVehicleCode)"]
            }
            if micomCountryCode != 0x06 {
                args += ["-global", "gen5w-tcc803x-micom-bsp-test.country-code=\(micomCountryCode)"]
            }
        }
        for index in 0...5 {
            if index == 0 || index == 5 {
                let uart = "uart\(index)"
                // Keep the desktop chardev IDs used by existing save states.
                let id = inputQMP == nil ? uart : (index == 0 ? "ap-console" : "r5-console")
                let logfile = option(logs.appendingPathComponent("\(uart).log").path)
                let backend: String
                if let control {
                    backend = "socket,id=\(id),path=\(control.appendingPathComponent(uart).path),server=on,wait=off,logfile=\(logfile)"
                } else {
                    backend = "file,id=\(id),path=\(logfile)"
                }
                args += ["-chardev", backend, "-serial", "chardev:\(id)"]
            } else {
                args += ["-serial", index == 2 && firmwareMicom ? "chardev:micom" : "null"]
            }
        }
        if debugger, let control { args += ["-gdb", "unix:\(control.appendingPathComponent("gdb").path),server=on,wait=off"] }
        if paused { args.append("-S") }
        if let restore { args += ["-loadvm", restore] }
        for device in passthrough {
            // QEMU connects out to the already-listening supervisor socket,
            // mirroring the post-boot chardev-add path (server=off, no wait).
            args += ["-chardev", "socket,id=\(device.chardevID),path=\(device.socketPath),server=off"]
            args += ["-device", "usb-redir,id=\(device.deviceID),bus=\(device.bus),port=\(device.port),chardev=\(device.chardevID)"]
        }
        return args
    }
}
