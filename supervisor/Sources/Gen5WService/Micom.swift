import Foundation
import Gen5WControl
import Gen5WCore

struct MicomFirmware {
    let flash: URL
    let adcSample: Int?
    let vehicleEvents: URL?

    init?(_ profile: VMProfile) throws {
        try profile.validateMicomVariant()
        guard let path = profile.selectedMicomFlash else { return nil }
        adcSample = profile.micomADCSample
        if let adcSample, !(0...1023).contains(adcSample) {
            throw Failure("Choose a MICOM ADC sample between 0 and 1023.")
        }
        flash = try VMProfile.file(path)
        if let path = profile.micomVehicleEvents, !path.isEmpty {
            vehicleEvents = try VMProfile.file(path)
        } else {
            vehicleEvents = nil
        }
    }

    func launch(in files: RuntimeFiles, runtime: URL, input: Pipe, output: Pipe) throws -> Process {
        let fm = FileManager.default
        let candidates = [
            runtime.appendingPathComponent("gen5w-micom"),
            Bundle.main.executableURL?.deletingLastPathComponent().appendingPathComponent("gen5w-micom"),
            Bundle.main.bundleURL.appendingPathComponent("Contents/Helpers/gen5w-micom"),
        ].compactMap { $0 }
        guard let executable = candidates.first(where: { fm.isExecutableFile(atPath: $0.path) }) else {
            throw Failure("The bundled gen5w-micom companion is missing. Rebuild the app with supervisor/macOS/build-app.sh.")
        }
        try fm.createDirectory(at: files.micomOutput, withIntermediateDirectories: false)
        let log = files.logs.appendingPathComponent("micom.log")
        try Data().write(to: log, options: .withoutOverwriting)
        let handle = try FileHandle(forWritingTo: log)
        defer { try? handle.close() }

        let child = Process()
        child.executableURL = executable
        child.arguments = MicomCompanion(flash: flash, vehicleEvents: vehicleEvents, adcSample: adcSample)
            .arguments(output: files.micomOutput)
        child.standardInput = input
        child.standardOutput = output
        child.standardError = handle
        try child.run()

        do {
            try MicomCompanion.waitForUART(child, output: files.micomOutput, log: log)
            return child
        } catch {
            if child.isRunning { child.terminate() }
            let detail = (try? Core.tail(log, limit: 2048)) ?? ""
            throw Failure("\(error)\n\(detail)")
        }
    }
}
