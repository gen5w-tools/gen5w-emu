import AppKit
import CUSBRedir
import Foundation
import Gen5WControl
import Gen5WCore
import Gen5WUSBHost
import IOKit
import IOKit.usb
@preconcurrency import IOUSBHost

#if canImport(AccessoryAccess)
import AccessoryAccess
#endif

enum AccessoryAccessStatus: Equatable {
    case available
    case unavailableOS
    case unentitled
    case error(String)
}

struct AAAccessoryItem: Identifiable, Hashable {
    let registryID: UInt64
    let vendorID: UInt16
    let productID: UInt16
    let speed: USBDeviceSpeed
    let displayName: String

    var id: UInt64 { registryID }
    var vidPid: String { String(format: "%04x:%04x", vendorID, productID) }

    static func == (lhs: AAAccessoryItem, rhs: AAAccessoryItem) -> Bool {
        lhs.registryID == rhs.registryID
    }

    func hash(into hasher: inout Hasher) {
        hasher.combine(registryID)
    }
}

@MainActor
final class USBPassthroughManager: ObservableObject {
    @Published private(set) var accessoryAccessStatus: AccessoryAccessStatus = .unavailableOS
    @Published private(set) var accessories: [AAAccessoryItem] = []
    @Published private(set) var libusbDevices: [HostUSBDeviceInfo] = []
    /// Every USB device in the IOKit registry, claimed ones included.
    /// Enumeration needs no entitlement, so this is populated in ad-hoc
    /// and developer-signed builds alike.
    @Published private(set) var iokitDevices: [IOKitUSBDeviceInfo] = []
    @Published private(set) var discoveryError: String?

    /// Devices a macOS driver has claimed (e.g. mass storage) that neither
    /// the AccessoryAccess list nor the libusb list surfaces. Shown so the
    /// user can tell "claimed by macOS" apart from "not detected"; they
    /// cannot be attached until macOS releases them.
    var claimedOnlyDevices: [IOKitUSBDeviceInfo] {
        let accessoryIDs = Set(accessories.map(\.registryID))
        let accessoryVidPids = Set(accessories.map(\.vidPid))
        let libusbVidPids = Set(libusbDevices.map(\.vidPid))
        return iokitDevices.filter {
            $0.claimedByMacOS
                && !accessoryIDs.contains($0.registryID)
                && !accessoryVidPids.contains($0.vidPid)
                && !libusbVidPids.contains($0.vidPid)
        }
    }

    var onAccessoryDisconnected: ((UInt64) -> Void)?
    var onAccessoryConnected: ((UInt64) -> Void)?

    private var rawAccessories: [UInt64: AnyObject] = [:]
    private var listenerBox: AnyObject?

    init() {
        #if canImport(AccessoryAccess)
        if #available(macOS 27.0, *) {
            if AppCapabilities.accessoryAccessEntitled {
                startAccessoryAccessListener()
            } else {
                accessoryAccessStatus = .unentitled
            }
        } else {
            accessoryAccessStatus = .unavailableOS
        }
        #else
        accessoryAccessStatus = .unavailableOS
        #endif
    }

    func refreshLibUSBDevices() {
        do {
            libusbDevices = try USBHostDiscovery.listDevices()
            discoveryError = nil
        } catch {
            libusbDevices = []
            discoveryError = String(describing: error)
        }
        refreshIOKitDevices()
    }

    func refreshIOKitDevices() {
        iokitDevices = IOKitUSBDiscovery.listDevices()
    }

    func startSession(forAccessory registryID: UInt64, socketPath: String,
                      onDisconnect: @escaping @Sendable (String?) -> Void) throws -> any USBRedirSession {
        #if canImport(AccessoryAccess)
        if #available(macOS 27.0, *), let accessory = rawAccessories[registryID] as? AAUSBAccessory {
            let item = accessories.first { $0.registryID == registryID }
            return try AAUSBRedirServer(
                socketPath: socketPath,
                accessory: accessory,
                displayName: item?.displayName ?? "USB Accessory",
                onDisconnect: onDisconnect
            )
        }
        #endif
        throw Failure("USB accessory is no longer connected.")
    }

    #if canImport(AccessoryAccess)
    @available(macOS 27.0, *)
    private func startAccessoryAccessListener() {
        let listener = AccessoryListener { [weak self] accessory, connected in
            Task { @MainActor [weak self] in
                guard let self else { return }
                if connected {
                    self.addAccessory(accessory)
                } else {
                    self.removeAccessory(registryID: accessory.registryID)
                }
            }
        }
        self.listenerBox = listener
        AAUSBAccessoryManager.shared.registerListener(listener, matchingCriteria: []) { [weak self] initial, error in
            Task { @MainActor [weak self] in
                guard let self else { return }
                if let error {
                    self.accessoryAccessStatus = .error(error.localizedDescription)
                    return
                }
                self.accessoryAccessStatus = .available
                for acc in initial {
                    self.addAccessory(acc)
                }
            }
        }
    }

    @available(macOS 27.0, *)
    private func addAccessory(_ accessory: AAUSBAccessory) {
        rawAccessories[accessory.registryID] = accessory
        let item = Self.describeAccessory(accessory)
        if let idx = accessories.firstIndex(where: { $0.registryID == item.registryID }) {
            accessories[idx] = item
        } else {
            accessories.append(item)
        }
        onAccessoryConnected?(accessory.registryID)
    }

    @available(macOS 27.0, *)
    private func removeAccessory(registryID: UInt64) {
        rawAccessories.removeValue(forKey: registryID)
        accessories.removeAll { $0.registryID == registryID }
        onAccessoryDisconnected?(registryID)
    }

    @available(macOS 27.0, *)
    private static func describeAccessory(_ accessory: AAUSBAccessory) -> AAAccessoryItem {
        let data = accessory.deviceDescriptorData
        var vid: UInt16 = 0
        var pid: UInt16 = 0
        var bcdUSB: UInt16 = 0x0200
        if data.count >= MemoryLayout<IOUSBDeviceDescriptor>.size {
            data.withUnsafeBytes { raw in
                let desc = raw.load(as: IOUSBDeviceDescriptor.self)
                vid = desc.idVendor.littleEndian
                pid = desc.idProduct.littleEndian
                bcdUSB = desc.bcdUSB.littleEndian
            }
        }
        let speed: USBDeviceSpeed = bcdUSB >= 0x0200 ? .high : .full
        return AAAccessoryItem(
            registryID: accessory.registryID,
            vendorID: vid,
            productID: pid,
            speed: speed,
            displayName: String(format: "USB Accessory (%04x:%04x)", vid, pid)
        )
    }
    #endif
}

#if canImport(AccessoryAccess)
@available(macOS 27.0, *)
private final class AccessoryListener: NSObject, AAUSBAccessoryListener, @unchecked Sendable {
    private let handler: @Sendable (AAUSBAccessory, Bool) -> Void

    init(handler: @escaping @Sendable (AAUSBAccessory, Bool) -> Void) {
        self.handler = handler
    }

    func usbAccessoryDidConnect(_ usbAccessory: AAUSBAccessory) {
        handler(usbAccessory, true)
    }

    func usbAccessoryDidDisconnect(_ usbAccessory: AAUSBAccessory) {
        handler(usbAccessory, false)
    }
}

/// Session facade for the privileged `gen5w-usbhelper` process, which owns
/// the actual usbredir socket server (it captures kernel-claimed devices
/// via .deviceCapture as root). The helper exits on QEMU disconnect or
/// when this app dies (its parent-pid watchdog); we cannot signal it
/// ourselves, so `stop()` is best-effort and exit is reported via callback.
final class ProcessUSBRedirSession: USBRedirSession, @unchecked Sendable {
    let socketPath: String
    let speed: USBDeviceSpeed
    let deviceDescription: String

    private let pidFile: String
    private let onDisconnect: @Sendable (String?) -> Void
    private let lock = NSLock()
    private var stopped = false
    private var notified = false

    init(socketPath: String, speed: USBDeviceSpeed, deviceDescription: String,
         pidFile: String, onDisconnect: @escaping @Sendable (String?) -> Void) {
        self.socketPath = socketPath
        self.speed = speed
        self.deviceDescription = deviceDescription
        self.pidFile = pidFile
        self.onDisconnect = onDisconnect
        Thread.detachNewThread { [self] in watch() }
    }

    func stop() {
        lock.lock()
        stopped = true
        lock.unlock()
        // Ask the root helper to release the device: it polls for this
        // file (we cannot signal it). It also exits on QEMU disconnect.
        let releaseFile = socketPath + ".release"
        FileManager.default.createFile(atPath: releaseFile, contents: nil)
        if let pid = helperPID() {
            _ = kill(pid, SIGTERM)
        }
    }

    private func helperPID() -> Int32? {
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: pidFile)),
              let text = String(data: data, encoding: .utf8),
              let pid = Int32(text.trimmingCharacters(in: .whitespacesAndNewlines)),
              pid > 0 else { return nil }
        return pid
    }

    private func isStopped() -> Bool {
        lock.lock(); defer { lock.unlock() }
        return stopped
    }

    private func watch() {
        var pid: Int32 = 0
        while pid == 0 {
            if isStopped() { return }
            pid = helperPID() ?? 0
            if pid == 0 { Thread.sleep(forTimeInterval: 0.25) }
        }
        while !isStopped() {
            if kill(pid, 0) != 0 && errno == ESRCH { break }
            Thread.sleep(forTimeInterval: 1)
        }
        lock.lock()
        let shouldNotify = !stopped && !notified
        notified = true
        lock.unlock()
        if shouldNotify {
            onDisconnect("Privileged USB helper exited (device released).")
        }
    }
}

@available(macOS 27.0, *)
private final class AAUSBRedirServer: USBRedirSession, @unchecked Sendable {
    let socketPath: String
    let speed: USBDeviceSpeed
    let deviceDescription: String

    private let accessory: AAUSBAccessory
    private let inner: IOUSBHostRedirServer

    init(socketPath: String, accessory: AAUSBAccessory, displayName: String,
         onDisconnect: @escaping @Sendable (String?) -> Void) throws {
        self.socketPath = socketPath
        self.accessory = accessory
        self.deviceDescription = displayName

        let ioQueue = DispatchQueue(label: "org.gen5w.usbredir.io")
        let openSem = DispatchSemaphore(value: 0)
        final class OpenResult: @unchecked Sendable {
            var device: IOUSBHostDevice?
            var error: Error?
        }
        let openResult = OpenResult()
        accessory.open(serviceQueue: ioQueue) { dev, err in
            openResult.device = dev
            openResult.error = err
            openSem.signal()
        }
        openSem.wait()
        if let openError = openResult.error {
            throw Failure("Failed to open USB accessory: \(openError.localizedDescription)")
        }
        guard let openedDevice = openResult.device else {
            throw Failure("Failed to open USB accessory.")
        }
        self.inner = try IOUSBHostRedirServer(
            socketPath: socketPath,
            hostDevice: openedDevice,
            deviceService: openedDevice.ioService,
            deviceDescriptorData: accessory.deviceDescriptorData,
            configurationDescriptorData: accessory.configurationDescriptorData,
            displayName: displayName,
            onDisconnect: onDisconnect,
            recapture: { [accessory] in
                let queue = DispatchQueue(label: "org.gen5w.usbredir.io")
                let deadline = Date().addingTimeInterval(10)
                while true {
                    let sem = DispatchSemaphore(value: 0)
                    final class Result: @unchecked Sendable { var device: IOUSBHostDevice?; var error: Error? }
                    let result = Result()
                    accessory.open(serviceQueue: queue) { dev, err in
                        result.device = dev
                        result.error = err
                        sem.signal()
                    }
                    sem.wait()
                    if let device = result.device {
                        return (device, device.ioService)
                    }
                    if Date() > deadline {
                        throw result.error ?? Failure("USB accessory did not reopen after reset.")
                    }
                    Thread.sleep(forTimeInterval: 0.1)
                }
            })
        self.speed = inner.speed
    }

    func stop() {
        inner.stop()
        let sem = DispatchSemaphore(value: 0)
        accessory.close { _ in sem.signal() }
        _ = sem.wait(timeout: .now() + 2)
    }
}

#endif
