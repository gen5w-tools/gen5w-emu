# Gen5W Emulator for macOS

MacOS supervisor app runs Gen5W QEMU machine as a separate process and
boots through R5 ROM with stock eMMC boot partitions. It requires macOS 13
or later and your local firmware and eMMC files. Ordinary non-secure VMs use
included open-source Rust boot stub; only secure-boot VMs need an OEM R5 ROM.
QEMU, the boot stub, the MICOM companion, the ext4 formatter, and the
`gen5w` supervisor helper are bundled inside the app.

The app, `gen5w vm`, and `gen5w mcp` share the same VM library and running
instances. Quitting the app leaves VMs running. See the
[supervisor and MCP setup](../../docs/SUPERVISOR-MCP.md) for CLI and agent configuration.

## Build and install

Build the app from repository root with Rust 1.91 or later, Xcode with
Swift 6.2 or later, and Homebrew's `e2fsprogs` and `usbredir` formulae. To use another local
e2fsprogs build, set `GEN5W_E2FSPROGS_DIR` to its installation prefix. Pass QEMU build directory produced by
`scripts/runtime/prepare.py` and `scripts/runtime/build.py`; the build bundles
`qemu-system-aarch64`, `qemu-img`, `qemu-io`, their Homebrew dylibs, QEMU
keymaps, build manifest, 128 KiB Rust `bootrom_r5.bin`, native MICOM
companion, and `mke2fs` with its dylibs.

```sh
python3 scripts/runtime/prepare.py /absolute/path/to/gen5w-qemu
python3 scripts/runtime/build.py /absolute/path/to/gen5w-qemu
supervisor/macOS/build-app.sh "$HOME/Applications/Gen5W Emulator.app" /absolute/path/to/gen5w-qemu/build
open "$HOME/Applications/Gen5W Emulator.app"
```

Build script ad-hoc signs the app for local use, and releases are
published with that ad-hoc signature. Ad-hoc apps cannot use macOS 27
`AccessoryAccess` USB passthrough: `com.apple.developer.accessory-access.usb`
is a profile-backed restricted entitlement, so AMFI only honours it on an app
signed with a real Apple Development (or Developer ID) identity plus a
provisioning profile whose App ID has portal's **Claim USB Accessory**
capability enabled.

If you have a paid Apple Developer membership, you can re-sign a downloaded
release with your own identity instead of rebuilding from source. The only
prerequisite beyond the membership is Xcode with your Apple ID signed in
(**Xcode → Settings → Accounts**; a one-time setup).

```sh
supervisor/macOS/resign-developer.sh "$HOME/Applications/Gen5W Emulator.app"
open "$HOME/Applications/Gen5W Emulator.app (Developer Signed).app"
```

This writes a developer-signed copy next to the original (add `--in-place` to
re-sign in place, `--open` to launch it, `--team`/`--bundle-id`/`--profile`/
`--identity` only if defaults are wrong; `--help` lists them). Under the
hood it builds a throwaway one-file stub project with
`xcodebuild -allowProvisioningUpdates`, which makes Xcode's automatic signing
create the App ID, certificate, and managed provisioning profile (this Mac is
registered automatically, and re-running the script renews them yearly). It
then discards the stub and re-signs the real app inside-out with `codesign`:
nested helpers/dylibs first, then the bundle with merged entitlements
(`com.apple.application-identifier`, team identifier, accessory-access, and
`get-task-allow` for development signing) and the profile embedded at
`Contents/embedded.provisionprofile`. Quit the app before re-signing it
in place. If you already obtain profiles some other way (portal download,
App Store Connect API), pass `--profile <file.provisionprofile>` and script skips Xcode step and only does `codesign` work.

For a from-source build, `build-app.sh` accepts the same ingredients directly:
set `GEN5W_SIGN_IDENTITY` and `GEN5W_PROVISIONING_PROFILE` to the identity and
a profile authorizing `com.apple.developer.accessory-access.usb` for
`org.gen5w.emulator`. A downloadable release DMG still needs Developer ID
signing and notarization for drag-to-Applications workflow; we do not
codesign public releases, so that path is intentionally left to whoever
publishes one. Include the license notices and corresponding source for
bundled QEMU build (including this project's patches), `usbredir`, `libusb`, and
e2fsprogs when publishing release binaries.

App uses its bundled QEMU at every VM start. Power off VMs before replacing
the app. Bundled runtime enables USB storage, folder-backed FAT media, USB
ADB, and incremental display updates over a private Unix socket.

For development, set `GEN5W_QEMU_DIR` to a QEMU build directory to use a freshly
built runtime without rebundling the app:

```sh
GEN5W_QEMU_DIR=/absolute/path/to/gen5w-qemu/build open "$HOME/Applications/Gen5W Emulator.app"
```

## Create a base VM image

Choose **New Base VM Image…** from the toolbar and complete four steps.

1. **Source** — Choose the update folder or its immediate parent and enter your
   AES key and IV. **Next** decrypts and verifies the update bootloader and
   checks whether stock boot descriptor enables BL32.
2. **Security** — Enable OP-TEE if the update hasn't already enabled it.
   OP-TEE selects 31-partition layout and requires a raw 64 MiB ext4
   `sest_backup.img` containing factory TA certificates. Builder
   checks image size and ext4 signature and installs it unchanged.
   With OP-TEE off, the builder uses the 27-partition layout.
3. **Boot Chain** — Keep plain zero-key boot chain, select an existing TCSB
   key set, or generate one. TCSB provisions new image and requires a
   compatible R5 boot ROM selected in app settings for VM to boot.
4. **eMMC** — Choose 64 GB or 128 GB, enter an image name, and select a
   destination folder. **Skip Navigation Maps** keeps navigation software and the
   same partition size while omitting large map archives. App checks
   selected volume's free space before enabling **Create**.

Output contains a sparse `emmc.qcow2` that VMs open read-only. TCSB builds also include
`OTP.bin`, a provisioning receipt, and a private copy of the key set in
`TCSB-Keys`. Each of the four key classes (`rootkey`, `mckey`, `tckey`, and
`apkey`) contains a P-256 `signkey.pem` and an AES-128 `enckey.bin`.
Builder stores these files with owner-only permissions. Provisioning uses RBID
zero and a blank settings template with first-boot manufacturing trigger.

**Use in New VM…** fills in base image, proposes a unique writable overlay
beside the image folder, and assigns OTP seed when present. Multiple VMs
can share a base image, with each VM keeping disk writes and OTP changes in
its own files.

## App settings and VM settings

Open **Gen5W Emulator → Settings** (⌘,) to choose R5 boot source. Leave
**TCC803x R5 boot ROM** empty to use included open-source Rust boot stub for
ordinary non-secure-boot VMs. To use a secure-boot/TCSB VM, select a custom
128 KiB OEM R5 boot ROM you are licensed to use. This is an app-wide CPU input
shared by every VM, not a per-VM disk or hardware option. A change takes effect
on next VM launch. On first launch after upgrading, app migrates the
first nonempty ROM path from existing profile library; clearing the override
later keeps the bundled stub selected.

## Run a VM

1. Click **New VM**. Under **Disks**, choose raw or qcow2 **eMMC machine
   image** built from an update. It is an immutable blueprint shared by any
   number of VMs and is never opened for guest writes. OP-TEE and partition
   layout are inherited from this base image; there is no per-VM OP-TEE toggle.
2. Pick a new **Writable overlay** path for each VM. On first start the app
   creates a sparse qcow2 backed by the combined machine image and materializes
   boot1 plus the boot, recovery and splash mirrors into it. After that, all
   boot-area, mirror and user-area writes persist independently in that VM's
   overlay. An existing overlay must reference the same machine image and its
   backing chain. New run logs are stored centrally under `Gen5W Logs`; the
   toolbar's folder button opens that folder.
3. A 64 KiB OTP is created automatically under the app's `VM State`
   folder on first start (blank, or copied from the profile's OTP seed for
   provisioned images) and reused on every later boot. Guest fuse programming
   is saved atomically and survives guest resets, app restarts and snapshot
   restore. **VM Settings → Hardware → Reset OTP…** is the only operation that
   restores the seed, requires the VM to be stopped and asks for confirmation.
   A legacy OTP capture seeds the profile-owned file once and remains unchanged.
4. Save the profile and click **Start VM**. Profile is read-only while the
   process owns the disk. Sidebar shows number of active VMs, including
   paused ones. Right-click a profile to edit it, open its latest log folder, or
   remove it. Closing the main window leaves VMs running.
5. **Pause** freezes guest execution. **Power Off** exits QEMU, preserving
   overlay and OTP. Power off behaves like removing power from guest. Use a
   guest shutdown if available before powering off.
6. Use **Debug → Save State** to save a named checkpoint inside writable
   eMMC overlay. Use **Debug → Restore State** with the same name to roll back
   guest memory, device state, OTP and all eMMC areas. Eject attached USB media
   and disconnect ADB first. After powering off, profile's **Start from a
   saved state** list restores directly into a fresh QEMU process, skipping
   R5/Linux/Android boot. Run an experiment, power off, and start from the same
   checkpoint again as needed. **Start VM** retains normal cold-boot behavior.

   New checkpoints record actual QEMU and R5 ROM contents plus
   machine-affecting profile settings. Stopped-VM list marks states
   **compatible**, **incompatible**, or **unverified** and explains any runtime,
   ROM, or setting mismatch. Incompatible states cannot be launched; legacy
   states without metadata remain available as unverified and are validated by
   QEMU. CPU count, panel straps, console GPIO, MICOM mode/engine type, and
   TZC-pause behavior affect compatibility. GDB and Pause at reset do not.
   Direct QEMU `diagnostic-psci=on` is intentionally unmigratable and is not
   used by supervised stock-ROM VMs. Pending Mali/GPSB work can transiently
   reject a save. Firmware MICOM and vehicle state are external and are not
   rewound. Host video decoder starts with a fresh context after restore.

UART windows open from **UART** menu. A53 UART0 carries LK, kernel and
Android console output. R5 UART carries ROM and bootloader output — this is
Telechips on-chip R5, not a separate MICOM chip. Both are
captured from launch. UART windows use libghostty for terminal emulation,
rendering, keyboard input and scrollback. Click a UART window and type;
keystrokes go to that guest console, and guest's echo comes back in the
transcript. Scrolling up pauses autoscroll. Scroll back to the bottom, or use
**Jump to Bottom**,
to follow again. **Copy Socket Command** is for an external client. Close the
UART window first — while it is open it owns the console socket.

With firmware-backed MICOM, menu also offers **MICOM LINFlex2 · Debug
console (TX only)**. This is the separate MPC5607B chip's debug UART
(`0xFFE48000`, driver channel 2), distinct from its LINFlex1 SoC link
(driver channel 1, wired to TCC803x UART2 and logged as `uart2.log`). It is
read-only text captured to `MICOM/uart2-tx.bin`; there is no socket and
keyboard input is ignored.

In **VM Settings → Audio**, select built-in or external amplifier
path to play guest audio through CoreAudio. Profile can filter I2S or
SPDIF input and set PCM rate. Use **Board ADC Straps** and **MICOM**
settings to supply the identity that LK and Android receive. Amplifier
path is selected explicitly for each profile. Use **All guest PCM (I2S and
SPDIF)** for ordinary playback. The filter only controls which guest PCM
streams reach the host. It cannot switch guest's audio routing. As one validated example, on NEEV V016.010 image, Android media playback was verified on I2S3 at 44100 Hz using
app's CoreAudio backend. Dirana radio tuner is outside this PCM model. [Audio routing reference](../../docs/platform/audio-variant-routing.md)

Under **VM Settings → Audio → Microphone**, choose **System Default** or a
named CoreAudio input and start the VM. Approve macOS microphone prompt
on first use. The default is **Off**. Capture works with amplifier off
and opens host input while Android records from I2S3. Guest PCM
clock defaults to stock 44100 Hz.

In **VM Settings → Rear Camera**, choose **Static Image** to use a PNG,
JPEG, or the built-in color bars. Choose **Host Camera** to select a macOS
camera. The app asks for camera access on the first launch with a live
source. The VM uses color bars if live video is unavailable. Choose **Off**
to disable the decoder. Restart the VM to apply changes.

In **VM Settings → GPS**, enable HIPPO receiver to give Android a GPS fix on
`ttyTCC3` (UART3). Set decimal latitude/longitude, altitude, speed, and course.
Receiver answers stock HAL's queries and emits GPS fix, UTC, DOP, and
satellite reports once per virtual second. HAL produces Android location,
NMEA, and time-policy callbacks from these reports; raw NMEA input alone does
not initialize this vendor HAL. Nonzero speed moves the position along the
course. Default is a stationary fix in Seoul. These settings apply at
launch, and simulated position and pending reports are included in QEMU
save states. This is a software GPS receiver, not access to Mac's location
services.

SoC RTC starts from Mac's UTC clock and advances while VM is
running or paused. Android can set it, which preserves a guest-specific offset
across warm resets and save states. Local time and 12/24-hour formatting remain
Android timezone and locale settings. Hyundai's launcher does not read this RTC
directly: its `--:--` placeholder clears after `TimePolicyService` accepts valid
GPS UTC (or NITZ), so a working HIPPO receiver is required when no external RTC
board is present.

Center panel shows VIOC scanout. With display strap enabled, click
or drag inside the guest image to send a single touch through emulated
SiW SW17700 on I²C bus 1.

If panel is black during boot and UART0 reports
`there is no image from [hyundai_1920x720]`, LK could not find its boot
logo. Until Android unlocks the framebuffer, VIOC continues to scan out
the boot buffer. For measured GPT layout with splash partition
starting at sector 6920226 (512-byte sectors), put the captured 16 MiB LK
splash in a new overlay. Confirm the partition start in LK log before
using this offset. Images with a resized partition table (for example an
enlarged system partition) move the splash offset: read `splash`
first-LBA directly from base image's primary GPT instead of using the
constant below. Table has 128 entries of 128 bytes each and starts at
user-area byte 1024; splash entry's first-LBA field is at entry offset 32.

```sh
runtime="$HOME/Applications/Gen5W Emulator.app/Contents/Helpers"
base="/absolute/path/to/emmc.qcow2"
overlay="/absolute/path/to/new-splash-overlay.qcow2"
splash="/absolute/path/to/splash.img"
"$runtime/qemu-img" create -f qcow2 -F qcow2 -b "$base" "$overlay" &&
  "$runtime/qemu-io" -f qcow2 -c "write -s $splash $((66060288 + 3543155712)) 16777216" "$overlay"
```

Use same base and new writable overlay in a separate VM profile.
This restores LK boot logo. Android video starts after guest
switches scanout to its own framebuffer.

## MICOM and virtual vehicle settings

Base image builder packages update's MICOM firmware beside
`emmc.qcow2`. In **VM Settings → MICOM**, **Automatic** runs firmware
from the base image. Choose **Package default** or a bundled region and model.
Older profiles can still use their saved flash path with images that have no
bundled firmware. App runs its bundled
`gen5w-micom` companion before starting R5 Boot ROM and stops it when QEMU
exits. When `GEN5W_QEMU_DIR` is set, a `gen5w-micom` placed
beside QEMU binary in that directory takes precedence for development.
QEMU forwards LK's request signal and MICOM firmware sends BSP
identity over UART2.

**MICOM ADC sample** configures the board inputs the firmware sees. Leave it
at 512 for default identity. Select **Diagnostic peer** to use
lightweight peer and its **BSP engine type** setting. **Automatic** also
uses this peer when there is no bundled firmware or saved flash.
It answers LK's identity request and supplies captured Android `0x8101`
startup reply, but does not implement firmware's full vehicle behavior.
When Android's Welcome service sends its `0x01fb` option-info request, QEMU
automatically supplies virtual cluster's `0xcd01` start request over UART2
in either MICOM mode. After playback, respond to stock consent and first-run prompts to reach Launcher.

Set **Vehicle CAN profile** to an optional read-only JSONL file of timed
frames and request/reply mappings. While VM is running, use **MICOM → Assert
Wake Switches** or **Release Wake Switches** to replace current switch input
word. **Show Vehicle State Folder** opens directory for live CAN and switch
inputs. See [format and protocol coverage](../../runtime/micom/README.md#virtual-vehicle-settings).

For firmware-backed runs, **Debug → Show Logs** opens per-run directory
under app's Application Support folder. It contains `micom.log`,
`uart2.log` (bytes transmitted by QEMU), and `MICOM` subfolder for
firmware traces, UART captures, live inputs, and an exit summary. QEMU save
states cover QEMU and its disks. MICOM firmware and virtual vehicle state
continue independently across an Android pause or restore.

## USB storage, passthrough, and ADB

Guest exposes a single generic USB slot on the mux host controllers (`usb-bus.4` EHCI for High-Speed devices, `usb-bus.3` OHCI for Full/Low-Speed devices).

Use **USB → Attach Host USB Device** to pass a physical USB device into the slot:
- On macOS 27+ when signed with `com.apple.developer.accessory-access.usb`, `AccessoryAccess` handles the standard system consent flow and captures storage, HID, serial, and modem devices via `IOUSBHostDevice`.
- When `AccessoryAccess` is unavailable (for example, ad-hoc local builds), direct `libusb` passthrough is available for unclaimed devices.
- Choose **USB → Eject USB Device…** (or unplug the host device) before saving or restoring VM state.

Use **USB → Attach Host Folder** to present a dedicated host folder as a
writable FAT32 drive. Android normally exposes it at `/storage/usb0`.
Keep the folder free of host edits while attached. Android writes are
published to the host at successful USB cache flushes and on eject.
Unmount in Android before choosing **Eject Flash Drive**. See
[host-folder storage guide](../../docs/HOST-FOLDER-USB.md) for filesystem
requirements, limits, and conflict recovery.

**Attach Read-only IMG** presents an existing raw disk image. Use a partitioned
image with an Android-readable filesystem such as FAT32 for automatic mounting.
Both choices attach to the mux EHCI controller.

App exposes a loopback ADB transport when QEMU runtime supports it.
It does not configure Android, change guest USB mode, or modify the eMMC
filesystem. Start `adbd` in the guest yourself, for example through the UART
console after enabling USB debugging and peripheral mode with guest's own
configuration tools.

With guest `adbd` running, open **USB → USB ADB…**, copy the connect command,
and run it in a Mac terminal. Approve the host key in Android if it prompts.
Use the address shown by the app with `adb -s 127.0.0.1:PORT shell`. Loopback connection attaches a virtual USB cable to the guest. Guest
enumerates on DWC2 and transfers ADB data over USB bulk endpoints. Mac
ADB client lists the device by its loopback address.

Use `adb disconnect 127.0.0.1:PORT` before saving or restoring VM state.

## Fast Mode

Enable **Fast Mode (A53 and Android)** under **VM Settings → CPU and Memory** before
starting a VM. Fast Mode is opt-in on Apple Silicon. For a direct QEMU launch,
add `fast-mode=on` to the `gen5w-tcc803x-v1` machine options and keep
`-accel tcg,thread=multi`.

After the A53 enters nonsecure AArch32 with the MMU enabled, Fast Mode uses
optimized QEMU translation for the Linux kernel and Android. Ordinary
supervisor calls and generic timer reads avoid the global device lock when
safe. The memory fast path checks QEMU's software TLB before using native
loads. On LPAE process switches, eligible global kernel translations from
TTBR1 stay cached. Guest TLB maintenance still invalidates those mappings.
The translator extends eligible ARM and Thumb blocks through a forward
conditional branch and shortens indirect branch lookups. QEMU handles page
walks, MMIO, faults, and restricted exception paths. The guest clock runs
at its normal rate.

Fast Mode runs linked AArch64 monitor regions, hot ARM and Thumb loops, and
sampled straight-line ARM and Thumb regions of at least 12 translated guest
instructions in Apple Hypervisor.framework vCPUs. The Thumb backend includes
wide modified-immediate and shifted-register arithmetic and logic. ARM and
Thumb can use paired register transfers and contiguous NEON loads and stores.
The hardware backend can read and write eligible DDR pages using persistent
LPAE mirrors keyed by the guest's translation context and ASID. QEMU's MMU and
dirty tracking govern mapping permissions. QEMU handles MMIO, guest faults,
exclusive accesses and other unsupported instructions.

A per-vCPU register frame transfers AArch32 state at hardware entry and exit.
QEMU commits guest state at the boundary and uses the existing snapshot
format. If Hypervisor.framework is unavailable, the runtime uses the
Android TCG optimizations.

The build signs the QEMU executable with the hypervisor entitlement, including
when bundled in the app. Run the owned differential guest against a local
runtime to verify hardware execution on both sides of the EL3 handoff.

```sh
python3 tests/qemu/test_fast_el3.py /path/to/qemu/build/qemu-system-aarch64
python3 tests/qemu/test_fast_el3.py /path/to/qemu/build/qemu-system-aarch64 --benchmark 3
```

To compare complete stock boots through a firmware-specific UART milestone,
run the Android benchmark with a VM profile JSON. Each run starts from a
fresh overlay and records elapsed wall time and QEMU CPU time. With
`--handoff`, the benchmark also records time from the architectural handoff
and the number of completed AArch32 HVF slices.
Supply `--tcg-runtime` with a second copy of the same runtime signed without
the hypervisor entitlement to measure the optimized TCG path independently.

```sh
python3 tests/qemu/benchmark_android_boot.py /path/to/gen5w /path/to/qemu/build \
    /path/to/profile.json --handoff --ready 'on property:sys.boot_completed=1'
```

## CPU debugging

**Debug → CPU Registers** displays register state for all emulated CPUs. Enable
local GDB socket in a stopped profile for address breakpoints and single-step.
**Pause on TZC interrupt violations** stops after a denied DRAM access asserts
TZCINT and records its failure registers, before secure firmware can handle the
violation. A DECERR-only response does not pause and reaches REE as its usual
bus error. Enable **Pause at reset** to attach before first guest instruction. Start
the VM and use **Debug → Copy GDB Connect Command** with an ARM-capable GDB
that supports UNIX sockets. With a matching ELF, for example:

```text
(gdb) target extended-remote /tmp/g5w-…/gdb
(gdb) info threads
(gdb) hbreak *0xc0000200
(gdb) continue
(gdb) info registers
(gdb) stepi
```

`0xc0000200` is R5 BL1 entry on current stock boot path. In TCG, QEMU
installs instruction breakpoints on every emulated CPU. A breakpoint matches
the address in each CPU's address space. `stepi` advances the selected thread.
For symbols, load ELF for the CPU and boot stage you are debugging. Use GDB
for resume and step while it is attached.
[QEMU GDB documentation](https://www.qemu.org/docs/master/system/gdb.html)

## Verification

Run `swift test --package-path supervisor` for host tests. For a real-core test,
set `GEN5W_DESKTOP_TEST_RUNTIME` to a runtime directory and
`GEN5W_DESKTOP_TEST_PROFILE` to a JSON profile with `machineImage`, the GDB
socket and pause at reset enabled. Configure the app-wide boot ROM in
**Gen5W Emulator → Settings**
first. Use a disposable eMMC overlay path. Set
`GEN5W_DESKTOP_TEST_GUEST_USB=1` to boot the guest, check that stock kernel
enumerates USB drive and mounts its writable FAT32 partition. Set
`GEN5W_DESKTOP_TEST_UPDATE_FOLDER` to also check a real update folder. Optional `GEN5W_DESKTOP_TEST_GUEST_USB_WRITEBACK=1` case needs a guest test
console with access to mounted volume.
