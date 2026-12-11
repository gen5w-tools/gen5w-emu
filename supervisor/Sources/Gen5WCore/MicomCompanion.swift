import Foundation
import Gen5WControl

public struct MicomCompanion: Sendable {
    static let flashSize = 0x180000

    static func packFlash(_ payload: Data) throws -> Data {
        guard payload.count > 8, payload.count <= flashSize,
              payload.starts(with: [0x00, 0x5a, 0x00, 0x00]) else {
            throw Failure("Expected a flat MPC5607B flash image with a VLE boot header.")
        }
        let entry = payload.dropFirst(4).prefix(4).reduce(0) { ($0 << 8) | Int($1) }
        guard entry >= 8, entry < payload.count, entry.isMultiple(of: 2) else {
            throw Failure("MICOM boot entry is outside the payload or unaligned.")
        }
        return payload + Data(repeating: 0xff, count: flashSize - payload.count)
    }

    public static func bundleDirectory(_ bundle: URL) -> URL {
        bundle.appendingPathComponent("MICOM", isDirectory: true)
    }

    static func bundledFlashPath(_ bundle: URL) -> URL {
        bundleDirectory(bundle).appendingPathComponent("flash.bin")
    }

    static func variantFlashPath(in bundle: URL, variant: String) -> URL? {
        guard variant.range(of: #"\A[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+\z"#, options: .regularExpression) != nil else {
            return nil
        }
        return bundleDirectory(bundle).appendingPathComponent(variant, isDirectory: true)
            .appendingPathComponent("flash.bin")
    }

    private static func regularFile(_ url: URL) -> Bool {
        (try? url.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true
    }

    public static func bundledVariants(in bundle: URL) -> [String] {
        let fm = FileManager.default
        let root = bundleDirectory(bundle)
        let regions = (try? fm.contentsOfDirectory(atPath: root.path)) ?? []
        return regions.flatMap { region in
            let models = (try? fm.contentsOfDirectory(atPath: root.appendingPathComponent(region).path)) ?? []
            return models.map { "\(region)/\($0)" }.filter { variant in
                variantFlashPath(in: bundle, variant: variant).map(regularFile) == true
            }
        }.sorted()
    }

    public static func bundledFlash(in bundle: URL, variant: String? = nil) -> URL? {
        if let variant {
            return variantFlashPath(in: bundle, variant: variant).flatMap { regularFile($0) ? $0 : nil }
        }
        let flash = bundledFlashPath(bundle)
        if regularFile(flash) { return flash }
        // Bundles built before all package variants were selectable may contain only variant files.
        return bundledVariants(in: bundle).first.flatMap { variantFlashPath(in: bundle, variant: $0) }
    }

    public let flash: URL
    public let vehicleEvents: URL?
    public let adcSample: Int?

    public init(flash: URL, vehicleEvents: URL?, adcSample: Int?) {
        self.flash = flash
        self.vehicleEvents = vehicleEvents
        self.adcSample = adcSample
    }

    public func arguments(output: URL) -> [String] {
        var args = [flash.path, "--out", output.path, "--uart-stdio"]
        if let vehicleEvents { args += ["--vehicle-events", vehicleEvents.path] }
        if let adcSample { args += ["--adc-sample", String(adcSample)] }
        return args
    }

    public static func waitForUART(_ process: Process, output: URL, log: URL,
                                   cancelled: () -> Bool = { false }) throws {
        let ready = output.appendingPathComponent("uart-ready")
        let deadline = ProcessInfo.processInfo.systemUptime + 120
        while process.isRunning && ProcessInfo.processInfo.systemUptime < deadline && !cancelled() {
            if FileManager.default.fileExists(atPath: ready.path) { return }
            Thread.sleep(forTimeInterval: 0.1)
        }
        throw Failure("MICOM did not initialize its UART. See \(log.path).")
    }
}
