import AppKit
import CUSBRedir
import Foundation
import Gen5WControl
import Gen5WCore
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
    @Published private(set) var discoveryError: String?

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

@available(macOS 27.0, *)
private final class AAUSBRedirServer: USBRedirSession, @unchecked Sendable {
    let socketPath: String
    let speed: USBDeviceSpeed
    let deviceDescription: String

    private let accessory: AAUSBAccessory
    private let hostDevice: IOUSBHostDevice
    private let ioQueue = DispatchQueue(label: "org.gen5w.usbredir.io")
    private let stateLock = NSLock()
    private let onDisconnect: @Sendable (String?) -> Void

    private var interfaces: [UInt8: IOUSBHostInterface] = [:]
    private var pipes: [UInt8: IOUSBHostPipe] = [:]
    private var interruptStreams: Set<UInt8> = []
    private var aaBridge: OpaquePointer?

    private var listenFD: Int32 = -1
    private var clientFD: Int32 = -1
    private var wakePipe: [Int32] = [-1, -1]
    private var stopped = false
    private var workerThread: Thread?

    init(socketPath: String, accessory: AAUSBAccessory, displayName: String,
         onDisconnect: @escaping @Sendable (String?) -> Void) throws {
        self.socketPath = socketPath
        self.accessory = accessory
        self.deviceDescription = displayName
        self.onDisconnect = onDisconnect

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
        self.hostDevice = openedDevice
        self.speed = Self.queryDeviceSpeed(openedDevice)

        if hostDevice.configurationDescriptor == nil {
            let descData = accessory.deviceDescriptorData
            var numConfigs: UInt8 = 1
            if descData.count >= MemoryLayout<IOUSBDeviceDescriptor>.size {
                descData.withUnsafeBytes { raw in
                    numConfigs = raw.load(as: IOUSBDeviceDescriptor.self).bNumConfigurations
                }
            }
            if numConfigs > 0 {
                try? hostDevice.__configure(withValue: 1, matchInterfaces: true)
            }
        }
        refreshInterfaces()

        var addr = sockaddr_un()
        let maxPathLen = MemoryLayout.size(ofValue: addr.sun_path)
        guard socketPath.utf8.count < maxPathLen else {
            throw Failure("USB redirection socket path is too long.")
        }
        if Darwin.pipe(&wakePipe) != 0 {
            throw Failure("Failed to create USB redirection wakeup pipe.")
        }
        _ = fcntl(wakePipe[0], F_SETFL, O_NONBLOCK)
        _ = fcntl(wakePipe[1], F_SETFL, O_NONBLOCK)

        unlink(socketPath)
        listenFD = socket(AF_UNIX, SOCK_STREAM, 0)
        guard listenFD >= 0 else {
            cleanupFDs()
            throw Failure("Failed to create USB redirection socket.")
        }
        addr.sun_family = sa_family_t(AF_UNIX)
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: CChar.self, capacity: maxPathLen) { buf in
                _ = socketPath.withCString { strncpy(buf, $0, maxPathLen - 1) }
            }
        }
        let bindResult = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                Darwin.bind(listenFD, sa, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bindResult == 0, Darwin.listen(listenFD, 1) == 0 else {
            cleanupFDs()
            throw Failure("Failed to listen on USB redirection socket \(socketPath).")
        }
        _ = fcntl(listenFD, F_SETFL, O_NONBLOCK)

        let thread = Thread { [weak self] in
            self?.runServerLoop()
        }
        thread.name = "gen5w.aa-usbredir"
        self.workerThread = thread
        thread.start()
    }

    func stop() {
        stateLock.lock()
        if stopped {
            stateLock.unlock()
            return
        }
        stopped = true
        interruptStreams.removeAll()
        let pipesToAbort = Array(pipes.values)
        pipes.removeAll()
        interfaces.removeAll()
        stateLock.unlock()

        for pipe in pipesToAbort {
            try? pipe.__abort(with: .synchronous)
        }
        try? hostDevice.__abortDeviceRequests(with: .synchronous)
        wakeLoop()
        let sem = DispatchSemaphore(value: 0)
        accessory.close { _ in sem.signal() }
        _ = sem.wait(timeout: .now() + 2)
        try? FileManager.default.removeItem(atPath: socketPath)
    }

    deinit {
        stop()
    }

    private func cleanupFDs() {
        if listenFD >= 0 { Darwin.close(listenFD); listenFD = -1 }
        if clientFD >= 0 { Darwin.close(clientFD); clientFD = -1 }
        if wakePipe[0] >= 0 { Darwin.close(wakePipe[0]); wakePipe[0] = -1 }
        if wakePipe[1] >= 0 { Darwin.close(wakePipe[1]); wakePipe[1] = -1 }
    }

    private func wakeLoop() {
        var b: UInt8 = 1
        if wakePipe[1] >= 0 {
            _ = Darwin.write(wakePipe[1], &b, 1)
        }
    }

    private static func queryDeviceSpeed(_ device: IOUSBHostDevice) -> USBDeviceSpeed {
        if let prop = IORegistryEntryCreateCFProperty(device.ioService, "Device Speed" as CFString, kCFAllocatorDefault, 0)?.takeRetainedValue() as? NSNumber {
            switch prop.intValue {
            case 0: return .low
            case 1: return .full
            case 2: return .high
            case 3, 4: return .super
            default: break
            }
        }
        return .high
    }

    private func refreshInterfaces() {
        stateLock.lock()
        pipes.removeAll()
        interfaces.removeAll()
        stateLock.unlock()

        let expectedCount = Int(hostDevice.configurationDescriptor?.pointee.bNumInterfaces ?? 0)
        for attempt in 0..<15 {
            var found: [UInt8: IOUSBHostInterface] = [:]
            var iter: io_iterator_t = 0
            if IORegistryEntryGetChildIterator(hostDevice.ioService, kIOServicePlane, &iter) == KERN_SUCCESS {
                defer { IOObjectRelease(iter) }
                while case let child = IOIteratorNext(iter), child != 0 {
                    defer { IOObjectRelease(child) }
                    if IOObjectConformsTo(child, "IOUSBHostInterface") != 0,
                       let iface = try? IOUSBHostInterface(__ioService: child, options: [], queue: ioQueue, interestHandler: nil) {
                        let num = iface.interfaceDescriptor.pointee.bInterfaceNumber
                        found[num] = iface
                    }
                }
            }
            if found.count >= expectedCount || attempt == 14 {
                stateLock.lock()
                interfaces = found
                stateLock.unlock()
                break
            }
            Thread.sleep(forTimeInterval: 0.02)
        }
    }

    private func pipe(forEndpoint endpoint: UInt8) -> IOUSBHostPipe? {
        stateLock.lock()
        if let cached = pipes[endpoint] {
            stateLock.unlock()
            return cached
        }
        let ifaces = Array(interfaces.values)
        stateLock.unlock()

        for iface in ifaces {
            if let p = try? iface.copyPipe(withAddress: Int(endpoint)) {
                stateLock.lock()
                pipes[endpoint] = p
                stateLock.unlock()
                return p
            }
        }
        return nil
    }

    private func runServerLoop() {
        defer { cleanupFDs() }

        while true {
            var fds = [
                pollfd(fd: listenFD, events: Int16(POLLIN), revents: 0),
                pollfd(fd: wakePipe[0], events: Int16(POLLIN), revents: 0),
            ]
            let pr = Darwin.poll(&fds, 2, -1)
            if pr < 0 && errno == EINTR { continue }
            if pr < 0 || (fds[1].revents & Int16(POLLIN)) != 0 { return }
            if (fds[0].revents & Int16(POLLIN)) != 0 {
                let fd = Darwin.accept(listenFD, nil, nil)
                if fd >= 0 {
                    _ = fcntl(fd, F_SETFL, O_NONBLOCK)
                    clientFD = fd
                    break
                }
            }
        }
        Darwin.close(listenFD)
        listenFD = -1

        var cbs = gen5w_usbredir_aa_callbacks()
        cbs.on_reset = { rawCtx in
            guard let rawCtx else { return }
            Unmanaged<AAUSBRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().handleReset()
        }
        cbs.on_set_configuration = { rawCtx, id, cfg in
            guard let rawCtx else { return }
            Unmanaged<AAUSBRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().handleSetConfiguration(id: id, config: cfg)
        }
        cbs.on_get_configuration = { rawCtx, id in
            guard let rawCtx else { return }
            Unmanaged<AAUSBRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().handleGetConfiguration(id: id)
        }
        cbs.on_set_alt_setting = { rawCtx, id, ifaceNum, alt in
            guard let rawCtx else { return }
            Unmanaged<AAUSBRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().handleSetAltSetting(id: id, ifaceNum: ifaceNum, alt: alt)
        }
        cbs.on_get_alt_setting = { rawCtx, id, ifaceNum in
            guard let rawCtx else { return }
            Unmanaged<AAUSBRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().handleGetAltSetting(id: id, ifaceNum: ifaceNum)
        }
        cbs.on_start_interrupt_receiving = { rawCtx, id, ep in
            guard let rawCtx else { return }
            Unmanaged<AAUSBRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().handleStartInterruptReceiving(id: id, endpoint: ep)
        }
        cbs.on_stop_interrupt_receiving = { rawCtx, id, ep in
            guard let rawCtx else { return }
            Unmanaged<AAUSBRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().handleStopInterruptReceiving(id: id, endpoint: ep)
        }
        cbs.on_control_packet = { rawCtx, id, ep, req, reqType, status, value, index, length, data, dataLen in
            guard let rawCtx else { return }
            let copy = data.map { Data(bytes: $0, count: Int(dataLen)) }
            Unmanaged<AAUSBRedirServer>.fromOpaque(rawCtx).takeUnretainedValue()
                .handleControlPacket(id: id, endpoint: ep, request: req, requestType: reqType,
                                     value: value, index: index, length: length, data: copy)
        }
        cbs.on_bulk_packet = { rawCtx, id, ep, status, length, data, dataLen in
            guard let rawCtx else { return }
            let copy = data.map { Data(bytes: $0, count: Int(dataLen)) }
            Unmanaged<AAUSBRedirServer>.fromOpaque(rawCtx).takeUnretainedValue()
                .handleBulkPacket(id: id, endpoint: ep, length: length, data: copy)
        }
        cbs.on_interrupt_packet = { rawCtx, id, ep, status, length, data, dataLen in
            guard let rawCtx else { return }
            let copy = data.map { Data(bytes: $0, count: Int(dataLen)) }
            Unmanaged<AAUSBRedirServer>.fromOpaque(rawCtx).takeUnretainedValue()
                .handleInterruptPacket(id: id, endpoint: ep, length: length, data: copy)
        }
        cbs.on_wake = { rawCtx in
            guard let rawCtx else { return }
            Unmanaged<AAUSBRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().wakeLoop()
        }

        let box = Unmanaged.passRetained(self)
        guard let bridge = gen5w_usbredir_aa_create(clientFD, &cbs, box.toOpaque()) else {
            box.release()
            return
        }
        self.aaBridge = bridge
        defer {
            gen5w_usbredir_aa_destroy(bridge)
            self.aaBridge = nil
            box.release()
        }

        let devData = accessory.deviceDescriptorData
        let cfgData = accessory.configurationDescriptorData
        devData.withUnsafeBytes { devRaw in
            let devPtr = devRaw.bindMemory(to: UInt8.self).baseAddress
            if let cfgData {
                cfgData.withUnsafeBytes { cfgRaw in
                    gen5w_usbredir_aa_send_connect(bridge, speed.rawValue, devPtr, Int32(devData.count),
                                                   cfgRaw.bindMemory(to: UInt8.self).baseAddress, Int32(cfgData.count))
                }
            } else {
                gen5w_usbredir_aa_send_connect(bridge, speed.rawValue, devPtr, Int32(devData.count), nil, 0)
            }
        }

        while true {
            stateLock.lock()
            let isStopped = stopped
            stateLock.unlock()
            if isStopped { break }

            let writePending = gen5w_usbredir_aa_has_data_to_write(bridge) > 0
            var fds = [
                pollfd(fd: wakePipe[0], events: Int16(POLLIN), revents: 0),
                pollfd(fd: clientFD, events: Int16(POLLIN) | (writePending ? Int16(POLLOUT) : 0), revents: 0),
            ]
            let pr = Darwin.poll(&fds, 2, 250)
            if pr < 0 && errno == EINTR { continue }
            if pr < 0 { break }
            if (fds[0].revents & Int16(POLLIN)) != 0 {
                var drain = [UInt8](repeating: 0, count: 64)
                _ = Darwin.read(wakePipe[0], &drain, drain.count)
            }
            if (fds[1].revents & Int16(POLLIN | POLLHUP | POLLERR)) != 0 {
                if gen5w_usbredir_aa_do_read(bridge) < 0 {
                    break
                }
            }
            if gen5w_usbredir_aa_has_data_to_write(bridge) > 0 {
                if gen5w_usbredir_aa_do_write(bridge) < 0 {
                    break
                }
            }
        }
    }

    private func mapIOReturn(_ err: NSError?) -> UInt8 {
        guard let err else { return UInt8(GEN5W_USB_STATUS_SUCCESS) }
        switch Int32(err.code) {
        case kIOReturnAborted: return UInt8(GEN5W_USB_STATUS_CANCELLED)
        case Int32(bitPattern: 0xe000404f), kIOReturnNotResponding: return UInt8(GEN5W_USB_STATUS_STALL)
        case Int32(bitPattern: 0xe0004051), kIOReturnTimeout: return UInt8(GEN5W_USB_STATUS_TIMEOUT)
        case kIOReturnOverrun: return UInt8(GEN5W_USB_STATUS_BABBLE)
        default: return UInt8(GEN5W_USB_STATUS_IOERROR)
        }
    }

    private func handleReset() {
        stateLock.lock()
        let activePipes = Array(pipes.values)
        stateLock.unlock()
        for pipe in activePipes {
            try? pipe.__abort(with: .synchronous)
            try? pipe.clearStall()
        }
    }

    private func handleSetConfiguration(id: UInt64, config: UInt8) {
        var status = UInt8(GEN5W_USB_STATUS_IOERROR)
        do {
            try hostDevice.__configure(withValue: Int(config), matchInterfaces: true)
            refreshInterfaces()
            status = UInt8(GEN5W_USB_STATUS_SUCCESS)
        } catch {
            status = UInt8(GEN5W_USB_STATUS_IOERROR)
        }
        if let bridge = aaBridge {
            gen5w_usbredir_aa_send_configuration_status(bridge, id, status, config)
        }
    }

    private func handleGetConfiguration(id: UInt64) {
        let cfg = hostDevice.configurationDescriptor?.pointee.bConfigurationValue ?? 0
        if let bridge = aaBridge {
            gen5w_usbredir_aa_send_configuration_status(bridge, id, UInt8(GEN5W_USB_STATUS_SUCCESS), cfg)
        }
    }

    private func handleSetAltSetting(id: UInt64, ifaceNum: UInt8, alt: UInt8) {
        stateLock.lock()
        let iface = interfaces[ifaceNum]
        pipes.removeAll()
        stateLock.unlock()
        var status = UInt8(GEN5W_USB_STATUS_INVAL)
        if let iface {
            do {
                try iface.selectAlternateSetting(Int(alt))
                status = UInt8(GEN5W_USB_STATUS_SUCCESS)
            } catch {
                status = UInt8(GEN5W_USB_STATUS_IOERROR)
            }
        }
        if let bridge = aaBridge {
            gen5w_usbredir_aa_send_alt_setting_status(bridge, id, status, ifaceNum, alt)
        }
    }

    private func handleGetAltSetting(id: UInt64, ifaceNum: UInt8) {
        stateLock.lock()
        let iface = interfaces[ifaceNum]
        stateLock.unlock()
        if let iface, let bridge = aaBridge {
            let alt = iface.interfaceDescriptor.pointee.bAlternateSetting
            gen5w_usbredir_aa_send_alt_setting_status(bridge, id, UInt8(GEN5W_USB_STATUS_SUCCESS), ifaceNum, alt)
        } else if let bridge = aaBridge {
            gen5w_usbredir_aa_send_alt_setting_status(bridge, id, UInt8(GEN5W_USB_STATUS_INVAL), ifaceNum, 0)
        }
    }

    private func handleControlPacket(id: UInt64, endpoint: UInt8, request: UInt8, requestType: UInt8,
                                     value: UInt16, index: UInt16, length: UInt16, data: Data?) {
        let req = IOUSBDeviceRequest(
            bmRequestType: requestType,
            bRequest: request,
            wValue: value,
            wIndex: index,
            wLength: length
        )
        let isIn = (endpoint & 0x80) != 0 || (requestType & 0x80) != 0
        let buf: NSMutableData? = length > 0
            ? (isIn ? NSMutableData(length: Int(length)) : (data.map { NSMutableData(data: $0) } ?? NSMutableData()))
            : nil

        do {
            try hostDevice.__enqueue(req, data: buf, completionTimeout: 5.0) { [weak self] ioStatus, transferred in
                guard let self, let bridge = self.aaBridge else { return }
                let status = self.mapIOReturn(ioStatus == kIOReturnSuccess ? nil : NSError(domain: NSOSStatusErrorDomain, code: Int(ioStatus)))
                let len = min(Int(transferred), Int(length))
                let ptr = (isIn && len > 0) ? buf?.mutableBytes.assumingMemoryBound(to: UInt8.self) : nil
                gen5w_usbredir_aa_send_control_packet(bridge, id, endpoint, request, requestType,
                                                      status, value, index, UInt16(len), ptr, Int32(len))
            }
        } catch {
            if let bridge = aaBridge {
                gen5w_usbredir_aa_send_control_packet(bridge, id, endpoint, request, requestType,
                                                      mapIOReturn(error as NSError), value, index, 0, nil, 0)
            }
        }
    }

    private func handleBulkPacket(id: UInt64, endpoint: UInt8, length: UInt32, data: Data?) {
        let totalLen = Int(length)
        let isIn = (endpoint & 0x80) != 0
        guard let pipe = pipe(forEndpoint: endpoint) else {
            if let bridge = aaBridge {
                gen5w_usbredir_aa_send_bulk_packet(bridge, id, endpoint, UInt8(GEN5W_USB_STATUS_INVAL), 0, nil, 0)
            }
            return
        }
        let buf: NSMutableData? = totalLen > 0
            ? (isIn ? NSMutableData(length: totalLen) : (data.map { NSMutableData(data: $0) } ?? NSMutableData()))
            : nil
        do {
            try pipe.enqueueIORequest(with: buf, completionTimeout: 10.0) { [weak self] ioStatus, transferred in
                guard let self, let bridge = self.aaBridge else { return }
                let status = self.mapIOReturn(ioStatus == kIOReturnSuccess ? nil : NSError(domain: NSOSStatusErrorDomain, code: Int(ioStatus)))
                let len = min(Int(transferred), totalLen)
                let ptr = (isIn && len > 0) ? buf?.mutableBytes.assumingMemoryBound(to: UInt8.self) : nil
                gen5w_usbredir_aa_send_bulk_packet(bridge, id, endpoint, status, UInt32(len), ptr, Int32(len))
            }
        } catch {
            if let bridge = aaBridge {
                gen5w_usbredir_aa_send_bulk_packet(bridge, id, endpoint, mapIOReturn(error as NSError), 0, nil, 0)
            }
        }
    }

    private func handleInterruptPacket(id: UInt64, endpoint: UInt8, length: UInt16, data: Data?) {
        let totalLen = Int(length)
        let isIn = (endpoint & 0x80) != 0
        guard let pipe = pipe(forEndpoint: endpoint) else {
            if let bridge = aaBridge {
                gen5w_usbredir_aa_send_interrupt_packet(bridge, id, endpoint, UInt8(GEN5W_USB_STATUS_INVAL), 0, nil, 0)
            }
            return
        }
        let buf: NSMutableData? = totalLen > 0
            ? (isIn ? NSMutableData(length: totalLen) : (data.map { NSMutableData(data: $0) } ?? NSMutableData()))
            : nil
        do {
            try pipe.enqueueIORequest(with: buf, completionTimeout: 5.0) { [weak self] ioStatus, transferred in
                guard let self, let bridge = self.aaBridge else { return }
                let status = self.mapIOReturn(ioStatus == kIOReturnSuccess ? nil : NSError(domain: NSOSStatusErrorDomain, code: Int(ioStatus)))
                let len = min(Int(transferred), totalLen)
                let ptr = (isIn && len > 0) ? buf?.mutableBytes.assumingMemoryBound(to: UInt8.self) : nil
                gen5w_usbredir_aa_send_interrupt_packet(bridge, id, endpoint, status, UInt16(len), ptr, Int32(len))
            }
        } catch {
            if let bridge = aaBridge {
                gen5w_usbredir_aa_send_interrupt_packet(bridge, id, endpoint, mapIOReturn(error as NSError), 0, nil, 0)
            }
        }
    }

    private func handleStartInterruptReceiving(id: UInt64, endpoint: UInt8) {
        guard let pipe = pipe(forEndpoint: endpoint) else {
            if let bridge = aaBridge {
                gen5w_usbredir_aa_send_interrupt_receiving_status(bridge, id, UInt8(GEN5W_USB_STATUS_INVAL), endpoint)
            }
            return
        }
        stateLock.lock()
        interruptStreams.insert(endpoint)
        stateLock.unlock()
        if let bridge = aaBridge {
            gen5w_usbredir_aa_send_interrupt_receiving_status(bridge, id, UInt8(GEN5W_USB_STATUS_SUCCESS), endpoint)
        }
        let maxPkt = max(1, Int(pipe.descriptors.pointee.descriptor.wMaxPacketSize.littleEndian & 0x07FF))
        pumpInterruptPipe(pipe, endpoint: endpoint, maxPacketSize: maxPkt)
    }

    private func handleStopInterruptReceiving(id: UInt64, endpoint: UInt8) {
        stateLock.lock()
        interruptStreams.remove(endpoint)
        stateLock.unlock()
        if let bridge = aaBridge {
            gen5w_usbredir_aa_send_interrupt_receiving_status(bridge, id, UInt8(GEN5W_USB_STATUS_SUCCESS), endpoint)
        }
    }

    private func pumpInterruptPipe(_ pipe: IOUSBHostPipe, endpoint: UInt8, maxPacketSize: Int) {
        stateLock.lock()
        let active = !stopped && interruptStreams.contains(endpoint)
        stateLock.unlock()
        guard active else { return }

        let buf = NSMutableData(length: maxPacketSize)
        do {
            try pipe.enqueueIORequest(with: buf, completionTimeout: 0) { [weak self] ioStatus, transferred in
                guard let self else { return }
                self.stateLock.lock()
                let stillActive = !self.stopped && self.interruptStreams.contains(endpoint)
                self.stateLock.unlock()
                guard stillActive, let bridge = self.aaBridge else { return }

                if ioStatus == kIOReturnSuccess || ioStatus == kIOReturnUnderrun {
                    let len = min(Int(transferred), maxPacketSize)
                    let ptr = len > 0 ? buf?.mutableBytes.assumingMemoryBound(to: UInt8.self) : nil
                    gen5w_usbredir_aa_send_interrupt_packet(bridge, 0, endpoint, UInt8(GEN5W_USB_STATUS_SUCCESS),
                                                            UInt16(len), ptr, Int32(len))
                    self.pumpInterruptPipe(pipe, endpoint: endpoint, maxPacketSize: maxPacketSize)
                }
            }
        } catch {
            // Stop pumping on pipe error
        }
    }
}
#endif
