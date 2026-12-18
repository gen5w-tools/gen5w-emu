import Gen5WRemote
import Gen5WControl
import Gen5WService
import Foundation
import CryptoKit
import Darwin

struct Manifest: Codable {
    var schemaVersion = 1
    var id = UUID().uuidString
    var kind = "owned-diagnostic"
    var machine = "gen5w-tcc803x-v1"
    var files: [String: String]
}
func hash(_ url: URL) throws -> String {
    let f = try FileHandle(forReadingFrom: url)
    defer { try? f.close() }
    var digest = SHA256()
    while let data = try f.read(upToCount: 1024 * 1024), !data.isEmpty { digest.update(data: data) }
    return digest.finalize().map { String(format: "%02x", $0) }.joined()
}
func emit(_ object: [String: Any]) throws {
    let data = try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
    FileHandle.standardError.write(data + Data([10]))
}
func url(_ path: String) -> URL { URL(fileURLWithPath: path).standardizedFileURL.resolvingSymlinksInPath() }
func relativeFiles(_ root: URL) throws -> [String] {
    let fm = FileManager.default
    guard let e = fm.enumerator(at: root, includingPropertiesForKeys: [.isSymbolicLinkKey, .isRegularFileKey]) else {
        throw Failure("cannot enumerate \(root.path)")
    }
    var result: [String] = []
    for case let file as URL in e {
        let values = try file.resourceValues(forKeys: [.isSymbolicLinkKey, .isRegularFileKey])
        if values.isSymbolicLink == true { throw Failure("external/symbolic links are not supported: \(file.path)") }
        if values.isRegularFile == true {
            result.append(file.resolvingSymlinksInPath().pathComponents
                .dropFirst(root.resolvingSymlinksInPath().pathComponents.count).joined(separator: "/"))
        }
    }
    return result.sorted()
}
func readManifest(_ root: URL) throws -> Manifest {
    let metadata = root.appendingPathComponent("vm.json")
    guard try metadata.resourceValues(forKeys: [.isSymbolicLinkKey]).isSymbolicLink != true else {
        throw Failure("vm.json must not be a symlink")
    }
    let manifest = try JSONDecoder().decode(Manifest.self, from: Data(contentsOf: metadata))
    guard manifest.schemaVersion == 1, manifest.kind == "owned-diagnostic",
          manifest.machine == "gen5w-tcc803x-v1" else { throw Failure("unsupported bundle schema/profile") }
    return manifest
}
func validate(_ root: URL) throws -> Manifest {
    let manifest = try readManifest(root)
    let listed = Set(try relativeFiles(root))
    for (path, digest) in manifest.files {
        guard !path.hasPrefix("/"), !path.split(separator: "/").contains(".."), listed.contains(path),
              try hash(root.appendingPathComponent(path)) == digest else {
            throw Failure("missing, unsafe or changed bundle file: \(path)")
        }
    }
    for required in ["runtime/bin/qemu-system-aarch64", "firmware/entry64.bin", "firmware/core.bin"] {
        guard manifest.files[required] != nil else { throw Failure("missing required asset: \(required)") }
    }
    return manifest
}
struct BundleBusy: Error, CustomStringConvertible {
    var description: String { "bundle has an active writer" }
}
final class BundleLock {
    let fd: Int32
    init(_ root: URL) throws {
        let execution = root.appendingPathComponent("execution")
        let values = try execution.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey])
        guard values.isDirectory == true, values.isSymbolicLink != true else {
            throw Failure("execution must be a private bundle directory")
        }
        // Never unlink the lock inode: child QEMU retains this same open description.
        let lockPath = root.appendingPathComponent("execution/lock").path
        fd = open(lockPath, O_CREAT | O_RDWR | O_NOFOLLOW, 0o600)
        guard fd >= 0 else { throw Failure("cannot open bundle lock") }
        guard flock(fd, LOCK_EX | LOCK_NB) == 0 else {
            let code = errno
            close(fd)
            if code == EWOULDBLOCK { throw BundleBusy() }
            throw Failure("cannot lock bundle (errno \(code))")
        }
    }
    deinit { close(fd) }
}
func save(_ manifest: Manifest, _ root: URL) throws {
    let encoder = JSONEncoder(); encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    try encoder.encode(manifest).write(to: root.appendingPathComponent("vm.json"), options: .atomic)
}
func initialize(_ runtime: URL, _ guests: URL, _ destination: URL) throws {
    let fm = FileManager.default
    guard !fm.fileExists(atPath: destination.path) else { throw Failure("destination exists") }
    _ = try relativeFiles(runtime)
    let stage = destination.deletingLastPathComponent().appendingPathComponent(".gen5w-\(UUID().uuidString).partial")
    try fm.createDirectory(at: stage, withIntermediateDirectories: false)
    do {
        try fm.copyItem(at: runtime, to: stage.appendingPathComponent("runtime"))
        for dir in ["firmware", "execution", "logs", "storage"] {
            try fm.createDirectory(at: stage.appendingPathComponent(dir), withIntermediateDirectories: false)
        }
        for file in ["entry64.bin", "core.bin"] {
            try fm.copyItem(at: guests.appendingPathComponent(file), to: stage.appendingPathComponent("firmware/\(file)"))
        }
        var files: [String: String] = [:]
        for file in try relativeFiles(stage) { files[file] = try hash(stage.appendingPathComponent(file)) }
        try save(Manifest(files: files), stage)
        _ = try validate(stage)
        try fm.moveItem(at: stage, to: destination)
    } catch { try? fm.removeItem(at: stage); throw error }
}
func forkBundle(_ source: URL, _ destination: URL) throws {
    let fm = FileManager.default
    let lock = try BundleLock(source)
    defer { withExtendedLifetime(lock) {} }
    var manifest = try validate(source)
    guard !fm.fileExists(atPath: destination.path) else { throw Failure("destination exists") }
    let stage = destination.deletingLastPathComponent().appendingPathComponent(".gen5w-\(UUID().uuidString).partial")
    try fm.createDirectory(at: stage, withIntermediateDirectories: false)
    do {
        // clonefile deliberately has no full-copy fallback. Only persistent declared assets.
        for path in manifest.files.keys.sorted() {
            let target = stage.appendingPathComponent(path)
            try fm.createDirectory(at: target.deletingLastPathComponent(), withIntermediateDirectories: true)
            guard clonefile(source.appendingPathComponent(path).path, target.path, 0) == 0 else {
                throw Failure("APFS clone failed (errno \(errno)); source/destination must support same-volume cloning")
            }
        }
        for dir in ["execution", "logs", "storage"] {
            try fm.createDirectory(at: stage.appendingPathComponent(dir), withIntermediateDirectories: true)
        }
        manifest.id = UUID().uuidString
        try save(manifest, stage)
        _ = try validate(stage)
        try fm.moveItem(at: stage, to: destination)
    } catch { try? fm.removeItem(at: stage); throw error }
}
func run(_ root: URL, paused: Bool, debug: Bool) throws {
    let fm = FileManager.default
    let lock = try BundleLock(root)
    defer { withExtendedLifetime(lock) {} }
    _ = try validate(root)
    // QEMU comma-delimited options cannot safely encode arbitrary comma paths here.
    guard !root.path.contains(","), root.appendingPathComponent("execution/serial.sock").path.utf8.count < 100 else {
        throw Failure("bundle path must be short enough for UNIX sockets and contain no commas")
    }
    for name in ["qmp.sock", "gdb.sock", "serial.sock"] {
        let path = root.appendingPathComponent("execution/\(name)")
        if fm.fileExists(atPath: path.path) { try fm.removeItem(at: path) }
    }
    var argv = [root.appendingPathComponent("runtime/bin/qemu-system-aarch64").path,
        "-M", "gen5w-tcc803x-v1", "-accel", "tcg,thread=single", "-m", "4G", "-smp", "1",
        "-nodefaults", "-nic", "none", "-display", "none", "-monitor", "none",
        "-serial", "unix:\(root.path)/execution/serial.sock,server=on,wait=off",
        "-qmp", "unix:\(root.path)/execution/qmp.sock,server=on,wait=off",
        "-add-fd", "fd=9,set=1,opaque=gen5w-lock",
        "-semihosting-config", "enable=on,target=native",
        "-device", "loader,file=\(root.path)/firmware/core.bin,addr=0x20200000,force-raw=on",
        "-device", "loader,file=\(root.path)/firmware/entry64.bin,addr=0x20000000,cpu-num=0,force-raw=on"]
    if debug { argv += ["-gdb", "unix:\(root.path)/execution/gdb.sock,server=on,wait=off"] }
    if paused { argv += ["-S"] }
    var actions: posix_spawn_file_actions_t?
    posix_spawn_file_actions_init(&actions)
    defer { posix_spawn_file_actions_destroy(&actions) }
    posix_spawn_file_actions_adddup2(&actions, lock.fd, 9)
    let args = argv.map { strdup($0) } + [nil]
    defer { for arg in args { free(arg) } }
    var child: pid_t = 0
    let status = args.withUnsafeBufferPointer { pointer in
        posix_spawn(&child, argv[0], &actions, nil, pointer.baseAddress!, environ)
    }
    guard status == 0 else { throw Failure("runtime spawn failed: \(status)") }
    try emit(["event": "runtime-started", "pid": child, "paused": paused,
              "scope": "owned-diagnostic", "qmp": "execution/qmp.sock", "debug": debug])
    var result: Int32 = 0
    while waitpid(child, &result, 0) < 0 {
        if errno != EINTR { throw Failure("waitpid failed") }
    }
    try emit(["event": "runtime-exited", "waitStatus": result])
    guard result == 0 else { throw Failure("runtime failed (wait status \(result))") }
}
do {
    let args = Array(CommandLine.arguments.dropFirst())
    guard let command = args.first else { throw Failure("usage: gen5w vm COMMAND | mcp | init-diagnostic RUNTIME GUESTS BUNDLE | inspect BUNDLE | fork SOURCE DEST | run BUNDLE [--debug] [--paused] | status BUNDLE | reset BUNDLE | stop BUNDLE --force") }
    let executable = Bundle.main.executableURL ?? url(CommandLine.arguments[0])
    let supervisor = SupervisorClient(executable: executable)
    switch command {
    case "serve" where args.count == 1:
        try serveVMs(executable: executable)
    case "worker" where args.count == 2:
        try runWorker(args[1])
    case "vm":
        try managedCLI(Array(args.dropFirst()), client: supervisor)
    case "mcp" where args.count == 1:
        serveMCP(supervisor)
    case "init-diagnostic" where args.count == 4:
        try initialize(url(args[1]), url(args[2]), url(args[3]))
        try emit(["event": "bundle-created", "scope": "owned-diagnostic"])
    case "inspect" where args.count == 2:
        let manifest = try validate(url(args[1]))
        let data = try JSONEncoder().encode(manifest)
        FileHandle.standardOutput.write(data + Data([10]))
    case "fork" where args.count == 3:
        try forkBundle(url(args[1]), url(args[2]))
        try emit(["event": "bundle-forked", "restore": "cold-boot-only"])
    case "run" where args.count >= 2:
        guard args.dropFirst(2).allSatisfy({ ["--paused", "--debug"].contains($0) }) else { throw Failure("unknown run option") }
        try run(url(args[1]), paused: args.contains("--paused"), debug: args.contains("--debug"))
    case "status" where args.count == 2, "reset" where args.count == 2:
        try control(url(args[1]), action: command)
    case "stop" where args.count == 3 && args[2] == "--force":
        try control(url(args[1]), action: command)
    case "stop":
        throw Failure("use stop BUNDLE --force for power-off; verified guest shutdown is not implemented")
    default: throw Failure("unknown command or invalid arguments")
    }
} catch {
    FileHandle.standardError.write(Data("gen5w: \(error)\n".utf8))
    exit(1)
}
