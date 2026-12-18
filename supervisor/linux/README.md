# Gen5W Linux supervisor

Swift CLI manages the same TCC803x QEMU machine as the macOS app. It uses
software CPU emulation on Linux AArch64 and x86-64. Each VM has its own
writable eMMC overlay, persistent OTP, UART transcripts and private QMP socket.
One supervisor can manage multiple VMs.

## Build natively on Linux

Build on AArch64 or x86-64 Linux from repository root. Install Swift 6.2
or later, Rust 1.91 or later, `libarchive-dev`, `libssl-dev`, and QEMU
build dependencies listed in [Dockerfile](Dockerfile). Supervisor
uses system `mke2fs` from `e2fsprogs` to populate ext4 images without
mounting them. Python and its `cryptography` package are used by build and
test tools. CLI and firmware builder run without Python.

```sh
repo="$PWD"
qemu_build="$HOME/gen5w-qemu"
bin="$HOME/.local/bin"
mkdir -p "$bin"

python3 scripts/runtime/prepare.py "$qemu_build"
python3 scripts/runtime/build.py "$qemu_build"
cargo build --locked --release --manifest-path runtime/micom/Cargo.toml
swift build --package-path supervisor -c release --product gen5w
install -m 755 "$(swift build --package-path supervisor -c release --show-bin-path)/gen5w" "$bin/"
install -m 755 runtime/micom/target/release/gen5w-micom "$bin/"

export PATH="$bin:$qemu_build/build:$PATH"
gen5w --help
```

Use these environment variables in every shell that runs `gen5w`. Runtime
build places `bootrom_r5.bin` beside QEMU, so non-secure VMs need no ROM setting.
Secure-boot VMs need a custom OEM R5 ROM in YAML, along with eMMC and any
optional MPC5607B flash.

For examples below, keep input files together and use absolute paths:

```sh
inputs="$PWD/supervisor/linux/inputs"
mkdir -p "$inputs"
cp supervisor/linux/vm.example.yaml "$inputs/vm.yaml"
# For a secure-boot VM only, also copy your licensed OEM ROM and uncomment rom:
cp /path/to/bootrom_r5.bin "$inputs/"
# Edit $inputs/vm.yaml for your ROM or other optional inputs.
```

Paths in YAML are resolved relative to YAML file, not current
working directory.

## Create a base VM image

Build a base image from a supported Gen5W update package. Enter one line of
`KEY:IV` with hexadecimal characters in each field. Credential travels
on stdin. Builder progress and diagnostics go to stderr. With navigation maps
included, a typical update package needs roughly 117 GiB free at build start, so ensure volume holding `GEN5W_HOME` has enough space.

```sh
read -rs credentials
printf '%s\n' "$credentials" | gen5w image build v016 --update "$inputs/update-package" --json
unset credentials
```

Add `--skip-navigation-maps` to keep navigation software and the same
full-size `navi` partition while omitting large `navi_backup.tar*` map
archives. Map files may be absent from the update folder when this flag is
used, substantially reducing temporary and output storage use.

Default capacity is 128 GB. Use `--size 64` for a smaller eMMC. OP-TEE is
enabled if source boot descriptor already enables BL32 or if you pass
`--enable-optee`. Builder derives 31-partition layout from that
setting, so the same command requires
`--sest-backup /path/to/sest_backup.img`, a raw 64 MiB ext4 image containing factory TA certificates. Guest restores them into initially
empty `sest` partition. With OP-TEE off, builder uses 27-partition
layout.

Optionally pass `--tcsb-keys DIR` to provision a new TCSB boot chain. Base
image includes a private copy of the supplied key set and an OTP seed. Builder uses RBID zero and a blank settings template with the first-boot
manufacturing trigger.

Capacity changes adjust `navi` and `navi2` equally while preserving other
layout-specific sizes and `reseved` tail. GPTs are generated programmatically;
no captured GPT resource is needed.

For an existing combined raw or qcow2 image, use `image import`. With
`--reference`, it keeps using the read-only source file. Without that flag, it
copies the image into the library. Combined images contain boot0, boot1 and the
GPT user area. Split boot/user-area images are not supported; use a combined
machine image built from a supported update package.
To import a base image bundle from macOS, pass the bundle directory. The
supervisor imports its MICOM firmware and any OTP seed alongside the disk.

```sh
gen5w image import my_image "$inputs/emmc.qcow2" --reference
gen5w image ls --json
gen5w create vm-a --config "$inputs/vm.yaml" --image my_image
gen5w start vm-a
gen5w run vm-b --config "$inputs/vm.yaml" --image my_image
gen5w ls --json
gen5w pause vm-a
gen5w resume vm-a
gen5w stop vm-a
```

Use `gen5w <command> -h` or `gen5w <group> <command> -h` for flags.
`--json` emits one JSON result on stdout, or an object with an `error` field
and a nonzero exit code. Use `logs --follow` and interactive `console` in
text mode. VM workers detach from the invoking command and retain their state
under `GEN5W_HOME`; use `start ID` to boot an existing stopped VM.

## Connect an MCP client

Use the installed `gen5w` executable with `["mcp"]` as its arguments in a
local stdio MCP configuration. The client inherits the runtime lookup from
`PATH` and selects the same library as the CLI through `GEN5W_HOME`.
Use `gen5w vm ls` to inspect that library through the shared interface.
Agents can attach to VMs created through `gen5w create` and vice versa.
See the [shared supervisor guide](../../docs/SUPERVISOR-MCP.md) for the common
tool schemas, examples, and verification commands.

## Control a VM

- `inspect ID` shows the saved settings, live status, sockets and latest log
  directory. Edit settings with `update ID --config FILE` while stopped.
  OTP seed is set at creation. OP-TEE comes from the base image. OTP
  seed in the YAML takes precedence over an image's seed. `reset-otp ID --yes` restores
  OTP seed (blank unless VM was created with a seed) while stopped.
- `logs ID --stream uart5` reads R5 boot logs. UART0 is default, and
  `--stream host` shows QEMU errors. Use `--run RUN_ID` for older transcripts.
  `console ID --send STRING --read-for 2s --json` sends exactly those bytes
  and reads a bounded reply. Run `gen5w console ID` for an interactive
  terminal. Press Ctrl-] to detach.
- `screenshot ID ./display.ppm` writes one VIOC frame.
  Use `touch ID X Y --phase down` and then `--phase up`, with coordinates
  between 0 and 1. Set `vnc: true` to expose a private VNC Unix socket.
- `registers ID` reads all CPU registers. With `debugger: true`, use the
  GDB socket from `inspect ID`. With `start_paused: true`, the guest waits for
  `resume ID` or GDB.
- `snapshot save ID NAME`, `snapshot ls ID` and `snapshot restore ID NAME`
  operate on running VM's overlay. Save states include QEMU's disks and
  hardware state. `start ID --snapshot NAME` restores directly in a fresh QEMU
  process, skipping R5/Linux/Android boot. `snapshot check ID` explains the
  current configuration's save-state support and transient constraints.
- `usb attach ID "$inputs/files" --folder` presents a writable FAT32 USB drive.
  Dedicate folder to guest until eject. Unmount it in Android, then
  run `usb eject ID`. Omit `--folder` to attach a read-only raw disk image.
  See [host-folder USB storage](../../docs/HOST-FOLDER-USB.md) for requirements
  and write-back behavior.
- Use `usb devices` to list host USB devices (`BUS:ADDR`, `VID:PID`, speed, and
  name) and `usb attach-host ID SPEC` (where `SPEC` is `BUS:ADDR` or `VID:PID`)
  to pass a host USB device into guest USB slot via `usb-redir`. Use
  `usb eject ID` before saving or restoring a checkpoint.
- When supported by QEMU runtime, CLI exposes a loopback ADB
  transport automatically. It does not configure Android or modify its ext4
  filesystem. Start `adbd` in guest yourself, for example through
  UART console, then connect with `adb connect ADDRESS` using `adb`
  endpoint reported by `inspect ID --json`.
- With `micom: true`, the companion uses default MICOM firmware from
  base image. Set `micom_variant` to a bundled region and model such as
  `us/cvev` to select an alternative. Set `micom_diagnostic_peer: true` to use diagnostic peer,
  which handles LK's BSP identity and captured Android startup reply.
  Images without bundled firmware use diagnostic peer by default.
  Existing `micom_flash` settings provide a fallback for older images.
  Optional `micom_vehicle_events` and `micom_adc_sample`
  configure its inputs. QEMU answers Android's `0x01fb` request with
  virtual cluster's Welcome start automatically. Use `micom assert-wake ID` or
  `micom release-wake ID` for other live events. Companion continues while Android is paused and
  has its own logs and state.

For audio, set `audio_path` to `internal` or `external` in VM YAML.
`audio_inputs` selects `both`, `i2s`, or `spdif`. Set `audio_rate` to
guest stream's sample rate if it differs from 44100 Hz. Linux uses a
PulseAudio-compatible service. In containers, make that service reachable
through the host socket and `PULSE_SERVER`, or set `audio_backend: none` for
silent playback. Set `microphone_source: ""` to use default PulseAudio or
PipeWire input, or set it to a source name from `pactl list short sources`.
Omit the setting to disable host capture. Microphone input works with the
amplifier path off and uses the same `audio_rate` clock as playback.

Set `gps.enabled: true` to provide Android's
`ttyTCC3` (UART3) with a HIPPO GPS fix and UTC reports understood by stock
vendor HAL. Nested `latitude`, `longitude`, `altitude`, `speed_kmh`, and
`course` values configure the initial fix and constant motion; reports arrive
once per virtual second and are included in QEMU save states. Launcher’s
`--:--` placeholder separately requires valid GPS UTC through this HIPPO path;
it does not read SoC RTC directly. SoC RTC starts from host UTC and
preserves guest-set offsets across warm resets and save states. Example
YAML includes GPS, board ADC, and MICOM identity settings.
[VM YAML example](vm.example.yaml)

### Rear camera

The stock guest receives the built-in color bars by default. Set
`rear_camera.source` in the VM YAML when running `gen5w create`,
`gen5w run`, or `gen5w update`.

| Source | Settings |
| --- | --- |
| `image` | Set `rear_camera.image` to a PNG or JPEG path relative to the YAML. Omit it for the built-in image. |
| `device` | Set `rear_camera.device` to a V4L2 capture node such as `/dev/video2`. The default is `/dev/video0`. |
| `off` | Disable the virtual decoder and camera capture. |

The user running the supervisor needs access to the V4L2 capture node.
The VM uses color bars when live video is unavailable. Restart the VM
to apply source changes.

### Save states and cold restore

A typical experiment starts from a booted, idle Android VM:

```sh
gen5w usb eject experiment                 # if USB storage is attached
adb disconnect 127.0.0.1:PORT             # if ADB is connected
gen5w snapshot save experiment android-ready
gen5w stop experiment
gen5w start experiment --snapshot android-ready
```

Final command loads guest RAM, QEMU devices, OTP, and every eMMC area from
the overlay; it does not cold-boot the guest. Run the experiment, stop VM,
and start from the same checkpoint again as needed. Starting without
`--snapshot` retains normal cold-boot behavior. Use `snapshot restore`
instead when deliberately rolling back an already running VM.

New checkpoints have compatibility records in `vms/ID/snapshots.json`.
`snapshot ls ID --json` reports `compatible`, `incompatible`, or `unverified`
for each checkpoint, with human-readable `issues` and `warnings`. Incompatible
states are rejected before QEMU starts. Legacy qcow2 checkpoints without a
record remain available as `unverified`; QEMU performs its own migration
validation for those states.

Compatibility covers QEMU executable, R5 ROM contents, CPU count, console
GPIO, panel and ADC straps, MICOM mode and identity inputs, audio path and
rate, and `pause_tzc_violation`. Supervisor records QEMU executable
identity at launch. Debugger, start-paused, VNC, overlay path, audio input
filter and host backend are outside compatibility check. Immutable
backing image and its chain must remain available and unchanged.

Hardware constraints are distinct from configuration mismatches:

| Constraint | Effect |
| --- | --- |
| Direct QEMU `diagnostic-psci=on` | Permanently unmigratable. Supervised stock-ROM VMs do not use this mutually exclusive diagnostic mode. |
| Attached USB storage or connected USB ADB | Save/restore is rejected until the medium is ejected or ADB is disconnected. A disconnected ADB listener is fine. |
| Pending Mali GPU work or active GPSB DMA | Save can fail transiently; wait for the guest/device to become idle and retry. |
| Firmware-backed MICOM and virtual-vehicle state | These run outside QEMU and are **not** paused, rewound, or synchronized by a checkpoint. The lightweight diagnostic MICOM peer is part of QEMU and is restored. |
| VPU/host video decoder | Restored with a fresh host decoder context rather than a bit-exact host context. |

Qcow2 snapshot and its JSON compatibility record are separate writes. A
metadata write failure is reported explicitly; do not treat a partially
recorded save as verified. `snapshot rm ID NAME` removes both records when
VM is running.

`rm ID` deletes a stopped VM and its overlay, OTP and logs.
`image rm ID` requires that no VMs reference the image.

CLI stores state under `GEN5W_HOME`, then `$XDG_DATA_HOME/gen5w`,
then `~/.local/share/gen5w`.

## Test natively on Linux

After building, with the same `PATH` environment:

```sh
supervisor/linux/test.sh
```

This runs Swift tests, locked Rust tests, host-side Python unit tests and native Linux image/VM smoke test. Smoke test creates only synthetic
firmware and disposable VM state. `gen5w image build` enforces its own space
requirement per build (covered by unit tests). To run just that integration
smoke test:

```sh
supervisor/linux/smoke.sh
```

Pass `--no-vnc` to `scripts/runtime/build.py` to compile out VNC. Leave `vnc`
disabled in YAML for that runtime; smoke test detects build's VNC
support automatically.

QEMU device tests under `tests/qemu/test_*.py` and stock Android/MICOM
integration tests are separate opt-in suites with their own fixture
requirements.

## Build and test Linux artifacts

On macOS, use Docker-based build tool from repository root:

```sh
supervisor/linux/docker.sh arm64 .build/linux-arm64
supervisor/linux/docker.sh amd64 .build/linux-amd64
```

Each command builds selected Linux architecture, runs the same Swift, Rust,
Python and smoke tests, and exports a native tree containing `bin/`,
`lib/`, and `share/`. Keep these directories together so supervisor can
find its Swift runtime libraries. Executables target Debian trixie
ABI. On a Linux machine of matching architecture, install native
runtime packages from Dockerfile's `host-runtime` stage (or equivalent libraries for your distribution),
copy the tree, and set:

```sh
export PATH="/path/to/linux-arm64/bin:$PATH"
gen5w --help
```

Allow 8 GiB free while compiling QEMU, plus space for cached packages and architecture builds.

Set `BUILD_JOBS` to control parallelism or `QEMU_VNC=off` to compile out VNC:

```sh
BUILD_JOBS=8 QEMU_VNC=off supervisor/linux/docker.sh arm64 .build/linux-arm64
```
