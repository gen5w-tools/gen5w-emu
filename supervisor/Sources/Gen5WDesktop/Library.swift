import Gen5WRemote
import Gen5WService
import AppKit
import AVFoundation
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
    @Published var debugger = false
    var run: UUID?
    var files: RuntimeFiles?
    var control: RuntimeControl?
    var usbSocketDirs: [URL] = []
    var lastManualDevice: USBRememberedDevice?
    var passthroughNextIndex = 0
    var hasUSB: Bool { usbSlot != nil || !passthroughs.isEmpty }

    var paused: Bool { ["paused", "prelaunch", "debug", "restore-vm"].contains(status) }
    var ready: Bool {
        !["Preparing", "starting", "stopping", "unreachable", "restore-vm", "inmigrate"].contains(status) && control != nil
    }
}

@MainActor
final class VMLibrary: ObservableObject {
    let appSettings: AppSettingsStore
    let usbPassthrough = USBPassthroughManager()
    @Published private(set) var profiles: [VMProfile] = []
    @Published private(set) var sessions: [UUID: VMSession] = [:]
    @Published private(set) var failures: [UUID: String] = [:]
    @Published private(set) var lastLogs: [UUID: RuntimeFiles] = [:]
    @Published private(set) var savedStates: [UUID: [SavedState]] = [:]
    @Published var error: String?
    @Published private(set) var canEdit = true
    private var pendingStarts = Set<UUID>()
    private let client: SupervisorClient
    private var subscription: Task<Void, Never>?
    private var savedStateRefreshes: [UUID: UUID] = [:]
    private var settingsObserver: AnyCancellable?

    init(appSettings: AppSettingsStore = AppSettingsStore(), supervisor: SupervisorClient? = nil) {
        self.appSettings = appSettings
        let bundled = DesktopPaths.helpers.appendingPathComponent("gen5w")
        let sibling = Bundle.main.executableURL?.deletingLastPathComponent().appendingPathComponent("gen5w")
        client = supervisor ?? SupervisorClient(executable: FileManager.default.isExecutableFile(atPath: bundled.path) ? bundled : sibling)
        subscribe()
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

    deinit { subscription?.cancel() }

    func save(_ profile: VMProfile) throws {
        guard canEdit, sessions[profile.id] == nil else {
            throw Failure("Power off the VM before editing its profile.")
        }
        var updated = profile
        updated.name = profile.name.trimmingCharacters(in: .whitespacesAndNewlines)
        let operation: VMOperation = profiles.contains(where: { $0.id == updated.id }) ? .update : .create
        _ = try client.raw(VMRequest(operation, vm: updated.id.uuidString,
                                     arguments: ["profile": jsonObject(updated)]))
        try refreshLibrary()
    }

    func remove(_ profile: VMProfile) {
        guard sessions[profile.id] == nil, canEdit else { return }
        do {
            _ = try client.raw(VMRequest(.delete, vm: profile.id.uuidString))
            try refreshLibrary()
        } catch { report(error) }
    }

    func fork(_ profile: VMProfile, name: String) {
        let client = self.client
        Task {
            do {
                try await Task.detached {
                    _ = try client.raw(VMRequest(.fork, vm: profile.id.uuidString, arguments: ["name": name]),
                                       timeout: 600)
                }.value
            } catch { report(error) }
        }
    }

    func resetOTP(_ profile: VMProfile) throws {
        guard sessions[profile.id] == nil, canEdit else {
            throw Failure("Power off the VM before resetting its OTP.")
        }
        _ = try client.raw(VMRequest(.resetOTP, vm: profile.id.uuidString))
    }

    private var appliedEpoch: UUID?
    private var appliedRevision: UInt64 = 0

    private func refreshLibrary() throws {
        apply(try client.call(VMRequest(.list), as: LibrarySnapshot.self))
    }

    private func subscribe() {
        let client = self.client
        subscription = Task { [weak self] in
            var previous: LibrarySnapshot?
            while !Task.isCancelled {
                do {
                    let cursor = previous
                    let snapshot: LibrarySnapshot = try await Task.detached(priority: .utility) {
                        if let cursor {
                            return try client.call(VMRequest(.changes, arguments: [
                                "epoch": cursor.epoch.uuidString, "revision": cursor.revision
                            ]), timeout: 20)
                        }
                        return try client.call(VMRequest(.list))
                    }.value
                    guard let self else { return }
                    self.apply(snapshot)
                    self.canEdit = true
                    previous = snapshot
                } catch {
                    guard let self else { return }
                    if self.canEdit { self.report("Could not reach the VM supervisor. \(error)") }
                    self.canEdit = false
                    previous = nil
                    try? await Task.sleep(for: .seconds(1))
                }
            }
        }
    }

    private func apply(_ snapshot: LibrarySnapshot) {
        if appliedEpoch == snapshot.epoch && snapshot.revision < appliedRevision { return }
        appliedEpoch = snapshot.epoch
        appliedRevision = snapshot.revision
        let updated = snapshot.vms.map(\.profile)
        if updated != profiles { profiles = updated }
        let ids = Set(updated.map(\.id))
        let inactiveFailures = failures.filter { ids.contains($0.key) }
        if inactiveFailures != failures { failures = inactiveFailures }
        for id in Array(sessions.keys) where !ids.contains(id) && !pendingStarts.contains(id) {
            clearSession(id)
        }
        for vm in snapshot.vms where !pendingStarts.contains(vm.profile.id) {
            apply(vm)
        }
    }

    private func apply(_ state: VMStatus) {
        let id = state.profile.id
        let failure = state.status == "failed" ? state.error ?? "The VM worker exited." : nil
        if failures[id] != failure { failures[id] = failure }
        if let files = state.files, lastLogs[id]?.logs != files.logs || lastLogs[id]?.firmwareMicom != files.firmwareMicom {
            lastLogs[id] = files
        }
        if !state.active {
            let wasActive = sessions[id] != nil
            clearSession(id)
            if wasActive {
                refreshSavedStates(state.profile)
                if let error = state.error { report(error) }
            }
            return
        }
        if let old = sessions[id]?.run, old != state.run { clearSession(id) }
        let session = sessions[id] ?? VMSession()
        session.run = state.run
        let debugger = (state.effectiveProfile ?? state.profile).debugger
        if session.debugger != debugger { session.debugger = debugger }
        if let files = state.files, let run = state.run, state.qemuStatus != nil, session.control == nil {
            session.files = files
            session.control = RuntimeControl(files, client: client, vm: id, run: run)
        }
        if let media = state.usbStorage {
            if session.usbSlot?.path != media.path || session.usbSlot?.folder != media.folder {
                session.usbSlot = USBMedium(path: media.path, folder: media.folder)
            }
        } else if state.qemuStatus != nil && session.usbSlot != nil {
            session.usbSlot = nil
        }
        let observed = state.active && ["starting", "stopping", "unreachable"].contains(state.status) ? state.status : (state.qemuStatus ?? state.status)
        if session.status != observed { session.status = observed }
        if sessions[id] == nil { sessions[id] = session }
    }

    private func clearSession(_ id: UUID) {
        guard let session = sessions.removeValue(forKey: id) else { return }
        for attached in session.passthroughs { attached.server.stop() }
        for dir in session.usbSocketDirs { try? FileManager.default.removeItem(at: dir) }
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
        guard sessions[profile.id] == nil, !pendingStarts.contains(profile.id) else { return }
        guard !profile.machineImage.isEmpty else {
            report("Choose a combined eMMC machine image in VM Settings → Disks before starting this VM.")
            return
        }
        guard appSettings.canEdit else {
            report(appSettings.error ?? "App settings are unavailable.")
            return
        }
        let session = VMSession()
        sessions[profile.id] = session
        pendingStarts.insert(profile.id)
        let launchUSB = prepareLaunchUSB(profile: profile, session: session)
        let devices = launchUSB.devices
        session.passthroughs = launchUSB.attached
        session.usbSocketDirs = launchUSB.socketDirs
        let client = self.client
        Task {
            defer { pendingStarts.remove(profile.id) }
            do {
                if profile.rearCamera?.source == .device,
                   Bundle.main.object(forInfoDictionaryKey: "NSCameraUsageDescription") != nil,
                   AVCaptureDevice.authorizationStatus(for: .video) == .notDetermined {
                    _ = await AVCaptureDevice.requestAccess(for: .video)
                }
                if profile.microphoneSource != nil { await Microphone.requestAccess() }
                let state: VMStatus = try await Task.detached(priority: .userInitiated) {
                    var arguments: [String: Any] = ["passthrough": try jsonObject(devices)]
                    arguments["restore"] = restore
                    return try client.call(VMRequest(.start, vm: profile.id.uuidString, arguments: arguments))
                }.value
                session.run = state.run
                apply(state)
                for warning in launchUSB.warnings { report(warning) }
            } catch {
                clearSession(profile.id)
                report(error)
            }
        }
    }

    func refreshSavedStates(_ profile: VMProfile) {
        guard sessions[profile.id] == nil, appSettings.canEdit else { return }
        let client = self.client
        let refresh = UUID()
        savedStateRefreshes[profile.id] = refresh
        Task {
            do {
                let states = try await Task.detached(priority: .utility) {
                    try client.call(VMRequest(.checkpoint, vm: profile.id.uuidString, arguments: ["action": "list"]),
                                    as: [SavedState].self)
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

    func removeSavedState(_ profile: VMProfile, named tag: String) {
        guard sessions[profile.id] == nil, canEdit else { return }
        let client = self.client
        Task {
            do {
                _ = try await Task.detached(priority: .userInitiated) {
                    try client.raw(VMRequest(.checkpoint, vm: profile.id.uuidString,
                                             arguments: ["action": "rm", "name": tag]), timeout: 620)
                }.value
                guard sessions[profile.id] == nil else { return }
                savedStates[profile.id]?.removeAll { $0.name == tag }
                refreshSavedStates(profile)
            } catch { report(error) }
        }
    }

    func powerOff(_ session: VMSession) {
        guard let id = sessions.first(where: { $0.value === session })?.key, let run = session.run,
              !session.busy, session.status != "stopping" else { return }
        let client = self.client
        session.busy = true
        Task {
            defer { session.busy = false }
            do {
                _ = try await Task.detached {
                    try client.raw(VMRequest(.stop, vm: id.uuidString, run: run))
                }.value
            } catch { report(error) }
        }
    }

    func perform(_ session: VMSession, action: @escaping @MainActor (RuntimeControl) async throws -> Void) {
        guard session.ready, !session.busy, let control = session.control else { return }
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
        guard let entry = session.lastManualDevice, let run = session.run,
              let profileID = sessions.first(where: { $0.value === session })?.key else { return }
        do {
            _ = try client.raw(VMRequest(.rememberUSB, vm: profileID.uuidString, run: run,
                                         arguments: ["device": jsonObject(entry)]))
            try refreshLibrary()
        } catch { report(error) }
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

    /// Attach a device a macOS driver has claimed (visible via IOKit
    /// enumeration, but neither AccessoryAccess nor libusb can capture it)
    /// by launching the bundled privileged helper elevated. The helper
    /// captures the device with .deviceCapture as root — no special
    /// entitlement or Apple review needed — and serves the same usbredir
    /// socket QEMU connects to for the other backends.
    func attachClaimedDevice(_ device: IOKitUSBDeviceInfo, to session: VMSession) {
        guard let files = session.files else { return }
        perform(session) { control in
            let ids = self.nextPassthroughIDs(session: session)
            let index = session.passthroughNextIndex - 1
            let socketPath = files.usbRedir(index: index)
            let pidFile = socketPath + ".helper.pid"
            let logFile = socketPath + ".helper.log"
            let releaseFile = socketPath + ".release"
            let helper = DesktopPaths.helpers.appendingPathComponent("gen5w-usbhelper").path
            guard FileManager.default.isExecutableFile(atPath: helper) else {
                throw Failure("Privileged USB helper is missing from this build (gen5w-usbhelper).")
            }
            // A crashed helper leaves its socket/pid files behind; remove
            // them so readiness polling below only sees this launch's files.
            for stale in [socketPath, pidFile, releaseFile] {
                try? FileManager.default.removeItem(atPath: stale)
            }
            try Self.launchPrivilegedHelper(helper: helper, vidPid: device.vidPid,
                                            socketPath: socketPath, pidFile: pidFile,
                                            releaseFile: releaseFile, logFile: logFile)
            // The pid file is written after the helper's server is listening.
            let deadline = Date().addingTimeInterval(30)
            while !(FileManager.default.fileExists(atPath: socketPath)
                        && FileManager.default.fileExists(atPath: pidFile)) {
                if Date() > deadline {
                    let log = (try? String(contentsOf: URL(fileURLWithPath: logFile), encoding: .utf8)) ?? ""
                    throw Failure("Privileged USB helper did not start. Log: \(log)")
                }
                try await Task.sleep(nanoseconds: 200_000_000)
            }
            let attachID = UUID()
            let redir = ProcessUSBRedirSession(
                socketPath: socketPath, speed: device.speed, deviceDescription: device.displayName,
                pidFile: pidFile) { [weak self, weak session] message in
                    Task { @MainActor [weak self, weak session] in
                        guard let self, let session else { return }
                        self.handlePassthroughDisconnect(session: session, id: attachID, errorMessage: message)
                    }
                }
            do {
                let port = self.nextPassthroughPort(for: device.speed.targetBus, session: session)
                try await control.attachPassthroughUSB(socketPath: socketPath, speed: device.speed,
                                                        chardevID: ids.chardevID, deviceID: ids.deviceID, port: port)
                session.passthroughs.append(AttachedPassthrough(
                    id: attachID, description: device.displayName, backend: "privileged-helper",
                    server: redir, chardevID: ids.chardevID, deviceID: ids.deviceID,
                    bus: device.speed.targetBus, port: port,
                    key: "claimed:\(String(format: "%08x", device.locationID))",
                    vendorID: device.vendorID, productID: device.productID, serial: device.serial))
                session.lastManualDevice = USBRememberedDevice(vendorID: device.vendorID, productID: device.productID,
                                                                displayName: device.displayName)
            } catch {
                redir.stop()
                throw error
            }
        }
    }

    /// Launch the helper elevated. `osascript ... with administrator
    /// privileges` shows the system admin-auth dialog; the helper itself
    /// backgrounds (`&`) and logs to `logFile`. Works for local
    /// ad-hoc/developer-signed builds where SMAppService registration of a
    /// privileged helper is not available.
    private static func launchPrivilegedHelper(helper: String, vidPid: String, socketPath: String,
                                               pidFile: String, releaseFile: String, logFile: String) throws {
        func shellQuote(_ value: String) -> String {
            "'" + value.replacingOccurrences(of: "'", with: "'\\''") + "'"
        }
        let parentPID = ProcessInfo.processInfo.processIdentifier
        let command = "\(shellQuote(helper)) capture --vidpid \(vidPid) --socket \(shellQuote(socketPath)) "
            + "--pid-file \(shellQuote(pidFile)) --release-file \(shellQuote(releaseFile)) "
            + "--uid \(getuid()) --parent-pid \(parentPID) </dev/null >>\(shellQuote(logFile)) 2>&1 &"
        let escaped = command
            .replacingOccurrences(of: "\\", with: "\\\\")
            .replacingOccurrences(of: "\"", with: "\\\"")
        let script = "do shell script \"\(escaped)\" with administrator privileges"
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
        process.arguments = ["-e", script]
        let stderr = Pipe()
        process.standardError = stderr
        try process.run()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else {
            let message = String(data: stderr.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
            throw Failure("Privileged helper launch was cancelled or failed. \(message)")
        }
    }

    func detachPassthrough(from session: VMSession, id: UUID) {
        guard let attached = session.passthroughs.first(where: { $0.id == id }) else { return }
        perform(session) { control in
            // Stop first: sets the session's suppress flag before QMP
            // detach closes the socket and the backend process exits,
            // so a user-initiated eject does not report an error popup.
            attached.server.stop()
            try await control.detachPassthrough(chardevID: attached.chardevID, deviceID: attached.deviceID)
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

}
