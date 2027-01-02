import Foundation
import Gen5WControl

public struct USBADBSocket: Sendable {
    public let port: UInt16
    public let connected: Bool

    public init?(filename: String) {
        let disconnected = filename.hasPrefix("disconnected:")
        let socket = disconnected ? filename.dropFirst("disconnected:".count) : filename[...]
        let endpoint = socket.hasPrefix("tcp:") ? socket.dropFirst("tcp:".count) : socket
        let address = endpoint.prefix { $0 != "," }
        let fields = address.split(separator: ":", omittingEmptySubsequences: false)
        guard fields.count == 2, fields[0] == "127.0.0.1" || fields[0] == "localhost",
              fields[1].utf8.allSatisfy({ (48...57).contains($0) }),
              let port = UInt16(fields[1]), port != 0 else { return nil }
        self.port = port
        connected = !disconnected
    }

    public var address: String { "127.0.0.1:\(port)" }
}

public enum USBDeviceSpeed: UInt8, Sendable, Codable, Hashable {
    case low = 0
    case full = 1
    case high = 2
    case `super` = 3
    case unknown = 255

    public var targetBus: String {
        switch self {
        case .high, .super: "usb-bus.4"
        case .low, .full, .unknown: "usb-bus.3"
        }
    }

    public var label: String {
        switch self {
        case .low: "Low Speed"
        case .full: "Full Speed"
        case .high: "High Speed"
        case .super: "SuperSpeed"
        case .unknown: "Unknown Speed"
        }
    }
}

public enum GuestControl {
    public static let mediaNode = "gen5w-flash-media"
    public static let usbID = "gen5w-flash"
    public static let passthroughChardev = "gen5w-usb-passthrough-ch"
    public static let passthroughID = "gen5w-usb-passthrough"
    /// Indexed IDs for boot-time and additional hotplug attachments.
    public static let passthroughChardevPrefix = "gen5w-usb-pt-"
    public static let passthroughIDPrefix = "gen5w-usb-pt-"

    public static func indexedChardevID(_ index: Int) -> String { "\(passthroughChardevPrefix)\(index)-ch" }
    public static func indexedDeviceID(_ index: Int) -> String { "\(passthroughIDPrefix)\(index)" }

    public static func setWake(_ enabled: Bool, state: URL) throws {
        // The MICOM SPI switch word uses bit 10 for wake and bit 6 for reverse.
        try JSONEncoder().encode(["switches": enabled ? 0x01fc_1c00 : 0x01fc_1800]).write(to: state, options: .atomic)
    }

    public static func validateSnapshotName(_ tag: String) throws {
        guard (1...255).contains(tag.utf8.count), !tag.utf8.contains(0) else {
            throw Failure("Snapshot name must be 1–255 UTF-8 bytes.")
        }
    }

    #if !os(Windows)
    private static let folderDriver = "gen5w-folder"
    private static let folderTimeout: TimeInterval = 600

    public static func status(_ qmp: QMPClient) throws -> String {
        guard let result = try qmp.command("query-status") as? [String: Any],
              let state = result["status"] as? String else { throw Failure("Invalid QEMU run status.") }
        return state
    }

    public static func registers(_ qmp: QMPClient) throws -> String {
        guard let text = try qmp.command("human-monitor-command", arguments: ["command-line": "info registers -a"]) as? String,
              !text.isEmpty else { throw Failure("QEMU returned no CPU registers.") }
        return text
    }

    public static func adb(_ qmp: QMPClient) throws -> USBADBSocket? {
        guard let devices = try qmp.command("query-chardev") as? [[String: Any]] else {
            throw Failure("Invalid QEMU character device response.")
        }
        guard let filename = devices.first(where: { $0["label"] as? String == "gen5w-adb" })?["filename"] as? String else {
            return nil
        }
        guard let socket = USBADBSocket(filename: filename) else { throw Failure("Invalid local USB ADB listener.") }
        return socket
    }

    public static func touch(_ qmp: QMPClient, x: Double, y: Double, down: Bool, timeout: TimeInterval? = nil) throws {
        guard (0...1).contains(x), (0...1).contains(y) else { throw Failure("Touch coordinates must be between 0 and 1.") }
        let events: [[String: Any]] = [
            ["type": "abs", "data": ["axis": "x", "value": Int((x * 32767).rounded())]],
            ["type": "abs", "data": ["axis": "y", "value": Int((y * 32767).rounded())]],
            ["type": "btn", "data": ["button": "left", "down": down]],
        ]
        _ = try qmp.command("input-send-event", arguments: ["events": events], timeout: timeout)
    }

    public static func blockNodes(_ qmp: QMPClient) throws -> [[String: Any]] {
        guard let nodes = try qmp.command("query-named-block-nodes") as? [[String: Any]] else {
            throw Failure("Invalid QEMU block node response.")
        }
        return nodes
    }

    public static func snapshot(_ qmp: QMPClient, tag: String, restore: Bool,
                                cancelled: () -> Bool = { false }) throws {
        try validateSnapshotName(tag)
        if try hasUSBAttached(qmp) {
            throw Failure("Eject the USB device before using checkpoints.")
        }
        if try adb(qmp)?.connected == true {
            throw Failure("Disconnect USB ADB before saving or restoring a checkpoint.")
        }
        let jobID = "gen5w-" + UUID().uuidString
        let node = QEMUMachine.emmc
        _ = try qmp.command(restore ? "snapshot-load" : "snapshot-save", arguments: [
            "job-id": jobID, "tag": tag, "vmstate": node, "devices": [node]
        ])
        while true {
            guard let jobs = try qmp.command("query-jobs") as? [[String: Any]],
                  let job = jobs.first(where: { $0["id"] as? String == jobID }) else {
                throw Failure("QEMU lost the save-state job.")
            }
            if job["status"] as? String == "concluded" {
                _ = try qmp.command("job-dismiss", arguments: ["id": jobID])
                if let error = job["error"] as? String { throw Failure(error) }
                return
            }
            if cancelled() {
                _ = try? qmp.command("job-cancel", arguments: ["id": jobID], timeout: 2)
                throw Failure("Checkpoint operation was cancelled.")
            }
            Thread.sleep(forTimeInterval: 0.1)
        }
    }

    private static func peripheralIDs(_ qmp: QMPClient) throws -> Set<String> {
        guard let entries = try qmp.command("qom-list", arguments: ["path": "/machine/peripheral"]) as? [[String: Any]] else {
            throw Failure("Invalid QEMU peripheral list response.")
        }
        return Set(entries.compactMap { $0["name"] as? String })
    }

    private static func chardevLabels(_ qmp: QMPClient) throws -> Set<String> {
        guard let devices = try qmp.command("query-chardev") as? [[String: Any]] else {
            throw Failure("Invalid QEMU character device response.")
        }
        return Set(devices.compactMap { $0["label"] as? String })
    }

    public static func hasUSBAttached(_ qmp: QMPClient) throws -> Bool {
        if try blockNodes(qmp).contains(where: { $0["node-name"] as? String == mediaNode }) {
            return true
        }
        if try peripheralIDs(qmp).contains(passthroughID) {
            return true
        }
        if try chardevLabels(qmp).contains(passthroughChardev) {
            return true
        }
        return false
    }

    public static func attachUSB(_ qmp: QMPClient, path: URL, folder: Bool) throws {
        if try hasStorageAttached(qmp) {
            throw Failure("Eject the currently attached USB storage before attaching another.")
        }
        var block: [String: Any] = ["node-name": mediaNode, "read-only": !folder]
        if folder {
            block["driver"] = folderDriver
            block["dir"] = path.path
        } else {
            block["driver"] = "raw"
            block["file"] = ["driver": "file", "filename": path.path, "read-only": true]
        }
        _ = try qmp.command("blockdev-add", arguments: block, timeout: folder ? folderTimeout : nil)
        do {
            _ = try qmp.command("device_add", arguments: ["driver": "usb-storage", "id": usbID,
                "bus": "usb-bus.4", "port": "1", "drive": mediaNode, "removable": true])
        } catch {
            _ = try? qmp.command("blockdev-del", arguments: ["node-name": mediaNode])
            throw error
        }
    }

    public static func attachPassthroughUSB(_ qmp: QMPClient, socketPath: String, speed: USBDeviceSpeed) throws {
        try attachPassthroughUSB(qmp, socketPath: socketPath, speed: speed,
                                 chardevID: passthroughChardev, deviceID: passthroughID, port: "1")
    }

    public static func attachPassthroughUSB(_ qmp: QMPClient, socketPath: String, speed: USBDeviceSpeed,
                                            chardevID: String, deviceID: String, port: String) throws {
        if try hasPassthroughAttached(qmp, chardevID: chardevID, deviceID: deviceID) {
            throw Failure("That USB device slot is already in use.")
        }
        _ = try qmp.command("chardev-add", arguments: [
            "id": chardevID,
            "backend": [
                "type": "socket",
                "data": [
                    "addr": ["type": "unix", "data": ["path": socketPath]],
                    "server": false,
                ],
            ],
        ])
        do {
            _ = try qmp.command("device_add", arguments: [
                "driver": "usb-redir",
                "id": deviceID,
                "bus": speed.targetBus,
                "port": port,
                "chardev": chardevID,
            ])
        } catch {
            _ = try? qmp.command("chardev-remove", arguments: ["id": chardevID])
            throw error
        }
    }

    private static func hasPassthroughAttached(_ qmp: QMPClient, chardevID: String, deviceID: String) throws -> Bool {
        if try peripheralIDs(qmp).contains(deviceID) { return true }
        return try chardevLabels(qmp).contains(chardevID)
    }

    public static func ejectUSB(_ qmp: QMPClient) throws {
        try ejectStorage(qmp)
        for (chardevID, deviceID) in try passthroughAttachments(qmp) {
            try ejectPassthrough(qmp, chardevID: chardevID, deviceID: deviceID)
        }
        if try chardevLabels(qmp).contains(passthroughChardev) {
            _ = try qmp.command("chardev-remove", arguments: ["id": passthroughChardev])
        }
    }

    public static func hasStorageAttached(_ qmp: QMPClient) throws -> Bool {
        try blockNodes(qmp).contains(where: { $0["node-name"] as? String == mediaNode })
    }

    public static func ejectStorage(_ qmp: QMPClient) throws {
        guard let node = try blockNodes(qmp).first(where: { $0["node-name"] as? String == mediaNode }) else {
            return
        }
        let writableFolder = node["drv"] as? String == folderDriver
        let arguments = ["node-name": mediaNode]
        if writableFolder {
            // Keep the device connected if the guest's current checkpoint cannot be published.
            _ = try qmp.command("gen5w-folder-flush", arguments: arguments, timeout: folderTimeout)
        }
        guard let devices = try qmp.command("query-block") as? [[String: Any]] else {
            throw Failure("Invalid QEMU block device response.")
        }
        if devices.contains(where: { ($0["qdev"] as? String)?.split(separator: "/").contains(Substring(usbID)) == true }) {
            _ = try qmp.command("device_del", arguments: ["id": usbID])
            try qmp.waitForEvent("DEVICE_DELETED") {
                $0["device"] as? String == usbID || ($0["path"] as? String)?.hasSuffix("/" + usbID) == true
            }
        }
        _ = try qmp.command("blockdev-del", arguments: arguments, timeout: writableFolder ? folderTimeout : nil)
    }

    /// All launch-time and hotplug passthrough attachments, legacy fixed IDs included.
    public static func passthroughAttachments(_ qmp: QMPClient) throws -> [(chardevID: String, deviceID: String)] {
        let peripherals = try peripheralIDs(qmp)
        let chardevs = try chardevLabels(qmp)
        var ids = Set<String>()
        for name in peripherals where name.hasPrefix(passthroughIDPrefix) || name == passthroughID {
            ids.insert(name)
        }
        var out: [(String, String)] = []
        for deviceID in ids {
            let chardevID: String
            if deviceID == passthroughID {
                chardevID = passthroughChardev
            } else {
                chardevID = "\(passthroughChardevPrefix)\(deviceID.dropFirst(passthroughIDPrefix.count))-ch"
            }
            guard peripherals.contains(deviceID) || chardevs.contains(chardevID) else { continue }
            out.append((chardevID, deviceID))
        }
        for label in chardevs where label.hasPrefix(passthroughChardevPrefix) || label == passthroughChardev {
            let deviceID: String
            if label == passthroughChardev {
                deviceID = passthroughID
            } else {
                let index = label.dropFirst(passthroughChardevPrefix.count).dropLast(3)
                deviceID = "\(passthroughIDPrefix)\(index)"
            }
            if !out.contains(where: { $0.1 == deviceID }) {
                out.append((label, deviceID))
            }
        }
        return out
    }

    public static func ejectPassthrough(_ qmp: QMPClient, chardevID: String, deviceID: String) throws {
        if try peripheralIDs(qmp).contains(deviceID) {
            _ = try qmp.command("device_del", arguments: ["id": deviceID])
            try qmp.waitForEvent("DEVICE_DELETED") {
                $0["device"] as? String == deviceID || ($0["path"] as? String)?.hasSuffix("/" + deviceID) == true
            }
        }
        if try chardevLabels(qmp).contains(chardevID) {
            _ = try qmp.command("chardev-remove", arguments: ["id": chardevID])
        }
    }
    #endif
}
