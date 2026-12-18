import CUSBRedir
import Foundation
import Gen5WControl
#if os(macOS)
import IOKit
#endif

public struct HostUSBDeviceInfo: Sendable, Codable, Hashable, Identifiable {
    public let bus: UInt8
    public let address: UInt8
    public let port: UInt8
    public let speed: USBDeviceSpeed
    public let vendorID: UInt16
    public let productID: UInt16
    public let bcdDevice: UInt16
    public let deviceClass: UInt8
    public let manufacturer: String
    public let product: String
    public let serial: String

    public var id: String { "\(bus):\(address)" }
    public var vidPid: String { String(format: "%04x:%04x", vendorID, productID) }

    public var displayName: String {
        let parts = [manufacturer, product]
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        if !parts.isEmpty {
            return "\(parts.joined(separator: " ")) (\(vidPid))"
        }
        return "USB Device \(vidPid)"
    }

    public init(bus: UInt8, address: UInt8, port: UInt8, speed: USBDeviceSpeed,
                vendorID: UInt16, productID: UInt16, bcdDevice: UInt16, deviceClass: UInt8,
                manufacturer: String, product: String, serial: String) {
        self.bus = bus
        self.address = address
        self.port = port
        self.speed = speed
        self.vendorID = vendorID
        self.productID = productID
        self.bcdDevice = bcdDevice
        self.deviceClass = deviceClass
        self.manufacturer = manufacturer
        self.product = product
        self.serial = serial
    }
}

public protocol USBRedirSession: AnyObject, Sendable {
    var socketPath: String { get }
    var speed: USBDeviceSpeed { get }
    var deviceDescription: String { get }
    func stop()
}

private func cStringFromTuple<T>(_ tuple: T) -> String {
    withUnsafeBytes(of: tuple) { raw in
        let bytes = raw.bindMemory(to: UInt8.self)
        let length = bytes.firstIndex(of: 0) ?? bytes.count
        return String(decoding: bytes.prefix(length), as: UTF8.self)
    }
}

public enum USBHostDiscovery {
    public static func listDevices() throws -> [HostUSBDeviceInfo] {
        var rawList: UnsafeMutablePointer<gen5w_usb_device_info>?
        var count: Int32 = 0
        var errBuf = [CChar](repeating: 0, count: 512)
        let rc = gen5w_usb_list_devices(&rawList, &count, &errBuf, errBuf.count)
        guard rc == 0 else {
            let msg = errBuf.withUnsafeBufferPointer { buf in
                String(cString: buf.baseAddress!)
            }
            throw Failure(msg.isEmpty ? "Failed to enumerate host USB devices." : msg)
        }
        defer { gen5w_usb_free_device_list(rawList) }
        guard let rawList, count > 0 else { return [] }
        return (0..<Int(count)).map { idx in
            let item = rawList[idx]
            return HostUSBDeviceInfo(
                bus: item.bus,
                address: item.address,
                port: item.port,
                speed: USBDeviceSpeed(rawValue: item.speed) ?? .unknown,
                vendorID: item.vendor_id,
                productID: item.product_id,
                bcdDevice: item.bcd_device,
                deviceClass: item.device_class,
                manufacturer: cStringFromTuple(item.manufacturer),
                product: cStringFromTuple(item.product),
                serial: cStringFromTuple(item.serial)
            )
        }
    }

    public static func resolveDevice(_ spec: String, from devices: [HostUSBDeviceInfo]? = nil) throws -> HostUSBDeviceInfo {
        let list = try devices ?? listDevices()
        let trimmed = spec.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw Failure("Specify a USB device as BUS:ADDR (e.g. 1:5) or VID:PID (e.g. 046d:c52b).")
        }

        // Check VID:PID first when 4-hex-digit pairs are given or 0x prefix is used.
        let lower = trimmed.lowercased()
        let colonParts = lower.split(separator: ":")
        if colonParts.count == 2 {
            let left = colonParts[0]
            let right = colonParts[1]
            let isHexPair = left.hasPrefix("0x") || right.hasPrefix("0x") || left.count == 4 || right.count == 4
            if isHexPair,
               let vid = UInt16(left.hasPrefix("0x") ? String(left.dropFirst(2)) : String(left), radix: 16),
               let pid = UInt16(right.hasPrefix("0x") ? String(right.dropFirst(2)) : String(right), radix: 16) {
                let matches = list.filter { $0.vendorID == vid && $0.productID == pid }
                if matches.count == 1 { return matches[0] }
                if matches.count > 1 {
                    let choices = matches.map(\.id).joined(separator: ", ")
                    throw Failure("Multiple USB devices match \(String(format: "%04x:%04x", vid, pid)) (\(choices)). Specify BUS:ADDR instead.")
                }
                throw Failure("No USB device found with VID:PID \(String(format: "%04x:%04x", vid, pid)).")
            }
        }

        let busAddrParts = trimmed.split { $0 == ":" || $0 == "-" || $0 == "/" }
        if busAddrParts.count == 2,
           let bus = UInt8(busAddrParts[0]),
           let addr = UInt8(busAddrParts[1]) {
            guard let match = list.first(where: { $0.bus == bus && $0.address == addr }) else {
                throw Failure("No USB device found at \(bus):\(addr).")
            }
            return match
        }

        throw Failure("Invalid USB device specifier '\(trimmed)'. Use BUS:ADDR (e.g. 1:5) or VID:PID (e.g. 046d:c52b).")
    }
}

#if os(macOS)
/// A USB device as seen in the IOKit registry. Unlike `HostUSBDeviceInfo`
/// (libusb, unclaimed devices only), this includes devices a macOS driver
/// has already claimed — e.g. a mass-storage interface owned by
/// `IOUSBMassStorageInterfaceNub`. Registry matching/property reads need
/// no entitlement, so this works in ad-hoc and developer-signed builds;
/// only capturing such a device needs AccessoryAccess.
public struct IOKitUSBDeviceInfo: Sendable, Codable, Hashable, Identifiable {
    public let registryID: UInt64
    public let vendorID: UInt16
    public let productID: UInt16
    public let deviceClass: UInt8
    public let speed: USBDeviceSpeed
    public let manufacturer: String
    public let product: String
    public let serial: String
    public let locationID: UInt32
    /// `UsbExclusiveOwner` of an interface, or empty when no macOS
    /// driver owns an interface (device is available to capture).
    public let exclusiveOwner: String

    public var id: UInt64 { registryID }
    public var vidPid: String { String(format: "%04x:%04x", vendorID, productID) }
    public var claimedByMacOS: Bool { !exclusiveOwner.isEmpty }

    public var displayName: String {
        let parts = [manufacturer, product]
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        if !parts.isEmpty {
            return "\(parts.joined(separator: " ")) (\(vidPid))"
        }
        return "USB Device \(vidPid)"
    }
}

public enum IOKitUSBDiscovery {
    public static func listDevices() -> [IOKitUSBDeviceInfo] {
        let matching = IOServiceMatching("IOUSBHostDevice")
        var iterator: io_iterator_t = 0
        guard IOServiceGetMatchingServices(kIOMainPortDefault, matching, &iterator) == KERN_SUCCESS else {
            return []
        }
        defer { IOObjectRelease(iterator) }

        func number(_ service: io_service_t, _ key: String) -> NSNumber? {
            IORegistryEntryCreateCFProperty(service, key as CFString, kCFAllocatorDefault, 0)?.takeRetainedValue() as? NSNumber
        }
        func string(_ service: io_service_t, _ key: String) -> String {
            (IORegistryEntryCreateCFProperty(service, key as CFString, kCFAllocatorDefault, 0)?.takeRetainedValue() as? String) ?? ""
        }
        // First interface with a UsbExclusiveOwner names the claiming driver.
        func exclusiveOwner(of service: io_service_t) -> String {
            var childIterator: io_iterator_t = 0
            guard IORegistryEntryGetChildIterator(service, kIOServicePlane, &childIterator) == KERN_SUCCESS else {
                return ""
            }
            defer { IOObjectRelease(childIterator) }
            while case let child = IOIteratorNext(childIterator), child != 0 {
                defer { IOObjectRelease(child) }
                var className: [CChar] = Array(repeating: 0, count: 128)
                IOObjectGetClass(child, &className)
                guard String(cString: className) == "IOUSBHostInterface" else { continue }
                let owner = string(child, "UsbExclusiveOwner")
                if !owner.isEmpty { return owner }
            }
            return ""
        }

        var devices: [IOKitUSBDeviceInfo] = []
        while case let service = IOIteratorNext(iterator), service != 0 {
            defer { IOObjectRelease(service) }
            let deviceClass = UInt8(clamping: number(service, "bDeviceClass")?.intValue ?? 0)
            if deviceClass == 9 { continue } // Hubs are not passthrough candidates.
            var registryID: UInt64 = 0
            _ = IORegistryEntryGetRegistryEntryID(service, &registryID)
            let speedValue = number(service, "Device Speed")?.uint8Value ?? USBDeviceSpeed.unknown.rawValue
            devices.append(IOKitUSBDeviceInfo(
                registryID: registryID,
                vendorID: UInt16(clamping: number(service, "idVendor")?.intValue ?? 0),
                productID: UInt16(clamping: number(service, "idProduct")?.intValue ?? 0),
                deviceClass: deviceClass,
                speed: USBDeviceSpeed(rawValue: speedValue) ?? .unknown,
                manufacturer: string(service, "kUSBVendorString"),
                product: string(service, "kUSBProductString"),
                serial: string(service, "kUSBSerialNumberString"),
                locationID: number(service, "locationID")?.uint32Value ?? 0,
                exclusiveOwner: exclusiveOwner(of: service)))
        }
        return devices.sorted { $0.displayName.localizedCaseInsensitiveCompare($1.displayName) == .orderedAscending }
    }
}
#endif

public final class LibUSBRedirServer: USBRedirSession, @unchecked Sendable {
    public let socketPath: String
    public let speed: USBDeviceSpeed
    public let deviceDescription: String

    private let lock = NSLock()
    private var server: OpaquePointer?
    private let callbackBox: Unmanaged<CallbackBox>

    private final class CallbackBox {
        let onDisconnect: (@Sendable (String?) -> Void)?
        let onLog: (@Sendable (String) -> Void)?
        var notified = false

        init(onDisconnect: (@Sendable (String?) -> Void)?, onLog: (@Sendable (String) -> Void)?) {
            self.onDisconnect = onDisconnect
            self.onLog = onLog
        }
    }

    public init(socketPath: String, device: HostUSBDeviceInfo,
                onDisconnect: (@Sendable (String?) -> Void)? = nil,
                onLog: (@Sendable (String) -> Void)? = nil) throws {
        self.socketPath = socketPath
        self.speed = device.speed
        self.deviceDescription = device.displayName

        let box = CallbackBox(onDisconnect: onDisconnect, onLog: onLog)
        self.callbackBox = Unmanaged.passRetained(box)

        var errBuf = [CChar](repeating: 0, count: 512)
        let ctx = callbackBox.toOpaque()
        let srv = gen5w_usbredir_server_start(
            socketPath,
            device.bus, device.address,
            device.vendorID, device.productID,
            { rawCtx, event, rawMsg in
                guard let rawCtx else { return }
                let box = Unmanaged<CallbackBox>.fromOpaque(rawCtx).takeUnretainedValue()
                let msg = rawMsg.map { String(cString: $0) }
                switch event {
                case Int32(GEN5W_USBREDIR_EVENT_LOG):
                    if let msg { box.onLog?(msg) }
                case Int32(GEN5W_USBREDIR_EVENT_DEVICE_LOST):
                    if !box.notified {
                        box.notified = true
                        box.onDisconnect?(nil)
                    }
                case Int32(GEN5W_USBREDIR_EVENT_ERROR):
                    if !box.notified {
                        box.notified = true
                        box.onDisconnect?(msg ?? "USB redirection error")
                    }
                default:
                    break
                }
            },
            ctx,
            &errBuf, errBuf.count
        )
        guard let srv else {
            callbackBox.release()
            let msg = errBuf.withUnsafeBufferPointer { String(cString: $0.baseAddress!) }
            throw Failure(msg.isEmpty ? "Failed to start USB redirection server for \(device.displayName)." : msg)
        }
        self.server = srv
    }

    public func stop() {
        lock.lock()
        let srv = server
        server = nil
        lock.unlock()
        if let srv {
            gen5w_usbredir_server_stop(srv)
            try? FileManager.default.removeItem(atPath: socketPath)
            callbackBox.release()
        }
    }

    deinit {
        stop()
    }
}
