import Foundation
import Gen5WControl
import Gen5WCore
import Gen5WUSBHost
import IOKit
import IOUSBHost

// Privileged USB capture helper.
//
// The desktop app launches this (elevated) to capture a USB device that a
// macOS driver has already claimed — e.g. a mass-storage interface owned by
// IOUSBMassStorageInterfaceNub, which neither the AccessoryAccess daemon
// (does not present kernel-claimed devices) nor libusb (cannot claim the
// interface) can hand over. Running as root, IOUSBHostDevice's
// .deviceCapture option terminates the claiming drivers without needing
// the review-gated com.apple.vm.device-access entitlement. The helper
// then serves the usual usbredir Unix socket for QEMU and exits (releasing
// the device, which resets and re-registers its drivers) when QEMU
// disconnects or the desktop app exits.

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data("gen5w-usbhelper: \(message)\n".utf8))
    exit(1)
}

func log(_ message: String) {
    FileHandle.standardError.write(Data("gen5w-usbhelper: \(message)\n".utf8))
}

var args: [String] = Array(CommandLine.arguments.dropFirst())
guard !args.isEmpty, args[0] == "capture" else {
    fail("usage: gen5w-usbhelper capture (--vidpid VID:PID | --location 0xXXXXXXXX) --socket PATH [--pid-file PATH] [--release-file PATH] [--parent-pid PID]")
}
args.removeFirst()

var vidPid: (UInt16, UInt16)?
var locationID: UInt32?
var socketPath: String?
var pidFile: String?
var releaseFile: String?
var restoreUID: UInt32?
var parentPID: Int32 = 0
while !args.isEmpty {
    let key = args.removeFirst()
    guard !args.isEmpty else { fail("missing value for \(key)") }
    let value = args.removeFirst()
    switch key {
    case "--vidpid":
        let parts = value.split(separator: ":")
        guard parts.count == 2,
              let vid = UInt16(parts[0], radix: 16), let pid = UInt16(parts[1], radix: 16) else {
            fail("invalid --vidpid \(value) (expected VID:PID hex)")
        }
        vidPid = (vid, pid)
    case "--location":
        let hex = value.hasPrefix("0x") || value.hasPrefix("0X") ? String(value.dropFirst(2)) : value
        guard let parsed = UInt32(hex, radix: 16) else {
            fail("invalid --location \(value)")
        }
        locationID = parsed
    case "--socket":
        socketPath = value
    case "--pid-file":
        pidFile = value
    case "--release-file":
        releaseFile = value
    case "--uid":
        restoreUID = UInt32(value)
    case "--parent-pid":
        parentPID = Int32(value) ?? 0
    default:
        fail("unknown option \(key)")
    }
}
guard vidPid != nil || locationID != nil else { fail("need --vidpid or --location") }
guard let socketPath else { fail("need --socket") }
guard geteuid() == 0 else {
    fail("must run as root: .deviceCapture requires the entitlement exemption for root. "
        + "Re-run via sudo or the desktop app's admin prompt.")
}

// Processes elevated via `osascript ... with administrator privileges`
// start with a deleted audit id (AU_DELETED_ID), and IOUSBHost then
// refuses interface-client creation (it keys authorization off the
// caller's audit identity). A Terminal `sudo` launch preserves the
// invoking user's auid. As root we can restore it ourselves when the
// desktop app tells us its uid.
var currentAUID: UInt32 = 0
_ = getauid(&currentAUID)
if currentAUID == 0xFFFF_FFFF, let restoreUID {
    var target = restoreUID
    if setauid(&target) == 0 {
        log("restored auid to \(restoreUID)")
    } else {
        log("setauid(\(restoreUID)) failed: errno=\(errno)")
    }
}

func property(_ service: io_service_t, _ key: String) -> Any? {
    IORegistryEntryCreateCFProperty(service, key as CFString, kCFAllocatorDefault, 0)?.takeRetainedValue() as Any
}

/// Issue one REQUEST SENSE BOT transaction to clear any pending sense
/// left by the previous host driver's probe (interrupted by our capture).
/// Without this, cheap BOT firmware hands the pending sense to the guest
/// as the data stage of its first INQUIRY. Best-effort: logs and returns.
func clearPendingSense(service: io_service_t, configurationData: Data?, queue: DispatchQueue) {
    guard let configurationData else { log("pending-sense clear skipped: no configuration data"); return }
    var bulkOut: UInt8?
    var bulkIn: UInt8?
    var offset = 0
    while offset + 2 <= configurationData.count {
        let bLength = Int(configurationData[offset])
        let bType = configurationData[offset + 1]
        guard bLength >= 2, offset + bLength <= configurationData.count else { break }
        if bType == 5, bLength >= 7 {
            let addr = configurationData[offset + 2]
            let attrs = configurationData[offset + 3] & 0x03
            if attrs == 2 {
                if addr & 0x80 != 0 { bulkIn = addr } else { bulkOut = addr }
            }
        }
        offset += bLength
    }
    guard let outEP = bulkOut, let inEP = bulkIn else {
        log("pending-sense clear skipped: no bulk endpoint pair")
        return
    }
    var childIter: io_iterator_t = 0
    guard IORegistryEntryGetChildIterator(service, kIOServicePlane, &childIter) == KERN_SUCCESS else { return }
    defer { IOObjectRelease(childIter) }
    var ifaceService: io_service_t = 0
    while case let child = IOIteratorNext(childIter), child != 0 {
        var cls: [CChar] = Array(repeating: 0, count: 128)
        IOObjectGetClass(child, &cls)
        if String(cString: cls) == "IOUSBHostInterface" { ifaceService = child; break }
        IOObjectRelease(child)
    }
    guard ifaceService != 0 else { log("pending-sense clear skipped: no interface"); return }
    defer { IOObjectRelease(ifaceService) }
    let iface: IOUSBHostInterface
    do {
        iface = try IOUSBHostInterface(__ioService: ifaceService, options: [], queue: queue, interestHandler: nil)
    } catch {
        log("pending-sense clear skipped: interface open failed: \(error)")
        return
    }
    defer { iface.destroy() }
    guard let outPipe = try? iface.copyPipe(withAddress: Int(outEP)),
          let inPipe = try? iface.copyPipe(withAddress: Int(inEP)) else {
        log("pending-sense clear skipped: pipe creation failed")
        return
    }
    func transfer(_ pipe: IOUSBHostPipe, _ buf: NSMutableData?) -> (Int32, Int) {
        let sem = DispatchSemaphore(value: 0)
        final class R: @unchecked Sendable { var status: IOReturn = -1; var transferred = 0 }
        let r = R()
        do {
            try pipe.enqueueIORequest(with: buf, completionTimeout: 5) { st, transferred in
                r.status = st
                r.transferred = transferred
                sem.signal()
            }
        } catch {
            log("pending-sense transfer enqueue threw: \(error)")
            return (-1, 0)
        }
        _ = sem.wait(timeout: .now() + 6)
        return (r.status, r.transferred)
    }
    var cbw = Data(count: 31)
    cbw[0] = 0x55; cbw[1] = 0x53; cbw[2] = 0x42; cbw[3] = 0x43 // "USBC"
    cbw[4] = 0xEF; cbw[5] = 0xBE; cbw[6] = 0xAD; cbw[7] = 0xDE // tag
    cbw[8] = 18 // transfer length, LE (rest zero)
    cbw[12] = 0x80 // IN
    cbw[14] = 6 // CDB length
    cbw[15] = 0x03 // REQUEST SENSE
    cbw[19] = 18 // allocation length
    let (s1, t1) = transfer(outPipe, NSMutableData(data: cbw))
    let senseBuf = NSMutableData(length: 18)
    let (s2, t2) = transfer(inPipe, senseBuf)
    let cswBuf = NSMutableData(length: 13)
    let (s3, t3) = transfer(inPipe, cswBuf)
    let senseCount = max(0, min(t2, 18))
    var senseHex = ""
    if senseCount > 0 {
        let p = senseBuf!.bytes.bindMemory(to: UInt8.self, capacity: senseCount)
        senseHex = (0..<senseCount).map { String(format: "%02x", p[$0]) }.joined()
    }
    log("pending-sense clear: cbw status=\(s1)/\(t1) data status=\(s2)/\(t2) sense=\(senseHex) csw status=\(s3)/\(t3)")
}

var iterator: io_iterator_t = 0
guard IOServiceGetMatchingServices(kIOMainPortDefault, IOServiceMatching("IOUSBHostDevice"), &iterator) == KERN_SUCCESS else {
    fail("IOServiceGetMatchingServices failed")
}
var matches: [io_service_t] = []
while case let service = IOIteratorNext(iterator), service != 0 {
    let vid = (property(service, "idVendor") as? NSNumber)?.intValue ?? -1
    let pid = (property(service, "idProduct") as? NSNumber)?.intValue ?? -1
    let loc = (property(service, "locationID") as? NSNumber)?.uint32Value ?? 0
    let wanted = (vidPid.map { $0.0 == vid && $0.1 == pid } ?? false)
        || (locationID.map { $0 == loc } ?? false)
    if wanted {
        matches.append(service)
    } else {
        IOObjectRelease(service)
    }
}
IOObjectRelease(iterator)
guard matches.count == 1 else {
    for service in matches { IOObjectRelease(service) }
    fail("expected exactly one matching USB device, found \(matches.count)")
}
var service = matches[0]
var targetRegistryID: UInt64 = 0
_ = IORegistryEntryGetRegistryEntryID(service, &targetRegistryID)
let displayName = IOKitUSBDiscovery.listDevices().first {
    $0.registryID == targetRegistryID
}?.displayName ?? "USB Device"

let queue = DispatchQueue(label: "org.gen5w.usbhelper.io")
var hostDevice: IOUSBHostDevice
do {
    hostDevice = try IOUSBHostDevice(__ioService: service, options: [.deviceCapture], queue: queue, interestHandler: nil)
} catch {
    IOObjectRelease(service)
    fail("device capture failed: \(error)")
}
log("captured \(displayName)")

// The socket is created by root but connected to by QEMU running as the
// desktop user. Clear umask so the socket is connectable; it lives in the
// per-user 0700 runtime directory, so reachability stays private.
_ = umask(0)

let targetLocationID = (property(service, "locationID") as? NSNumber)?.uint32Value ?? 0
let recapture: @Sendable () throws -> (IOUSBHostDevice, io_service_t) = {
    func locationID(of s: io_service_t) -> UInt32 {
        (IORegistryEntryCreateCFProperty(s, "locationID" as CFString, kCFAllocatorDefault, 0)?.takeRetainedValue() as? NSNumber)?.uint32Value ?? 0
    }
    // After a bus reset the kernel re-enumerates the device and the mass
    // storage driver re-claims it within milliseconds; catch the new
    // service early and keep retrying capture until it sticks.
    let deadline = Date().addingTimeInterval(10)
    while Date() < deadline {
        var iter: io_iterator_t = 0
        guard IOServiceGetMatchingServices(kIOMainPortDefault, IOServiceMatching("IOUSBHostDevice"), &iter) == KERN_SUCCESS else {
            Thread.sleep(forTimeInterval: 0.05)
            continue
        }
        defer { IOObjectRelease(iter) }
        while case let s = IOIteratorNext(iter), s != 0 {
            guard locationID(of: s) == targetLocationID else {
                IOObjectRelease(s)
                continue
            }
            do {
                let dev = try IOUSBHostDevice(__ioService: s, options: [.deviceCapture], queue: queue, interestHandler: nil)
                try? dev.__configure(withValue: 1, matchInterfaces: true)
                return (dev, s)
            } catch {
                IOObjectRelease(s)
                Thread.sleep(forTimeInterval: 0.05)
            }
        }
        Thread.sleep(forTimeInterval: 0.05)
    }
    throw Failure("device at location \(String(format: "0x%08x", targetLocationID)) did not reappear after reset")
}

// Start from a known device state: capture alone leaves firmware
// transaction counters and any pending sense from previous host sessions
// intact, which desyncs BOT CSW tags from the guest's CBW tags. A reset
// after configuring clears both (observed with this Realtek dongle).
do {
    try? hostDevice.__configure(withValue: 1, matchInterfaces: true)
    try hostDevice.reset()
    let (newDevice, newService) = try recapture()
    hostDevice = newDevice
    service = newService
    log("startup reset complete")
} catch {
    log("startup reset/recapture failed, continuing: \(error)")
}

guard let descriptor = hostDevice.deviceDescriptor else {
    fail("captured device has no device descriptor")
}
let deviceDescriptorData = Data(bytes: descriptor, count: MemoryLayout<IOUSBDeviceDescriptor>.size)
let configurationData: Data? = hostDevice.configurationDescriptor.map {
    Data(bytes: $0, count: Int($0.pointee.wTotalLength.littleEndian))
}

clearPendingSense(service: service, configurationData: configurationData, queue: queue)

let done = DispatchSemaphore(value: 0)
let server: IOUSBHostRedirServer
do {
    server = try IOUSBHostRedirServer(
        socketPath: socketPath,
        hostDevice: hostDevice,
        deviceService: service,
        deviceDescriptorData: deviceDescriptorData,
        configurationDescriptorData: configurationData,
        displayName: displayName,
        onDisconnect: { _ in },
        onSocketClosed: {
            log("client disconnected, releasing device")
            done.signal()
        },
        recapture: recapture)
} catch {
    fail("usbredir server failed: \(error)")
}
log("READY socket=\(socketPath) vidpid=\(String(format: "%04x:%04x", vidPid?.0 ?? 0, vidPid?.1 ?? 0))")

if let pidFile {
    try? "\(getpid())".write(toFile: pidFile, atomically: true, encoding: .utf8)
}

// Exit when the desktop app asks (release file — it cannot signal a root
// process) or dies (parent-pid watchdog).
if parentPID > 0 || releaseFile != nil {
    Thread.detachNewThread {
        while true {
            Thread.sleep(forTimeInterval: 1)
            if let releaseFile, FileManager.default.fileExists(atPath: releaseFile) {
                log("release requested, releasing device")
                done.signal()
                return
            }
            if parentPID > 0 && kill(parentPID, 0) != 0 && errno == ESRCH {
                log("desktop app (pid \(parentPID)) exited, releasing device")
                done.signal()
                return
            }
        }
    }
}

_ = done.wait(timeout: .distantFuture)
server.stop()
hostDevice.destroy()
IOObjectRelease(service)
log("released \(displayName)")
exit(0)
