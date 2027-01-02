# Gen5W on Windows

A native Windows image builder and launcher for the repository's TCC803x QEMU
machine. Windows support is an unshipped preview.

## Run the portable preview

On x86-64 Windows 10 (1903 or later) or Windows 11, extract the entire
`Gen5W-windows-x64.zip` produced by the build below. Double-click
`Gen5W/Gen5W.exe` in the extracted folder, not from inside the ZIP. Keep the
extracted files together. No separate Python, Swift, WSL, or other build-tool
installation is needed. The head-unit display opens in a separate SDL window.
Vulkan rendering uses a compatible host driver when available and falls back
to the CPU renderer otherwise.

Bring your own authorized firmware: a compatible update folder (such as
Nudl's `EV6` folder) or a combined eMMC image, plus any required firmware-specific
inputs. These files are not bundled. Use local drive paths, not UNC network
shares, for image-building destinations.

### Starting with a Nudl download

1. Choose **Build from update folder**, then **Choose folder…** beside
   **Downloaded update folder**. Select `EV6` itself, containing the `.tar`
   archives and `.ver` file. Do not select one archive or combine the files.
2. Choose a new `.qcow2` destination under **Save new emulator image as**.
   Existing files are never overwritten. The update folder is read-only.
3. Click **Load key files…** and select the folder containing your existing
   `image.dat` and `iv.dat` pair. Each file may contain 16 raw bytes or 32
   hexadecimal digits. A pair beside the selected update files is detected
   automatically. Alternatively, paste `KEY:IV`, with 32 hex digits per side.
   The entry is masked, never saved in preferences, and cleared when building
   starts. The emulator neither supplies nor recovers missing keys. Files
   inside an encrypted system image cannot be read before that image is
   decrypted; use an existing authorized copy of the pair.
4. Map files are optional image contents. They land in `/storage/navi/navi`,
   but their presence does not establish that stock Map/Nav works. Empty
   partitions such as `/data` are formatted to the full GPT size. The app
   creates a 128 GB virtual disk and checks destination free space before
   building. It can need tens of GiB of temporary space even without maps.
5. Click **Build image**. The app reports the current build step. **Cancel
   build**, or closing the launcher during a build, cancels and removes
   unfinished output. Some firmware uses OP-TEE and needs your raw 64 MiB
   `sest_backup.img` factory-certificate partition; the builder reports this
   requirement rather than changing the source boot configuration.
6. Only after the image has been built and checked does the app select it
   under **Open existing image**. Click **Start emulator** to run it.

#### Package key and IV: exactly what to enter

The **Package key:IV** field takes one line: a 32-character hexadecimal key,
one colon, then a 32-character hexadecimal IV. Hexadecimal uses `0–9` and
`a–f` (uppercase also works). Do not include labels, quotes, spaces or `0x`.

**Dummy format example only, not firmware credentials:**

```text
000102030405060708090a0b0c0d0e0f:101112131415161718191a1b1c1d1e1f
```

The left side is the system/OTA AP image key (`image.dat`); the right side is
its IV (`iv.dat`). Use the pair appropriate to your firmware version. A
navigation-library key, a manifest XOR value, or a signing certificate is
not a substitute.

If your notes list `Key:` and `IV:` separately, join their values with the
colon. Alternatively, **Load key files…** reads the existing two files from
a folder; it does not read a Markdown notes file such as `kia.md`.
A successful file load checks the format, not compatibility with the update.
The builder checks decrypted payload digests during the build.

#### Factory certificates: when the optional field is needed

Leave **Factory certificates, if requested** empty unless the builder reports
that the selected firmware requires it. This input is a **raw 64 MiB
(67,108,864-byte) ext4 partition image named `sest_backup.img`**, containing
factory Trusted Application certificates for OP-TEE. It is not an individual
`.crt` or `.pem` file, and it is separate from `image.dat` and `iv.dat`.

Use an existing compatible backup you are authorized to use. The builder
checks its size and ext4 signature; those checks alone do not prove that its
certificates match the firmware. Do not substitute an empty image or assume
a backup from another unit is interchangeable.

The emulator does not supply these private inputs, and a Nudl update download
is not guaranteed to include them. If the firmware requires a factory backup
and you do not have one, image building is blocked; the Windows builder does
not disable OP-TEE to work around the missing input.

### Starting with an existing image

Choose **Open existing image** and browse to a combined raw or qcow2 eMMC
image, then click **Start emulator**. A `.tar`, `.ver` or `.zip` from an
update download is not a combined image; use the folder-building tab instead.

**Settings & logs** holds the runtime folder, **R5 ROM**, **OTP seed**,
**Enable sound**, **Use Kia EV6 hardware profile (US)**, **Enable GPS receiver**,
**Enable USB ADB listener**, and **Open runtime log**.
For an ordinary non-secure image, leave ROM and seed empty.
Secure images require your own compatible files,
which are not supplied by this project.

**Enable sound** is off by default. Turn it on to play guest audio through
Windows output only. Stop the emulator before changing it; the choice applies
on the next start. It is remembered in `launcher.json` after a successful
start or image build, alongside your file choices.

The SoC RTC already starts from the host UTC clock. The Android `--:--`
placeholder does not read that RTC; it needs GPS UTC from the HIPPO receiver.
**Enable GPS receiver** is off by default. Turn it on and set latitude and
longitude before starting. The launcher does not change a running GPS fix.

**Enable USB ADB listener** opens a local `127.0.0.1` port after start. The
launcher reports that port. It does not start `adbd` or modify the guest
image. Stock firmware may not have ADB running.

This board has no Wi-Fi or Ethernet device, so host network access cannot be
attached. Fuel cannot be set: this EV profile has no evidenced fuel frames.

**Settings & logs** also holds diagnostic EV battery, range, and climate:
**Battery %** (5-100 in steps of 5), **Range km** (0-999), and **Ambient C**,
**Driver C**, **Passenger C** (14-32). Defaults are 80%, 320 km, and 22 C.
The diagnostic MICOM peer sends those values after Android's startup handshake.
**Apply battery and climate** updates a running emulator. These are simulated
inputs and do not establish real vehicle behavior.

First start prepares a private writable overlay. **Running** means QEMU is
alive, not that Android has finished booting. The Windows pointer stays visible
over the display; a left click is a touchscreen tap. **Stop**, closing the
display, or closing the launcher stops its emulator.

**Stop** requests a QEMU exit, not an Android shutdown. Shut down Android inside
the guest first to save application data. If QEMU is forcibly stopped after the
timeout, disk changes may not be saved. Use **Cancel build** rather than
force-quitting the launcher in Task Manager during image preparation.

### EV6 profile and physical NAV

For compatible US EV6 firmware, enable **Use Kia EV6 hardware profile (US)** in
**Settings & logs** before starting. It is off by default, so other vehicles
retain the generic profile. The setting is remembered after a successful
start or image build. Stop the emulator to change it; it takes effect on the
next start, without rebuilding or patching your image.

The EV6 profile selects vehicle code `0xcc` (`cvev`) and US country code `1`
on the diagnostic MICOM peer. **NAV** in the main action row is available only while that profile is
running. Each click queues one physical NAV press and release through MICOM;
it does not launch an Android activity, send an ADB command, or provide map
support. A queued acknowledgement does not prove that the guest received
or handled the tap.
If MICOM is busy, wait and click again.

To use NEMESIS's three-press shortcut, NEMESIS must already be installed in
the guest. Once Android is ready, click **NAV** three times about **0.5
seconds apart**. The launcher never generates three taps automatically.
Stock Nudl firmware does not include NEMESIS, and this control does not
install it or guarantee that its screen will open. Guest firmware must
support the EV6 profile and physical key mapping.

Settings also provides **Open runtime log** for launch failures or unexpected
exits. The launcher remembers file choices after a successful start. For source
runs, set `GEN5W_QEMU_DIR` before first launch to use a custom runtime folder.

## Images and saved changes

An image must contain **boot0, boot1, then the complete GPT user area**. An OEM
update archive, a standalone `system.img`, or split boot/user images cannot be
selected directly under **Open existing image**. Use **Build from update
folder** to create the combined image. Only self-contained raw and qcow2 base
images are accepted.

The source image is used read-only. Guest writes and OTP state are kept under
`%LOCALAPPDATA%\Gen5W Emulator`, separately for each base image. Selecting the
same unchanged image resumes those disk changes; it does not restore guest RAM.
The OTP seed is used only when creating new OTP state; choosing a different
seed does not reset an existing VM.
Keep the base image available and unchanged. Do not replace it in place while
an overlay refers to it. Two launchers cannot run the same saved VM together.

Firmware, ROMs, OTP seeds, and other private inputs stay local. Do not commit
them or upload runtime logs without checking for sensitive guest output.

## Scope

The Windows launcher targets compatible host and firmware configurations,
not full Android support. Stock Map/Nav is unsupported and has not been
validated, even with map files present.

- Native Windows QEMU with a diagnostic MICOM peer.
- Vulkan compute rendering with a CPU fallback. Large perspective draws
  still use the CPU rasterizer.
- Next start raises QEMU priority, enlarges the TCG cache, and on a Ryzen 9
  7950X3D pins the process to the V-Cache CCD.
- Optional Windows audio output through **Enable sound**, off by default.
- Optional HIPPO GPS receiver and local USB ADB listener, both off by default.
- Host UTC on the SoC RTC. Android clock display still depends on GPS UTC.
- Opt-in Kia EV6 hardware profile and single physical NAV taps through diagnostic MICOM.
- Optional user-supplied ROM and OTP seed, persistent disk overlay, UART and host logs.
- Update-folder building preserves the package's boot and security payloads.
  It does not generate new secure-boot keys or change the source OP-TEE setting.
- Diagnostic MICOM EV battery, range, and climate frames. Fuel stays unset.
- No firmware-backed MICOM companion, guest Wi-Fi/Ethernet, snapshot controls,
  or full macOS/Linux supervisor interface.

Existing macOS and Linux launchers remain separate and retain their controls.

## Build from source on Windows

These tools are for developers, not for running the extracted ZIP:

- x64 Developer PowerShell for Visual Studio 2022, with Microsoft C++ Build
  Tools and a Windows SDK.
- Swift 6.2 or later, Git, and vcpkg (`VCPKG_ROOT` set). Use the dynamic
  `x64-windows` triplet for `libarchive` and `openssl`, not a static triplet.
- x64 CPython 3.11 or later with Tcl/Tk, `pefile` for staging and packaging,
  and PyInstaller 6 or later for the ZIP only.
- Rust via rustup for the pinned boot stub toolchain and `armv7r-none-eabi`
  target. Internet access for initial downloads.
- At least 24 GiB free for source preparation and 8 GiB free for the runtime
  build, plus space for firmware, images, and growing writable overlays.

From the repository root in x64 Developer PowerShell:

```powershell
python -m pip install pefile 'pyinstaller>=6'
& "$env:VCPKG_ROOT\vcpkg.exe" install --triplet x64-windows libarchive openssl
python scripts/runtime/windows_build.py --jobs 4
$native = @(
    '--vcpkg-triplet', "$env:VCPKG_ROOT\installed\x64-windows"
    '--swift-runtime-dir', "$env:SystemDrive\Library\Swift\bin"
    '--vc-runtime-dir', "$env:VCToolsRedistDir\x64\Microsoft.VC143.CRT"
)
```

Use the actual x64 Swift runtime DLL directory if it is installed elsewhere.
The QEMU helper sets up private MSYS2 CLANG64 under `.build` and puts the
custom QEMU, boot stub, DLLs, and pinned Cygwin ext4 tools in
`.build/windows-runtime`. It does not change the system `PATH`. Upstream
QEMU lacks the Gen5W machine.

To stage the Swift bridge and its DLLs in that runtime and launch from source:

```powershell
python -m scripts.runtime.windows_package @native --stage-core
python -m supervisor.windows.gui
```

To build a portable ZIP instead:

```powershell
python -m scripts.runtime.windows_package @native --output dist\Gen5W-windows-x64.zip
```

The output path must be new. The ZIP includes the launcher and its runtime;
it does not contain firmware. Review third-party notices and
corresponding-source obligations before distributing a build.

## Focused checks

From the repository root after building and staging the Windows runtime,
use a desktop session for Tk. Add the dynamic vcpkg DLLs to the current
shell's `PATH` for the Swift tests:

```powershell
python -m unittest discover -s tests -p 'test_windows_*.py'
$env:PATH = "$env:VCPKG_ROOT\installed\x64-windows\bin;$env:PATH"
swift test --package-path supervisor
```

These checks exercise packaging, image construction, process lifecycle, and
error handling using synthetic inputs, with native bridge and filesystem
checks where the tools are available. They do not establish that a
particular firmware configuration reaches a usable Android UI or behaves
like a real vehicle.
