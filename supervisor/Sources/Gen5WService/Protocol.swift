import Gen5WRemote
import Foundation

package struct VMStatus: Codable, Sendable {
    package let profile: VMProfile
    package var effectiveProfile: VMProfile? = nil
    package var run: UUID? = nil
    package var status = "stopped"
    package var qemuStatus: String? = nil
    package var files: RuntimeFiles? = nil
    package var usbStorage: VMUSBStorage? = nil
    package var error: String? = nil

    package var active: Bool { !["stopped", "failed"].contains(status) }
}

package struct LibrarySnapshot: Codable, Sendable {
    package let epoch: UUID
    package let revision: UInt64
    package let vms: [VMStatus]
}

