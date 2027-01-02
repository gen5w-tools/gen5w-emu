// swift-tools-version: 6.2
import Foundation
import PackageDescription

func commandOutput(_ arguments: [String]) -> String? {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
    process.arguments = arguments
    let output = Pipe()
    process.standardOutput = output
    process.standardError = FileHandle.nullDevice
    do {
        try process.run()
        process.waitUntilExit()
    } catch {
        return nil
    }
    guard process.terminationStatus == 0 else { return nil }
    let result = String(decoding: output.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
    return result.trimmingCharacters(in: .whitespacesAndNewlines)
}

#if os(Windows)
let environment = ProcessInfo.processInfo.environment
// Both the developer bridge and release use the dynamic x64-windows import libraries.
let vcpkgRoot = environment["VCPKG_INSTALLED_DIR"] ?? environment["VCPKG_ROOT"].map { "\($0)/installed" }
let vcpkgTriplet = vcpkgRoot.map { "\($0)/x64-windows" }
let firmwareCFlags = vcpkgTriplet.map { ["-I\($0)/include"] } ?? []
let firmwareLinkerFlags = vcpkgTriplet.map { ["-L\($0)/lib"] } ?? []
let usbDependencies: [Target.Dependency] = []
let coreExcludes = ["USBHostPassthrough.swift"]
let coreTestExcludes = ["USBPassthroughTests.swift"]
#else
let firmwareCFlags: [String] = []
let firmwareLinkerFlags: [String] = []
let usbDependencies: [Target.Dependency] = ["CUSBRedir"]
let coreExcludes: [String] = []
let coreTestExcludes: [String] = []

let usbCFlags: [String]
let usbLinkerFlags: [String]
#if os(macOS)
let usbPackages = ["libusb-1.0", "libusbredirhost", "libusbredirparser-0.5"]
if let includes = commandOutput(["pkg-config", "--cflags-only-I"] + usbPackages),
   let libraries = commandOutput(["pkg-config", "--libs-only-L"] + usbPackages) {
    usbCFlags = includes.split(separator: " ").map(String.init)
    usbLinkerFlags = libraries.split(separator: " ").map(String.init)
} else if let prefix = commandOutput(["brew", "--prefix"]), !prefix.isEmpty {
    usbCFlags = ["-I\(prefix)/include", "-I\(prefix)/include/libusb-1.0"]
    usbLinkerFlags = ["-L\(prefix)/lib"]
} else {
    // Also support system installations and compiler/linker default search paths.
    usbCFlags = []
    usbLinkerFlags = []
}
#else
usbCFlags = []
usbLinkerFlags = []
#endif
#endif

let firmwareSwiftSettings: [SwiftSetting] = [
    .unsafeFlags(firmwareCFlags.flatMap { ["-Xcc", $0] }, .when(platforms: [.windows])),
]

var products: [Product] = [.library(name: "Gen5WCore", targets: ["Gen5WCore"])]
var dependencies: [Package.Dependency] = [
    .package(url: "https://github.com/apple/swift-crypto.git", exact: "4.5.2"),
]
var targets: [Target] = [
    .target(name: "Gen5WControl"),
    .target(name: "CFirmware", cSettings: [
        .unsafeFlags(firmwareCFlags, .when(platforms: [.windows])),
    ], linkerSettings: [
        .unsafeFlags(firmwareLinkerFlags, .when(platforms: [.windows])),
        .linkedLibrary("archive"),
        .linkedLibrary("crypto", .when(platforms: [.linux])),
        .linkedLibrary("libcrypto", .when(platforms: [.windows])),
    ]),
    .target(name: "Gen5WCore", dependencies: [
        "Gen5WControl", "CFirmware",
        .product(name: "Crypto", package: "swift-crypto"),
        .product(name: "CryptoExtras", package: "swift-crypto"),
    ] + usbDependencies, exclude: coreExcludes, swiftSettings: firmwareSwiftSettings, linkerSettings: [
        .linkedLibrary("Advapi32", .when(platforms: [.windows])),
    ]),
    .testTarget(name: "Gen5WCoreTests", dependencies: ["Gen5WCore", "Gen5WControl"], exclude: coreTestExcludes,
                swiftSettings: firmwareSwiftSettings + [
                    // SwiftPM only forwards -I flags to synthesized test targets.
                    .unsafeFlags(firmwareCFlags, .when(platforms: [.windows])),
                ]),
]

#if !os(Windows)
targets += [
    .target(name: "CUSBRedir", cSettings: [
        .unsafeFlags(usbCFlags, .when(platforms: [.macOS])),
        .unsafeFlags(["-I/usr/include/libusb-1.0"], .when(platforms: [.linux])),
    ], linkerSettings: [
        .linkedLibrary("usbredirparser"),
        .linkedLibrary("usbredirhost"),
        .linkedLibrary("usb-1.0"),
        .unsafeFlags(usbLinkerFlags, .when(platforms: [.macOS])),
    ]),
    .target(name: "Gen5WRemote", dependencies: ["Gen5WControl", "Gen5WCore", .product(name: "Crypto", package: "swift-crypto")]),
]
#endif

#if os(macOS)
products += [
    .executable(name: "gen5w", targets: ["Gen5W"]),
    .executable(name: "Gen5WDesktop", targets: ["Gen5WDesktop"]),
    .executable(name: "gen5w-usbhelper", targets: ["Gen5WUSBHelper"]),
]
dependencies.append(.package(url: "https://github.com/Lakr233/libghostty-spm.git", exact: "2.2.2026112201"))
targets += [
    .target(name: "Gen5WService", dependencies: ["Gen5WCore", "Gen5WControl", "Gen5WRemote"]),
    .executableTarget(name: "Gen5W", dependencies: ["Gen5WControl", "Gen5WService", "Gen5WRemote"]),
    .executableTarget(name: "Gen5WDesktop", dependencies: [
        "Gen5WControl", "Gen5WCore", "Gen5WService", "Gen5WRemote", "Gen5WUSBHost",
        .product(name: "GhosttyTerminal", package: "libghostty-spm"),
    ]),
    // IOUSBHost-based usbredir server. macOS-only: IOKit/IOUSBHost have no
    // Linux counterpart, so this stays out of cross-platform Gen5WCore.
    .target(name: "Gen5WUSBHost", dependencies: ["Gen5WCore", "CUSBRedir"]),
    .executableTarget(name: "Gen5WUSBHelper", dependencies: ["Gen5WCore", "Gen5WUSBHost"]),
    .testTarget(name: "Gen5WDesktopTests", dependencies: ["Gen5WDesktop", "Gen5WControl", "Gen5WCore", "Gen5WService", "Gen5WRemote"]),
]
#elseif os(Linux)
products.append(.executable(name: "gen5w", targets: ["Gen5WLinux"]))
dependencies.append(.package(url: "https://github.com/jpsim/Yams.git", exact: "6.2.2"))
targets += [
    .target(name: "CLinux"),
    .executableTarget(name: "Gen5WLinux", dependencies: ["CLinux", "Gen5WControl", "Gen5WCore", "Gen5WRemote", "Yams"]),
]
#elseif os(Windows)
products.append(.executable(name: "Gen5WWindowsCore", targets: ["Gen5WWindowsCore"]))
targets.append(.executableTarget(name: "Gen5WWindowsCore", dependencies: ["Gen5WCore", "Gen5WControl"],
                                 path: "Sources/Gen5WWindowsCore", swiftSettings: firmwareSwiftSettings))
#endif

let package = Package(name: "Gen5W", platforms: [.macOS(.v13)],
                      products: products, dependencies: dependencies, targets: targets)
