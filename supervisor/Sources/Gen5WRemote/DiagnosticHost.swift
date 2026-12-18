import Foundation
import Gen5WControl

package struct DiagnosticFiles: Sendable {
    package let control: URL
    package let logs: URL
    package let hostLog: URL
    package let micomOutput: URL
    let traceFile: URL?

    package init(control: URL, logs: URL, hostLog: URL, micomOutput: URL, traceFile: URL? = nil) {
        self.control = control
        self.logs = logs
        self.hostLog = hostLog
        self.micomOutput = micomOutput
        self.traceFile = traceFile
    }

    var qmp: String { control.appendingPathComponent("qmp").path }
    var gdb: String { control.appendingPathComponent("gdb").path }
    var apSocket: String { control.appendingPathComponent("uart0").path }
    var r5Socket: String { control.appendingPathComponent("uart5").path }
    var apLog: URL { logs.appendingPathComponent("uart0.log") }
    var r5Log: URL { logs.appendingPathComponent("uart5.log") }
    var micomLog: URL { micomOutput.appendingPathComponent("uart2-tx.bin") }
    var traceLog: URL { traceFile ?? logs.appendingPathComponent("trace.log") }
    package var media: URL { logs.appendingPathComponent("usb-storage.json") }
}

package struct DiagnosticRun: Sendable {
    package let id: String
    let apCPUs: Int
    let debugger: Bool
    package let files: DiagnosticFiles

    package init(id: String, apCPUs: Int, debugger: Bool, files: DiagnosticFiles) {
        self.id = id
        self.apCPUs = apCPUs
        self.debugger = debugger
        self.files = files
    }
}

package struct DiagnosticState: Sendable {
    package let status: String
    package let run: DiagnosticRun?
    package var active: Bool { !["stopped", "failed"].contains(status) }

    package init(status: String, run: DiagnosticRun?) {
        self.status = status
        self.run = run
    }

    package func validate(expected: String?) throws {
        if let expected, run?.id.caseInsensitiveCompare(expected) != .orderedSame {
            throw Failure("The run ID is stale. Refresh the VM state.")
        }
    }

    package func requireLiveRun() throws -> DiagnosticRun {
        guard active, let run else { throw Failure("The VM is stopped.") }
        return run
    }
}

package protocol DiagnosticHost {
    var waits: VMWaits { get }
    /// Serialize against the same VM lock used for pause, stop and replacement.
    func withDiagnosticVM<T>(_ id: String, _ action: (DiagnosticState) throws -> T) throws -> T
}

extension DiagnosticHost {
    var fm: FileManager { .default }
}

package enum DiagnosticPath {
    package static func resolve(_ path: String, directory: Bool = false) throws -> URL {
        guard path.hasPrefix("/") else { throw Failure("Choose an absolute path.") }
        let url = URL(fileURLWithPath: path).standardizedFileURL.resolvingSymlinksInPath()
        let values = try url.resourceValues(forKeys: [.isRegularFileKey, .isDirectoryKey])
        let matches = directory ? values.isDirectory : values.isRegularFile
        guard matches == true, FileManager.default.isReadableFile(atPath: url.path) else {
            throw Failure("Cannot read \(directory ? "directory" : "file") at \(path).")
        }
        return url
    }
}

package struct VMUSBStorage: Codable, Equatable, Sendable {
    package let path: String
    package let folder: Bool

    package init(path: String, folder: Bool) {
        self.path = path
        self.folder = folder
    }
}
