# Hardware notes

This directory contains durable, human-readable notes about the emulated
hardware. It is not an output directory for test receipts, captured logs, or
generated JSON contracts.

## Current notes

- [TrustZone and TZC-400](trustzone-tzc400.md) describes secure/non-secure
  memory filtering, OP-TEE selection, console behavior, and known limits.
- [Audio routing and variant selection](audio-variant-routing.md) describes
  the stock SoC audio fabric, Dirana/amp path, LK command-line construction,
  MICOM variant records, and known emulator gaps.
- [Provenance classes](provenance.md) defines how measured behavior,
  source-derived behavior, emulator policy, and synthesized unit identity are
  distinguished.

For a system-level overview and current feature boundaries, see
[Architecture and current status](../ARCHITECTURE.md).

## Finding the implementation

The authoritative device behavior is in `runtime/qemu/hw/arm/gen5w-*.c` and its
runtime tests in `tests/qemu/test_*.py`.

Useful starting points:

| Area | Implementation |
| --- | --- |
| Board composition and boot | `runtime/qemu/hw/arm/gen5w-tcc803x.c` |
| eMMC/SDHCI | `gen5w-sdhci.c` and QEMU's SD model |
| Display and GPU | `gen5w-vioc.c`, `gen5w-gpu-identity.c`, `gen5w-gpu-exec.h` |
| USB | `gen5w-dwc2-gadget.inc`, EHCI/OHCI integration in the board source |
| Security | `gen5w-r5-otp.c`, `gen5w-cipher.c`, `gen5w-tcc803x.c` |
| MICOM cable and BSP-only peer | `gen5w-micom.c` |

