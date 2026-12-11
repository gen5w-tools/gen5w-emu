# Architecture and current status

## System overview

Gen5W Emulator combines a purpose-specific QEMU machine with host supervisors
and a companion MICOM firmware runner:

```text
macOS app or Linux CLI
        |
        | process control, QMP, UART, display, USB
        v
QEMU 10.1 + gen5w-tcc803x-v1
        |
        | UART2 + GPA22 request stream
        v
MPC5607B MICOM runner (when firmware-backed MICOM is enabled)
        |
        +-- ADC, switch-monitor, CAN, SPI, and I2C board models
```

Machine executes R5 Boot ROM and the installed boot chain. Ordinary
non-secure VMs use the included independent Rust boot stub, which enumerates
eMMC boot0, validates the zero-key BL1 header/body seals, performs the blank-OTP
reset, and enters unmodified BL1. Secure-boot/TCSB VMs require a user-supplied
OEM R5 ROM. Stock BL1/LK loads the stock Linux kernel, ramdisk, device tree, and
Android userspace from eMMC. The emulator does not substitute a generic virt
kernel, replacement Android system, synthetic graphics HAL, or host-generated
MICOM protocol replies in firmware-backed mode.

## CPU execution

The application processors are modeled as four Cortex-A53 CPUs. Important
firmware stages and the stock Android system use AArch32 even though the SoC
also supports AArch64. Apple Silicon's Hypervisor.framework cannot virtualize
those AArch32 guests, so the runtime uses QEMU TCG rather than HVF.

The machine includes GICv2 interrupt handling, timers, SRAM/DRAM mappings,
secure and non-secure address spaces, and the reset/debug facilities needed by
the supported boot path. It is a workload-driven board model, not a complete or
cycle-accurate TCC803x implementation.

## Boot and firmware images

Normal workflow starts with an original Hyundai update or an existing
machine image. Firmware builder:

1. Verifies and decrypts supported update payloads with user-supplied
   credentials.
2. Preserves the stock boot, recovery, kernel, ramdisk, Android, and vendor
   payloads required by the selected profile.
3. Creates a combined raw or qcow2 machine image containing eMMC boot0, boot1,
   and the GPT user area.
4. Synthesizes disk/partition identity and clean writable filesystems where
   required rather than cloning a physical unit's identity.

Navigation map archives can be omitted without removing the navigation
software or changing the logical partition size.

Builder programmatically generates non-secure and secure
GPTs at exact 64 GB or 128 GB device capacities. Layout-specific partition sizes
are fixed; capacity deltas are divided between `navi` and `navi2`, preserving the
`reseved` tail. Primary and backup GPTs share fresh disk/partition GUIDs and have
recomputed CRCs.

Two explicit boot transformations are available:

- **Base-image OP-TEE selection** enables BL32 in the stock descriptor before
  any TCSB provisioning. A stock descriptor with BL32 already enabled is
  preserved. OP-TEE selects the 31-partition layout and requires a raw 64 MiB
  `sest_backup.img` containing the factory TA certificates. The builder
  installs it verbatim and leaves `sest` empty for the guest's automatic
  restore. Each VM stores later changes in its own overlay.
- **TCSB provisioning** creates a secure-boot image and a separate keyset/OTP
  provisioning flow.

See [TrustZone and TZC-400 notes](platform/trustzone-tzc400.md) for the
security model and its boundaries.

## Storage and VM state

A machine image is an immutable blueprint. Every VM receives its own qcow2
overlay covering the boot areas, mirrors, and GPT user area. Writes never go to
the shared image. Persistent OTP is stored separately per VM and survives guest
resets, application restarts, and snapshot restore.

QEMU save states include guest RAM, device state, OTP, and eMMC state in the
VM's overlay. They support both QMP rollback in a running process and direct
`-loadvm` restore in a fresh process, which bypasses guest boot. Supervisors
record the actual launch-time QEMU/ROM hashes and machine-affecting settings
beside new checkpoints, report mismatches before restore, and mark legacy
checkpoints without records as unverified. Host-only debugging/display options
are excluded from compatibility. The immutable machine-image backing chain
must remain unchanged.

Attached USB media and ADB connections must be removed before save/restore.
Pending Mali work and active GPSB DMA can transiently reject saving. Direct
QEMU `diagnostic-psci=on` is permanently unmigratable; supervised stock-ROM
configurations do not instantiate that diagnostic device.

MICOM is a separate process with its own checkpoints and synthetic instruction
clock. Pausing or restoring QEMU does not pause, rewind, or synchronize
firmware-backed MICOM and virtual-vehicle state. The lightweight diagnostic
MICOM peer is inside QEMU and is included in save states.

## Emulated hardware

Board overlay under `runtime/qemu/hw/arm/` contains Gen5W-specific
models and integrates QEMU's standard device models where their contracts fit.
Implemented surface includes:

- eMMC/SDHCI, boot-area backends, DMA, and persistent storage;
- PL011 UARTs, PL081 DMA, GPIO, I2C, I2S, GPSB, ADC, PWM, and timers;
- A BCD RTC running from host UTC with guest-set offsets and battery-backed migration state;
- An optional HIPPO GPS receiver on UART3 with configurable position, motion and query handling;
- VIOC display scanout, touchscreen input, HDMI-related register interfaces,
  and bounded Mali Bifrost job execution for stock Android rendering;
- EHCI/OHCI/DWC USB, read-only removable media, and a USB ADB gadget path;
- secure clocks/services, OTP, TZC-400 filtering, OP-TEE handoff, watchdog/reset,
  and selected media/security peripherals.

Mali implementation targets stock firmware's observed workloads. It is
not a general-purpose Mali or OpenGL ES implementation. Likewise, register
storage for a peripheral does not imply complete analog, media, electrical, or
timing behavior. Unsupported accesses should fail explicitly rather than
returning blanket success.

See [Bifrost rendering on Apple Silicon](BIFROST-METAL.md) for render pipeline,
compatibility limits, and CPU comparison results.

## MICOM

Vehicle MICOM is an MPC5607B PowerPC VLE MCU alongside TCC803x and its
on-chip R5. Native runner in `runtime/micom/` executes MPC5607B VLE flash
with Icicle. Runner embeds SLEIGH processor description and models MCU
registers, interrupts, UART and auxiliary-SPI transfers, and DSPI4/eDMA
path to a generated, process-local external NVM. It locates the shared driver
interfaces and UART state in each firmware layout. Firmware tasks and
protocol handlers run unchanged; no captured SPI NVM image is required.

QEMU connects TCC803x UART2 to MICOM UART1. During LK boot, GPA22 is forwarded
to MICOM input pin 66 and the firmware generates the BSP identity response. The
same UART then carries Android's framed protocol. Supervisors start MICOM
before R5 ROM so startup handshake is not lost.

Base image builder decrypts MICOM variants from selected update and
verifies them against `update.info`. It writes flat flash images in
`MICOM/<region>/<model>/flash.bin` alongside the eMMC disk. First variant
listed in update manifest supplies the default seed at `MICOM/flash.bin`.
VM profile can select any bundled variant. A future UART updater can keep writable flash per VM while
using the same UART link and shared base seed.

ADC sample, switch-monitor word, and optional CAN profiles configure the
firmware's environment. They do not constitute a complete vehicle model. With
no MICOM seed, or when selected in VM profile, QEMU exposes a lightweight diagnostic
peer for LK and Android's captured startup reply. It supports Welcome playback
but does not implement the firmware's full Android vehicle behavior.

See [MICOM companion guide](../runtime/micom/README.md).

## Host supervisors

### macOS

SwiftUI app in `supervisor/Sources/Gen5WDesktop/` manages machine images,
per-VM overlays, OTP, firmware-backed MICOM, UART terminals, display/touch,
snapshots, USB storage/ADB, and GDB. QEMU runs as a separate process. App is
built by `supervisor/macOS/build-app.sh`, which bundles QEMU executables,
their dylibs, keymaps, build manifest, ext4 formatter, and MICOM executable into
`Contents/Helpers`. App uses its bundled runtime at each launch;
`GEN5W_QEMU_DIR` overrides it for development.

### Linux

Swift CLI in `supervisor/Sources/Gen5WLinux/` provides equivalent image and VM lifecycle
management with YAML configuration and optional JSON output. CLI launches
QEMU and MICOM from `PATH` and runs natively on AArch64 and x86-64 Linux.
Guest CPU execution uses TCG on both host architectures. Docker is not an
emulator runtime: `supervisor/linux/docker.sh` is a macOS-only build tool that
runs Linux tests and exports the same native executables and resources.

Both frontends use `Gen5WCore` for firmware assembly, TCSB and OP-TEE
transforms, eMMC overlays, launch arguments, checkpoint compatibility, and
guest controls. Supervisors launch QEMU and its image tools as separate
executables. `Gen5WControl` implements QMP over Unix sockets.
Desktop UI and Linux YAML, terminal I/O, and detached worker management live
in respective frontends.

## Repository layout

| Path | Purpose |
| --- | --- |
| `runtime/micom/` | Native Icicle firmware runner and MPC5607B board models |
| `runtime/qemu/` | Gen5W QEMU board and device sources |
| `scripts/runtime/` | Pinned QEMU preparation/build and runtime integration tests |
| `supervisor/` | Swift supervisors, shared business logic, and host tests |
| `supervisor/linux/` | Linux build, installation and integration test scripts |
| `tests/` | Host-side Python unit tests |
| `docs/platform/` | Durable human-readable hardware/model notes |
| `docs/REFERENCE/` | Hardware reference material |

Generated experiment logs, JSON receipts, and iteration-by-iteration bring-up
reports are not maintained as user documentation. Use Git history for those
historical artifacts and write new diagnostic output outside the documentation
tree.

## Verification

Run host-side tests from repository root:

```sh
python3 -m unittest discover -s tests -p 'test_*.py'
swift test --package-path supervisor
```

QEMU device tests live in `tests/qemu/test_*.py` and require a built
runtime plus their documented fixtures. On native Linux,
`supervisor/linux/test.sh` runs Go, Rust, Python and image/VM smoke suites;
`supervisor/linux/smoke.sh` runs only last suite. On macOS,
`supervisor/linux/docker.sh` performs equivalent Linux build and tests and
exports native Linux artifacts. Stock Android and MICOM integration tests are
opt-in because they need proprietary firmware, considerable disk space, and
disposable VM state.

Boot, UI, USB, secure-boot, and MICOM claims require their corresponding integration tests.

## Current boundaries

- Development runtimes are ad-hoc signed on macOS. Production notarization and
  clean-machine release qualification are separate release tasks.
- Proprietary firmware, encryption keys, personal/unit identity, and captured
  owner data must not be committed.
