import CUSBRedir
import Foundation
import Gen5WControl
import Gen5WCore
import IOKit
import IOKit.usb
@preconcurrency import IOUSBHost

public final class IOUSBHostRedirServer: USBRedirSession, @unchecked Sendable {
    public let socketPath: String
    public let speed: USBDeviceSpeed
    public let deviceDescription: String

    private let deviceDescriptorData: Data
    private let configurationDescriptorData: Data?
    private let onSocketClosed: (@Sendable () -> Void)?
    private var hostDevice: IOUSBHostDevice
    /// The device's registry service, used for interface discovery.
    /// (`hostDevice.ioService` proved unreliable for this in practice:
    /// child iteration over it finds no interfaces, while the raw
    /// matching service from IOServiceMatching works.) Caller retains
    /// ownership; this server does not release it.
    private var deviceService: io_service_t
    /// Re-acquires the device after a bus reset (which terminates the
    /// current IOUSBHostDevice). Returns the new device + its service.
    private let recapture: (@Sendable () throws -> (IOUSBHostDevice, io_service_t))?
    /// True between a successful reset() and a successful recapture:
    /// hostDevice is a dead object during this window and the next reset
    /// must go straight to recapture instead of resetting again.
    private var needsRecapture = false
    /// Tag of the most recent CBW seen on an OUT bulk packet. Some BOT
    /// firmware (e.g. Realtek USB-DISK) returns its own transaction
    /// counter in the CSW instead of echoing the CBW tag; the guest
    /// kernel rejects mismatched tags and reset-loops. We rewrite the
    /// CSW tag to the CBW tag we forwarded (a no-op when already correct).
    private var lastCBWTag: UInt32?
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

    public init(socketPath: String, hostDevice: IOUSBHostDevice, deviceService: io_service_t,
                deviceDescriptorData: Data,
                configurationDescriptorData: Data?, displayName: String,
                onDisconnect: @escaping @Sendable (String?) -> Void,
                onSocketClosed: (@Sendable () -> Void)? = nil,
                recapture: (@Sendable () throws -> (IOUSBHostDevice, io_service_t))? = nil) throws {
        self.socketPath = socketPath
        self.hostDevice = hostDevice
        self.deviceService = deviceService
        self.recapture = recapture
        self.deviceDescriptorData = deviceDescriptorData
        self.configurationDescriptorData = configurationDescriptorData
        self.deviceDescription = displayName
        self.onDisconnect = onDisconnect
        self.onSocketClosed = onSocketClosed

        self.speed = Self.queryDeviceSpeed(deviceService)

        if hostDevice.configurationDescriptor == nil {
            let descData = deviceDescriptorData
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

    public func stop() {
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

    private static func queryDeviceSpeed(_ service: io_service_t) -> USBDeviceSpeed {
        if let prop = IORegistryEntryCreateCFProperty(service, "Device Speed" as CFString, kCFAllocatorDefault, 0)?.takeRetainedValue() as? NSNumber {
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
        var diagnostics = ""
        for attempt in 0..<60 {
            var found: [UInt8: IOUSBHostInterface] = [:]
            var childClasses: [String] = []
            var initErrors: [String] = []
            var iter: io_iterator_t = 0
            if IORegistryEntryGetChildIterator(deviceService, kIOServicePlane, &iter) == KERN_SUCCESS {
                defer { IOObjectRelease(iter) }
                while case let child = IOIteratorNext(iter), child != 0 {
                    defer { IOObjectRelease(child) }
                    var className: [CChar] = Array(repeating: 0, count: 128)
                    IOObjectGetClass(child, &className)
                    let cls = String(cString: className)
                    childClasses.append(cls)
                    guard cls == "IOUSBHostInterface" else { continue }
                    do {
                        let iface = try IOUSBHostInterface(__ioService: child, options: [], queue: ioQueue, interestHandler: nil)
                        let num = iface.interfaceDescriptor.pointee.bInterfaceNumber
                        found[num] = iface
                    } catch {
                        // The claiming driver may not have released the
                        // interface yet (or may have re-claimed it after
                        // device capture). As root, .deviceCapture on the
                        // interface itself terminates the claiming driver.
                        do {
                            let iface = try IOUSBHostInterface(__ioService: child, options: [.deviceCapture], queue: ioQueue, interestHandler: nil)
                            let num = iface.interfaceDescriptor.pointee.bInterfaceNumber
                            found[num] = iface
                        } catch {
                            initErrors.append("\(error)")
                        }
                    }
                }
            }
            diagnostics = "children=\(childClasses) errors=\(initErrors)"
            if found.count >= expectedCount || attempt == 59 {
                packetLog("refreshInterfaces expected=\(expectedCount) found=\(found.count) ifnums=\(found.keys.sorted()) \(found.isEmpty ? diagnostics : "")")
                stateLock.lock()
                interfaces = found
                stateLock.unlock()
                break
            }
            Thread.sleep(forTimeInterval: 0.05)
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

        var errors: [String] = []
        for iface in ifaces {
            do {
                let p = try iface.copyPipe(withAddress: Int(endpoint))
                stateLock.lock()
                pipes[endpoint] = p
                stateLock.unlock()
                return p
            } catch {
                errors.append("\(error)")
            }
        }
        packetLog("pipe lookup ep=\(String(format: "0x%02x", endpoint)) interfaces=\(ifaces.count) errors=\(errors)")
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
            Unmanaged<IOUSBHostRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().handleReset()
        }
        cbs.on_set_configuration = { rawCtx, id, cfg in
            guard let rawCtx else { return }
            Unmanaged<IOUSBHostRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().handleSetConfiguration(id: id, config: cfg)
        }
        cbs.on_get_configuration = { rawCtx, id in
            guard let rawCtx else { return }
            Unmanaged<IOUSBHostRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().handleGetConfiguration(id: id)
        }
        cbs.on_set_alt_setting = { rawCtx, id, ifaceNum, alt in
            guard let rawCtx else { return }
            Unmanaged<IOUSBHostRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().handleSetAltSetting(id: id, ifaceNum: ifaceNum, alt: alt)
        }
        cbs.on_get_alt_setting = { rawCtx, id, ifaceNum in
            guard let rawCtx else { return }
            Unmanaged<IOUSBHostRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().handleGetAltSetting(id: id, ifaceNum: ifaceNum)
        }
        cbs.on_start_interrupt_receiving = { rawCtx, id, ep in
            guard let rawCtx else { return }
            Unmanaged<IOUSBHostRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().handleStartInterruptReceiving(id: id, endpoint: ep)
        }
        cbs.on_stop_interrupt_receiving = { rawCtx, id, ep in
            guard let rawCtx else { return }
            Unmanaged<IOUSBHostRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().handleStopInterruptReceiving(id: id, endpoint: ep)
        }
        cbs.on_control_packet = { rawCtx, id, ep, req, reqType, status, value, index, length, data, dataLen in
            guard let rawCtx else { return }
            let copy = data.map { Data(bytes: $0, count: Int(dataLen)) }
            Unmanaged<IOUSBHostRedirServer>.fromOpaque(rawCtx).takeUnretainedValue()
                .handleControlPacket(id: id, endpoint: ep, request: req, requestType: reqType,
                                     value: value, index: index, length: length, data: copy)
        }
        cbs.on_bulk_packet = { rawCtx, id, ep, status, length, data, dataLen in
            guard let rawCtx else { return }
            let copy = data.map { Data(bytes: $0, count: Int(dataLen)) }
            Unmanaged<IOUSBHostRedirServer>.fromOpaque(rawCtx).takeUnretainedValue()
                .handleBulkPacket(id: id, endpoint: ep, length: length, data: copy)
        }
        cbs.on_interrupt_packet = { rawCtx, id, ep, status, length, data, dataLen in
            guard let rawCtx else { return }
            let copy = data.map { Data(bytes: $0, count: Int(dataLen)) }
            Unmanaged<IOUSBHostRedirServer>.fromOpaque(rawCtx).takeUnretainedValue()
                .handleInterruptPacket(id: id, endpoint: ep, length: length, data: copy)
        }
        cbs.on_wake = { rawCtx in
            guard let rawCtx else { return }
            Unmanaged<IOUSBHostRedirServer>.fromOpaque(rawCtx).takeUnretainedValue().wakeLoop()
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

        // The parser drops non-hello packets sent before the peer's hello
        // has been parsed, so drive the handshake first.
        let helloDeadline = Date().addingTimeInterval(10)
        while gen5w_usbredir_aa_hello_received(bridge) == 0 && Date() < helloDeadline {
            stateLock.lock()
            let isStopped = stopped
            stateLock.unlock()
            if isStopped { break }
            if gen5w_usbredir_aa_do_read(bridge) < 0 { break }
            _ = gen5w_usbredir_aa_do_write(bridge)
            var pfd = pollfd(fd: clientFD, events: Int16(POLLIN), revents: 0)
            _ = Darwin.poll(&pfd, 1, 100)
        }
        guard gen5w_usbredir_aa_hello_received(bridge) != 0 else {
            onSocketClosed?()
            return
        }

        let devData = deviceDescriptorData
        let cfgData: Data? = hostDevice.configurationDescriptor.map {
            Data(bytes: $0, count: Int($0.pointee.wTotalLength.littleEndian))
        } ?? configurationDescriptorData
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
        onSocketClosed?()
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

    private func hexPrefix(_ data: NSMutableData?, _ count: Int) -> String {
        guard let data, count > 0 else { return "-" }
        let n = min(count, 31)
        let bytes = data.bytes.bindMemory(to: UInt8.self, capacity: n)
        return (0..<n).map { String(format: "%02x", bytes[$0]) }.joined()
    }

    private func packetLog(_ message: String) {
        FileHandle.standardError.write(Data("gen5w-usbredir: \(message)\n".utf8))
    }

    private func handleReset() {
        packetLog("reset received")
        stateLock.lock()
        let activePipes = Array(pipes.values)
        stateLock.unlock()
        for pipe in activePipes {
            try? pipe.__abort(with: .synchronous)
            try? pipe.clearStall()
        }
        // A guest reset must reach the physical device: some firmware
        // (e.g. Realtek USB-DISK) keeps transaction state that only a bus
        // reset clears, and its CSW tag counter only resyncs on reset.
        // reset() terminates the current IOUSBHostDevice, so re-acquire
        // the re-enumerated device via the caller's recapture closure.
        guard let recapture else { return }
        stateLock.lock()
        let wasInvalid = needsRecapture
        stateLock.unlock()
        if !wasInvalid {
            do {
                try hostDevice.reset()
            } catch {
                packetLog("reset failed, will try recapture anyway: \(error)")
            }
            stateLock.lock()
            needsRecapture = true
            stateLock.unlock()
        }
        do {
            let (newDevice, newService) = try recapture()
            stateLock.lock()
            hostDevice = newDevice
            deviceService = newService
            needsRecapture = false
            stateLock.unlock()
            refreshInterfaces()
            packetLog("reset complete, device recaptured")
        } catch {
            packetLog("reset/recapture failed: \(error)")
        }
    }

    private func handleSetConfiguration(id: UInt64, config: UInt8) {
        var status = UInt8(GEN5W_USB_STATUS_IOERROR)
        do {
            try hostDevice.__configure(withValue: Int(config), matchInterfaces: true)
            refreshInterfaces()
            status = UInt8(GEN5W_USB_STATUS_SUCCESS)
        } catch {
            packetLog("set_configuration \(config) failed: \(error)")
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
                self.packetLog("control ep=\(String(format: "0x%02x", endpoint)) req=\(String(format: "0x%02x", request)) type=\(String(format: "0x%02x", requestType)) value=\(String(format: "0x%04x", value)) index=\(index) len=\(length) -> status=\(status) ioStatus=\(String(format: "0x%08x", UInt32(bitPattern: ioStatus))) transferred=\(transferred) data=\(self.hexPrefix(buf, isIn ? Int(transferred) : 0))")
                let len = min(Int(transferred), Int(length))
                let ptr = (isIn && len > 0) ? buf?.mutableBytes.assumingMemoryBound(to: UInt8.self) : nil
                gen5w_usbredir_aa_send_control_packet(bridge, id, endpoint, request, requestType,
                                                      status, value, index, UInt16(len), ptr, isIn ? Int32(len) : 0)
            }
        } catch {
            packetLog("control req=\(String(format: "0x%02x", request)) value=\(String(format: "0x%04x", value)) enqueue threw: \(error)")
            if let bridge = aaBridge {
                gen5w_usbredir_aa_send_control_packet(bridge, id, endpoint, request, requestType,
                                                      mapIOReturn(error as NSError), value, index, 0, nil, 0)
            }
        }
    }

    private func handleBulkPacket(id: UInt64, endpoint: UInt8, length: UInt32, data: Data?) {
        let totalLen = Int(length)
        packetLog("bulk-in ep=\(String(format: "0x%02x", endpoint)) len=\(totalLen) data=\(hexPrefix(data.map { NSMutableData(data: $0) }, endpoint & 0x80 == 0 ? totalLen : 0))")
        if endpoint & 0x80 == 0, let data, data.count >= 15,
           data.withUnsafeBytes({ $0.load(fromByteOffset: 0, as: UInt32.self) }) == 0x4342_5355 /* "USBC" LE */ {
            let tag = data.withUnsafeBytes { $0.load(fromByteOffset: 4, as: UInt32.self) }
            stateLock.lock()
            lastCBWTag = tag
            stateLock.unlock()
        }
        let isIn = (endpoint & 0x80) != 0
        guard let pipe = pipe(forEndpoint: endpoint) else {
            packetLog("bulk ep=\(String(format: "0x%02x", endpoint)) len=\(totalLen) NO PIPE")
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
                self.packetLog("bulk ep=\(String(format: "0x%02x", endpoint)) len=\(totalLen) -> status=\(status) ioStatus=\(String(format: "0x%08x", UInt32(bitPattern: ioStatus))) transferred=\(transferred) data=\(self.hexPrefix(buf, isIn ? Int(transferred) : totalLen))")
                let len = min(Int(transferred), totalLen)
                if isIn, len >= 13, let buf {
                    let raw = buf.mutableBytes
                    if raw.load(fromByteOffset: 0, as: UInt32.self) == 0x5342_5355 /* "USBS" LE */ {
                        stateLock.lock()
                        let expectedTag = lastCBWTag
                        stateLock.unlock()
                        if let expectedTag {
                            let deviceTag = raw.load(fromByteOffset: 4, as: UInt32.self)
                            if deviceTag != expectedTag {
                                raw.storeBytes(of: expectedTag, toByteOffset: 4, as: UInt32.self)
                                self.packetLog("CSW tag rewritten \(deviceTag) -> \(expectedTag)")
                            }
                        }
                    }
                }
                let ptr = (isIn && len > 0) ? buf?.mutableBytes.assumingMemoryBound(to: UInt8.self) : nil
                gen5w_usbredir_aa_send_bulk_packet(bridge, id, endpoint, status, UInt32(len), ptr, isIn ? Int32(len) : 0)
            }
        } catch {
            packetLog("bulk ep=\(String(format: "0x%02x", endpoint)) len=\(totalLen) enqueue threw: \(error)")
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
                gen5w_usbredir_aa_send_interrupt_packet(bridge, id, endpoint, status, UInt16(len), ptr, isIn ? Int32(len) : 0)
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
