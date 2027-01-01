# Gen5W Emulator

A QEMU-based emulator for Hyundai/Mobis Gen5W head units built around the
Telechips TCC803x. The current board profile runs the stock R5 boot chain, LK, Linux, and Android without
replacing guest kernel or Android userspace.

Project includes QEMU machine, a native macOS app, a Linux supervisor, and firmware-backed MICOM emulation.

## Capabilities

- Boot stock firmware with no modifications, including BL1, OP-TEE, LK and unmodified Android.
- Build re-usable sparse 64/128 GB eMMC images from OEM update packages.
- Keep each VM's eMMC writes and OTP state in persistent, per-VM storage overlay.
- Display VIOC scanout, use serial terminals and touch input
- Debug through QMP, GDB or ADB.
- Save VM state, roll it back live, or restore it at process launch to skip guest boot.
- TCSB secure boot (requires data obtained from actual device, not supplied)
- Run actual MICOM firmware with configurable ADC and CAN inputs.

This is not a cycle-accurate TCC803x model or a complete vehicle simulator.
Hardware support is aimed at the stock boot and Android workloads; unsupported
devices and vehicle-specific CAN behavior still require explicit models or
profiles. QEMU snapshots do not synchronize or roll back the independent MICOM
process.

## Requirements

| Host | Requirements |
| --- | --- |
| macOS | To run: Apple Silicon, macOS 13 or later. To build: Swift/Xcode command-line tools, Rust 1.91 or later. |
| Linux | To run: AArch64 or x86-64. To build: Swift 6.2 or later, Rust 1.91 or later. |

Firmware, update packages, encryption keys, and proprietary OEM R5 boot ROMs are
not included. The default Rust boot stub supports ordinary non-secure images;
secure-boot VMs need a user-supplied OEM ROM. Use only files you are licensed to use (duh).

## Build and run on macOS

Prepare an external QEMU source/build directory, then build the app with that
runtime. QEMU, its dylibs, and the MICOM companion are bundled inside the app:

```sh
python3 scripts/runtime/prepare.py /absolute/path/to/gen5w-qemu
python3 scripts/runtime/build.py /absolute/path/to/gen5w-qemu
supervisor/macOS/build-app.sh "$HOME/Applications/Gen5W Emulator.app" /absolute/path/to/gen5w-qemu/build
open "$HOME/Applications/Gen5W Emulator.app"
```

A manual QEMU build needs the usual QEMU build dependencies plus libfdt,
FFmpeg, libjpeg, pixman, and Rust's `armv7r-none-eabi` target. Non-secure VMs
use the bundled boot stub automatically; secure-boot VMs need an OEM ROM selected
under **Settings**. Use **Build eMMC…** or select an existing raw/qcow2 image
when creating a VM.

For development, set `GEN5W_QEMU_DIR` to a QEMU build directory to run the app
against a freshly built runtime instead of the bundled one, or pass that
directory to `build-app.sh` to bake it into the app.

See the [macOS guide](supervisor/macOS/README.md) for image building, secure
boot, USB/ADB, snapshots, debugging, and MICOM settings.

## Build and run on Linux

From the repository root:

```sh
python3 scripts/runtime/prepare.py "$HOME/gen5w-qemu"
python3 scripts/runtime/build.py "$HOME/gen5w-qemu"
cargo build --locked --release --manifest-path runtime/micom/Cargo.toml
swift build --package-path supervisor -c release --product gen5w
```

Optional Vulkan rendering on Linux needs Vulkan headers, `glslangValidator`
or `glslang`, and `pkg-config` with `gmodule-2.0` at build time. At runtime it
needs `libvulkan.so.1` and a compatible Vulkan driver. QEMU uses the CPU
renderer without Vulkan support.

Follow the [native Linux build and installation guide](supervisor/linux/README.md#build-natively-on-linux)
to install MICOM, configure `PATH`, and create a VM. The guide also covers image management,
VM configuration, snapshots, USB, and native testing.

On macOS, `supervisor/linux/docker.sh` can build and test the native Linux stack
and export its binaries. Do not use that file on Linux. Unless you have reasons to.

## MICOM integration

`runtime/micom/` builds the native `gen5w-micom` companion. It executes
MPC5607B firmware packaged from the stock update and connects to
QEMU's UART2 and GPA22 request signal. Starting a firmware-backed VM uses the same
native executable on macOS and Linux.

- The macOS app bundles the companion.
- The Linux supervisor runs `gen5w-micom` from `PATH`.
- VMs use their base image's MICOM firmware by default. The profile can select
  another region and model from the same package, or QEMU's diagnostic peer.

See the [MICOM companion guide](runtime/micom/README.md) for packaging, standalone validation,
CAN/switch input formats, and protocol coverage.

## Development and verification

Run the native macOS host tests from the repository root:

```sh
python3 -m unittest discover -s tests -p 'test_*.py'
swift test --package-path supervisor
cargo test --locked --release --manifest-path runtime/micom/Cargo.toml
```

After build, run tests with:

```sh
supervisor/linux/test.sh
```

On macOS, build, test, and export the equivalent native Linux stack with:

```sh
supervisor/linux/docker.sh arm64 .build/linux-arm64
# Optionally exercise the x86-64 build through Docker emulation:
supervisor/linux/docker.sh amd64 .build/linux-amd64
```

Runtime integration tests additionally require a built QEMU binary and, for
stock-boot tests, private firmware and disposable VM images. Do not run them
against a VM or disk you want to preserve.

## Documentation

- [Architecture, status, and repository layout](docs/ARCHITECTURE.md)
- [macOS app](supervisor/macOS/README.md)
- [Shared VM supervisor and MCP setup](docs/SUPERVISOR-MCP.md)
- [Linux supervisor](supervisor/linux/README.md)
- [Writable host-folder USB storage](docs/HOST-FOLDER-USB.md)
- [MICOM companion](runtime/micom/README.md)
- [Hardware notes](docs/platform/README.md)
