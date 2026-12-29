# Native MICOM companion

`gen5w-micom` runs packaged MPC5607B flash on a 32-bit e200 VLE
core using Icicle. Firmware, RTOS tasks, CAN handlers, and HU protocol code
run unchanged; hardware contracts and absent board devices are simulated.
The base image builder packages MICOM firmware from the user's update. The desktop app
bundles the executable and the Linux supervisor resolves it from `PATH`.
The executable embeds its instruction description and starts without
Docker, Python, or Ghidra.

## Package and run standalone

For standalone development, build the runner with Rust and package the
preserved plaintext.

```sh
cargo build --release --locked --manifest-path runtime/micom/Cargo.toml
python3 runtime/micom/package.py /path/to/micom_sw_decrypted.bin /path/to/packaged-micom
runtime/micom/target/release/gen5w-micom /path/to/packaged-micom/flash.bin \
  --out /path/to/new-run --steps 12000000
```

The runner validates the flash geometry and VLE boot header. It records the
SHA-256 in run diagnostics. It boots with the ACC-on inputs
and models FlexCAN, SPI memory, the SPI switch monitor, an I²C register peer
at address `0x33`, and the additional SPI board peer. With `--uart-stdio`,
stdin and stdout carry raw UART bytes and the output directory contains the
GPIO request wire, live vehicle state, UART captures, and JSON diagnostics.
Use a fresh output directory for each run.

## Supervisor connection

The supervisors launch the companion with `--uart-stdio` and wait for
`uart-ready` before starting the R5 boot ROM. The companion's stdin and stdout
carry raw MICOM UART1 bytes (LINFlex1, driver channel 1). QEMU connects the
other ends to TCC803x UART2.
QEMU appends one byte per event to `ap-request.gpio`. Bytes 0 and 1 drive
GPA22 low and high on MICOM input pin 66. Byte 2 signals an AP reset before
the next request. Use matching builds of QEMU and the companion. For an older
level-only reader, pass
`-global gen5w-tcc803x-micom-bsp-test.notify-reset=off` to QEMU. An older
QEMU works with the new reader but provides no reset notifications.
`vehicle-state.json` supplies live switch and CAN inputs. The run directory
also contains `uartN-tx.bin` captures, `live.jsonl` events, and `result.json`.
`uart1-tx.bin` is the binary SoC link; `uart2-tx.bin` is the separate-chip
MICOM debug console (LINFlex2, driver channel 2, TX-only text) shown in the
desktop app's UART menu; other channels are captured if the firmware emits
them. Only channel 1 is wired to QEMU.
SIGINT and SIGTERM stop execution and write the summary.

The board model delivers interrupts at guest-instruction boundaries and locates
the shared UART and auxiliary-SPI driver interfaces for synchronous virtual
transfers and UART receive DMA. External-NVM traffic uses the DSPI4 register
interface, including PUSHR/POPR, FIFO clearing, status interrupts, and TCD-based
eDMA. The firmware generates its own BSP and Android replies. Timing is
instruction-derived and the process runs
independently of QEMU's snapshots.

## Rebooting Android

After the initial cold start, a QEMU cold reset restores the firmware CPU,
RAM and modeled peripherals to the point where UART1 became ready. The
companion clears its UART queues and holds execution and virtual time until
the next GPA22 high level. Without that request, it stays held until stopped.
The firmware generates the BSP and Android startup responses. Snapshot loading
only replays the GPIO level. It does not restore the external controller.

The checkpoint models a fresh handshake. It does not run power-on initialization
again or reload cached settings from SPI. Current SPI cells, switch levels, CAN
inputs and reply rules survive. Event steps, vehicle scheduling and `--steps`
continue across resets. Each reset emits a `micom-reset` event in `live.jsonl`.

To check a private firmware-backed guest, let Android finish starting, reboot
twice from Android in the same QEMU process, then stop the guest. Check the
product, device and new Android boot ID after each reboot. From the repository
root, verify the corresponding wire events, BSP identity and startup exchanges
with the following command. Add `--restored` when starting from a running
Android snapshot, which skips the initial boot handshake.

```sh
python3 tests/qemu/test_micom_reset.py /path/to/run/micom --reboots 2
```

## External SPI NVM

The 32 KiB NVM on DSPI4/PCS0 is synthesized from the supported MICOM firmware
configuration on every launch. The values below are the current NEEV-based
defaults (examples); other firmware uses the same synthesis with its own values.
It contains the compatible variant and build
records, valid A/B configuration mirrors, factory defaults, part number
`96560CV080   `, and a synthetic unit identity. Radio-station storage and the
circular event log start zeroed. No captured SPI image is accepted or required,
and runtime writes remain process-local rather than being saved.

The default unit identity is `250221A08 GEN5W00001`. Use
`--nvm-unit-serial 42` to produce `250221A08 GEN5W00042` instead, and
`--nvm-mode 0` or `--nvm-mode 1` to select the mode byte. The observed firmware uses the
CPU-driven DSPI branch for its boot-time mirror read; the eDMA implementation is
also covered by a full 424-byte PUSHR/POPR transfer test.

## Virtual vehicle settings

VM profile stores a **MICOM ADC sample** and an optional CAN JSONL profile.
Sample supplies a shared 10-bit ADC value to the firmware's board inputs.
Default 512 produces BSP identity `62 73 70 bd 06 48 00 92` with
current NEEV-based defaults (example); tested value
950 produces `62 73 70 bd 06 08 00 d2`, clearing the modem flag. Use 512 for
default boot profile. Firmware initializes its observed vehicle and country fields
to `0xbd` and `0x06` during startup.

A CAN profile accepts timed frames and request/reply mappings. These IDs and
payloads illustrate the format, not verified vehicle semantics:

```jsonl
{"kind":"can","step":2500000,"unit":0,"id":291,"data":"01020304"}
{"kind":"can-reply","request":{"unit":0,"id":1379,"data":"630100000000ffff"},"response":{"unit":0,"id":291,"data":"01020304"}}
```

A request rule matches the controller, CAN ID, optional `extended` flag, and
full payload. Responses pass through normal FlexCAN receive-mailbox filters
and IRQ handling. Timed frames can use `period_steps` and `until_step`.

For live input, atomically replace `MICOM/vehicle-state.json` in the current
run's log directory. Its optional `switches` field sets bits 1 through 24 of the
switch-monitor word, with bit zero clear. Its optional `can` field lists one-shot
classic CAN frames queued when the file changes. Optional `replies` field
replaces live request/response overrides; an empty array restores the profile
mappings.

```json
{"switches":33299456,"can":[{"unit":0,"id":291,"data":"01020304"}]}
```

QEMU automatically supplies the virtual cluster's Welcome start when Android
sends its `0x01fb` option-info request, in either MICOM mode. Desktop **MICOM**
menu writes wake-switch words and opens the vehicle-state folder. Invalid live input is recorded as
`vehicle-state-invalid`; last valid inputs remain active. A new run starts
with fresh switch and CAN state. Stock switch word uses bit 10 for wake and
bit 6 for reverse. Default wake sequence leaves reverse deasserted.
Logs expose `uart-rx`, `can-tx`, and
`can-rx` events for deriving profiles from actual firmware behavior.

## Protocol coverage

| Traffic | Handling and evidence |
| --- | --- |
| LK GPA22 request | GPA22 reaches MICOM pin 66. Firmware generates UART response and stock LK accepts it. |
| Android `0x0101`, `0x0c5f`, `0x0c01` | Firmware generated `0x8101`, `0x8c5f`, and `0x8c01` from captured startup/settings requests. The lightweight peer replays only the captured 158-byte `0x8101` response; other settings still require firmware. |
| Android `0x0c4a`, `0x0c4c`, `0x0c4d`, `0x0c4f`–`0x0c51`, `0x0c52`–`0x0c56`, `0x0c67` | Additional observed settings requests. Firmware owns their responses; corresponding vehicle fields and CAN encodings remain unverified. |
| Android `0x0149`, `0x0802`, `0x0109` | Observed UART requests handled by firmware. First two can occur periodically even when the startup handshake was missed. |
| Android `0x01fb` / virtual cluster `0xcd01` | Stock Welcome bytecode sends option `0x01` when registering its `0xc3` callback. QEMU detects the exact checksummed request `ff8a010101fb0002018c` and injects start `ff4dc300cd01000201be`. A `0xcd01` payload of `0x02` is the stock stop request. |
| Firmware CAN TX `0x563` | Startup payloads `630100000000ffff` and `630200000000ffff` have been observed. Response ID, layout, and semantics remain unverified, so the default profile leaves them unanswered. |
| Other ECU-dependent functions | Window position, motor power, and cluster behavior need CAN signal evidence. No default signal encodings are supplied. |

## Processor description

Pinned Icicle revision is recorded in `Cargo.toml` and `Cargo.lock`.
`spec/` sources are PowerPC subset from Ghidra 12.1.4, under 
[Apache 2.0 license](spec/LICENSE-Ghidra). Project supplies
`micom_vle.slaspec` to select 32-bit e200 VLE and Book E instructions
used by MICOM firmware. In `ppc_vle.sinc`, widening unsigned constants before shifting
avoids Icicle constant-folding errors and the rotate-and-mask instructions
use inclusive PowerPC bit ranges.
