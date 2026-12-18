import Gen5WService
import Gen5WCore
import AppKit
import GhosttyTerminal
import SwiftUI
import UniformTypeIdentifiers

struct LibraryView: View {
    @ObservedObject var library: VMLibrary
    @State private var selection: UUID?
    @State private var editor: VMProfile?
    @State private var buildingFirmware = false
    @State private var builtProfile: VMProfile?
    @State private var removing: VMProfile?

    private var selected: VMProfile? { library.profiles.first { $0.id == selection } }

    var body: some View {
        NavigationSplitView {
            List(selection: $selection) {
                ForEach(library.profiles) { profile in
                    ProfileRow(profile: profile, session: library.sessions[profile.id],
                               failed: library.failures[profile.id] != nil)
                        .tag(profile.id)
                        .contextMenu {
                            Button("Edit Profile…") {
                                selection = profile.id
                                editor = profile
                            }
                            .disabled(library.sessions[profile.id] != nil || !library.canEdit)
                            Button("Open Log Folder") {
                                if let folder = library.logFolder(for: profile) {
                                    NSWorkspace.shared.open(folder)
                                }
                            }
                            .disabled(library.logFolder(for: profile) == nil)
                            Button("Fork VM") {
                                library.fork(profile, name: profile.name + " Copy")
                            }
                            .disabled(library.sessions[profile.id] != nil || !library.canEdit || profile.overlay.isEmpty)
                            Divider()
                            Button("Remove Profile…", role: .destructive) {
                                removing = profile
                            }
                            .disabled(library.sessions[profile.id] != nil || !library.canEdit)
                        }
                }
            }
            .navigationSplitViewColumnWidth(min: 200, ideal: 235, max: 330)
            .safeAreaInset(edge: .bottom, spacing: 0) {
                VStack(spacing: 0) {
                    Divider()
                    HStack {
                        Label("\(library.sessions.count) active", systemImage: "circle.fill")
                            .font(.caption)
                            .foregroundStyle(library.sessions.isEmpty ? Color.secondary : Color.green)
                            .accessibilityLabel("\(library.sessions.count) active VMs")
                        Spacer()
                        Button { editor = VMProfile() } label: {
                            Image(systemName: "plus").frame(width: 20, height: 20)
                        }
                        .help("New VM")
                        .accessibilityLabel("New VM")
                        .disabled(!library.canEdit)
                    }
                    .padding(14)
                    .background(.bar)
                }
            }
        } detail: {
            if let profile = selected {
                VMDetail(library: library, profile: profile, session: library.sessions[profile.id]) {
                    editor = profile
                }
                .id(profile.id)
            } else {
                VStack(spacing: 14) {
                    Image(systemName: "display").font(.system(size: 42, weight: .light)).foregroundStyle(.secondary)
                    Text(library.profiles.isEmpty ? "Create your first VM" : "Select a VM")
                        .font(.title2.weight(.semibold))
                    if library.profiles.isEmpty {
                        Button("New VM…") { editor = VMProfile() }
                            .buttonStyle(.borderedProminent)
                            .disabled(!library.canEdit)
                    }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .navigationTitle("Gen5W Emulator")
            }
        }
        .toolbar {
            ToolbarItem(placement: .primaryAction) {
                Button { buildingFirmware = true } label: { Label("New Base VM Image…", systemImage: "internaldrive") }
                    .labelStyle(.titleAndIcon)
            }
            ToolbarItem(placement: .primaryAction) {
                Button { editor = VMProfile() } label: { Label("New VM", systemImage: "plus") }
                    .labelStyle(.titleAndIcon)
                    .disabled(!library.canEdit)
            }
            ToolbarItem(placement: .primaryAction) {
                Button {
                    try? FileManager.default.createDirectory(at: DesktopPaths.logs, withIntermediateDirectories: true)
                    NSWorkspace.shared.open(DesktopPaths.logs)
                } label: {
                    Label("Open Logs Folder", systemImage: "folder")
                }
                .labelStyle(.titleAndIcon)
                .help(DesktopPaths.logs.path)
            }
        }
        .onAppear { if selection == nil { selection = library.profiles.first?.id } }
        .sheet(isPresented: $buildingFirmware, onDismiss: {
            if let builtProfile { editor = builtProfile }
            builtProfile = nil
        }) {
            FirmwareBuilder(bootROM: library.appSettings.settings.bootROM) { image in
                var profile = VMProfile()
                profile.machineImage = image.appendingPathComponent("emmc.qcow2").path
                profile.overlay = image.deletingLastPathComponent()
                    .appendingPathComponent("VM-\(profile.id.uuidString)-overlay.qcow2").path
                let otp = image.appendingPathComponent("OTP.bin")
                if FileManager.default.fileExists(atPath: otp.path) {
                    // Seed only the profile-owned VM OTP. The builder's file stays unchanged.
                    profile.otp = otp.path
                }
                builtProfile = profile
            }
        }
        .sheet(item: $editor) { profile in
            ProfileEditor(profile: profile, editable: library.sessions[profile.id] == nil && library.canEdit,
                          storageDirectory: library.appSettings.settings.storageDirectory, save: { edited in
                try library.save(edited)
                selection = edited.id
                library.refreshSavedStates(edited)
                editor = nil
            }, resetOTP: { profile in
                try library.resetOTP(profile)
            }, usbPassthrough: library.usbPassthrough)
        }
        .alert("Gen5W Emulator", isPresented: Binding(
            get: { library.error != nil },
            set: { if !$0 { library.error = nil } }
        )) {
            Button("OK", role: .cancel) { library.error = nil }
        } message: {
            Text(library.error ?? "")
        }
        .confirmationDialog("Remove this VM profile?", isPresented: Binding(
            get: { removing != nil },
            set: { if !$0 { removing = nil } }
        ), presenting: removing) { profile in
            Button("Remove Profile", role: .destructive) {
                library.remove(profile)
                selection = library.profiles.first?.id
            }
        } message: { _ in
            Text("Your eMMC images, overlay, OTP and logs will stay on disk.")
        }
    }
}

private struct ProfileRow: View {
    let profile: VMProfile
    let session: VMSession?
    let failed: Bool

    var body: some View {
        if let session {
            LiveProfileRow(profile: profile, session: session)
        } else {
            Label {
                Text(profile.name).lineLimit(1)
            } icon: {
                Image(systemName: failed ? "exclamationmark.circle.fill" : "display")
                    .foregroundStyle(failed ? Color.red : Color.secondary)
            }
            .padding(.vertical, 4)
            .accessibilityLabel("\(profile.name), \(failed ? "Failed" : "Powered off")")
        }
    }
}

private struct LiveProfileRow: View {
    let profile: VMProfile
    @ObservedObject var session: VMSession

    var body: some View {
        Label {
            Text(profile.name).lineLimit(1)
        } icon: {
            Image(systemName: symbolName)
                .foregroundStyle(symbolColor)
        }
        .padding(.vertical, 4)
        .accessibilityLabel("\(profile.name), \(vmStatusText(session.status))")
    }

    private var symbolName: String {
        if session.paused { "pause.circle.fill" }
        else if session.status == "running" { "play.circle.fill" }
        else { "hourglass" }
    }

    private var symbolColor: Color {
        if session.paused { .orange }
        else if session.status == "running" { .green }
        else { .secondary }
    }
}

private struct VMDetail: View {
    @ObservedObject var library: VMLibrary
    let profile: VMProfile
    let session: VMSession?
    let inspect: () -> Void
    @State private var removingState: SavedState?

    var body: some View {
        if let session {
            ActiveVM(library: library, profile: profile, session: session, inspect: inspect)
        } else {
            VStack(spacing: 0) {
                VStack(spacing: 14) {
                    Image(systemName: "power").font(.system(size: 38, weight: .light))
                        .foregroundStyle(.secondary)
                    Button { library.start(profile) } label: {
                        Label("Start VM", systemImage: "play.fill")
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.large)
                    .disabled(!library.canEdit || profile.machineImage.isEmpty)
                    if profile.machineImage.isEmpty {
                        Text("Choose a combined eMMC machine image and writable overlay in VM Settings → Disks.")
                            .font(.callout)
                            .foregroundStyle(.secondary)
                            .multilineTextAlignment(.center)
                            .padding(.horizontal)
                    }
                    let states = library.savedStates[profile.id] ?? []
                    if !states.isEmpty {
                        Divider().padding(.vertical, 4)
                        Text("Start from a saved state — skip the guest boot")
                            .font(.headline)
                        List(states) { state in
                            VStack(alignment: .leading, spacing: 4) {
                                HStack {
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(state.name).font(.body.weight(.medium))
                                        Text([
                                            state.date?.formatted(date: .abbreviated, time: .shortened),
                                            state.size > 0 ? ByteCountFormatter.string(fromByteCount: state.size, countStyle: .file) : nil,
                                        ].compactMap { $0 }.joined(separator: " · "))
                                        .font(.caption).foregroundStyle(.secondary)
                                    }
                                    Spacer()
                                    Button("Start") { library.start(profile, restore: state.name) }
                                        .disabled(!library.canEdit || state.compatibility == .incompatible)
                                    Button("Delete…", role: .destructive) { removingState = state }
                                        .disabled(!library.canEdit)
                                }
                                ForEach(state.warnings, id: \.self) { warning in
                                    Label(warning, systemImage: "questionmark.circle")
                                        .font(.caption).foregroundStyle(.secondary)
                                        .fixedSize(horizontal: false, vertical: true)
                                }
                                ForEach(state.issues, id: \.self) { issue in
                                    Label(issue, systemImage: "xmark.circle")
                                        .font(.caption).foregroundStyle(.red)
                                        .fixedSize(horizontal: false, vertical: true)
                                }
                            }
                            .padding(.vertical, 4)
                        }
                        .listStyle(.plain)
                        .frame(minHeight: 90, maxHeight: 210)
                    }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .task(id: "\(profile.id.uuidString)|\(library.appSettings.settings.bootROM)") {
                    library.refreshSavedStates(profile)
                }
                Divider()
                HStack {
                    if let files = library.lastLogs[profile.id] {
                        UARTMenu(id: profile.id, library: library)
                        Button("Show Logs") { NSWorkspace.shared.open(files.logs) }
                    }
                    Spacer()
                    Button("Edit Profile…", action: inspect)
                        .disabled(!library.canEdit)
                }
                .padding(14)
                .background(.bar)
            }
            .navigationTitle(profile.name)
            .navigationSubtitle(library.failures[profile.id] == nil ? "Powered off" : "Failed")
            .confirmationDialog("Delete this saved state?", isPresented: Binding(
                get: { removingState != nil },
                set: { if !$0 { removingState = nil } }
            ), presenting: removingState) { state in
                Button("Delete Saved State", role: .destructive) {
                    library.removeSavedState(profile, named: state.name)
                }
            } message: { state in
                Text("‘\(state.name)’ will be permanently deleted. The VM's current disk contents will not change.")
            }
        }
    }
}

private func vmStatusText(_ raw: String) -> String {
    switch raw {
    case "running": "Running"
    case "starting": "Starting"
    case "stopping": "Powering off"
    case "unreachable": "Control unavailable"
    case "prelaunch": "Paused at reset"
    case "debug": "Stopped in debugger"
    case "paused": "Paused"
    case "restore-vm": "Restoring saved state…"
    default: raw
    }
}

private struct ActiveVM: View {
    @ObservedObject var library: VMLibrary
    let profile: VMProfile
    @ObservedObject var session: VMSession
    let inspect: () -> Void
    @Environment(\.openWindow) private var openWindow
    @State private var showSnapshot = false
    @State private var restoreSnapshot = false
    @State private var snapshotName = ""
    @State private var confirmOff = false
    @State private var showADBStatus = false
    @State private var adbSocket: USBADBSocket?

    var body: some View {
        VStack(spacing: 0) {
            GuestDisplay(control: session.control)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            Divider()
            HStack(spacing: 12) {
                Button(session.paused ? "Resume" : "Pause") {
                    let shouldPause = !session.paused
                    library.perform(session) { try await $0.setPaused(shouldPause) }
                }
                .disabled(!session.ready || session.busy)
                Button("Power Off…") { confirmOff = true }
                    .disabled(session.run == nil || session.busy || session.status == "stopping")
                ActiveVMUSBMenu(library: library, session: session,
                                showADB: { adbSocket = $0; showADBStatus = true })
                .fixedSize()
                .disabled(!session.ready || session.busy)
                UARTMenu(id: profile.id, library: library)
                    .disabled(session.files == nil)
                if let files = session.files, files.firmwareMicom {
                    Menu("MICOM") {
                        Button("Assert Wake Switches") {
                            library.perform(session) { try await $0.setMicomWakeInputs(true) }
                        }
                        Button("Release Wake Switches") {
                            library.perform(session) { try await $0.setMicomWakeInputs(false) }
                        }
                        Button("Show Vehicle State Folder") { NSWorkspace.shared.open(files.micomOutput) }
                    }
                    .fixedSize()
                    .disabled(!session.ready || session.busy)
                }
                Menu {
                    Button("CPU Registers") { openWindow(value: profile.id) }
                    Button("Save State…") { promptSnapshot(restore: false) }
                        .disabled(session.busy || session.hasUSB)
                    Button("Restore State…") { promptSnapshot(restore: true) }
                        .disabled(session.busy || session.hasUSB)
                    if session.debugger, let files = session.files {
                        Button("Copy GDB Connect Command") {
                            NSPasteboard.general.clearContents()
                            NSPasteboard.general.setString("target extended-remote \(files.gdb)", forType: .string)
                        }
                    }
                    if let files = session.files {
                        Button("Show Logs") { NSWorkspace.shared.open(files.logs) }
                    }
                } label: { Label("Debug", systemImage: "ladybug") }
                .fixedSize()
                .disabled(!session.ready)
                Spacer()
                Button("Inspect Profile…", action: inspect)
            }
            .padding(14)
            .background(.bar)
        }
        .navigationTitle(profile.name)
        .navigationSubtitle(vmStatusText(session.status))
        .alert(restoreSnapshot ? "Restore State" : "Save State", isPresented: $showSnapshot) {
            TextField("State name", text: $snapshotName)
            Button("Cancel", role: .cancel) {}
            Button(restoreSnapshot ? "Restore" : "Save", role: restoreSnapshot ? .destructive : nil) {
                let name = snapshotName.trimmingCharacters(in: .whitespacesAndNewlines)
                let restore = restoreSnapshot
                library.perform(session) { control in
                    try await control.snapshot(named: name, restore: restore)
                }
            }
            .disabled(snapshotName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
        } message: {
            if restoreSnapshot {
                Text("Restoring replaces the current machine and eMMC state with the named save.")
            } else {
                Text("Choose a name for this machine and eMMC state.")
            }
        }
        .confirmationDialog("Power off \(profile.name)?", isPresented: $confirmOff) {
            Button("Power Off", role: .destructive) { library.powerOff(session) }
        } message: {
            Text("This is equivalent to removing power. The eMMC overlay is kept.")
        }
        .alert("USB ADB", isPresented: $showADBStatus) {
            if let adbSocket {
                Button("Copy Connect Command") {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString("adb connect \(adbSocket.address)", forType: .string)
                }
            }
            Button("OK", role: .cancel) {}
        } message: {
            if let adbSocket {
                Text(adbSocket.connected
                    ? "A virtual USB cable is connected to \(adbSocket.address)."
                    : "Run adb connect \(adbSocket.address) and approve the host key in Android. The guest must already have USB debugging enabled, for example by starting adbd through its UART console.")
            } else {
                Text("Rebuild the QEMU runtime to use USB ADB with this VM.")
            }
        }
    }

    private func promptSnapshot(restore: Bool) {
        restoreSnapshot = restore
        snapshotName = ""
        showSnapshot = true
    }
}

private struct ActiveVMUSBMenu: View {
    @ObservedObject var library: VMLibrary
    @ObservedObject var session: VMSession
    var showADB: (USBADBSocket?) -> Void
    @State private var confirmEjectStorage = false
    @State private var ejectPassthroughID: UUID?

    var body: some View {
        Menu {
            if let medium = session.usbSlot {
                Text("Attached: \(URL(fileURLWithPath: medium.path).lastPathComponent)")
                Button("Eject USB Storage…") { confirmEjectStorage = true }
                Divider()
            }
            ForEach(session.passthroughs) { attached in
                Text("Attached: \(attached.description) [\(attached.backend)]")
                Button("Eject \(attached.description)…") { ejectPassthroughID = attached.id }
            }
            if !session.passthroughs.isEmpty {
                Divider()
            }
            if session.usbSlot == nil {
                Button("Attach Read-only IMG…") { selectUSB(folder: false) }
                Button("Attach Host Folder…") { selectUSB(folder: true) }
                Divider()
            }
            HostUSBMenu(library: library, session: session, usbPassthrough: library.usbPassthrough)
            if session.lastManualDevice != nil {
                Divider()
                Button("Remember Attached Device…") {
                    library.rememberAttachedDevice(session: session)
                }
            }
            Divider()
            Button("USB ADB…") {
                library.perform(session) {
                    showADB(try await $0.usbADB())
                }
            }
        } label: {
            Label(session.hasUSB ? "USB · Attached" : "USB", systemImage: "externaldrive")
        }
        .confirmationDialog("Eject the attached USB storage?", isPresented: $confirmEjectStorage) {
            Button("Eject", role: .destructive) {
                library.detachStorage(from: session)
            }
        } message: {
            Text("Unmount the USB device in Android first if it is in use.")
        }
        .confirmationDialog(
            ejectTitle,
            isPresented: Binding(
                get: { ejectPassthroughID != nil },
                set: { if !$0 { ejectPassthroughID = nil } }
            )
        ) {
            Button("Eject", role: .destructive) {
                if let id = ejectPassthroughID {
                    library.detachPassthrough(from: session, id: id)
                }
                ejectPassthroughID = nil
            }
        } message: {
            Text("Unmount the USB device in Android first if it is in use.")
        }
    }

    private var ejectTitle: String {
        if let id = ejectPassthroughID,
           let attached = session.passthroughs.first(where: { $0.id == id }) {
            return "Eject \(attached.description)?"
        }
        return "Eject the USB device?"
    }

    private func selectUSB(folder: Bool) {
        let panel = NSOpenPanel()
        panel.canChooseFiles = !folder
        panel.canChooseDirectories = folder
        panel.message = folder ? "Choose a dedicated folder for a writable USB drive. Keep host apps from editing it until you eject it." : "Choose a raw disk image containing an Android-readable filesystem."
        if !folder { panel.allowedContentTypes = [.init(filenameExtension: "img") ?? .data, .init(filenameExtension: "raw") ?? .data] }
        guard panel.runModal() == .OK, let url = panel.url else { return }
        let medium = USBMedium(path: url.path, folder: folder)
        library.perform(session) {
            try await $0.attachUSB(medium)
            session.usbSlot = medium
        }
    }
}

struct UARTWindowID: Codable, Hashable {
    let vm: UUID
    let channel: Int
}

private struct UARTMenu: View {
    let id: UUID
    @ObservedObject var library: VMLibrary
    @Environment(\.openWindow) private var openWindow

    var body: some View {
        Menu {
            let files = library.sessions[id]?.files ?? library.lastLogs[id]
            ForEach(UART.channels(files: files)) { channel in
                Button(channel.label) { openWindow(value: UARTWindowID(vm: id, channel: channel.rawValue)) }
            }
        } label: { Label("UART", systemImage: "terminal") }
        .fixedSize()
    }
}

struct UARTWindow: View {
    @ObservedObject var library: VMLibrary
    let id: UARTWindowID
    @StateObject private var terminal = UARTTerminal()
    @State private var scrollbar: TerminalScrollbar?

    private var channel: UART { UART(rawValue: id.channel) ?? .ap }
    private var files: RuntimeFiles? { library.lastLogs[id.vm] }
    private var live: Bool { library.sessions[id.vm] != nil }
    private var logURL: URL? { files?.uart(channel) }
    private var socketPath: String? {
        guard live, let files, !channel.isReadOnly else { return nil }
        return files.consoleSocket(channel)
    }

    private var followBottom: Bool {
        guard let scrollbar else { return true }
        return scrollbar.offset + scrollbar.len >= scrollbar.total
    }

    private var statusLine: String {
        if !live { return "Offline" }
        if channel.isReadOnly {
            if !followBottom { return "Autoscroll paused" }
            return "Live · TX only"
        }
        if !terminal.connected { return "Connecting…" }
        if !followBottom { return "Autoscroll paused" }
        return "Live"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .center, spacing: 12) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(channel.label).font(.headline)
                    Text(statusLine).font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                if !followBottom {
                    Button("Jump to Bottom") {
                        terminal.viewState.performBindingAction("scroll_to_bottom")
                    }
                }
                if let files {
                    if live, !channel.isReadOnly {
                        Button("Copy Socket Command") {
                            NSPasteboard.general.clearContents()
                            NSPasteboard.general.setString("nc -U \(files.consoleSocket(channel))", forType: .string)
                        }
                        .help("Close this window before connecting. An open UART window owns the socket.")
                    }
                    Button("Show in Finder") {
                        NSWorkspace.shared.activateFileViewerSelecting([files.uart(channel)])
                    }
                }
            }
            .padding(12)
            .background(.bar)
            TerminalSurfaceView(context: terminal.viewState)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .accessibilityLabel(channel.label)
                .accessibilityHint(channel.isReadOnly ? "Read-only debug output. Scroll up to pause autoscroll." : "Type to send keystrokes to the guest. Scroll up to pause autoscroll.")
                .overlay(alignment: .topLeading) {
                    if !terminal.hasOutput {
                        Text(live ? "Waiting for output" : "No UART output")
                            .font(.system(size: 12, design: .monospaced))
                            .foregroundStyle(Color.white.opacity(0.45))
                            .padding(16)
                            .allowsHitTesting(false)
                    }
                }
        }
        .navigationTitle(library.profiles.first { $0.id == id.vm }?.name ?? "UART")
        .onReceive(terminal.viewState.$scrollbar) { scrollbar = $0 }
        .task(id: logURL) {
            guard let logURL else {
                terminal.clear()
                return
            }
            await terminal.follow(log: logURL)
        }
        .task(id: socketPath) {
            await terminal.attach(socketPath)
        }
    }
}

struct RegistersView: View {
    @ObservedObject var library: VMLibrary
    @ObservedObject var session: VMSession

    var body: some View {
        VStack(alignment: .leading) {
            Button("Refresh") {
                library.perform(session) { session.registers = try await $0.registers() }
            }
            .disabled(!session.ready || session.busy)
            TextEditor(text: .constant(session.registers)).font(.system(.caption, design: .monospaced))
        }
        .padding(12)
        .task { library.perform(session) { session.registers = try await $0.registers() } }
    }
}

private struct HostUSBMenu: View {
    @ObservedObject var library: VMLibrary
    @ObservedObject var session: VMSession
    @ObservedObject var usbPassthrough: USBPassthroughManager

    var body: some View {
        Menu("Attach Host USB Device") {
            if usbPassthrough.accessoryAccessStatus == .available {
                if usbPassthrough.accessories.isEmpty {
                    Text("No host devices")
                } else {
                    ForEach(usbPassthrough.accessories) { item in
                        Button("\(item.displayName) · \(item.speed.label)") {
                            library.attachAccessory(item, to: session)
                        }
                    }
                }
                Divider()
            }

            if usbPassthrough.libusbDevices.isEmpty {
                Text("No direct libusb devices")
            } else {
                ForEach(usbPassthrough.libusbDevices) { dev in
                    Button("\(dev.displayName) [\(dev.id)] · \(dev.speed.label)") {
                        library.attachLibUSBDevice(dev, to: session)
                    }
                }
            }
            if let err = usbPassthrough.discoveryError {
                Text("Discovery error: \(err)")
            }
            if !usbPassthrough.claimedOnlyDevices.isEmpty {
                Divider()
                Text("Claimed by macOS — capture via privileged helper:")
                ForEach(usbPassthrough.claimedOnlyDevices) { dev in
                    Button("\(dev.displayName) · \(dev.speed.label) · \(dev.exclusiveOwner)") {
                        library.attachClaimedDevice(dev, to: session)
                    }
                }
            }
            Divider()
            Button("Refresh Host USB Devices") {
                usbPassthrough.refreshLibUSBDevices()
            }
        }
        .onAppear {
            usbPassthrough.refreshLibUSBDevices()
        }
    }
}
