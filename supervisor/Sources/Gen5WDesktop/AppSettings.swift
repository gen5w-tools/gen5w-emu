import Gen5WService
import SwiftUI

struct EmulatorSettings: Codable, Equatable, Sendable {
    var bootROM: String
    var storageDirectory: String

    init(bootROM: String = "", storageDirectory: String = DesktopPaths.virtualMachineStorage.path) {
        self.bootROM = bootROM
        self.storageDirectory = storageDirectory
    }

    private enum CodingKeys: String, CodingKey {
        case bootROM, storageDirectory
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        bootROM = try values.decodeIfPresent(String.self, forKey: .bootROM) ?? ""
        storageDirectory = try values.decodeIfPresent(String.self, forKey: .storageDirectory)
            ?? DesktopPaths.virtualMachineStorage.path
    }
}

@MainActor
final class AppSettingsStore: ObservableObject {
    @Published private(set) var settings = EmulatorSettings()
    @Published var error: String?
    private(set) var canEdit = true
    private let fileURL: URL

    init(fileURL: URL = DesktopPaths.appSettings, legacyProfilesURL: URL = DesktopPaths.profiles) {
        self.fileURL = fileURL
        do {
            let hadSettings = FileManager.default.fileExists(atPath: fileURL.path)
            if hadSettings {
                settings = try JSONDecoder().decode(EmulatorSettings.self, from: Data(contentsOf: fileURL))
            }
            if !hadSettings && settings.bootROM.isEmpty, FileManager.default.fileExists(atPath: legacyProfilesURL.path) {
                struct LegacyProfile: Decodable { let rom: String? }
                let profiles = try JSONDecoder().decode([LegacyProfile].self, from: Data(contentsOf: legacyProfilesURL))
                if let legacy = profiles.first(where: { !($0.rom ?? "").isEmpty })?.rom {
                    try persist(EmulatorSettings(bootROM: legacy))
                    settings.bootROM = legacy
                }
            }
        } catch {
            canEdit = false
            self.error = "Could not read app settings. \(error)"
        }
    }

    func setBootROM(_ path: String) {
        update { $0.bootROM = path }
    }

    func setStorageDirectory(_ path: String) {
        update { $0.storageDirectory = path }
    }

    private func update(_ change: (inout EmulatorSettings) -> Void) {
        guard canEdit else { return }
        var updated = settings
        change(&updated)
        do {
            try persist(updated)
            settings = updated
            error = nil
        } catch {
            self.error = String(describing: error)
        }
    }

    private func persist(_ updated: EmulatorSettings) throws {
        try FileManager.default.createDirectory(at: fileURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        try encoder.encode(updated).write(to: fileURL, options: .atomic)
    }
}

struct AppSettingsView: View {
    @ObservedObject var store: AppSettingsStore

    var body: some View {
        Form {
            Section {
                PathField("TCC803x R5 boot ROM", text: Binding(
                    get: { store.settings.bootROM },
                    set: { store.setBootROM($0) }
                ), prompt: "Bundled non-secure boot stub (default)")
                    .disabled(!store.canEdit)
                // Always present (disabled while already on the bundled stub)
                // so the form's height never changes: the Settings window
                // does not resize when its content's ideal size changes.
                Button("Use Bundled Boot Stub") { store.setBootROM("") }
                    .disabled(!store.canEdit || store.settings.bootROM.isEmpty)
            } header: {
                Text("CPU")
            } footer: {
                Text("Leave empty to use the included open-source Rust boot stub for ordinary non-secure-boot VMs. Secure-boot VMs require a custom 128 KiB OEM R5 boot ROM. Changes apply the next time a VM starts.")
            }
            Section {
                PathField("Virtual machine folder", text: Binding(
                    get: { store.settings.storageDirectory },
                    set: { store.setStorageDirectory($0) }
                ), prompt: DesktopPaths.virtualMachineStorage.path, directoryPicker: true)
                    .disabled(!store.canEdit)
            } header: {
                Text("Storage")
            } footer: {
                Text("File pickers for new writable eMMC overlays start in this folder. Existing VM disk paths are not changed.")
            }
        }
        .formStyle(.grouped)
        // The grouped form is scroll-backed; a fixed height below its ideal
        // height makes this two-field window scroll (and clip the last
        // footer). Size the fixed-size Settings window to the content
        // instead of imposing a height.
        .frame(width: 620)
        .fixedSize(horizontal: false, vertical: true)
        .alert("App Settings", isPresented: Binding(
            get: { store.error != nil },
            set: { if !$0 { store.error = nil } }
        )) {
            Button("OK", role: .cancel) { store.error = nil }
        } message: {
            Text(store.error ?? "")
        }
    }
}
