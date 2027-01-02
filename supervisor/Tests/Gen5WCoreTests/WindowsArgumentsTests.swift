import Foundation
import Gen5WCore
import Testing

@Test func windowsQEMUUsesStdioQMPAndFileUARTs() throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("gen5w, windows")
    let rom = root.appendingPathComponent("bootrom_r5.bin")
    let otp = root.appendingPathComponent("otp.bin")
    let overlay = root.appendingPathComponent("emmc.qcow2")
    let logs = root.appendingPathComponent("logs")
    var gps = GPSConfiguration()
    gps.enabled = true
    gps.latitude = -33.25
    gps.longitude = 151.5

    let args = QEMUMachine.windowsArguments(rom: rom, otp: otp, overlay: overlay, logs: logs,
                                            audio: true, ev6: true, gps: gps, adb: true)
    func values(_ flag: String) -> [String] {
        zip(args, args.dropFirst()).compactMap { $0 == flag ? $1 : nil }
    }
    let machine = try #require(values("-M").first)
    #expect(machine.contains("r5-rom=" + rom.path.replacingOccurrences(of: ",", with: ",,")))
    #expect(machine.contains(",gps=on,gps-latitude=-33.25,gps-longitude=151.5,"))
    #expect(machine.contains(",usb-adb-chardev=gen5w-adb"))
    #expect(values("-nic") == ["none"])
    #expect(values("-display") == ["sdl,gl=off,show-cursor=on"])
    #expect(values("-qmp") == ["stdio"])
    #expect(values("-audiodev") == ["sdl,id=gen5w-audio,in.voices=0"])
    #expect(values("-serial") == ["chardev:uart0", "null", "null", "null", "null", "chardev:uart5"])
    #expect(values("-chardev").contains("file,id=uart0,path=" + logs.appendingPathComponent("uart0.log").path.replacingOccurrences(of: ",", with: ",,")))
    #expect(values("-chardev").contains("socket,id=gen5w-adb,host=127.0.0.1,port=0,server=on,wait=off,nodelay=on"))
    let globals = values("-global")
    #expect(globals.contains("gen5w-tcc803x-micom-bsp-test.vehicle-peer=on"))
    #expect(globals.contains("gen5w-tcc803x-micom-bsp-test.vehicle-code=204"))
    #expect(globals.contains("gen5w-tcc803x-micom-bsp-test.country-code=1"))
}

@Test func posixQEMUKeepsSocketControlAndHeadlessDisplay() {
    let root = FileManager.default.temporaryDirectory
    let machine = QEMUMachine(cpus: 4, consoleGPIO: "high", displayStrap: true, micom: true,
                              firmwareMicom: false, engineType: 1, pauseTZC: false, copyOnRead: true)
    let args = machine.arguments(rom: root, otp: root, overlay: root, control: root, logs: root,
                                 micomOutput: root, adb: false, debugger: false, paused: false)
    #expect(args.contains("unix:\(root.appendingPathComponent("qmp").path),server=on,wait=off"))
    #expect(args.contains("socket,id=uart0,path=\(root.appendingPathComponent("uart0").path),server=on,wait=off,logfile=\(root.appendingPathComponent("uart0.log").path)"))
    #expect(!args.contains("gen5w-tcc803x-micom-bsp-test.vehicle-peer=on"))
    #expect(!args.contains("sdl,gl=off,show-cursor=on"))
}

@Test func windowsADBEndpointAcceptsOnlyLocalListeners() {
    let listening = USBADBSocket(filename: "disconnected:localhost:65535")
    #expect(listening?.address == "127.0.0.1:65535")
    #expect(listening?.connected == false)
    let connected = USBADBSocket(filename: "tcp:127.0.0.1:55317,server=on <-> 127.0.0.1:55318")
    #expect(connected?.address == "127.0.0.1:55317")
    #expect(connected?.connected == true)
    for invalid in ["tcp:0.0.0.0:55317", "localhost:0", "localhost:65536", "tcp:127.0.0.1:,55317",
                    "localhost.example:55317", "localhost:+1", "localhost:1\n"] {
        #expect(USBADBSocket(filename: invalid) == nil)
    }
}
