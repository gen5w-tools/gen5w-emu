import Gen5WRemote
import Darwin
import Foundation
import Gen5WControl
import CoreGraphics
import Gen5WCore

import Gen5WService

struct USBMedium: Sendable {
    let path: String
    let folder: Bool
}

actor RuntimeControl {
    let files: RuntimeFiles
    private var inputClient: QMPClient?
    private let client: SupervisorClient?
    private let vm: UUID?
    private let run: UUID?

    init(_ files: RuntimeFiles, client: SupervisorClient? = nil, vm: UUID? = nil, run: UUID? = nil) {
        self.files = files
        self.client = client
        self.vm = vm
        self.run = run
    }

    private func remote(_ operation: VMOperation, _ arguments: [String: Any] = [:], timeout: Int = 30) throws -> Data? {
        guard let client, let vm, let run else { return nil }
        return try client.raw(VMRequest(operation, vm: vm.uuidString, run: run, arguments: arguments), timeout: timeout)
    }

    func setMicomWakeInputs(_ enabled: Bool) throws {
        if try remote(.peripheral, ["action": "micomWake", "enabled": enabled]) != nil { return }
        guard files.micomProcess?.isRunning == true else { throw Failure("MICOM firmware is offline.") }
        let path = files.micomOutput.appendingPathComponent("vehicle-state.json")
        try GuestControl.setWake(enabled, state: path)
    }

    func status() throws -> String {
        try GuestControl.status(QMPClient(files.qmp, timeout: 2))
    }

    func powerOff() throws {
        if try remote(.stop) != nil { return }
        _ = try QMPClient(files.qmp, timeout: 3).command("quit")
    }

    func registers() throws -> String {
        if let payload = try remote(.capture, ["kind": "registers", "all": true]) {
            let reply = try JSONSerialization.jsonObject(with: payload) as? [String: Any]
            let item = (reply?["items"] as? [[String: Any]])?.first
            if let text = item?["text"] as? String { return text }
            throw Failure(item?["error"] as? String ?? "The supervisor returned no CPU registers.")
        }
        return try GuestControl.registers(QMPClient(files.qmp, timeout: 3))
    }

    func setPaused(_ pause: Bool) throws {
        if try remote(pause ? .pause : .resume) != nil { return }
        _ = try QMPClient(files.qmp, timeout: 3).command(pause ? "stop" : "cont")
    }

    func usbADB() throws -> USBADBSocket? {
        guard files.usbADB else { return nil }
        if let payload = try remote(.peripheral, ["action": "adb"]) {
            guard let reply = try JSONSerialization.jsonObject(with: payload) as? [String: Any],
                  let address = reply["address"] as? String else { return nil }
            let prefix = reply["connected"] as? Bool == true ? "" : "disconnected:"
            return USBADBSocket(filename: prefix + "tcp:" + address)
        }
        return try GuestControl.adb(QMPClient(files.qmp, timeout: 2))
    }

    func snapshot(named tag: String, restore: Bool) throws {
        if try remote(.checkpoint, ["action": restore ? "restore" : "save", "name": tag], timeout: 620) != nil { return }
        try GuestControl.snapshot(QMPClient(files.qmp, timeout: 600), tag: tag, restore: restore)
    }

    func sendTouch(_ touch: GuestTouch) throws {
        // The main monitor accepts one connection at a time. Keep the touch
        // session on its own monitor so VM controls can still connect.
        do {
            let client = try inputClient ?? QMPClient(files.inputQMP, timeout: 2)
            try GuestControl.touch(client, x: touch.x, y: touch.y, down: touch.phase != .up, timeout: 2)
            inputClient = client
        } catch {
            // A failed acknowledgement leaves delivery uncertain. Reconnect
            // for the next event without replaying a possibly delivered one.
            inputClient = nil
            throw error
        }
    }

    func frame() async throws -> CGImage {
        // Feed QEMU's PPM stream directly into memory to avoid writing each frame to the SSD.
        let target = files.control.appendingPathComponent("frame-\(UUID().uuidString)")
        guard mkfifo(target.path, 0o600) == 0 else { throw Failure("Cannot create the display pipe.") }
        defer { try? FileManager.default.removeItem(at: target) }
        let reader = open(target.path, O_RDONLY | O_NONBLOCK | O_CLOEXEC)
        guard reader >= 0 else { throw Failure("Cannot open the display pipe for reading.") }
        // Keep the reader from seeing EOF before QEMU has opened its end.
        let writer = open(target.path, O_WRONLY | O_NONBLOCK | O_CLOEXEC)
        guard writer >= 0 else {
            close(reader)
            throw Failure("Cannot open the display pipe for writing.")
        }
        let stream = Task.detached { try Self.readFrame(reader) }
        do {
            let client = try QMPClient(files.qmp, timeout: 2)
            _ = try client.command("screendump", arguments: ["filename": target.path])
        } catch {
            try? FileManager.default.removeItem(at: target)
            close(writer)
            _ = await stream.result
            throw error
        }
        close(writer)
        return try Self.decodeFrame(await stream.value)
    }

    private static func readFrame(_ fd: Int32) throws -> Data {
        defer { close(fd) }
        var image = Data()
        var buffer = [UInt8](repeating: 0, count: 32 * 1024)
        let deadline = ProcessInfo.processInfo.systemUptime + 4
        while ProcessInfo.processInfo.systemUptime < deadline {
            var descriptor = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            let result = poll(&descriptor, 1, 250)
            if result < 0 && errno == EINTR { continue }
            guard result >= 0 else { break }
            // Darwin can report no poll event after the final FIFO writer closes.
            // A nonblocking read still distinguishes EOF from an idle writer.
            let count = Darwin.read(fd, &buffer, buffer.count)
            if count == 0 { return image }
            if count < 0 && [EAGAIN, EINTR].contains(errno) { continue }
            guard count > 0, image.count + count <= 32 * 1024 * 1024 else { break }
            image.append(contentsOf: buffer.prefix(count))
        }
        throw Failure("Could not read a complete QEMU display frame (\(image.count) bytes).")
    }

    static func decodeFrame(_ data: Data) throws -> CGImage {
        // QEMU writes a P6 header, split into magic, dimensions and maximum value.
        var cursor = data.startIndex
        var header: [Substring] = []
        for _ in 0..<3 {
            guard let end = data[cursor...].prefix(80).firstIndex(of: 10) else {
                throw Failure("Incomplete QEMU display frame.")
            }
            header += String(decoding: data[cursor..<end], as: UTF8.self).split(separator: " ")
            cursor = end + 1
        }
        guard header.count == 4, header[0] == "P6", header[3] == "255",
              let width = Int(header[1]), let height = Int(header[2]),
              (1...8192).contains(width), (1...8192).contains(height),
              data.count - cursor == ((width * 3 + 3) & ~3) * height,
              let provider = CGDataProvider(data: Data(data[cursor...]) as CFData),
              let image = CGImage(width: width, height: height, bitsPerComponent: 8, bitsPerPixel: 24,
                                  bytesPerRow: (width * 3 + 3) & ~3, space: CGColorSpaceCreateDeviceRGB(),
                                  bitmapInfo: [], provider: provider, decode: nil,
                                  shouldInterpolate: true, intent: .defaultIntent) else {
            throw Failure("Unsupported QEMU display frame.")
        }
        return image
    }

    func attachUSB(_ medium: USBMedium) throws {
        if try remote(.peripheral, ["action": "attach", "path": medium.path, "folder": medium.folder], timeout: 620) != nil { return }
        let url = try medium.folder ? VMProfile.directory(medium.path) : VMProfile.file(medium.path)
        let client = try QMPClient(files.qmp, timeout: 8)
        try GuestControl.ejectStorage(client)
        try GuestControl.attachUSB(client, path: url, folder: medium.folder)
    }

    func attachPassthroughUSB(socketPath: String, speed: USBDeviceSpeed) throws {
        let client = try QMPClient(files.qmp, timeout: 8)
        try GuestControl.attachPassthroughUSB(client, socketPath: socketPath, speed: speed)
    }

    func attachPassthroughUSB(socketPath: String, speed: USBDeviceSpeed,
                              chardevID: String, deviceID: String, port: String) throws {
        if try remote(.peripheral, [
            "action": "attachPassthrough", "socket": socketPath, "speed": speed.rawValue,
            "chardev": chardevID, "device": deviceID, "port": port
        ]) != nil { return }
        let client = try QMPClient(files.qmp, timeout: 8)
        try GuestControl.attachPassthroughUSB(client, socketPath: socketPath, speed: speed,
                                              chardevID: chardevID, deviceID: deviceID, port: port)
    }

    func detachUSB() throws {
        try GuestControl.ejectUSB(QMPClient(files.qmp, timeout: 5))
    }

    func detachStorage() throws {
        if try remote(.peripheral, ["action": "eject"], timeout: 620) != nil { return }
        try GuestControl.ejectStorage(QMPClient(files.qmp, timeout: 5))
    }

    func detachPassthrough(chardevID: String, deviceID: String) throws {
        if try remote(.peripheral, ["action": "detachPassthrough", "chardev": chardevID, "device": deviceID]) != nil { return }
        try GuestControl.ejectPassthrough(QMPClient(files.qmp, timeout: 5), chardevID: chardevID, deviceID: deviceID)
    }
}
