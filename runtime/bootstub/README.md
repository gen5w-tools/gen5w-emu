# Open R5 boot stub

This crate builds the emulator's default 128 KiB R5 reset image. It is an
independent Rust implementation, not Telechips firmware and not a secure-boot
implementation.

## Supported contract

- reset execution from the R5 ROM vector alias;
- SDHCI/eMMC enumeration at a conservative clock with single-lane PIO reads;
- selection of eMMC boot0 through `EXT_CSD[179]`;
- validation of the 512-byte BL1 header and its declared body using the existing
  zero-key CBC-MAC device;
- handoff to unmodified BL1 through `0x06000200`, preserving the observed
  `r0`/`r9` entry values.

The implementation intentionally omits TCSB, secure-boot authentication, key
provisioning, manufacturing flows, other boot media, bus-width changes, and
high-speed tuning. It sets only the blank virtual board's idempotent non-secure
OTP marker and performs the corresponding single reset; no keys are created or
modified. Secure-boot VMs require an OEM ROM override. Corrupt or unsupported
images stop with a diagnostic on the R5 UART.

## Build

Install the pinned Rust toolchain and target, then run:

```sh
python3 runtime/bootstub/build.py /path/to/build/bootrom_r5.bin \
  --manifest /path/to/build/bootstub-manifest.json
```

The build uses `armv7r-none-eabi`, LLVM `objcopy`, and a linker script that puts
all initialized bytes in the ROM output section and all uninitialized state in
R5 SRAM. The final artifact is zero-padded to exactly 131,072 bytes. No OEM ROM
bytes are inputs or outputs.

## Integration test

With a QEMU build and a non-secure boot0 image available, run:

```sh
python3 tests/qemu/test_bootstub.py /path/to/qemu-system-aarch64 \
  /path/to/build/bootrom_r5.bin /path/to/boot0.img /path/to/new-output \
  --require-lk
```

The test requires verified BL1 and stock LK entry, rejects header/body
corruption, and rejects a secure OTP profile. `--user-area` accepts a full raw
or qcow2 user area for the high-capacity addressing path; omit it to exercise
standard-capacity byte addressing with a small synthetic backend.
