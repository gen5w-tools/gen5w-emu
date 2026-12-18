import Gen5WService
import AppKit
import Gen5WControl
import Gen5WCore
import SwiftUI

struct FirmwareBuilder: View {
    private enum Step: Int, CaseIterable {
        case source, security, bootChain, emmc

        var title: String {
            switch self {
            case .source: "Source"
            case .security: "Security"
            case .bootChain: "Boot Chain"
            case .emmc: "eMMC"
            }
        }
    }

    private enum BootMode: String, CaseIterable, Identifiable {
        case zeroKey = "Plain (Zero-Key)"
        case existing = "Use Existing TCSB Key Set"
        case generate = "Generate TCSB Key Set"

        var id: Self { self }
    }

    private struct DestinationCheck: Equatable, Sendable {
        let package: URL
        let output: URL
        let diskSize: FirmwareBuild.DiskSize
        let optee: Bool
        let skipMaps: Bool
    }

    @Environment(\.dismiss) private var dismiss
    let bootROM: String
    let useImage: (URL) -> Void

    @State private var step = Step.source
    @State private var package: URL?
    @State private var key = ""
    @State private var iv = ""
    @State private var sourceEnablesOPTEE = false
    @State private var enableOPTEE = false
    @State private var sestBackup: URL?
    @State private var bootMode = BootMode.zeroKey
    @State private var keyset: URL?
    @State private var diskSize = FirmwareBuild.DiskSize.gb128
    @State private var skipMaps = false
    @State private var destination: URL?
    @State private var imageName = "Base VM Image"
    @State private var checkedDestination: DestinationCheck?
    @State private var space: FirmwareBuild.DestinationSpace?
    @State private var destinationError: String?
    @State private var activity: String?
    @State private var error: String?
    @State private var result: URL?

    private var optee: Bool { sourceEnablesOPTEE || enableOPTEE }

    private var credentials: Data {
        let keyText = key.trimmingCharacters(in: .whitespacesAndNewlines)
        let ivText = iv.trimmingCharacters(in: .whitespacesAndNewlines)
        return Data("\(keyText):\(ivText)\n".utf8)
    }

    private var destinationCheck: DestinationCheck? {
        let name = imageName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard step == .emmc, result == nil, let package, let destination,
              !name.isEmpty, name != ".", name != "..", !name.hasPrefix("."),
              !name.contains("/"), !name.contains(":"), !name.utf8.contains(0),
              name.utf8.count <= 255 else { return nil }
        return DestinationCheck(package: package,
                                output: destination.appendingPathComponent(name, isDirectory: true),
                                diskSize: diskSize, optee: optee, skipMaps: skipMaps)
    }

    private var canContinue: Bool {
        guard activity == nil else { return false }
        switch step {
        case .source: return package != nil && !key.isEmpty && !iv.isEmpty
        case .security: return !optee || sestBackup != nil
        case .bootChain: return bootMode != .existing || keyset != nil
        case .emmc: return checkedDestination == destinationCheck && space?.isSufficient == true
        }
    }

    var body: some View {
        let check = destinationCheck
        VStack(alignment: .leading, spacing: 0) {
            VStack(alignment: .leading, spacing: 12) {
                Text("New Base VM Image")
                    .font(.title2.weight(.semibold))
                    .accessibilityAddTraits(.isHeader)
                if result == nil {
                    HStack(spacing: 10) {
                        ForEach(Step.allCases, id: \.self) { item in
                            if item != .source {
                                Image(systemName: "chevron.right")
                                    .font(.caption2)
                                    .foregroundStyle(.tertiary)
                            }
                            Text(item.title)
                                .font(.subheadline.weight(item == step ? .semibold : .regular))
                                .foregroundStyle(item == step ? Color.accentColor : .secondary)
                        }
                    }
                    .accessibilityElement(children: .ignore)
                    .accessibilityLabel("Step \(step.rawValue + 1) of \(Step.allCases.count), \(step.title)")
                }
            }
            .padding(22)
            Divider()

            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    if let result {
                        completion(result)
                    } else {
                        switch step {
                        case .source: source
                        case .security: security
                        case .bootChain: bootChain
                        case .emmc: emmc
                        }
                    }
                    if let error {
                        notice(error, icon: "exclamationmark.circle.fill", color: .red)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(22)
            }
            .disabled(activity != nil)

            Divider()
            footer.padding(16)
        }
        .frame(width: 580, height: 410)
        .interactiveDismissDisabled(activity != nil)
        .task(id: check) {
            checkedDestination = nil
            space = nil
            destinationError = nil
            guard let check else { return }
            await monitorDestination(check)
        }
    }

    private var source: some View {
        Group {
            Text("Select an update package and enter its decryption key and initialization vector.")
                .foregroundStyle(.secondary)
            fileRow("Update Folder", url: package, button: "Choose Folder…") {
                guard let selected = choose("Choose the update folder or its parent.", directory: true) else { return }
                package = selected
                error = nil
            }
            row("AES Key") {
                SecureField("32 hexadecimal characters", text: $key)
                    .accessibilityLabel("AES Key")
                    .onChange(of: key) { _ in error = nil }
            }
            row("IV") {
                SecureField("32 hexadecimal characters", text: $iv)
                    .accessibilityLabel("Initialization Vector")
                    .onChange(of: iv) { _ in error = nil }
            }
        }
    }

    private var security: some View {
        Group {
            if sourceEnablesOPTEE {
                Label("OP-TEE is enabled by this update.", systemImage: "checkmark.circle")
            } else {
                Toggle("Enable OP-TEE", isOn: $enableOPTEE)
                    .onChange(of: enableOPTEE) { _ in error = nil }
            }
            if optee {
                fileRow("SEST Backup", url: sestBackup, button: "Choose Image…") {
                    guard let selected = choose("Choose the raw 64 MiB sest_backup.img.", directory: false) else { return }
                    sestBackup = nil
                    validateFile(selected, message: "Checking SEST backup…", validate: {
                        try FirmwareBuild.validateSestBackup(at: $0)
                    }, accept: { sestBackup = $0 })
                }
                hint("Supply a raw 64 MiB sest_backup.img containing the factory TA certificates. The guest restores them on first boot.")
            } else {
                hint("Enabling OP-TEE adds the storage partitions required by the trusted execution environment.")
            }
        }
    }

    private var bootChain: some View {
        Group {
            row("Boot Mode") {
                Picker("Boot Mode", selection: $bootMode) {
                    ForEach(BootMode.allCases) { Text($0.rawValue).tag($0) }
                }
                .labelsHidden()
                .onChange(of: bootMode) { _ in error = nil }
            }
            if bootMode == .existing {
                fileRow("TCSB Key Set", url: keyset, button: "Choose Folder…") {
                    guard let selected = choose("Choose the folder containing rootkey, mckey, tckey, and apkey.",
                                                directory: true) else { return }
                    keyset = nil
                    validateFile(selected, message: "Checking the key set…", validate: {
                        try TCSBKeyset.validate($0)
                    }, accept: { keyset = $0 })
                }
            }
            if bootMode != .zeroKey {
                hint("The key set provisions the new boot chain. The base image includes a copy and its OTP seed.")
            }
            if bootROM.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                notice(bootMode == .zeroKey
                       ? "No custom R5 boot ROM is set. Plain images use the bundled boot stub. If the stub is unavailable, select a boot ROM in Settings before booting."
                       : "No R5 boot ROM is set. You can create this image, but it won’t boot until you choose a compatible ROM in Settings.",
                       icon: "exclamationmark.triangle.fill", color: .orange)
            }
        }
    }

    private var emmc: some View {
        Group {
            row("Capacity") {
                Picker("eMMC Capacity", selection: $diskSize) {
                    ForEach(FirmwareBuild.DiskSize.allCases) { Text($0.displayName).tag($0) }
                }
                .labelsHidden()
                .pickerStyle(.segmented)
                .fixedSize()
                .onChange(of: diskSize) { _ in error = nil }
            }
            Toggle("Skip Navigation Maps", isOn: $skipMaps)
                .onChange(of: skipMaps) { _ in error = nil }
            hint("Skipping maps keeps the navigation software and reduces the space needed to build.")
            row("Image Name") {
                TextField("Base VM Image", text: $imageName)
                    .accessibilityLabel("Image Name")
                    .onChange(of: imageName) { _ in error = nil }
            }
            fileRow("Destination", url: destination, button: "Choose Folder…") {
                guard let selected = choose("Choose where to save the base image folder.", directory: true,
                                            createDirectories: true) else { return }
                destination = selected
                error = nil
            }
            if destination != nil {
                if destinationCheck == nil {
                    notice("Enter a valid name for the image folder.", icon: "exclamationmark.circle.fill", color: .red)
                } else if checkedDestination != destinationCheck {
                    hint("Checking the destination…")
                } else if let destinationError {
                    notice(destinationError, icon: "exclamationmark.circle.fill", color: .red)
                } else if let space {
                    let summary = "\(gib(space.available)) GiB available · \(gib(space.required)) GiB required"
                    if space.isSufficient {
                        hint(summary)
                    } else {
                        notice("Insufficient free space. \(summary)", icon: "exclamationmark.circle.fill", color: .red)
                    }
                }
            }
        }
    }

    private var footer: some View {
        HStack {
            if let activity {
                ProgressView().controlSize(.small)
                Text(activity).foregroundStyle(.secondary)
            } else {
                Button(result == nil ? "Cancel" : "Close") { dismiss() }
                    .keyboardShortcut(.cancelAction)
            }
            Spacer()
            if let result {
                Button("Use in New VM…") {
                    dismiss()
                    useImage(result)
                }
                .buttonStyle(.borderedProminent)
                .keyboardShortcut(.defaultAction)
            } else {
                if let previous = Step(rawValue: step.rawValue - 1) {
                    Button("Back") {
                        error = nil
                        step = previous
                    }
                    .disabled(activity != nil)
                }
                Button(step == .emmc ? "Create" : "Next", action: advance)
                    .buttonStyle(.borderedProminent)
                    .keyboardShortcut(.defaultAction)
                    .disabled(!canContinue)
            }
        }
    }

    private func completion(_ result: URL) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Label("Base VM Image Created", systemImage: "checkmark.circle.fill")
                .font(.headline)
            Text(result.path)
                .textSelection(.enabled)
            hint("You can reuse this image for multiple VMs. Each VM writes to its own overlay.")
            Button("Show in Finder") {
                NSWorkspace.shared.activateFileViewerSelecting([result])
            }
        }
    }

    private func row<Content: View>(_ title: String, @ViewBuilder content: () -> Content) -> some View {
        HStack(spacing: 12) {
            Text(title)
                .frame(width: 94, alignment: .trailing)
                .accessibilityHidden(true)
            content()
            Spacer(minLength: 0)
        }
    }

    private func fileRow(_ title: String, url: URL?, button: String, action: @escaping () -> Void) -> some View {
        row(title) {
            Text(url?.lastPathComponent ?? "None selected")
                .lineLimit(1)
                .truncationMode(.middle)
                .foregroundStyle(url == nil ? .secondary : .primary)
                .help(url?.path ?? "")
                .accessibilityLabel("\(title), \(url?.lastPathComponent ?? "none selected")")
                .frame(maxWidth: .infinity, alignment: .leading)
            Button(button, action: action)
                .accessibilityLabel("\(button) \(title)")
        }
    }

    private func hint(_ message: String) -> some View {
        Text(message).font(.callout).foregroundStyle(.secondary)
    }

    private func notice(_ message: String, icon: String, color: Color) -> some View {
        Label {
            Text(message).textSelection(.enabled)
        } icon: {
            Image(systemName: icon).foregroundStyle(color)
        }
        .font(.callout)
        .fixedSize(horizontal: false, vertical: true)
    }

    private func choose(_ message: String, directory: Bool, createDirectories: Bool = false) -> URL? {
        let panel = NSOpenPanel()
        panel.message = message
        panel.canChooseDirectories = directory
        panel.canChooseFiles = !directory
        panel.canCreateDirectories = createDirectories
        return panel.runModal() == .OK ? panel.url : nil
    }

    private func verify<Value: Sendable>(_ message: String, work: @escaping @Sendable () throws -> Value,
                                         accept: @escaping (Value) -> Void) {
        activity = message
        error = nil
        Task {
            defer { activity = nil }
            do {
                accept(try await Task.detached(operation: work).value)
            } catch {
                self.error = describe(error)
            }
        }
    }

    private func validateFile(_ url: URL, message: String, validate: @escaping @Sendable (URL) throws -> Void,
                              accept: @escaping (URL) -> Void) {
        verify(message, work: {
            try validate(url)
            return url
        }, accept: accept)
    }

    private func advance() {
        guard canContinue else { return }
        error = nil
        switch step {
        case .source:
            guard let package else { return }
            let input = credentials
            verify("Verifying the update…", work: {
                try FirmwareBuild.inspectSource(package: package, credentials: input)
            }, accept: {
                sourceEnablesOPTEE = $0
                step = .security
            })
        case .security:
            step = .bootChain
        case .bootChain:
            step = .emmc
        case .emmc:
            create()
        }
    }

    private func monitorDestination(_ check: DestinationCheck) async {
        while !Task.isCancelled {
            let result = await Task.detached {
                Result {
                    try FirmwareBuild.checkDestination(package: check.package, output: check.output,
                                                       diskSize: check.diskSize, opteeEnabled: check.optee,
                                                       skipNavigationMaps: check.skipMaps)
                }
            }.value
            guard !Task.isCancelled else { return }
            switch result {
            case .success(let newSpace):
                space = newSpace
                destinationError = nil
            case .failure(let failure):
                space = nil
                destinationError = describe(failure)
            }
            checkedDestination = check
            do {
                try await Task.sleep(for: .seconds(5))
            } catch {
                return
            }
        }
    }

    private func create() {
        guard let check = destinationCheck else { return }
        let chain: FirmwareBuild.BootChain
        switch bootMode {
        case .zeroKey: chain = .zeroKey
        case .generate: chain = .generateKeyset
        case .existing:
            guard let keyset else { return }
            chain = .existingKeyset(keyset)
        }
        let input = credentials
        let enable = enableOPTEE
        let backup = optee ? sestBackup : nil
        let qemu = DesktopPaths.runtime.appendingPathComponent("qemu-img")
        let ext4 = DesktopPaths.ext4
        verify("Creating the base image…", work: {
            try FirmwareBuild.run(package: check.package, output: check.output, credentials: input,
                                  diskSize: check.diskSize, enableOPTEE: enable, sestBackup: backup,
                                  qemu: qemu, ext4: ext4, bootChain: chain, skipNavigationMaps: check.skipMaps)
        }, accept: { _ in
            key = ""
            iv = ""
            result = check.output
        })
    }

    private func describe(_ error: any Error) -> String {
        (error as? Failure)?.description ?? error.localizedDescription
    }

    private func gib(_ bytes: Int) -> String {
        (Double(bytes) / 1_073_741_824).formatted(.number.precision(.fractionLength(1)))
    }
}
