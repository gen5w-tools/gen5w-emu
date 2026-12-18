import XCTest
@testable import Gen5WCore
import Gen5WControl

final class USBPassthroughTests: XCTestCase {
    func testSpeedTargetBusSelection() {
        XCTAssertEqual(USBDeviceSpeed.low.targetBus, "usb-bus.3")
        XCTAssertEqual(USBDeviceSpeed.full.targetBus, "usb-bus.3")
        XCTAssertEqual(USBDeviceSpeed.unknown.targetBus, "usb-bus.3")
        XCTAssertEqual(USBDeviceSpeed.high.targetBus, "usb-bus.4")
        XCTAssertEqual(USBDeviceSpeed.super.targetBus, "usb-bus.4")
    }

    func testResolveDeviceByBusAddrAndVidPid() throws {
        let devices = [
            HostUSBDeviceInfo(bus: 1, address: 3, port: 1, speed: .full,
                              vendorID: 0x046d, productID: 0xc52b, bcdDevice: 0x1200,
                              deviceClass: 0, manufacturer: "Logitech", product: "USB Receiver", serial: ""),
            HostUSBDeviceInfo(bus: 2, address: 5, port: 2, speed: .high,
                              vendorID: 0x0781, productID: 0x5583, bcdDevice: 0x0100,
                              deviceClass: 0, manufacturer: "SanDisk", product: "Ultra", serial: "1234"),
            HostUSBDeviceInfo(bus: 2, address: 6, port: 3, speed: .high,
                              vendorID: 0x0781, productID: 0x5583, bcdDevice: 0x0100,
                              deviceClass: 0, manufacturer: "SanDisk", product: "Ultra", serial: "5678"),
        ]

        let logi = try USBHostDiscovery.resolveDevice("046d:c52b", from: devices)
        XCTAssertEqual(logi.id, "1:3")
        XCTAssertEqual(logi.displayName, "Logitech USB Receiver (046d:c52b)")

        let byBusAddr = try USBHostDiscovery.resolveDevice("2:6", from: devices)
        XCTAssertEqual(byBusAddr.serial, "5678")

        let byDash = try USBHostDiscovery.resolveDevice("2-5", from: devices)
        XCTAssertEqual(byDash.serial, "1234")

        XCTAssertThrowsError(try USBHostDiscovery.resolveDevice("0781:5583", from: devices)) { error in
            XCTAssertTrue(String(describing: error).contains("Multiple USB devices match"))
        }
        XCTAssertThrowsError(try USBHostDiscovery.resolveDevice("9:9", from: devices))
        XCTAssertThrowsError(try USBHostDiscovery.resolveDevice("not-a-device", from: devices))
    }

    func testListDevicesRunsCleanly() throws {
        let devices = try USBHostDiscovery.listDevices()
        for dev in devices {
            XCTAssertFalse(dev.id.isEmpty)
            XCTAssertFalse(dev.vidPid.isEmpty)
        }
    }

    #if os(macOS)
    func testIOKitListDevicesRunsCleanly() {
        // Registry enumeration includes driver-claimed devices and needs
        // no entitlement; it must simply run and return sane fields.
        let devices = IOKitUSBDiscovery.listDevices()
        for dev in devices {
            XCTAssertFalse(dev.vidPid.isEmpty)
            XCTAssertFalse(dev.displayName.isEmpty)
            if dev.claimedByMacOS {
                XCTAssertFalse(dev.exclusiveOwner.isEmpty)
            }
        }
        let names = devices.map(\.displayName)
        XCTAssertEqual(names, names.sorted { $0.localizedCaseInsensitiveCompare($1) == .orderedAscending })
    }
    #endif
}
