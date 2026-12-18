import Gen5WService
import AppKit
import Darwin
import Foundation
import Gen5WControl
import Gen5WCore
import GhosttyTerminal
import Testing
@testable import Gen5WDesktop

@Test func decodesPaddedQEMUFrame() throws {
    let header = Data("P6\n1 1\n255\n".utf8)
    let frame = try RuntimeControl.decodeFrame(header + Data([255, 0, 0, 0]))
    #expect(frame.width == 1)
    #expect(frame.height == 1)
    #expect(throws: Failure.self) {
        try RuntimeControl.decodeFrame(header + Data([255, 0]))
    }
}

@Test func decodesConsecutiveRFBZlibRectanglesAndChecksSize() throws {
    // Two Z_SYNC_FLUSH rectangles from the same compressor. The second
    // relies on the first rectangle's dictionary.
    let first = try #require(Data(base64Encoded: "eAFiZGL+zziAGAAAAP//"))
    let second = try #require(Data(base64Encoded: "Gmi7AQAAAP//"))
    let pixels = Data(Array(repeating: [UInt8(1), 2, 3, 255], count: 32).joined())
    let decoder = try RFBZlib()
    #expect(try decoder.decode(first, size: pixels.count) == pixels)
    #expect(try decoder.decode(second, size: pixels.count) == pixels)

    #expect(throws: Failure.self) { try RFBZlib().decode(first, size: pixels.count - 1) }
    #expect(throws: Failure.self) { try RFBZlib().decode(first, size: pixels.count + 1) }
    #expect(throws: Failure.self) { try RFBZlib().decode(second, size: pixels.count) }
}

@Test @MainActor func touchQueueCoalescesMovesWithoutLosingGestureEdges() throws {
    let queue = GuestTouchQueue()
    defer { queue.finish() }

    queue.enqueue(GuestTouch(phase: .down, x: 0, y: 0))
    queue.enqueue(GuestTouch(phase: .move, x: 0.25, y: 0))
    queue.enqueue(GuestTouch(phase: .move, x: 0.5, y: 0))
    queue.enqueue(GuestTouch(phase: .up, x: 1, y: 0))
    queue.enqueue(GuestTouch(phase: .down, x: 0, y: 1))

    #expect(queue.pop()?.phase == .down)
    let move = try #require(queue.pop())
    #expect(move.phase == .move)
    #expect(move.x == 0.5)
    #expect(queue.pop()?.phase == .up)
    #expect(queue.pop()?.phase == .down)
    #expect(queue.pop() == nil)
}

@Test @MainActor func appSettingsMigrateLegacyBootROMAndPersistChanges() throws {
    let folder = FileManager.default.temporaryDirectory.appendingPathComponent("gen5w-settings-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: folder) }
    let firstROM = "/tmp/licensed-r5-bootrom.bin"
    let profilesURL = folder.appendingPathComponent("Profiles.json")
    try Data("""
    [{"rom":"\(firstROM)"},{"rom":"/tmp/other-profile-bootrom.bin"}]
    """.utf8).write(to: profilesURL)
    let settingsURL = folder.appendingPathComponent("AppSettings.json")

    let store = AppSettingsStore(fileURL: settingsURL, legacyProfilesURL: profilesURL)
    #expect(store.settings.bootROM == firstROM)
    #expect(store.settings.storageDirectory == DesktopPaths.virtualMachineStorage.path)
    #expect(store.canEdit)
    store.setBootROM("/tmp/new-app-wide-bootrom.bin")
    store.setStorageDirectory("/tmp/new-vm-storage")
    let saved = try JSONDecoder().decode(EmulatorSettings.self, from: Data(contentsOf: settingsURL))
    #expect(saved.bootROM == "/tmp/new-app-wide-bootrom.bin")
    #expect(saved.storageDirectory == "/tmp/new-vm-storage")

    let reloaded = AppSettingsStore(fileURL: settingsURL, legacyProfilesURL: profilesURL)
    #expect(reloaded.settings.bootROM == "/tmp/new-app-wide-bootrom.bin")
    #expect(reloaded.settings.storageDirectory == "/tmp/new-vm-storage")
}

@Test func legacyAppSettingsUseDefaultStorageDirectory() throws {
    let settings = try JSONDecoder().decode(
        EmulatorSettings.self, from: Data(#"{"bootROM":"/tmp/legacy-bootrom.bin"}"#.utf8))
    #expect(settings.bootROM == "/tmp/legacy-bootrom.bin")
    #expect(settings.storageDirectory == DesktopPaths.virtualMachineStorage.path)
}

@Test @MainActor func clearingROMOverrideDoesNotRemigrateLegacyPath() throws {
    let folder = FileManager.default.temporaryDirectory.appendingPathComponent("gen5w-settings-clear-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: folder) }
    let settingsURL = folder.appendingPathComponent("AppSettings.json")
    let profilesURL = folder.appendingPathComponent("Profiles.json")
    try Data(#"[{"rom":"/tmp/legacy-custom-rom.bin"}]"#.utf8).write(to: profilesURL)
    let store = AppSettingsStore(fileURL: settingsURL, legacyProfilesURL: profilesURL)
    #expect(store.settings.bootROM == "/tmp/legacy-custom-rom.bin")
    store.setBootROM("")
    let reloaded = AppSettingsStore(fileURL: settingsURL, legacyProfilesURL: profilesURL)
    #expect(reloaded.settings.bootROM.isEmpty)
}

@Test func bootROMResolutionAndCheckpointHashUseTheSameSelection() throws {
    let folder = FileManager.default.temporaryDirectory.appendingPathComponent("gen5w-rom-selection-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: folder) }
    let qemu = folder.appendingPathComponent("qemu-system-aarch64")
    try Data("runtime".utf8).write(to: qemu)
    let bundled = folder.appendingPathComponent("bootrom_r5.bin")
    try Data(repeating: 0x5a, count: 128 * 1024).write(to: bundled)
    let custom = folder.appendingPathComponent("custom.bin")
    try Data(repeating: 0xa5, count: 128 * 1024).write(to: custom)

    #expect(try HostTools.resolveBootROM(override: "", qemu: qemu) == bundled)
    #expect(try HostTools.resolveBootROM(override: custom.path, qemu: qemu) == custom)
    let linkedCustom = folder.appendingPathComponent("custom-link.bin")
    try FileManager.default.createSymbolicLink(at: linkedCustom, withDestinationURL: custom)
    #expect(try HostTools.resolveBootROM(override: linkedCustom.path, qemu: qemu) == custom)
    let defaultTarget = folder.appendingPathComponent("actual-default.bin")
    try FileManager.default.moveItem(at: bundled, to: defaultTarget)
    try FileManager.default.createSymbolicLink(at: bundled, withDestinationURL: defaultTarget)
    #expect(try HostTools.resolveBootROM(override: "", qemu: qemu) == defaultTarget)
    var profile = VMProfile()
    profile.overlay = folder.appendingPathComponent("overlay.qcow2").path
    let defaultMetadata = try Core.saveStateMetadata(profile, runtime: folder, bootROM: "")
    let bundledHash = try Core.fileSHA256(defaultTarget)
    #expect(defaultMetadata.romSHA256 == bundledHash)
    let customMetadata = try Core.saveStateMetadata(profile, runtime: folder, bootROM: custom.path)
    let customHash = try Core.fileSHA256(custom)
    #expect(customMetadata.romSHA256 == customHash)
}

@Test func legacySplitImageFieldsAreIgnored() throws {
    let data = Data("""
    {"id":"\(UUID().uuidString)","name":"Old VM","machineImage":"","overlay":"/tmp/old.qcow2",
     "boot0":"/tmp/boot0.img","boot1":"/tmp/boot1.img","base":"/tmp/card.qcow2",
     "apCPUs":4,"micom":true,"displayStrap":true,"consoleGPIO":"high","otp":"",
     "debugger":false,"startPaused":false}
    """.utf8)
    let decoded = try JSONDecoder().decode(VMProfile.self, from: data)
    #expect(decoded.machineImage.isEmpty)
    #expect(decoded.name == "Old VM")
}

@Test func micomUARTRequiresFirmwareCompanion() {
    #expect(UART.channels(firmwareMicom: false) == [.ap, .r5])
    #expect(UART.channels(firmwareMicom: true) == [.ap, .micomDebug, .r5])
    #expect(UART.channels(files: nil) == [.ap, .r5])
}

@Test @MainActor func findsLatestProfileLogFolder() throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("gen5w-logs-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: root) }
    let id = UUID()
    let older = root.appendingPathComponent("\(id.uuidString)-older", isDirectory: true)
    let newer = root.appendingPathComponent("\(id.uuidString)-newer", isDirectory: true)
    try FileManager.default.createDirectory(at: older, withIntermediateDirectories: false)
    try FileManager.default.createDirectory(at: newer, withIntermediateDirectories: false)
    let past = Date(timeIntervalSinceNow: -60)
    try FileManager.default.setAttributes([.creationDate: past], ofItemAtPath: older.path)
    try FileManager.default.setAttributes([.creationDate: Date()], ofItemAtPath: newer.path)
    #expect(VMLibrary.latestLogFolder(for: id, in: root)?.standardizedFileURL == newer.standardizedFileURL)
    #expect(VMLibrary.latestLogFolder(for: UUID(), in: root) == nil)
}

@Test func otpIsPersistentAndOnlyResetExplicitly() throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("gen5w-otp-\(UUID().uuidString)", isDirectory: true)
    defer { try? FileManager.default.removeItem(at: root) }
    let profile = VMProfile()
    let url = try Core.prepareOTP(profile, root: root)
    #expect(try Data(contentsOf: url) == Data(count: 64 * 1024))

    var programmed = Data(count: 64 * 1024)
    programmed[0x3200] = 0x78
    try programmed.write(to: url)
    #expect(try Core.prepareOTP(profile, root: root) == url)
    #expect(try Data(contentsOf: url) == programmed)

    try Core.resetOTP(profile, root: root)
    #expect(try Data(contentsOf: url) == Data(count: 64 * 1024))

    let capture = root.appendingPathComponent("capture.bin")
    try programmed.write(to: capture)
    var seeded = VMProfile()
    seeded.otp = capture.path
    let seededURL = try Core.prepareOTP(seeded, root: root)
    #expect(try Data(contentsOf: seededURL) == programmed)
    try Data(count: 64 * 1024).write(to: capture)
    #expect(try Data(contentsOf: try Core.prepareOTP(seeded, root: root)) == programmed)

    // Reset restores the builder seed instead of blanking a seeded profile:
    // zeros would erase the class keys a TCSB ROM needs to authenticate.
    try programmed.write(to: capture)
    try Core.resetOTP(seeded, root: root)
    #expect(try Data(contentsOf: seededURL) == programmed)
    var plain = VMProfile()
    try Core.resetOTP(plain, root: root)
    #expect(try Data(contentsOf: try Core.prepareOTP(plain, root: root)) == Data(count: 64 * 1024))
}

@Test func combinedOverlayMaterializesIndependentMirrors() throws {
    let env = ProcessInfo.processInfo.environment
    guard let runtime = env["GEN5W_DESKTOP_TEST_RUNTIME"] else { return }
    let tool = URL(fileURLWithPath: runtime).appendingPathComponent("qemu-img")
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("gen5w-machine-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: root) }
    let machine = root.appendingPathComponent("machine.raw").resolvingSymlinksInPath()
    let userSize: UInt64 = 127_305_515_008
    _ = FileManager.default.createFile(atPath: machine.path, contents: Data())
    let writer = try FileHandle(forWritingTo: machine)
    try writer.truncate(atOffset: UInt64(2 * MachineImage.bootAreaSize) + userSize)
    try writer.seek(toOffset: 0)
    let marker = Data("Gen5W canonical boot payload".utf8)
    try writer.write(contentsOf: marker)
    try writer.close()

    #expect(try MachineImage.readForTesting(tool, source: machine, format: "raw",
                                            offset: 0, count: marker.count) == marker)
    let overlay = root.appendingPathComponent("overlay.qcow2")
    try MachineImage.prepareOverlay(overlay, backing: machine, using: tool)
    #expect(try MachineImage.readForTesting(tool, source: overlay, format: "qcow2",
                                            offset: 0, count: marker.count) == marker)
    #expect(try MachineImage.readForTesting(tool, source: overlay, format: "qcow2",
                                            offset: MachineImage.bootAreaSize, count: marker.count) == marker)
    #expect(try MachineImage.readForTesting(tool, source: machine, format: "raw",
                                            offset: MachineImage.bootAreaSize, count: marker.count) == Data(count: marker.count))
    // A second start validates the existing overlay without reinitializing it.
    try MachineImage.prepareOverlay(overlay, backing: machine, using: tool)
}

@Test func bootArgumentsReserveSerialSlotsAndEscapePaths() throws {
    var profile = VMProfile()
    profile.debugger = true
    profile.startPaused = true
    profile.pauseTZCViolation = true
    let file = URL(fileURLWithPath: "/tmp/with,comma")
    let paths = RuntimeFiles(control: URL(fileURLWithPath: "/tmp/test"), logs: file)
    let args = Core.arguments(profile, rom: file, otp: file,
                              bootSize: 131_072, overlay: file, files: paths)
    let serials = args.indices.filter { args[$0] == "-serial" }.map { args[$0 + 1] }
    #expect(serials == ["chardev:ap-console", "null", "null", "null", "null", "chardev:r5-console"])
    let monitors = args.indices.filter { args[$0] == "-qmp" }.map { args[$0 + 1] }
    #expect(monitors == ["unix:/tmp/test/qmp,server=on,wait=off",
                         "unix:/tmp/test/input-qmp,server=on,wait=off"])
    #expect(args.contains { $0.contains("logfile=/tmp/with,,comma/uart0.log") })
    #expect(args.contains {
        $0.contains("socket,id=r5-console,path=/tmp/test/uart5,server=on,wait=off,logfile=/tmp/with,,comma/uart5.log")
    })
    #expect(args.contains { $0.contains("r5-rom=/tmp/with,,comma") })
    #expect(!args.contains { $0.contains("id=gen5w-boot0") })
    #expect(!args.contains { $0.contains("id=gen5w-boot1") })
    #expect(args.contains { $0.contains("r5-otp-persistent=on") })
    #expect(args.contains("-S"))
    #expect(args.contains { $0.contains("pause-tzc-violation=on") })

    profile.micomFlash = "/tmp/flash.bin"
    profile.micomEngineType = 2
    let live = Core.arguments(profile, rom: file, otp: file,
                              bootSize: 131_072, overlay: file, files: paths)
    let liveSerials = live.indices.filter { live[$0] == "-serial" }.map { live[$0 + 1] }
    #expect(liveSerials == ["chardev:ap-console", "null", "chardev:micom", "null", "null", "chardev:r5-console"])
    #expect(live.contains("gen5w-tcc803x-micom-bsp-test.gpio-chardev=micom-gpio"))
    #expect(!live.contains("gen5w-tcc803x-micom-bsp-test.engine-type=2"))

    let restored = Core.arguments(profile, rom: file, otp: file,
                                  bootSize: 131_072, overlay: file, files: paths, restore: "android-ready")
    let loadIndex = try #require(restored.firstIndex(of: "-loadvm"))
    #expect(restored[loadIndex + 1] == "android-ready")
}

@Test func fastModeIsOptInAndUsesTheSameCheckpointConfiguration() throws {
    let file = URL(fileURLWithPath: "/tmp/test")
    let files = RuntimeFiles(control: file, logs: file)
    let encoder = JSONEncoder()
    let decoder = JSONDecoder()
    var profile = VMProfile()
    let configuration = Core.machine(profile).checkpointConfiguration

    var legacy = try #require(JSONSerialization.jsonObject(with: encoder.encode(profile)) as? [String: Any])
    legacy.removeValue(forKey: "fastMode")
    profile = try decoder.decode(VMProfile.self, from: JSONSerialization.data(withJSONObject: legacy))
    #expect(!profile.fastMode)
    #expect(!Core.arguments(profile, rom: file, otp: file, bootSize: 131_072, overlay: file, files: files)
        .contains { $0.contains("fast-mode=on") })

    profile.fastMode = true
    let restored = try decoder.decode(VMProfile.self, from: encoder.encode(profile))
    #expect(restored.fastMode)
#if arch(arm64)
    #expect(Core.arguments(restored, rom: file, otp: file, bootSize: 131_072, overlay: file, files: files)
        .contains { $0.contains("fast-mode=on") })
#endif
    #expect(Core.machine(restored).checkpointConfiguration == configuration)
}

@Test func gpsConfigurationBuildsUART3ReceiverAndSurvivesLegacyProfiles() throws {
    let file = URL(fileURLWithPath: "/tmp/test")
    let files = RuntimeFiles(control: file, logs: file)
    var profile = VMProfile()
    #expect(!Core.machine(profile).checkpointConfiguration.keys.contains("gps"))
    #expect(!Core.arguments(profile, rom: file, otp: file, bootSize: 131_072, overlay: file, files: files)
        .contains { $0.contains("gps=") })

    profile.gps.enabled = true
    profile.gps.latitude = 51.5074
    profile.gps.longitude = -0.1278
    profile.gps.altitude = 11.5
    profile.gps.speedKMH = 72.0
    profile.gps.course = 270.0
    let args = Core.arguments(profile, rom: file, otp: file, bootSize: 131_072, overlay: file, files: files)
    let machine = args[args.firstIndex(of: "-M")! + 1]
    #expect(machine.contains("gps=on"))
    #expect(machine.contains("gps-latitude=51.5074"))
    #expect(machine.contains("gps-longitude=-0.1278"))
    #expect(machine.contains("gps-altitude=11.5"))
    #expect(machine.contains("gps-speed-kmh=72.0"))
    #expect(machine.contains("gps-course=270.0"))
    #expect(Core.machine(profile).checkpointConfiguration["gps_speed_kmh"] == "72.0")

    let legacy = try JSONDecoder().decode(GPSConfiguration.self, from: Data(#"{"enabled":true}"#.utf8))
    #expect(legacy.enabled)
    #expect(legacy.latitude == 37.5665)
    #expect(legacy.longitude == 126.9780)
    #expect(legacy.speedKMH == 0)
    #expect(legacy.isValid)
    profile.gps.course = 360
    #expect(!profile.gps.isValid)
}

@Test func copyOnReadCachesEMMCReadsInOverlay() throws {
    let file = URL(fileURLWithPath: "/tmp/test")
    let files = RuntimeFiles(control: file, logs: file)
    let drive = { (profile: VMProfile) in
        let args = Core.arguments(profile, rom: file, otp: file,
                                  bootSize: 131_072, overlay: file, files: files)
        let index = try! #require(args.firstIndex(of: "-drive"))
        return args[index + 1]
    }
    #expect(drive(VMProfile()).contains(",copy-on-read=on,"))
    var disabled = VMProfile()
    disabled.copyOnRead = false
    #expect(!drive(disabled).contains("copy-on-read"))
}

@Test func saveStateCompatibilityDistinguishesMachineAndHostSettings() throws {
    var profile = VMProfile()
    let metadata = SaveStateMetadata(schemaVersion: 1, created: 1, runtimeSHA256: "runtime",
                                     romSHA256: "rom", configuration: Core.saveStateConfiguration(profile))
    #expect(Core.assessRestore(metadata, profile: profile, runtimeSHA256: "runtime",
                               romSHA256: "rom").compatibility == .compatible)
    #expect(Core.assessRestore(nil, profile: profile, runtimeSHA256: "runtime",
                               romSHA256: "rom").compatibility == .unverified)

    profile.debugger.toggle()
    profile.startPaused.toggle()
    #expect(Core.assessRestore(metadata, profile: profile, runtimeSHA256: "runtime",
                               romSHA256: "rom").compatibility == .compatible)
    profile.apCPUs = 2
    let changed = Core.assessRestore(metadata, profile: profile, runtimeSHA256: "other", romSHA256: "rom")
    #expect(changed.compatibility == .incompatible)
    #expect(changed.issues.contains { $0.contains("A53 application cores") })
    #expect(changed.issues.contains { $0.contains("QEMU runtime") })

    profile.apCPUs = 4
    var overlayMetadata = metadata
    overlayMetadata.overlayPath = "/tmp/overlay-a.qcow2"
    #expect(Core.assessRestore(overlayMetadata, profile: profile, runtimeSHA256: "runtime",
                               romSHA256: "rom", overlayPath: "/tmp/overlay-a.qcow2").compatibility == .compatible)
    let replacement = Core.assessRestore(overlayMetadata, profile: profile, runtimeSHA256: "runtime",
                                         romSHA256: "rom", overlayPath: "/tmp/overlay-b.qcow2")
    #expect(replacement.compatibility == .unverified)
    #expect(replacement.warnings.contains { $0.contains("different overlay") })
    #expect(Core.assessRestore(metadata, profile: profile, runtimeSHA256: "runtime", romSHA256: "rom",
                               overlayPath: "/tmp/overlay-b.qcow2").compatibility == .unverified)

    let root = FileManager.default.temporaryDirectory.appendingPathComponent("gen5w-states-\(UUID().uuidString)", isDirectory: true)
    defer { try? FileManager.default.removeItem(at: root) }
    try SaveStateStore.record(metadata, name: "ready", profile: profile, root: root)
    #expect(try SaveStateStore.read(for: profile.id, root: root)["ready"]?.configuration["ap_cpus"] == "4")
}

@Test func incompatibleCheckpointCanBeDeletedWithoutRestoreValidation() throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("gen5w-delete-state-\(UUID().uuidString)", isDirectory: true)
    let runtime = root.appendingPathComponent("runtime", isDirectory: true)
    let metadataRoot = root.appendingPathComponent("state", isDirectory: true)
    try FileManager.default.createDirectory(at: runtime, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: root) }

    let overlay = root.appendingPathComponent("overlay.qcow2")
    try Data("overlay".utf8).write(to: overlay)
    let qemuImg = runtime.appendingPathComponent("qemu-img")
    try Data("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$0.args\"\n".utf8).write(to: qemuImg)
    try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: qemuImg.path)

    var profile = VMProfile()
    profile.overlay = overlay.path
    let old = SaveStateMetadata(created: 1, runtimeSHA256: "old-runtime", romSHA256: "old-rom",
                                configuration: Core.saveStateConfiguration(profile), overlayPath: overlay.path)
    try SaveStateStore.record(old, name: "old-runtime", profile: profile, root: metadataRoot)
    try SaveStateStore.record(old, name: "keep", profile: profile, root: metadataRoot)

    // There is deliberately no current qemu-system-aarch64 or boot ROM. Delete
    // only needs qemu-img and must not assess whether the state can be restored.
    try Core.deleteSavedState(named: "old-runtime", profile: profile,
                              runtime: runtime, metadataRoot: metadataRoot)

    let arguments = try String(contentsOf: qemuImg.appendingPathExtension("args"), encoding: .utf8)
        .split(whereSeparator: \.isNewline).map(String.init)
    #expect(arguments == ["snapshot", "-d", "old-runtime", overlay.path])
    let metadata = try SaveStateStore.read(for: profile.id, root: metadataRoot)
    #expect(metadata["old-runtime"] == nil)
    #expect(metadata["keep"] != nil)
}

@Test func usbADBUsesOneLoopbackListenerPerRuntime() {
    let file = URL(fileURLWithPath: "/tmp/test")
    var paths = RuntimeFiles(control: file, logs: file)
    let disabled = Core.arguments(VMProfile(), rom: file, otp: file,
                                  bootSize: 131_072, overlay: file, files: paths)
    #expect(!disabled.contains { $0.contains("gen5w-adb") })

    paths.usbADB = true
    let enabled = Core.arguments(VMProfile(), rom: file, otp: file,
                                 bootSize: 131_072, overlay: file, files: paths)
    #expect(enabled.contains { $0.contains("usb-adb-chardev=gen5w-adb") })
    #expect(enabled.contains { $0.contains("id=gen5w-adb,host=127.0.0.1,port=0,server=on") })

    let listening = USBADBSocket(filename: "disconnected:tcp:127.0.0.1:55317,server=on")
    #expect(listening?.address == "127.0.0.1:55317")
    #expect(listening?.connected == false)
    let connected = USBADBSocket(filename: "tcp:127.0.0.1:55317,server=on <-> 127.0.0.1:55318")
    #expect(connected?.address == listening?.address)
    #expect(connected?.connected == true)
    #expect(USBADBSocket(filename: "tcp:0.0.0.0:55317,server=on") == nil)
}

@Test func realCoreSmoke() async throws {
    let env = ProcessInfo.processInfo.environment
    guard let fixture = env["GEN5W_DESKTOP_TEST_PROFILE"],
          let runtime = env["GEN5W_DESKTOP_TEST_RUNTIME"] else { return }
    let profile = try JSONDecoder().decode(VMProfile.self, from: Data(contentsOf: URL(fileURLWithPath: fixture)))
    let settings = try JSONDecoder().decode(EmulatorSettings.self, from: Data(contentsOf: DesktopPaths.appSettings))
    let scratch = URL(fileURLWithPath: profile.overlay).deletingLastPathComponent()
        .appendingPathComponent("USB-test-\(UUID().uuidString)")
    let folder = scratch.appendingPathComponent("folder")
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: scratch) }
    let (process, files) = try Core.launch(profile, runtime: URL(fileURLWithPath: runtime), bootROM: settings.bootROM)
    print("Integration logs \(files.logs.path)")
    let control = RuntimeControl(files)
    defer {
        if process.isRunning { process.terminate() }
        process.waitUntilExit()
        try? FileManager.default.removeItem(at: files.control)
    }
    var ready = false
    for _ in 0..<50 {
        if (try? await control.status()) != nil { ready = true; break }
        guard process.isRunning else { break }
        try await Task.sleep(for: .milliseconds(100))
    }
    guard ready else { throw Failure("QEMU failed to initialize. \((try? Core.tail(files.hostLog)) ?? "")") }
    let state = try await control.status()
    #expect(state == "prelaunch")
    let frame = try await control.frame()
    print("VIOC frame \(frame.width)x\(frame.height)")
    #expect(frame.width > 0)
    #expect(try await control.registers().contains("CPU#"))
    try Data("Gen5W desktop USB fixture\n".utf8).write(to: folder.appendingPathComponent("hello.txt"))
    try await control.attachUSB(USBMedium(path: folder.path, folder: true))
    try await control.detachUSB()
    let raw = folder.deletingLastPathComponent().appendingPathComponent("USB-test.img")
    try Data(count: 1_048_576).write(to: raw)
    try await control.attachUSB(USBMedium(path: raw.path, folder: false))
    try await control.detachUSB()
    let guestUSB = env["GEN5W_DESKTOP_TEST_GUEST_USB"] != nil
    try Data("delete this file\n".utf8).write(to: folder.appendingPathComponent("delete-me.txt"))
    try await control.setPaused(false)
    #expect(try await control.status() == "running")
    if guestUSB {
        var hasShell = false
        for _ in 0..<180 {
            if let log = try? Core.tail(files.uart(.ap), limit: 2 * 1024 * 1024),
               log.contains("shell@") { hasShell = true; break }
            guard process.isRunning else { break }
            try await Task.sleep(for: .seconds(1))
        }
        guard hasShell else { throw Failure("The Android UART shell did not start.") }
        try await control.attachUSB(USBMedium(path: folder.path, folder: true))
        var seen = false
        for _ in 0..<180 {
            if let log = try? Core.tail(files.uart(.ap), limit: 2 * 1024 * 1024),
               log.contains("QEMU USB HARDDRIVE"), log.contains("Attached SCSI removable disk"),
               log.contains("Write Protect is off"), log.contains("sda: sda1") {
                seen = true
                print(log.split(separator: "\n").filter { $0.contains("HARDDRIVE") || $0.contains("removable disk") }.joined(separator: "\n"))
                break
            }
            guard process.isRunning else { break }
            try await Task.sleep(for: .seconds(1))
        }
        #expect(seen, "The guest must see a partition on the writable removable disk")
        let cable = UARTCable(path: files.console)
        cable.start()
        defer { cable.stop() }
        for _ in 0..<50 {
            if cable.isConnected { break }
            try await Task.sleep(for: .milliseconds(100))
        }
        #expect(cable.isConnected)
        let mountCheck = #"n=0; while [ "$n" -lt 45 ] && ! grep -q ' /mnt/media_rw/usb0 vfat rw,' /proc/mounts; do sleep 1; n=$((n+1)); done; grep ' /mnt/media_rw/usb0 vfat rw,' /proc/mounts"#
        func guestCommand(_ script: String, marker: String) async throws {
            // Split the printed marker so the echoed command cannot satisfy the check.
            let middle = marker.index(marker.startIndex, offsetBy: marker.count / 2)
            cable.send(Data(("{ " + script + "; } && echo " + marker[..<middle]
                            + "''" + marker[middle...] + "\n").utf8))
            for _ in 0..<60 {
                if try Core.tail(files.uart(.ap), limit: 2 * 1024 * 1024)
                    .split(whereSeparator: \.isNewline).contains(where: { $0 == marker }) {
                    return
                }
                try await Task.sleep(for: .seconds(1))
            }
            throw Failure("Guest command did not complete. See \(files.uart(.ap).path)")
        }

        try await guestCommand(mountCheck, marker: "FOLDER_MOUNT_COMPLETE")
        if env["GEN5W_DESKTOP_TEST_GUEST_USB_WRITEBACK"] != nil {
            if let consoleSetup = env["GEN5W_DESKTOP_TEST_GUEST_USB_CONSOLE_SETUP"] {
                cable.send(Data((consoleSetup + "\n").utf8))
            }
            try await guestCommand(
                #"cd /mnt/media_rw/usb0 && cat hello.txt && mkdir 'Guest directory' && echo created > 'Guest directory/New name.txt' && echo replacement > hello.txt && mv hello.txt 'Renamed on Android.txt' && rm delete-me.txt && sync"#,
                marker: "FOLDER_WRITEBACK_COMPLETE")
            let result = folder.appendingPathComponent("Renamed on Android.txt")
            for _ in 0..<10 {
                if FileManager.default.fileExists(atPath: result.path) { break }
                try await Task.sleep(for: .seconds(1))
            }
            #expect(try String(contentsOf: result, encoding: .utf8) == "replacement\n")
            #expect(try String(contentsOf: folder.appendingPathComponent("Guest directory/New name.txt"),
                               encoding: .utf8) == "created\n")
            #expect(!FileManager.default.fileExists(atPath: folder.appendingPathComponent("hello.txt").path))
            #expect(!FileManager.default.fileExists(atPath: folder.appendingPathComponent("delete-me.txt").path))
            try await guestCommand("cd / && sync", marker: "FOLDER_SYNC_COMPLETE")
        }

        if let updateFolder = env["GEN5W_DESKTOP_TEST_UPDATE_FOLDER"] {
            let packageCount = try FileManager.default.contentsOfDirectory(atPath: updateFolder)
                .filter { $0.hasPrefix("new_system_package_") && $0.hasSuffix(".tar") }.count
            try await control.detachUSB()
            try await guestCommand(
                #"n=0; while [ "$n" -lt 30 ] && grep -q ' /mnt/media_rw/usb0 vfat ' /proc/mounts; do sleep 1; n=$((n+1)); done; ! grep -q ' /mnt/media_rw/usb0 vfat ' /proc/mounts"#,
                marker: "FOLDER_UNMOUNT_COMPLETE")
            try await control.attachUSB(USBMedium(path: updateFolder, folder: true))
            try await guestCommand(mountCheck, marker: "UPDATE_FOLDER_MOUNT_COMPLETE")
            if env["GEN5W_DESKTOP_TEST_GUEST_USB_WRITEBACK"] != nil {
                try await guestCommand(
                    #"cd /mnt/media_rw/usb0 && test -s NEW_TarList.txt_encrypted && set -- new_system_package_*.tar && test "$#" -eq \#(packageCount) && echo "$# update packages" && cd /"#,
                    marker: "UPDATE_FOLDER_PACKAGE_SCAN_COMPLETE")
            }
            try await control.detachUSB()
        }
        let live = try await control.frame()
        print("Live VIOC frame \(live.width)x\(live.height)")

    }
    try await control.powerOff()
    process.waitUntilExit()
    #expect(process.terminationStatus == 0)
}

@Test func realBootstubBoot() async throws {
    let env = ProcessInfo.processInfo.environment
    guard let fixture = env["GEN5W_DESKTOP_TEST_PROFILE"],
          let runtime = env["GEN5W_DESKTOP_TEST_RUNTIME"] else { return }
    let profile = try JSONDecoder().decode(VMProfile.self, from: Data(contentsOf: URL(fileURLWithPath: fixture)))
    let (process, files) = try Core.launch(profile, runtime: URL(fileURLWithPath: runtime), bootROM: "")
    print("Boot stub integration logs \(files.logs.path)")
    defer {
        if process.isRunning { process.terminate() }
        process.waitUntilExit()
        try? FileManager.default.removeItem(at: files.control)
    }
    var reachedLK = false
    for _ in 0..<120 {
        if (try? Core.tail(files.uart(.ap)))?.contains("welcome to lk") == true {
            reachedLK = true
            break
        }
        guard process.isRunning else { break }
        try await Task.sleep(for: .milliseconds(500))
    }
    #expect(reachedLK, "The bundled Rust boot stub must reach stock LK. See \(files.logs.path).")
    #expect(try Core.tail(files.uart(.r5)).contains("[open-r5] BL1 verified; entering"))
    try await RuntimeControl(files).powerOff()
}

@Test func realMicomBoot() async throws {
    let env = ProcessInfo.processInfo.environment
    guard let fixture = env["GEN5W_DESKTOP_MICOM_TEST_PROFILE"],
          let runtime = env["GEN5W_DESKTOP_TEST_RUNTIME"] else { return }
    let profile = try JSONDecoder().decode(VMProfile.self, from: Data(contentsOf: URL(fileURLWithPath: fixture)))
    let settings = try JSONDecoder().decode(EmulatorSettings.self, from: Data(contentsOf: DesktopPaths.appSettings))
    let (process, files) = try Core.launch(profile, runtime: URL(fileURLWithPath: runtime), bootROM: settings.bootROM)
    print("MICOM integration logs \(files.logs.path)")
    defer {
        if process.isRunning { process.terminate() }
        process.waitUntilExit()
        if let micom = files.micomProcess {
            if micom.isRunning { micom.terminate() }
            micom.waitUntilExit()
        }
        try? FileManager.default.removeItem(at: files.control)
    }
    let micom = try #require(files.micomProcess)
    let tx = files.micomOutput.appendingPathComponent("uart1-tx.bin")
    let requireWelcome = env["GEN5W_DESKTOP_MICOM_TEST_WELCOME"] == "1"
    let requireIdleCamera = env["GEN5W_DESKTOP_MICOM_TEST_IDLE_CAMERA"] == "1"
    let requireEEPROM = env["GEN5W_DESKTOP_MICOM_TEST_EEPROM"] == "1"
    var nextStatusCheck: TimeInterval = 0
    let deadline = ProcessInfo.processInfo.systemUptime + 600
    while process.isRunning && micom.isRunning && ProcessInfo.processInfo.systemUptime < deadline {
        if let bytes = try? Data(contentsOf: tx) {
            // LK can request the BSP identity more than once before Android starts.
            var start = 0
            let bspPrefix = Data("bsp".utf8)
            while bytes.count >= start + 8, bytes.dropFirst(start).starts(with: bspPrefix) {
                #expect(bytes.dropFirst(start).prefix(8).reduce(UInt8(0), ^) == 0)
                start += 8
            }
            // Stock-image firmware can reach Android without LK's optional BSP reply.
            if (start > 0 || requireWelcome || requireIdleCamera || requireEEPROM), bytes.count >= start + 9,
               bytes[start] == 0xff, bytes[start + 4] == 0x81, bytes[start + 5] == 0x01 {
                let length = 8 + Int(bytes[start + 6]) * 256 + Int(bytes[start + 7])
                if length >= 9, bytes.count >= start + length {
                    #expect(bytes.dropFirst(start).prefix(length).reduce(UInt8(0), ^) == 0)
                    let uart = files.logs.appendingPathComponent("uart2.log")
                    if let requests = try? Data(contentsOf: uart),
                       requests.range(of: Data([0xff, 0x88, 0x0c, 0x01, 0x0c, 0x5f])) != nil ||
                       requests.range(of: Data([0xff, 0x88, 0x0c, 0x01, 0x0c, 0x01])) != nil {
                        let console = try Core.tail(files.uart(.ap))
                        if console.range(of: #"Micom Connected\s*:\s*true"#, options: .regularExpression) != nil {
                            #expect(try Core.tail(files.uart(.r5)).contains("welcome to BL1"))
                            if requireIdleCamera {
                                try #require(length > 16 && bytes[start + 16] & 0x40 == 0)
                                let bootLog = String(decoding: try Data(contentsOf: files.uart(.ap)), as: UTF8.self)
                                if bootLog.contains("DIRECT_DISPLAY_IF_START")
                                    || bootLog.contains("SET_HANDOVER_PROPERTY : 0") {
                                    throw Failure("Android started camera handover with idle switches. See \(files.logs.path).")
                                }
                                guard bootLog.contains("STOP_EARLY_CAMERA"),
                                      bootLog.contains("CM Last Gear Status: 0") else {
                                    try await Task.sleep(for: .seconds(1))
                                    continue
                                }
                                #expect(!bootLog.contains("CM_SEND_COMMAND - wait_event_interruptible_timeout: 0"))
                            }
                            if requireEEPROM {
                                var decoder = MicomFrameDecoder()
                                let replies = decoder.feed(Data(bytes.dropFirst(start))).filter {
                                    $0.header == Data([0x01, 0x8a, 0x01, 0x81])
                                }
                                // NEEV reads EEPROM for 0x0199. Android sends 0x019b next.
                                guard let eeprom = replies.firstIndex(where: {
                                    $0.command == 0x99 && $0.payload.count == 10
                                }), replies.dropFirst(eeprom + 1).contains(where: { $0.command == 0x9b }) else {
                                    try await Task.sleep(for: .seconds(1))
                                    continue
                                }
                            }
                            if !requireWelcome {
                                try await RuntimeControl(files).powerOff()
                                return
                            }
                            let welcomeRequest = MicomFrameCodec.welcomeRequest
                            if requests.range(of: welcomeRequest) != nil,
                               let events = try? String(contentsOf: files.hostLog, encoding: .utf8),
                               events.contains("Android 0x01fb triggered virtual cluster Welcome start") {
                                try await RuntimeControl(files).powerOff()
                                return
                            }
                        }
                        if ProcessInfo.processInfo.systemUptime >= nextStatusCheck {
                            try queryAndroidMicomStatus(files)
                            nextStatusCheck = ProcessInfo.processInfo.systemUptime + 5
                        }
                    }
                }
            }
        }
        try await Task.sleep(for: .seconds(1))
    }
    if requireEEPROM {
        throw Failure("Android did not complete the MICOM EEPROM and follow-up queries. See \(files.logs.path).")
    }
    if requireWelcome {
        throw Failure("Android did not exchange the Welcome trigger and cluster start. See \(files.logs.path).")
    }
    if requireIdleCamera {
        throw Failure("Android did not confirm idle camera shutdown with MICOM connected. See \(files.logs.path).")
    }
    throw Failure("Android did not report MICOM connected. See \(files.logs.path).")
}

@Test func realLightweightWelcome() async throws {
    let env = ProcessInfo.processInfo.environment
    guard let fixture = env["GEN5W_DESKTOP_LIGHTWEIGHT_TEST_PROFILE"],
          let runtime = env["GEN5W_DESKTOP_TEST_RUNTIME"] else { return }
    let profile = try JSONDecoder().decode(VMProfile.self, from: Data(contentsOf: URL(fileURLWithPath: fixture)))
    guard profile.micom, profile.selectedMicomFlash == nil else {
        throw Failure("The lightweight Welcome test requires the diagnostic MICOM peer.")
    }
    let settings = try JSONDecoder().decode(EmulatorSettings.self, from: Data(contentsOf: DesktopPaths.appSettings))
    let (process, files) = try Core.launch(profile, runtime: URL(fileURLWithPath: runtime), bootROM: settings.bootROM)
    print("Lightweight Welcome integration logs \(files.logs.path)")
    defer {
        if process.isRunning { process.terminate() }
        process.waitUntilExit()
        try? FileManager.default.removeItem(at: files.control)
    }
    var nextStatusCheck: TimeInterval = 0
    let deadline = ProcessInfo.processInfo.systemUptime + 600
    while process.isRunning && ProcessInfo.processInfo.systemUptime < deadline {
        let events = (try? String(contentsOf: files.hostLog, encoding: .utf8)) ?? ""
        if events.contains("lightweight peer answered Android 0x0101") {
            let console = try Core.tail(files.uart(.ap))
            if events.contains("Android 0x01fb triggered virtual cluster Welcome start"),
               console.range(of: #"Micom Connected\s*:\s*true"#, options: .regularExpression) != nil {
                #expect(try Core.tail(files.uart(.r5)).contains("welcome to BL1"))
                try await RuntimeControl(files).powerOff()
                return
            }
            if ProcessInfo.processInfo.systemUptime >= nextStatusCheck {
                try queryAndroidMicomStatus(files)
                nextStatusCheck = ProcessInfo.processInfo.systemUptime + 5
            }
        }
        try await Task.sleep(for: .seconds(1))
    }
    throw Failure("The lightweight peer did not drive Android through Welcome start. See \(files.logs.path).")
}

@Test @MainActor func uartTerminalRendersThroughLibGhostty() throws {
    let terminal = UARTTerminal()
    let view = TerminalView(frame: NSRect(x: 0, y: 0, width: 640, height: 320))
    view.controller = terminal.viewState.controller
    view.delegate = terminal.viewState
    view.configuration = terminal.viewState.configuration
    let window = NSWindow(contentRect: view.frame, styleMask: [.titled], backing: .buffered, defer: false)
    window.contentView = view
    defer { window.contentView = nil }

    terminal.session.receive(Data("plain\r\n\u{1b}[31mred\u{1b}[0m".utf8))
    #expect(terminal.session.waitForPendingOutput())
    let viewport = try #require(terminal.session.readViewportText())
    #expect(viewport.contains("plain"))
    #expect(viewport.contains("red"))
}

@Test func uartLogReaderFollowsAppends() throws {
    let url = FileManager.default.temporaryDirectory.appendingPathComponent("gen5w-uart-\(UUID().uuidString).log")
    defer { try? FileManager.default.removeItem(at: url) }
    try Data("abc\nDEFGH".utf8).write(to: url)
    var reader = UARTLogReader(limit: 6)
    let first = try reader.pull(from: url)
    #expect(first == .appended(Data("DEFGH".utf8)))
    #expect(try reader.pull(from: url) == nil)

    let handle = try FileHandle(forWritingTo: url)
    try handle.seekToEnd()
    try handle.write(contentsOf: Data("!\n".utf8))
    try handle.close()
    #expect(try reader.pull(from: url) == .appended(Data("!\n".utf8)))

    let leading = Data("é".utf8.prefix(1))
    try leading.write(to: url)
    var split = UARTLogReader()
    #expect(try split.pull(from: url) == .appended(leading))
    let trailing = Data("é".utf8.dropFirst())
    let writer = try FileHandle(forWritingTo: url)
    try writer.seekToEnd()
    try writer.write(contentsOf: trailing)
    try writer.close()
    #expect(try split.pull(from: url) == .appended(trailing))

    try Data("new".utf8).write(to: url)
    #expect(try reader.pull(from: url) == .reset(Data("new".utf8)))
}

@Test func micomFrameCodecDecodesSplitAndResyncs() throws {
    let vectors: [(Data, UInt8, Data)] = [
        (Data([0x8a, 0x01, 0x01, 0x01]), 0x01, Data()),
        (Data([0x8a, 0x01, 0x01, 0x01]), 0xfb, Data([0x01])),
        (Data([0x4d, 0xc3, 0x00, 0xcd]), 0x01, Data([0x01])),
    ]
    let wires = [MicomFrameCodec.startupRequest, MicomFrameCodec.welcomeRequest, MicomFrameCodec.welcomeResponse]
    for ((header, command, payload), wire) in zip(vectors, wires) {
        #expect(try MicomFrameCodec.encode(header: header, command: command, payload: payload) == wire)
        #expect(wire.reduce(UInt8(0), ^) == 0)
        var decoder = MicomFrameDecoder()
        #expect(decoder.feed(wire) == [MicomFrame(header: header, command: command, payload: payload)])
        #expect(decoder.dropped == 0)
    }
    let splitWire = MicomFrameCodec.welcomeRequest
    for split in 0..<splitWire.count {
        var decoder = MicomFrameDecoder()
        #expect(decoder.feed(splitWire.prefix(split)) == [])
        #expect(decoder.feed(splitWire.suffix(splitWire.count - split)) == [
            MicomFrame(header: Data([0x8a, 0x01, 0x01, 0x01]), command: 0xfb, payload: Data([0x01]))])
    }
    var resync = MicomFrameDecoder()
    var bad = MicomFrameCodec.welcomeRequest
    bad[bad.count - 1] ^= 0x01
    #expect(resync.feed(bad + MicomFrameCodec.welcomeRequest).count == 1)
    #expect(resync.dropped > 0)
    var noise = MicomFrameDecoder()
    #expect(noise.feed(Data([0x42, 0x00]) + MicomFrameCodec.startupRequest).count == 1)
    #expect(noise.dropped == 2)
}

@Test func uartCableDeliversInputAndDrains() async throws {
    let path = "/tmp/gen5w-uart-\(UUID().uuidString)"
    let server = try LocalListener(path)
    defer { server.close() }
    let cable = UARTCable(path: path)
    cable.start()
    let client = try server.accept(timeout: 2)
    cable.send(Data("hi".utf8))
    #expect(try client.readExact(2, timeout: 2) == Data("hi".utf8))
    try client.writeAll(Data(repeating: 0x61, count: 256 * 1024), timeout: 2)
    client.close()
    let again = try server.accept(timeout: 2)
    cable.send(Data("b".utf8))
    #expect(try again.readExact(1, timeout: 2) == Data("b".utf8))
    cable.stop()
    again.close()
}

private struct LocalListener {
    let fd: Int32
    let path: String

    init(_ path: String) throws {
        self.path = path
        unlink(path)
        fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { throw Failure("socket") }
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        address.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
        let bytes = Array(path.utf8) + [UInt8(0)]
        guard bytes.count <= MemoryLayout.size(ofValue: address.sun_path) else { throw Failure("path") }
        withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: bytes) }
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bound == 0, listen(fd, 4) == 0 else { throw Failure("listen errno \(errno)") }
        _ = fcntl(fd, F_SETFL, O_NONBLOCK)
    }

    func close() {
        Darwin.close(fd)
        unlink(path)
    }

    func accept(timeout: TimeInterval) throws -> LocalSocket {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            var descriptor = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            if poll(&descriptor, 1, 50) > 0 {
                let client = Darwin.accept(fd, nil, nil)
                if client >= 0 { return LocalSocket(fd: client) }
            }
        }
        throw Failure("accept timed out")
    }
}

private struct LocalSocket {
    let fd: Int32

    func close() { Darwin.close(fd) }

    func writeAll(_ data: Data, timeout: TimeInterval) throws {
        var rest = data
        let deadline = Date().addingTimeInterval(timeout)
        while !rest.isEmpty {
            let count = rest.withUnsafeBytes { raw -> Int in
                guard let base = raw.baseAddress else { return -1 }
                return Darwin.write(fd, base, raw.count)
            }
            if count > 0 { rest.removeFirst(count); continue }
            guard Date() < deadline, count < 0, [EAGAIN, EWOULDBLOCK, EINTR].contains(errno) else {
                throw Failure("write failed errno \(errno)")
            }
            var descriptor = pollfd(fd: fd, events: Int16(POLLOUT), revents: 0)
            _ = poll(&descriptor, 1, 50)
        }
    }

    func readExact(_ count: Int, timeout: TimeInterval) throws -> Data {
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        let deadline = Date().addingTimeInterval(timeout)
        while data.count < count {
            guard Date() < deadline else { throw Failure("read timed out after \(data.count) bytes") }
            var descriptor = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            if poll(&descriptor, 1, 50) == 0 { continue }
            let n = Darwin.read(fd, &buffer, min(buffer.count, count - data.count))
            if n > 0 { data.append(contentsOf: buffer.prefix(n)); continue }
            guard n < 0, [EAGAIN, EWOULDBLOCK, EINTR].contains(errno) else {
                throw Failure("read failed errno \(errno)")
            }
        }
        return data
    }
}

private func queryAndroidMicomStatus(_ files: RuntimeFiles) throws {
    let serial = Process()
    let input = Pipe()
    serial.executableURL = URL(fileURLWithPath: "/usr/bin/nc")
    serial.arguments = ["-w", "2", "-U", files.console]
    serial.standardInput = input
    serial.standardOutput = FileHandle.nullDevice
    serial.standardError = FileHandle.nullDevice
    try serial.run()
    try input.fileHandleForWriting.write(contentsOf: Data("\ndumpsys com.hkmc.micom.system | grep -e 'Micom Connected' -e BootMode -e IGN\n".utf8))
    try input.fileHandleForWriting.close()
    serial.waitUntilExit()
}

@Test func audioProfileRoundTripsAndSuppliesBoardIdentityToQEMU() throws {
    var profile = VMProfile()
    profile.audioPath = .external
    profile.audioInputs = .spdif
    profile.audioRate = 48000
    profile.microphoneSource = "CoreAudio,USB"
    profile.boardADC.hw = 700
    profile.micomVehicleCode = 0xe8
    profile.micomCountryCode = 0x01
    let decoded = try JSONDecoder().decode(VMProfile.self, from: JSONEncoder().encode(profile))
    #expect(decoded == profile)

    let file = URL(fileURLWithPath: "/tmp/audio-test")
    let paths = RuntimeFiles(control: file, logs: file)
    let args = Core.arguments(decoded, rom: file, otp: file,
                              bootSize: MachineImage.bootAreaSize, overlay: file, files: paths)
    let machine = try #require(args.first { $0.hasPrefix("gen5w-tcc803x-v1,") })
    #expect(machine.contains("audio-path=external"))
    #expect(machine.contains("audio-inputs=2"))
    #expect(machine.contains("audio-rate=48000"))
    #expect(machine.contains("board-adc-hw=700"))
    #expect(args.contains("coreaudio,id=gen5w-audio"))
    #expect(machine.contains("microphone-audiodev=gen5w-microphone"))
    #expect(args.contains("coreaudio,id=gen5w-microphone,timer-period=2000,in.fixed-settings=off,in-device=CoreAudio,,USB"))
    #expect(args.contains("gen5w-tcc803x-micom-bsp-test.vehicle-code=232"))
    #expect(args.contains("gen5w-tcc803x-micom-bsp-test.country-code=1"))

    let checkpoint = Core.saveStateConfiguration(decoded)
    #expect(checkpoint["audio_path"] == "external")
    #expect(checkpoint["audio_rate"] == "48000")
    #expect(checkpoint["board_adc_hw"] == "700")
    #expect(checkpoint["micom_vehicle_code"] == "232")
    #expect(checkpoint["micom_country_code"] == "1")

    profile.audioPath = .off
    profile.microphoneSource = ""
    let captureOnly = Core.arguments(profile, rom: file, otp: file,
                                     bootSize: MachineImage.bootAreaSize, overlay: file, files: paths)
    #expect(!captureOnly.contains("coreaudio,id=gen5w-audio"))
    #expect(captureOnly.contains("coreaudio,id=gen5w-microphone,timer-period=2000,in.fixed-settings=off"))

    profile.micomFlash = "/tmp/firmware"
    profile.micomADCSample = 950
    let firmware = Core.arguments(profile, rom: file, otp: file,
                                  bootSize: MachineImage.bootAreaSize, overlay: file, files: paths)
    #expect(!firmware.contains { $0.contains(".vehicle-code=") || $0.contains(".country-code=") })
    #expect(Core.saveStateConfiguration(profile)["micom_adc_sample"] == "950")
}
