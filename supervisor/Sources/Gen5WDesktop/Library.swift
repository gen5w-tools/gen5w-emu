import AppKit
import Combine
import Gen5WControl
import Gen5WCore
import SwiftUI

/// One live USB redirection: manual hotplug, boot-time, or plug-in auto.
struct AttachedPassthrough: Identifiable {
    let id: UUID
    var description: String
    var backend: String
    var server: any USBRedirSession
    var chardevID: String
    var deviceID: String
    var bus: String
    var port: String
    /// Dedupe key: "aa:<registryID>", "usb:<bus>:<addr>", or "launch:<entryID>".
    var key: String
    var vendorID: UInt16
    var productID: UInt16
    var serial: String
    var rememberedID: UUID?

    init(id: UUID = UUID(), description: String, backend: String, server: any USBRedirSession,
         chardevID: String, deviceID: String, bus: String, port: String, key: String,
         vendorID: UInt16, productID: UInt16, serial: String = "", rememberedID: UUID? = nil) {
        self.id = id
        self.description = description
        self.backend = backend
        self.server = server
        self.chardevID = chardevID
        self.deviceID = deviceID
        self.bus = bus
        self.port = port
        self.key = key
        self.vendorID = vendorID
        self.productID = productID
        self.serial = serial
        self.rememberedID = rememberedID
    }
}

@MainActor
final class VMSession: ObservableObject {
    @Published var status = "Preparing"
    @Published var busy = false
    @Published var usbSlot: USBMedium?
    @Published var passthroughs: [AttachedPassthrough] = []
    @Published var registers = ""
    var process: Process?
    var files: RuntimeFiles?
    var control: RuntimeControl?
    var usbSocketDirs: [URL] = []
    var lastManualDevice: USBRememberedDevice?
    var passthroughNextIndex = 0
    var hasUSB: Bool { usbSlot != nil || !passthroughs.isEmpty }

    var paused: Bool { ["paused", "prelaunch", "debug", "restore-vm"].contains(status) }
    var ready: Bool {
        !["Preparing", "Starting", "Powering off", "restore-vm", "inmigrate"].contains(status) && control != nil
    }
}

@MainActor
final class VMLibrary: ObservableObject {
    let appSettings: AppSettingsStore
    let usbPassthrough = USBPassthroughManager()
    @Published private(set) var profiles: [VMProfile] = []
    @Published private(set) var sessions: [UUID: VMSession] = [:]
    @Published private(set) var lastLogs: [UUID: RuntimeFiles] = [:]
    @Published private(set) var savedStates: [UUID: [SavedState]] = [:]
    @Published var error: String?
    @Published private(set) var canEdit = true
    private var quitting = false
    private var savedStateRefreshes: [UUID: UUID] = [:]
    private var settingsObserver: AnyCancellable?

    init(appSettings: AppSettingsStore = AppSettingsStore()) {
        self.appSettings = appSettings
        do {
            try FileManager.default.createDirectory(at: DesktopPaths.support, withIntermediateDirectories: true)
            if FileManager.default.fileExists(atPath: DesktopPaths.profiles.path) {
                let data = try Data(contentsOf: DesktopPaths.profiles)
                profiles = try JSONDecoder().decode([VMProfile].self, from: data)
                guard Set(profiles.map(\.id)).count == profiles.count else {
                    throw Failure("The profile library contains duplicate IDs.")
                }
            }
        } catch {
            profiles = []
            canEdit = false
            report("Could not read the profile library. \(error)")
        }
        // Observing VMLibrary alone does not forward changes published by its
        // nested AppSettingsStore. Reassess stopped VMs against the new ROM.
        settingsObserver = appSettings.objectWillChange.sink { [weak self] _ in
            Task { @MainActor in
                guard let self else { return }
                for profile in self.profiles where self.sessions[profile.id] == nil {
                    self.refreshSavedStates(profile)
                }
            }
        }
        usbPassthrough.onAccessoryDisconnected = { [weak self] registryID in
            guard let self else { return }
            for session in self.sessions.values {
                if session.passthroughs.contains(where: { $0.key == "aa:\(registryID)" }) {
                    self.detachPassthrough(from: session, key: "aa:\(registryID)")
                }
            }
        }
        usbPassthrough.onAccessoryConnected = { [weak self] registryID in
            guard let self else { return }
            self.autoAttachAccessory(registryID)
        }
        startUSBHotplugPoll()
    }

    func save(_ profile: VMProfile) throws {
        guard canEdit, sessions[profile.id] == nil, !quitting else {
            throw Failure("Power off the VM before editing its profile.")
        }
        var new = profile
        new.name = profile.name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !new.name.isEmpty else { throw Failure("Enter a VM name.") }
        var updated = profiles
        if let index = updated.firstIndex(where: { $0.id == new.id }) {
            updated[index] = new
        } else {
            updated.append(new)
        }
        try persist(updated)
    }

    func remove(_ profile: VMProfile) {
        guard sessions[profile.id] == nil, canEdit, !quitting else { return }
        do { try persist(profiles.filter { $0.id != profile.id }) }
        catch { report(error) }
    }

    func resetOTP(_ profile: VMProfile) throws {
        guard sessions[profile.id] == nil, canEdit, !quitting else {
            throw Failure("Power off the VM before resetting its OTP.")
        }
        try Core.resetOTP(profile)
    }

    private func persist(_ updated: [VMProfile]) throws {
        try FileManager.default.createDirectory(at: DesktopPaths.support, withIntermediateDirectories: true)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        try encoder.encode(updated).write(to: DesktopPaths.profiles, options: .atomic)
        profiles = updated
    }

    func report(_ failure: Any) { error = String(describing: failure) }

    func logFolder(for profile: VMProfile) -> URL? {
        lastLogs[profile.id]?.logs ?? Self.latestLogFolder(for: profile.id, in: DesktopPaths.logs)
    }

    static func latestLogFolder(for id: UUID, in root: URL) -> URL? {
        let keys: [URLResourceKey] = [.isDirectoryKey, .creationDateKey]
        guard let entries = try? FileManager.default.contentsOfDirectory(
            at: root, includingPropertiesForKeys: keys, options: [.skipsHiddenFiles]
        ) else { return nil }
        return entries.filter {
            $0.lastPathComponent.hasPrefix("\(id.uuidString)-") &&
                (try? $0.resourceValues(forKeys: Set(keys)).isDirectory) == true
        }.max {
            ((try? $0.resourceValues(forKeys: Set(keys)).creationDate) ?? .distantPast) <
                ((try? $1.resourceValues(forKeys: Set(keys)).creationDate) ?? .distantPast)
        }
    }

    func start(_ profile: VMProfile, restore: String? = nil) {
        guard sessions[profile.id] == nil, !quitting else { return }
        guard !profile.machineImage.isEmpty else {
            report("Choose a combined eMMC machine image in VM Settings → Disks before starting this VM.")
            return
        }
        guard appSettings.canEdit else {
            report(appSettings.error ?? "App settings are unavailable.")
            return
        }
        let bootROM = appSettings.settings.bootROM
        do {
            let overlay = try profile.overlayURL()
            guard !profiles.contains(where: { other in
                sessions[other.id] != nil && (try? other.overlayURL()) == overlay
            }) else { throw Failure("Another running VM already owns this eMMC overlay.") }
        } catch {
            report(error)
            return
        }
        let session = VMSession()
        sessions[profile.id] = session
        // Resolve remembered connect-at-launch devices now; their redir
        // servers must listen before QEMU starts. Absent devices are skipped
        // and the VM boots fine without them.
        let launchUSB = prepareLaunchUSB(profile: profile, session: session)
        Task {
            do {
                if profile.microphoneSource != nil { await Microphone.requestAccess() }
                let (process, files) = try await Task.detached(priority: .userInitiated) {
                    try Core.launch(profile, bootROM: bootROM, restore: restore, passthrough: launchUSB.devices)
                }.value
                session.process = process
                session.files = files
                session.control = RuntimeControl(files)
                session.passthroughs = launchUSB.attached
                session.usbSocketDirs = launchUSB.socketDirs
                lastLogs[profile.id] = files
                session.status = "Starting"
                for warning in launchUSB.warnings { report(warning) }
                if quitting { powerOff(session) }
                await observe(profile, session: session, process: process, files: files)
            } catch {
                for attached in launchUSB.attached { attached.server.stop() }
                for dir in launchUSB.socketDirs { try? FileManager.default.removeItem(at: dir) }
                sessions[profile.id] = nil
                report(error)
            }
        }
    }

    private func observe(_ profile: VMProfile, session: VMSession, process: Process, files: RuntimeFiles) async {
        let deadline = ProcessInfo.processInfo.systemUptime + 15
        var lastStatus: String?
        var micomExited = false
        while process.isRunning {
            if !micomExited, files.micomProcess?.isRunning == false, session.status != "Powering off" {
                micomExited = true
                report("MICOM exited while \(profile.name) was running. See \(files.logs.appendingPathComponent("micom.log").path).")
            }
            if session.status != "Powering off", let control = session.control {
                do {
                    let status = try await control.status()
                    lastStatus = status
                    if session.status != "Powering off", session.status != status { session.status = status }
                } catch {
                    if ProcessInfo.processInfo.systemUptime >= deadline, process.isRunning,
                       session.status != "Powering off" {
                        session.status = "Control unavailable"
                    }
                }
            }
            try? await Task.sleep(for: .milliseconds(700))
        }
        if let child = files.micomProcess, child.isRunning { child.terminate() }
        for attached in session.passthroughs { attached.server.stop() }
        session.passthroughs = []
        for dir in session.usbSocketDirs { try? FileManager.default.removeItem(at: dir) }
        session.usbSocketDirs = []
        session.usbSlot = nil
        sessions[profile.id] = nil
        refreshSavedStates(profile)
        let expected = session.status == "Powering off" && process.terminationStatus == 0
        if !expected && (process.terminationStatus != 0 || lastStatus == nil) {
            let detail = (try? Core.tail(files.hostLog, limit: 4096)) ?? ""
            report("\(profile.name) exited with status \(process.terminationStatus).\n\(detail)\n\(files.hostLog.path)")
        }
        try? FileManager.default.removeItem(at: files.control)
    }

    func refreshSavedStates(_ profile: VMProfile) {
        guard sessions[profile.id] == nil, appSettings.canEdit else { return }
        let runtime = DesktopPaths.runtime
        let bootROM = appSettings.settings.bootROM
        let refresh = UUID()
        savedStateRefreshes[profile.id] = refresh
        Task {
            do {
                let states = try await Task.detached(priority: .utility) {
                    try Core.savedStates(profile, runtime: runtime, bootROM: bootROM)
                }.value
                guard sessions[profile.id] == nil, savedStateRefreshes[profile.id] == refresh else { return }
                savedStates[profile.id] = states
            } catch {
                guard sessions[profile.id] == nil, savedStateRefreshes[profile.id] == refresh else { return }
                savedStates[profile.id] = []
                report(error)
            }
        }
    }

    func powerOff(_ session: VMSession) {
        guard let control = session.control, let process = session.process,
              !session.busy, session.status != "Powering off" else { return }
        let previous = session.status
        session.status = "Powering off"
        Task {
            do { try await control.powerOff() }
            catch {
                // During startup QMP may be absent. SIGTERM asks owned QEMU to exit and flush.
                if process.isRunning { process.terminate() }
            }
            let deadline = ProcessInfo.processInfo.systemUptime + 8
            while process.isRunning, ProcessInfo.processInfo.systemUptime < deadline {
                try? await Task.sleep(for: .milliseconds(100))
            }
            if process.isRunning {
                session.status = previous
                report("QEMU has not exited. The profile stays locked while it owns the disk.")
            }
        }
    }

    func perform(_ session: VMSession, action: @escaping @MainActor (RuntimeControl) async throws -> Void) {
        guard session.ready, !session.busy, let control = session.control, !quitting else { return }
        session.busy = true
        Task {
            defer { session.busy = false }
            do { try await action(control) }
            catch { report(error) }
        }
    }

    /// Next free port on a mux bus. Port 1 of usb-bus.4 belongs to USB
    /// storage media, so passthroughs there start at 2 and never collide.
    private func nextPassthroughPort(for bus: String, session: VMSession) -> String {
        var used = Set(session.passthroughs.filter { $0.bus == bus }.map(\.port))
        if bus == "usb-bus.4" { used.insert("1") }
        var n = 1
        while used.contains("\(n)") { n += 1 }
        return "\(n)"
    }

    private func nextPassthroughIDs(session: VMSession) -> (chardevID: String, deviceID: String) {
        let index = session.passthroughNextIndex
        session.passthroughNextIndex += 1
        return (GuestControl.indexedChardevID(index), GuestControl.indexedDeviceID(index))
    }

    // MARK: - Boot-time passthrough (Parallels-style)

    private struct LaunchUSBPrep {
        var devices: [LaunchPassthrough] = []
        var attached: [AttachedPassthrough] = []
        var socketDirs: [URL] = []
        var warnings: [String] = []
    }

    /// Resolve connect-at-launch entries and start their redir servers.
    /// Missing or unclaimable devices are skipped with a warning; the VM
    /// boots fine without them.
    private func prepareLaunchUSB(profile: VMProfile, session: VMSession) -> LaunchUSBPrep {
        var prep = LaunchUSBPrep()
        let entries = profile.usbDevices.filter(\.connectAtLaunch)
        guard !entries.isEmpty else { return prep }
        let libusb: [HostUSBDeviceInfo]
        do {
            libusb = try USBHostDiscovery.listDevices()
        } catch {
            prep.warnings.append("USB discovery failed at launch: \(error). Booting without remembered devices.")
            return prep
        }
        let accessories = usbPassthrough.accessories
        for entry in entries {
            if let dev = libusb.first(where: {
                $0.vendorID == entry.vendorID && $0.productID == entry.productID &&
                    (entry.serial.isEmpty || $0.serial == entry.serial)
            }) {
                do {
                    let ids = nextPassthroughIDs(session: session)
                    let dir = URL(fileURLWithPath: "/tmp/g5w-usb-\(UUID().uuidString)", isDirectory: true)
                    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: false,
                                                            attributes: [.posixPermissions: 0o700])
                    prep.socketDirs.append(dir)
                    let socket = dir.appendingPathComponent("usb-redir").path
                    let attachID = UUID()
                    let server = try LibUSBRedirServer(
                        socketPath: socket, device: dev,
                        onDisconnect: { [weak self, weak session] message in
                            Task { @MainActor [weak self, weak session] in
                                guard let self, let session else { return }
                                self.handlePassthroughDisconnect(session: session, id: attachID, errorMessage: message)
                            }
                        },
                        onLog: { message in NSLog("gen5w-usbredir: %@", message) }
                    )
                    let bus = dev.speed.targetBus
                    let port = nextPassthroughPort(for: bus, session: session)
                    prep.devices.append(LaunchPassthrough(socketPath: socket, chardevID: ids.chardevID,
                                                          deviceID: ids.deviceID, bus: bus, port: port))
                    prep.attached.append(AttachedPassthrough(
                        id: attachID, description: entry.displayName.isEmpty ? dev.displayName : entry.displayName,
                        backend: "libusb", server: server, chardevID: ids.chardevID, deviceID: ids.deviceID,
                        bus: bus, port: port, key: "launch:\(entry.id.uuidString)",
                        vendorID: dev.vendorID, productID: dev.productID, serial: dev.serial,
                        rememberedID: entry.id))
                } catch {
                    prep.warnings.append("USB \(entry.vidPid): \(error). Booting without it.")
                }
            } else if let item = accessories.first(where: {
                $0.vendorID == entry.vendorID && $0.productID == entry.productID
            }) {
                do {
                    let ids = nextPassthroughIDs(session: session)
                    let dir = URL(fileURLWithPath: "/tmp/g5w-usb-\(UUID().uuidString)", isDirectory: true)
                    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: false,
                                                            attributes: [.posixPermissions: 0o700])
                    prep.socketDirs.append(dir)
                    let socket = dir.appendingPathComponent("usb-redir").path
                    let attachID = UUID()
                    let server = try usbPassthrough.startSession(forAccessory: item.registryID, socketPath: socket) {
                        [weak self, weak session] message in
                        Task { @MainActor [weak self, weak session] in
                            guard let self, let session else { return }
                            self.handlePassthroughDisconnect(session: session, id: attachID, errorMessage: message)
                        }
                    }
                    let bus = server.speed.targetBus
                    let port = nextPassthroughPort(for: bus, session: session)
                    prep.devices.append(LaunchPassthrough(socketPath: socket, chardevID: ids.chardevID,
                                                          deviceID: ids.deviceID, bus: bus, port: port))
                    prep.attached.append(AttachedPassthrough(
                        id: attachID, description: entry.displayName.isEmpty ? item.displayName : entry.displayName,
                        backend: "AccessoryAccess", server: server, chardevID: ids.chardevID, deviceID: ids.deviceID,
                        bus: bus, port: port, key: "launch:\(entry.id.uuidString)",
                        vendorID: item.vendorID, productID: item.productID, rememberedID: entry.id))
                } catch {
                    prep.warnings.append("USB \(entry.vidPid): \(error). Booting without it.")
                }
            } else {
                // Not plugged in (or not yet re-enumerated after consent).
                // Parallels behavior: boot fine, without the device.
            }
        }
        return prep
    }

    // MARK: - Plug-in auto-attach (Parallels-style)

    private var usbPollTimer: Timer?
    private var lastLibUSBKeys = Set<String>()

    private func startUSBHotplugPoll() {
        usbPollTimer?.invalidate()
        usbPollTimer = Timer.scheduledTimer(withTimeInterval: 2.5, repeats: true) { [weak self] _ in
            Task { @MainActor [weak self] in self?.pollUSBHotplug() }
        }
    }

    private func autoAttachWanted() -> Bool {
        sessions.contains { session in
            guard let profile = profiles.first(where: { $0.id == session.key }) else { return false }
            return profile.usbDevices.contains(where: \.autoConnectOnPlug)
        }
    }

    private func pollUSBHotplug() {
        guard autoAttachWanted() else {
            if !lastLibUSBKeys.isEmpty { lastLibUSBKeys = [] }
            return
        }
        let devices: [HostUSBDeviceInfo]
        do { devices = try USBHostDiscovery.listDevices() } catch { return }
        let keys = Set(devices.map { "\($0.bus):\($0.address)" })
        let arrivals = keys.subtracting(lastLibUSBKeys)
        lastLibUSBKeys = keys
        guard !arrivals.isEmpty else { return }
        for device in devices where arrivals.contains("\(device.bus):\(device.address)") {
            autoAttachLibUSB(device)
        }
    }

    private func matchingSession(forVendor vendorID: UInt16, productID: UInt16, serial: String,
                                 key: String) -> (UUID, VMSession)? {
        for (id, session) in sessions {
            guard session.ready, !session.busy,
                  let profile = profiles.first(where: { $0.id == id }) else { continue }
            guard profile.usbDevices.contains(where: {
                $0.autoConnectOnPlug && $0.vendorID == vendorID && $0.productID == productID &&
                    ($0.serial.isEmpty || serial.isEmpty || $0.serial == serial)
            }) else { continue }
            if session.passthroughs.contains(where: { $0.key == key }) { continue }
            return (id, session)
        }
        return nil
    }

    private func autoAttachAccessory(_ registryID: UInt64) {
        guard let item = usbPassthrough.accessories.first(where: { $0.registryID == registryID }) else { return }
        guard let (_, session) = matchingSession(forVendor: item.vendorID, productID: item.productID,
                                                 serial: "", key: "aa:\(registryID)") else { return }
        attachAccessory(item, to: session, rememberedID: nil, key: "aa:\(registryID)")
    }

    private func autoAttachLibUSB(_ device: HostUSBDeviceInfo) {
        let key = "usb:\(device.bus):\(device.address)"
        guard let (_, session) = matchingSession(forVendor: device.vendorID, productID: device.productID,
                                                 serial: device.serial, key: key) else { return }
        attachLibUSBDevice(device, to: session, rememberedID: nil, key: key)
    }

    // MARK: - Remembered devices

    /// One-click "send this straight to the VM from now on": append the
    /// currently attached manual device to the profile's remembered list.
    /// Flags stay off; the user opts into auto behavior in VM Settings.
    func rememberAttachedDevice(session: VMSession) {
        guard let entry = session.lastManualDevice,
              let profileID = sessions.first(where: { $0.value === session })?.key,
              let index = profiles.firstIndex(where: { $0.id == profileID }) else { return }
        var profile = profiles[index]
        guard !profile.usbDevices.contains(where: {
            $0.vendorID == entry.vendorID && $0.productID == entry.productID && $0.serial == entry.serial
        }) else {
            report("\(entry.displayName) is already remembered for this VM.")
            return
        }
        profile.usbDevices.append(entry)
        var updated = profiles
        updated[index] = profile
        do {
            try persist(updated)
        } catch {
            report(error)
            return
        }
        report("\(entry.displayName) will stay listed under VM Settings → USB. Enable auto-connect there.")
    }

    func attachAccessory(_ item: AAAccessoryItem, to session: VMSession,
                         rememberedID: UUID? = nil, key: String? = nil) {
        guard let files = session.files else { return }
        perform(session) { control in
            let ids = self.nextPassthroughIDs(session: session)
            let index = session.passthroughNextIndex - 1
            let socketPath = files.usbRedir(index: index)
            let attachID = UUID()
            let redir = try self.usbPassthrough.startSession(forAccessory: item.registryID, socketPath: socketPath) { [weak self, weak session] message in
                Task { @MainActor [weak self, weak session] in
                    guard let self, let session else { return }
                    self.handlePassthroughDisconnect(session: session, id: attachID, errorMessage: message)
                }
            }
            do {
                let port = self.nextPassthroughPort(for: redir.speed.targetBus, session: session)
                try await control.attachPassthroughUSB(socketPath: socketPath, speed: redir.speed,
                                                        chardevID: ids.chardevID, deviceID: ids.deviceID, port: port)
                session.passthroughs.append(AttachedPassthrough(
                    id: attachID, description: item.displayName, backend: "AccessoryAccess",
                    server: redir, chardevID: ids.chardevID, deviceID: ids.deviceID,
                    bus: redir.speed.targetBus, port: port, key: key ?? "aa:\(item.registryID)",
                    vendorID: item.vendorID, productID: item.productID, rememberedID: rememberedID))
                session.lastManualDevice = USBRememberedDevice(vendorID: item.vendorID, productID: item.productID,
                                                                displayName: item.displayName)
            } catch {
                redir.stop()
                throw error
            }
        }
    }

    func attachLibUSBDevice(_ device: HostUSBDeviceInfo, to session: VMSession,
                            rememberedID: UUID? = nil, key: String? = nil) {
        guard let files = session.files else { return }
        perform(session) { control in
            let ids = self.nextPassthroughIDs(session: session)
            let index = session.passthroughNextIndex - 1
            let socketPath = files.usbRedir(index: index)
            let attachID = UUID()
            let redir = try LibUSBRedirServer(
                socketPath: socketPath,
                device: device,
                onDisconnect: { [weak self, weak session] message in
                    Task { @MainActor [weak self, weak session] in
                        guard let self, let session else { return }
                        self.handlePassthroughDisconnect(session: session, id: attachID, errorMessage: message)
                    }
                },
                onLog: { message in
                    NSLog("gen5w-usbredir: %@", message)
                }
            )
            do {
                let port = self.nextPassthroughPort(for: device.speed.targetBus, session: session)
                try await control.attachPassthroughUSB(socketPath: socketPath, speed: device.speed,
                                                        chardevID: ids.chardevID, deviceID: ids.deviceID, port: port)
                session.passthroughs.append(AttachedPassthrough(
                    id: attachID, description: device.displayName, backend: "libusb",
                    server: redir, chardevID: ids.chardevID, deviceID: ids.deviceID,
                    bus: device.speed.targetBus, port: port, key: key ?? "usb:\(device.bus):\(device.address)",
                    vendorID: device.vendorID, productID: device.productID, serial: device.serial,
                    rememberedID: rememberedID))
                session.lastManualDevice = USBRememberedDevice(vendorID: device.vendorID, productID: device.productID,
                                                                serial: device.serial, displayName: device.displayName)
            } catch {
                redir.stop()
                throw error
            }
        }
    }

    func detachPassthrough(from session: VMSession, id: UUID) {
        guard let attached = session.passthroughs.first(where: { $0.id == id }) else { return }
        perform(session) { control in
            try await control.detachPassthrough(chardevID: attached.chardevID, deviceID: attached.deviceID)
            attached.server.stop()
            session.passthroughs.removeAll(where: { $0.id == id })
        }
    }

    /// Eject one passthrough by its dedupe key (used for disconnect cleanup).
    func detachPassthrough(from session: VMSession, key: String) {
        guard let attached = session.passthroughs.first(where: { $0.key == key }) else { return }
        detachPassthrough(from: session, id: attached.id)
    }

    func detachStorage(from session: VMSession) {
        perform(session) { control in
            try await control.detachStorage()
            session.usbSlot = nil
        }
    }

    private func handlePassthroughDisconnect(session: VMSession, id: UUID, errorMessage: String?) {
        guard let attached = session.passthroughs.first(where: { $0.id == id }) else { return }
        attached.server.stop()
        session.passthroughs.removeAll(where: { $0.id == id })
        if session.ready, let _ = session.control {
            Task {
                try? await session.control?.detachPassthrough(chardevID: attached.chardevID, deviceID: attached.deviceID)
            }
        }
        if let errorMessage {
            report(errorMessage)
        }
    }

    func prepareQuit() async -> Bool {
        quitting = true
        let deadline = ProcessInfo.processInfo.systemUptime + 20
        while !sessions.isEmpty, ProcessInfo.processInfo.systemUptime < deadline {
            for session in sessions.values { powerOff(session) }
            try? await Task.sleep(for: .milliseconds(200))
        }
        if sessions.isEmpty { return true }
        quitting = false
        report("A VM is still starting or stopping. Quit again when it has powered off.")
        return false
    }
}
