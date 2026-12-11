import AppKit
import SwiftUI

@main
struct Gen5WDesktop: App {
    @NSApplicationDelegateAdaptor(DesktopDelegate.self) private var delegate

    var body: some Scene {
        Window("Gen5W Emulator", id: "library") {
            LibraryView(library: delegate.library)
                .frame(minWidth: 820, minHeight: 520)
        }
        .defaultSize(width: 1100, height: 720)

        WindowGroup("UART", for: UARTWindowID.self) { $id in
            if let id { UARTWindow(library: delegate.library, id: id) }
        }
        .defaultSize(width: 770, height: 420)

        WindowGroup("CPU Registers", for: UUID.self) { $id in
            if let id, let session = delegate.library.sessions[id] {
                RegistersView(library: delegate.library, session: session)
            }
        }
        .defaultSize(width: 780, height: 480)

        Settings {
            AppSettingsView(store: delegate.appSettings)
        }

        .commands {
            CommandGroup(replacing: .appInfo) {
                Button("About Gen5W Emulator") {
                    AboutPanel.show()
                }
            }
        }
    }
}

@MainActor
final class DesktopDelegate: NSObject, NSApplicationDelegate {
    let appSettings = AppSettingsStore()
    lazy var library = VMLibrary(appSettings: appSettings)

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard !library.sessions.isEmpty else { return .terminateNow }
        let alert = NSAlert()
        alert.messageText = "Power off all running VMs and quit?"
        alert.informativeText = "Power off is equivalent to removing power from the guest. Shut down from Android first if you have unsaved work."
        alert.addButton(withTitle: "Power Off and Quit")
        alert.addButton(withTitle: "Cancel")
        guard alert.runModal() == .alertFirstButtonReturn else { return .terminateCancel }
        Task {
            let ready = await library.prepareQuit()
            sender.reply(toApplicationShouldTerminate: ready)
        }
        return .terminateLater
    }
}
