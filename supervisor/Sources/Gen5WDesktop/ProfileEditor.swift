import Gen5WRemote
import Gen5WService
import AppKit
import AVFoundation
import Gen5WCore
import SwiftUI

private enum VMSettingsSection: String, CaseIterable, Identifiable {
    case general = "General"
    case disks = "Disks"
    case hardware = "Hardware"
    case usb = "USB"
    case micom = "MICOM"
    case audio = "Audio"
    case camera = "Rear Camera"
    case gps = "GPS"
    case emulation = "Emulation"

    var id: String { rawValue }
    var icon: String {
        switch self {
        case .general: "display"
        case .disks: "internaldrive"
        case .hardware: "cpu"
        case .usb: "externaldrive"
        case .micom: "car"
        case .audio: "speaker.wave.2"
        case .camera: "video"
        case .gps: "location"
        case .emulation: "ladybug"
        }
    }
}

struct ProfileEditor: View {
    @Environment(\.dismiss) private var dismiss
    @State var profile: VMProfile
    let editable: Bool
    let storageDirectory: String
    let save: (VMProfile) throws -> Void
    let resetOTP: (VMProfile) throws -> Void
    @ObservedObject var usbPassthrough: USBPassthroughManager
    @State private var error: String?
    @State private var section: VMSettingsSection = .general
    @State private var confirmOTPReset = false

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            VStack(alignment: .leading, spacing: 4) {
                Text("VM Settings")
                    .font(.headline)
                    .accessibilityAddTraits(.isHeader)
                if !editable {
                    Text("This profile is read-only.")
                        .foregroundStyle(.secondary)
                }
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 14)

            Divider()

            HStack(spacing: 0) {
                List(VMSettingsSection.allCases, selection: Binding<VMSettingsSection?>(
                    get: { section },
                    set: { if let selection = $0 { section = selection } }
                )) { item in
                    Label(item.rawValue, systemImage: item.icon).tag(item)
                }
                .listStyle(.sidebar)
                .accessibilityLabel("VM settings sections")
                .frame(width: 170)

                Divider()

                VStack(alignment: .leading, spacing: 0) {
                    Text(section.rawValue)
                        .font(.title2.weight(.semibold))
                        .accessibilityAddTraits(.isHeader)
                        .padding(.horizontal, 20)
                        .padding(.top, 16)

                    Form {
                        sectionContents
                    }
                    .formStyle(.grouped)
                    .toggleStyle(.switch)
                    .scrollContentBackground(.hidden)
                    .id(section)
                }
            }

            Divider()

            HStack(spacing: 8) {
                Spacer()
                if editable {
                    Button("Cancel", role: .cancel) { dismiss() }
                        .keyboardShortcut(.cancelAction)
                    Button("Save") {
                        do {
                            try profile.validateAudioAndStraps()
                            try profile.validateMicomVariant()
                            try save(profile)
                        } catch {
                            self.error = String(describing: error)
                        }
                    }
                    .buttonStyle(.borderedProminent)
                    .keyboardShortcut(.defaultAction)
                } else {
                    Button("Done") { dismiss() }
                        .buttonStyle(.borderedProminent)
                        .keyboardShortcut(.defaultAction)
                }
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 12)
        }
        .frame(width: 790, height: 650)
        .onExitCommand { dismiss() }
        .alert("Couldn’t Update VM Settings", isPresented: Binding(
            get: { error != nil },
            set: { if !$0 { error = nil } }
        ), presenting: error) { _ in
            Button("OK", role: .cancel) {}
                .keyboardShortcut(.defaultAction)
        } message: { error in
            Text(error)
        }
    }

    @ViewBuilder private var sectionContents: some View {
        switch section {
        case .general: general
        case .disks: disks
        case .hardware: hardware
        case .usb: usbDevices
        case .micom: micom
        case .audio: audio
        case .camera: camera
        case .gps: gps
        case .emulation: emulation
        }
    }

    @ViewBuilder private var general: some View {
        Section("Profile") {
            if editable {
                TextField("Name", text: $profile.name)
            } else {
                LabeledContent("Name", value: profile.name)
            }
        }
        Section {
            LabeledContent("Platform", value: "Telechips TCC803x · A53 + R5")
            LabeledContent("Guest RAM", value: "4 GiB")
#if arch(arm64)
            Toggle("Fast Mode (A53 and Android)", isOn: $profile.fastMode)
                .disabled(!editable)
#endif
        } header: {
            Text("Machine")
        } footer: {
            Text("Configure the R5 boot ROM in Gen5W Emulator → Settings.")
        }
    }

    @ViewBuilder private var disks: some View {
        Section {
            path("Base image", $profile.machineImage, prompt: "Choose a qcow2 image")
        } header: {
            Text("eMMC Machine Image")
        } footer: {
            Text("The read-only base image contains both hardware boot areas and the GPT user area. It stores mirrored payloads once.")
        }
        Section {
            path("Writable overlay", $profile.overlay, prompt: "Created on first start", overlay: true)
        } header: {
            Text("Per-VM Disk State")
        } footer: {
            Text("The first start copies the hardware and GPT mirrors into this overlay. All later guest writes persist here. Use a separate overlay for each VM.")
        }
        Section {
            Toggle("Cache eMMC reads in the overlay", isOn: Binding(
                get: { profile.copyOnRead ?? true },
                set: { profile.copyOnRead = $0 }
            ))
            .disabled(!editable)
        } footer: {
            Text("Copy-on-read speeds up later boots by caching blocks as the guest reads them. A boot to Android Settings can add a few hundred megabytes to the overlay. Turn this off to allocate space only for writes.")
        }
    }

    @ViewBuilder private var hardware: some View {
        Section {
            Picker("A53 application cores", selection: $profile.apCPUs) {
                ForEach(1...4, id: \.self) { Text(String($0)).tag($0) }
            }
            .disabled(!editable)
            LabeledContent("Guest RAM", value: "4 GiB")
        } header: {
            Text("CPU and Memory")
        } footer: {
            Text("The R5 boot processor is always present. Guest RAM is fixed at 4 GiB.")
        }
        Section {
            Toggle("Enable display panel straps", isOn: $profile.displayStrap)
                .disabled(!editable)
            Picker("Boot console GPIO", selection: $profile.consoleGPIO) {
                Text("High").tag("high")
                Text("Low").tag("low")
                Text("Unmodeled").tag("unmodeled")
            }
            .disabled(!editable)
        } header: {
            Text("Panel and Boot Inputs")
        } footer: {
            Text("Turn off display panel straps to diagnose boot without the panel identity. The boot chain samples GPC25. High usually enables the console, Low selects the alternate input, and Unmodeled leaves the signal unspecified.")
        }
        Section {
            LabeledContent("Storage", value: "Persistent · 64 KiB")
            if editable {
                Button("Reset OTP…") { confirmOTPReset = true }
                    .confirmationDialog("Reset this VM’s OTP?", isPresented: $confirmOTPReset) {
                        Button("Reset OTP", role: .destructive) {
                            do { try resetOTP(profile) }
                            catch { self.error = String(describing: error) }
                        }
                    } message: {
                        Text("This immediately replaces the VM’s current OTP with its seed, which is blank unless supplied by the builder image. The eMMC overlay is kept. Restoring an older save state can restore its earlier OTP.")
                    }
            }
        } header: {
            Text("Per-VM OTP")
        } footer: {
            Text("Guest programming survives VM resets and app restarts. Save states include a copy of the OTP.")
        }
    }

    @ViewBuilder private var audio: some View {
        Section {
            Picker("Audio path", selection: $profile.audioPath) {
                Text("Off").tag(AudioPath.off)
                Text("Built-in amplifier").tag(AudioPath.internal)
                Text("External amplifier").tag(AudioPath.external)
            }
            .disabled(!editable)
            if profile.audioPath != .off {
                Picker("Playback filter", selection: $profile.audioInputs) {
                    Text("All guest PCM").tag(AudioInputs.both)
                    Text("I2S").tag(AudioInputs.i2s)
                    Text("SPDIF").tag(AudioInputs.spdif)
                }
                .disabled(!editable)
            }
        } header: {
            Text("Amplifier")
        } footer: {
            if profile.audioPath != .off {
                Text("Guest PCM plays through the Mac’s audio output. Use All guest PCM for both I2S and SPDIF. Android chooses its own output path, and tuner audio is outside the PCM model.")
            } else {
                Text("Both amplifier paths play guest PCM through the Mac’s audio output.")
            }
        }
        Section {
            let devices = Microphone.devices()
            Picker("Input device", selection: $profile.microphoneSource) {
                Text("Off").tag(nil as String?)
                Text("System Default").tag("" as String?)
                ForEach(devices) { device in
                    Text(device.name).tag(device.id as String?)
                }
                if let saved = profile.microphoneSource, !saved.isEmpty,
                   !devices.contains(where: { $0.id == saved }) {
                    Text("Unavailable Device").tag(saved as String?)
                }
            }
            .disabled(!editable)
        } header: {
            Text("Microphone")
        } footer: {
            if profile.microphoneSource != nil {
                Text("Allow microphone access in macOS Privacy & Security. Android receives audio when it opens its I2S microphone.")
            }
        }
        if profile.audioPath != .off || profile.microphoneSource != nil {
            Section("Guest PCM Clock") {
                TextField("Sample rate (Hz)", value: $profile.audioRate, format: .number)
                    .disabled(!editable)
            }
        }
        Section {
            identitySample("Hardware revision", $profile.boardADC.hw, default: 0xba7)
            identitySample("Main board", $profile.boardADC.main, default: 0xba9)
            identitySample("Bluetooth", $profile.boardADC.bt, default: 0x176)
            identitySample("LCD", $profile.boardADC.lcd, default: 0xb05)
        } header: {
            Text("Board ADC Straps")
        } footer: {
            Text("The bootloader reads these 12-bit samples (0–4095). The vehicle identity and firmware ADC sample are under MICOM.")
        }
    }

    @ViewBuilder private var gps: some View {
        Section {
            Toggle("Emulate GPS receiver", isOn: $profile.gps.enabled)
                .disabled(!editable)
        } header: {
            Text("HIPPO Receiver")
        } footer: {
            Text("UART3 supplies Android with one GPS fix per virtual second. Changes apply on the next VM launch.")
        }
        if profile.gps.enabled {
            Section {
                Group {
                    TextField("Latitude (degrees)", value: $profile.gps.latitude, format: .number)
                    TextField("Longitude (degrees)", value: $profile.gps.longitude, format: .number)
                    TextField("Altitude (metres)", value: $profile.gps.altitude, format: .number)
                    TextField("Speed (km/h)", value: $profile.gps.speedKMH, format: .number)
                    TextField("Course (degrees from north)", value: $profile.gps.course, format: .number)
                }
                .disabled(!editable)
            } header: {
                Text("Position and Movement")
            } footer: {
                Text("The position follows the configured speed and course. Use zero speed for a stationary fix.")
            }
        }
    }

    private func identitySample<T: FixedWidthInteger & Codable>(
        _ title: String, _ value: Binding<T?>, default defaultValue: T
    ) -> some View {
        TextField(title, value: Binding(
            get: { value.wrappedValue ?? defaultValue },
            set: { value.wrappedValue = $0 == defaultValue ? nil : $0 }
        ), format: IntegerFormatStyle<T>())
        .disabled(!editable)
    }

    @ViewBuilder private var usbDevices: some View {
        Section {
            if profile.usbDevices.isEmpty {
                Text("No remembered USB devices.").foregroundStyle(.secondary)
            }
            ForEach($profile.usbDevices) { $entry in
                VStack(alignment: .leading, spacing: 8) {
                    LabeledContent {
                        if editable {
                            Button("Remove", role: .destructive) {
                                profile.usbDevices.removeAll(where: { $0.id == entry.id })
                            }
                            .accessibilityLabel("Remove \(entry.displayName)")
                        }
                    } label: {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(entry.displayName).fontWeight(.medium)
                            if !entry.serial.isEmpty {
                                Text(entry.serial)
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            }
                        }
                    }
                    Group {
                        Toggle("Connect at launch", isOn: $entry.connectAtLaunch)
                        Toggle("Auto-connect when plugged in", isOn: $entry.autoConnectOnPlug)
                    }
                    .toggleStyle(.checkbox)
                    .disabled(!editable)
                }
                .padding(.vertical, 4)
            }
        } header: {
            Text("Remembered Devices")
        } footer: {
            VStack(alignment: .leading, spacing: 6) {
                Text("Manual attachments last for one boot. Connect at launch passes through devices present at boot. Auto-connect attaches devices as you plug them in while this VM runs.")
                if AppCapabilities.signature == .adHoc {
                    Text("Capturing devices already claimed by macOS requires a Developer-signed build. This build can attach unclaimed devices.")
                }
            }
        }
        Section {
            if visibleDevices.isEmpty {
                Text("No USB devices visible right now.").foregroundStyle(.secondary)
            }
            ForEach(visibleDevices) { dev in
                LabeledContent {
                    if isRemembered(vendorID: dev.vendorID, productID: dev.productID, serial: dev.serial) {
                        Text("Added").foregroundStyle(.secondary)
                    } else if editable {
                        Button("Add") {
                            addRemembered(vendorID: dev.vendorID, productID: dev.productID,
                                          serial: dev.serial, displayName: dev.displayName)
                        }
                        .accessibilityLabel("Add \(dev.displayName)")
                    }
                } label: {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(dev.displayName)
                        Text(dev.detail)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }
                .padding(.vertical, 2)
            }
            Button("Refresh Devices") { usbPassthrough.refreshLibUSBDevices() }
        } header: {
            Text("Visible Devices")
        } footer: {
            if editable {
                Text("Add a device to remember it for this VM. You can then choose when to connect it.")
            }
        }
        .onAppear { usbPassthrough.refreshLibUSBDevices() }
    }

    private struct VisibleDevice: Identifiable {
        let vendorID: UInt16
        let productID: UInt16
        let serial: String
        let displayName: String
        let detail: String
        var id: String { "\(vendorID):\(productID):\(serial)" }
    }

    /// One row per distinct device. Route is chosen at attach time
    /// (direct first, host capture as fallback), so the picker only
    /// collects identity.
    private var visibleDevices: [VisibleDevice] {
        var rows: [VisibleDevice] = []
        if usbPassthrough.accessoryAccessStatus == .available {
            for item in usbPassthrough.accessories {
                rows.append(VisibleDevice(
                    vendorID: item.vendorID, productID: item.productID, serial: "",
                    displayName: item.displayName,
                    detail: "\(item.vidPid) · \(item.speed.label) · host capture"))
            }
        }
        for dev in usbPassthrough.libusbDevices {
            rows.append(VisibleDevice(
                vendorID: dev.vendorID, productID: dev.productID, serial: dev.serial,
                displayName: dev.displayName,
                detail: "\(dev.vidPid)\(dev.serial.isEmpty ? "" : " · \(dev.serial)") · [\(dev.id)] · \(dev.speed.label) · direct"))
        }
        // Claimed by a macOS driver (e.g. mass storage): visible so the user
        // can tell it apart from an absent device, but not attachable until
        // macOS releases it. Remembering it still works as an identity.
        for dev in usbPassthrough.claimedOnlyDevices {
            rows.append(VisibleDevice(
                vendorID: dev.vendorID, productID: dev.productID, serial: dev.serial,
                displayName: dev.displayName,
                detail: "\(dev.vidPid)\(dev.serial.isEmpty ? "" : " · \(dev.serial)") · \(dev.speed.label) · claimed by macOS (\(dev.exclusiveOwner))"))
        }
        return rows.sorted { $0.displayName.localizedCaseInsensitiveCompare($1.displayName) == .orderedAscending }
    }

    private func isRemembered(vendorID: UInt16, productID: UInt16, serial: String) -> Bool {
        profile.usbDevices.contains {
            $0.vendorID == vendorID && $0.productID == productID && $0.serial == serial
        }
    }

    private func addRemembered(vendorID: UInt16, productID: UInt16, serial: String = "", displayName: String) {
        guard !isRemembered(vendorID: vendorID, productID: productID, serial: serial) else { return }
        // Insert without animation: animating a row into this Form can leave
        // a transient scroll gap above the section.
        withAnimation(nil) {
            profile.usbDevices.append(USBRememberedDevice(vendorID: vendorID, productID: productID,
                                                           serial: serial, displayName: displayName))
        }
    }

    @ViewBuilder private var micom: some View {
        Section {
            Toggle("Emulate MICOM", isOn: $profile.micom)
                .disabled(!editable)
        } footer: {
            Text("Connects the head unit to a virtual MPC5607B MICOM over UART2. Turn this off for boot diagnostics without vehicle communication.")
        }
        if profile.micom {
            let variants = profile.bundledMicomVariants
            Section {
                Picker("MICOM mode", selection: Binding(
                    get: { profile.micomDiagnosticPeer ?? false },
                    set: { profile.micomDiagnosticPeer = $0 }
                )) {
                    Text("Automatic").tag(false)
                    Text("Diagnostic peer").tag(true)
                }
                .disabled(!editable)
                if profile.micomDiagnosticPeer != true {
                    if !variants.isEmpty || profile.micomVariant != nil {
                        Picker("MICOM firmware", selection: $profile.micomVariant) {
                            Text("Package default").tag(nil as String?)
                            ForEach(variants, id: \.self) { variant in
                                Text(variant).tag(Optional(variant))
                            }
                            if let selected = profile.micomVariant, !variants.contains(selected) {
                                Text("\(selected) (unavailable)").tag(Optional(selected))
                            }
                        }
                        .disabled(!editable)
                    } else if profile.bundledMicomFlash == nil && profile.selectedMicomFlash != nil {
                        path("Legacy MICOM flash", optionalPath($profile.micomFlash))
                    }
                }
            } header: {
                Text("Mode")
            } footer: {
                if profile.micomDiagnosticPeer != true, variants.isEmpty, profile.micomVariant == nil {
                    if profile.bundledMicomFlash != nil {
                        Text("Runs the MICOM firmware from the base image.")
                    } else if profile.selectedMicomFlash == nil {
                        Text("The base image has no bundled MICOM firmware. This VM will use the diagnostic peer.")
                    }
                }
            }
            if profile.selectedMicomFlash != nil {
                Section {
                    TextField("ADC sample", value: Binding(
                        get: { profile.micomADCSample ?? 512 },
                        set: { profile.micomADCSample = $0 }
                    ), format: .number)
                    .disabled(!editable)
                    path("Vehicle CAN profile", optionalPath($profile.micomVehicleEvents), prompt: "Optional JSONL file")
                } header: {
                    Text("Vehicle Inputs")
                } footer: {
                    Text("The ADC sample ranges from 0 to 1023 and defaults to 512. A CAN profile can supply timed frames and request/reply mappings. Live wake-switch controls remain available while the VM runs.")
                }
            } else if profile.micomDiagnosticPeer == true || profile.micomVariant == nil {
                Section {
                    identitySample("BSP vehicle code (decimal)", $profile.micomVehicleCode, default: 0xbd)
                    identitySample("BSP country code (decimal)", $profile.micomCountryCode, default: 0x06)
                    Picker("BSP engine type", selection: Binding(
                        get: { profile.micomEngineType ?? 1 },
                        set: { profile.micomEngineType = $0 }
                    )) {
                        ForEach(Array(["Combustion", "EV", "HEV", "PHEV", "FCEV", "Other"].enumerated()), id: \.offset) {
                            Text($0.element).tag($0.offset)
                        }
                    }
                    .disabled(!editable)
                } header: {
                    Text("Diagnostic Peer Identity")
                } footer: {
                    Text("The diagnostic peer reports this powertrain identity to LK. These values apply only when the diagnostic peer is active.")
                }
            }
        }
    }

    @ViewBuilder private var emulation: some View {
        Section {
            Toggle("Enable local QEMU GDB socket", isOn: $profile.debugger)
                .disabled(!editable)
            Toggle("Pause at reset", isOn: $profile.startPaused)
                .disabled(!editable || !profile.debugger)
        } header: {
            Text("Debugging")
        } footer: {
            Text("GDB connects through a private UNIX socket. Pause at reset holds the virtual CPUs before their first instruction so you can attach and resume through GDB.")
        }
        Section {
            Toggle("Pause on TZC interrupt violations", isOn: Binding(
                get: { profile.pauseTZCViolation ?? false },
                set: { profile.pauseTZCViolation = $0 }
            ))
            .disabled(!editable)
        } header: {
            Text("Security Violations")
        } footer: {
            Text("Stops when a denied access asserts TZCINT, before secure firmware handles it. DECERR-only bus errors continue without pausing.")
        }
        Section {
            LabeledContent("This configuration", value: "Supported")
        } header: {
            Text("Save-State Compatibility")
        } footer: {
            VStack(alignment: .leading, spacing: 6) {
                Text("To restore a save state, match its CPU count, board identity inputs, audio path and rate, console GPIO, MICOM settings, and TZC pause setting. GDB, Pause at reset, and display settings can differ.")
                Text("Before saving, eject USB storage and disconnect ADB. Saving waits for an idle Mali GPU and GPSB DMA. Firmware-backed MICOM and vehicle state are outside the save state.")
            }
        }
    }

    @ViewBuilder private var camera: some View {
        let settings = Binding(
            get: { profile.rearCamera ?? RearCameraConfiguration() },
            set: { profile.rearCamera = $0 }
        )
        Section {
            Picker("Source", selection: settings.source) {
                Text("Static Image").tag(RearCameraConfiguration.Source.image)
                Text("Host Camera").tag(RearCameraConfiguration.Source.device)
                Text("Off").tag(RearCameraConfiguration.Source.off)
            }
            switch settings.wrappedValue.source {
            case .image:
                path("Image", optionalPath(settings.image), prompt: "Built-in color bars")
            case .device:
                let types: [AVCaptureDevice.DeviceType] = if #available(macOS 14.0, *) {
                    [.builtInWideAngleCamera, .external, .continuityCamera]
                } else {
                    [.builtInWideAngleCamera, .externalUnknown]
                }
                let devices = AVCaptureDevice.DiscoverySession(
                    deviceTypes: types, mediaType: .video, position: .unspecified
                ).devices
                Picker("Camera", selection: optionalPath(settings.device)) {
                    Text("Default Camera").tag("")
                    ForEach(devices, id: \.uniqueID) { device in
                        Text(device.localizedName).tag(device.uniqueID)
                    }
                    if let saved = settings.wrappedValue.device, !saved.isEmpty,
                       !devices.contains(where: { $0.uniqueID == saved }) {
                        Text("Unavailable Camera").tag(saved)
                    }
                }
            case .off:
                EmptyView()
            }
        } footer: {
            switch settings.wrappedValue.source {
            case .image:
                Text("Choose a PNG or JPEG, or leave the image path empty for color bars.")
            case .device:
                Text("Host capture needs macOS camera access. The VM uses color bars if capture is unavailable.")
            case .off:
                EmptyView()
            }
        }
        .disabled(!editable)
    }

    private func optionalPath(_ value: Binding<String?>) -> Binding<String> {
        Binding(get: { value.wrappedValue ?? "" }, set: { value.wrappedValue = $0 })
    }

    @ViewBuilder
    private func path(_ label: String, _ value: Binding<String>, prompt: String = "", overlay: Bool = false) -> some View {
        if editable {
            PathField(label, text: value, prompt: prompt, overlay: overlay,
                      overlayDirectory: overlay ? storageDirectory : nil)
        } else {
            LabeledContent(label) {
                Text(value.wrappedValue.isEmpty ? "No path set" : value.wrappedValue)
                    .multilineTextAlignment(.trailing)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
            }
        }
    }
}

struct PathField: View {
    let title: String
    @Binding var text: String
    let prompt: String
    let overlay: Bool
    let overlayDirectory: String?
    let directoryPicker: Bool

    init(_ title: String, text: Binding<String>, prompt: String = "", overlay: Bool = false,
         overlayDirectory: String? = nil, directoryPicker: Bool = false) {
        self.title = title
        _text = text
        self.prompt = prompt
        self.overlay = overlay
        self.overlayDirectory = overlayDirectory
        self.directoryPicker = directoryPicker
    }

    var body: some View {
        LabeledContent(title) {
            HStack {
                TextField(title, text: $text, prompt: Text(prompt))
                    .labelsHidden()
                    .frame(minWidth: 255)
                if overlay {
                    Menu {
                        Button("Choose New Location…") { choose(new: true) }
                        Button("Choose Existing Overlay…") { choose(new: false) }
                    } label: {
                        Image(systemName: "folder")
                    }
                    .accessibilityLabel("Choose \(title)")
                    .fixedSize()
                } else {
                    Button { choose(new: false) } label: { Image(systemName: "folder") }
                        .accessibilityLabel("Choose \(title)")
                }
            }
        }
    }

    private func choose(new: Bool) {
        let panel: NSSavePanel
        if directoryPicker {
            let directoryPanel = NSOpenPanel()
            directoryPanel.canChooseFiles = false
            directoryPanel.canChooseDirectories = true
            directoryPanel.allowsMultipleSelection = false
            panel = directoryPanel
        } else {
            panel = new ? NSSavePanel() : NSOpenPanel()
        }
        if new { panel.nameFieldStringValue = "eMMC-overlay.qcow2" }
        let currentPath = directoryPicker
            ? text
            : URL(fileURLWithPath: text).deletingLastPathComponent().path
        if let url = try? VMProfile.directory(currentPath), !text.isEmpty {
            panel.directoryURL = url
        } else if overlay {
            let configured = overlayDirectory ?? ""
            let path = configured.isEmpty ? DesktopPaths.virtualMachineStorage.path : configured
            let url = URL(fileURLWithPath: path, isDirectory: true)
            try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
            panel.directoryURL = url
        }
        if panel.runModal() == .OK, let url = panel.url { text = url.path }
    }
}
