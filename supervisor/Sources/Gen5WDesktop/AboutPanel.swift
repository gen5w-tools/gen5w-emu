import AppKit
import Gen5WCore

enum AboutPanel {
    static func show() {
        let version = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0.2.0"
        let build = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "1"
        let alert = NSAlert()
        alert.messageText = "Gen5W Emulator"
        alert.informativeText = "Version \(version) (\(build))\nApp Signature: \(AppCapabilities.signature.rawValue)"
        alert.addButton(withTitle: "OK")
        alert.runModal()
    }
}
