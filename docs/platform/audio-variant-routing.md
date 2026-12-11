# Audio routing and variant selection

How stock Gen5W head unit decides which vehicle it is in, which audio
path to use (built-in amp vs. external Bose amp), and what the emulator
models. Opt-in PCM model is described below.

## Audio path in one paragraph

Android plays through one ALSA card (`TCC8031 EVM Card`) with four dummy-codec
links: `I2S_0`, `SPDIF_0_TX` (playback), `I2S_3`, `SPDIF_1_RX` (capture).
Telechips ADMA engines feed I2S/SPDIF through a channel mux
(`audio_chmux@16051000`, DT `dai=1,99,99,4... spdif=99,3,2...`). Stock R7 and R10 `sound@0` nodes bind playback `SPDIF_0_TX` to
hardware SPDIF2/ADMA2 and capture `SPDIF_1_RX` to SPDIF1/ADMA1. Only
streaming DAI in the reference capture is `I2S-3` at 44.1 kHz stereo
(~9 s and ~12 s, boot cue). Off-SoC, an NXP Dirana audio DSP
(`SAF775x` family: tuners + HiFi DSP + I2S/TDM/SPDIF/I2C/SPI) mixes SoC PCM
with its own radio and drives either the on-board amp or, on Bose trims, an
external amp. Board carries a 2 MiB Dirana SPI flash next to the 32 KiB
MICOM NVM. No `tas/tda/bose/a2b` driver exists in AP kernel; amp control
is outside ASoC.

## There are four strap systems, not one

| Strap | Where | What it does | Mechanism |
|---|---|---|---|
| TCC ADC, 4 channels | TCC803x `0x1b700000` | Board revision: HW / main / BT / LCD millivolts | Lookup table |
| TCC GPIO | `GPB24` (OEM), `GPB13` (MON), `GPB11` (boot_ok strobe) | Picks which LCD table to use; strobes MICOM | Table selector + handshake |
| MICOM switch word | MPC5607B SPI unit 0, bits 1–24 | Ignition, switches, front-panel keys | Raw bits |
| MICOM ADC | MPC5607B `0xffe00100`, one 10-bit value | Vehicle identity into the BSP reply | Lookup into reply bytes |

TCC GPIO does not select the amp. It selects the display path and performs
the MICOM request.

## Two ADCs

- **TCC ADC** → `daudio_adc_hw/main/bt/lcd` on the command line
  (e.g. `1311/1312/164/1240`). Resistor dividers into the SoC ADC.
  Full decode is OSS-derived, see below.
- **MICOM ADC** → emulator's `--adc-sample` (0–1023). Single MPC5607B
  value folded into the 8-byte BSP reply. Only `512` and `950` are validated
  (`512 → 62 73 70 bd 06 48 00 92`, `950` clears modem bit). The rest of
  the range is **unknown**.

## 20 bytes vs 424 bytes

Not a mistake. Different EEPROM regions with different accessors:

- `0x0000–0x0013`, 20 B: packed SoC-visible variant header. Read by
  `FUN_000a761c`, written by SoC case `0x17`, read back by `0x19`.
  Landmarks: bytes 0–1 variant (`CC 01` on the dumped unit,
  `BD 01/BD 06` default in `runtime/micom/src/nvm.rs`), bytes `0x0A–0x0D`
  ASCII `enNZ`. Mismatch against the firmware build triggers default init
  and clears the radio table.
- `0x0100–0x02A7` + `0x0300–0x04A7`, 424 B each (`0x1A8`): A/B mirrored field
  store, 193 fields, dispatcher `FUN_000a51d2`, commit markers
  `0000 → 0102` at `0x01A2/0x03A2`. Fallback B→A on torn writes.
- Also: third 424 B window at `0x0500`, 7-B defaults at `0x0750`
  (`22 2E 23 01 03 05 05`), serial `0x0760`, part `0x07B0`
  (`96560CV080`), validity `0x07C5` (`12 34` + mode 0/1), 100×28 B radio
  table `0x0800`, 101 B SoC blob `0x12F0`, 3456×8 B event log `0x1400`.

## What the bytes set

Header: model/display/audio/feature init selection (consumer
`FUN_000049dc`). Bit-level decode is **unknown** beyond the landmarks above.

Mirror (verified fields from `nvm-map.csv`; rest are zero or explicitly unnamed):

- `0xA0` validity `012D`, `0xA2` commit `0102`, `0xA4` log pointer
- `0xA6/0xA7` audio source, `0xA8` FM `222E` (87.50), `0xAA` AM `0212` (530)
- `0xAE` volume 37, `0xAF–0xB3` tones 10, brightness, presets, rheostat
- `0x13A = 02`, `0x142 = 0x41` (65), `0x144 = 200`, `0x147` DSP-tuning flag

Mutation result (**measured**): zeroing `0x01D4–0x02A7` moves Android
`0x8101` bytes `57–59/65–66/69/91/105–106/114/136–137/147` and `0x9c[13]`;
zeroing the header only moves `hello[61] 01→00`. Serial, part, market,
radio table, and event log do not move these replies in this window.

## LK builds the command line like this

`AVNT5W_DaudioKK_kernellk/target/tcc897x-lcn/init.c:588–706`,
`platform/tcc_shared/daudio_ver.c`, `target/.../mobis/mobis_getdata_micom.c`,
`app/aboot/aboot.c:353–354`.

| Command-line token | LK function | Source |
|---|---|---|
| `daudio_hw_ver` | `target_cmdline_daudio_board_version` | `bt<<24\|lcd<<16\|main<<8\|hw` from `get_daudio_*_ver()`; `460551` in all captures |
| `daudio_adc_hw/main/bt/lcd` | `target_cmdline_daudio_board_adc` | `get_daudio_*_adc()` millivolts |
| `daudio_info_id/mode` | `target_cmdline_daudio_em_setting_info` | `read_em_setting()` EEPROM; `0/0`, `mode` forced to 0 if `>1` |
| `vehicle_info` | `target_cmdline_mobis_vehicle_code` | BSP `buff[3]`, or `0xff` when `get_vehicle_country_info()==NULL` |
| `country_info` | `target_cmdline_mobis_country_code` | BSP `buff[4]`, or `0xff` |
| splash image | `target_display.c:135–159` | `modem/type/local/vehicle_code` → `bootlogo_info[]` → `hyundai/kia/genesis/newkia[_eco][_1280x720]` |
| `cabin_camera_type` | `sensor_if_open` | `0` = no cabin camera on this unit |

ADC tables (**OSS-derived**, `daudio_ver.c:30–123`): HW/main/BT each 9×200 mV
bins over 0–1800 mV (`ADCCONV(X)=(X+1)*1800/4095`); LCD four 11-entry tables
picked by `oem=GPB24, mon=GPB13` (`lcd_version_match`). Example:
`1240 mV + OE/DE → DAUDIOKK_LCD_OD_12_30_1920_720...`.

BSP parse (**OSS-derived**, `mobis_getdata_micom.c:122–186`):

```c
vehicle_code = buff[3]; country_code = buff[4];
oem_type  = (buff[5] & 0x80) >> 7;
has_modem = (buff[5] & 0x40) >> 6;
engine    = (buff[5] & 0x38) >> 3;  // 0 COMBUSTION, 1 EV, 2 HEV, 3 PHEV, 4 FCEV, 5 OTHER
```

Country table is complete (`mobis_getdata_micom.h:55–79`):
`0 KOR, 1 USA, 2 CHN, 3 GEN, 4 MIE, 5 EUR, 6 CAN, 7 RUS, 8 TUR, 9 AUS,
10 GUM, ...`. `0x06 = CAN` matches both real captures. Observed examples:
`0xbd/0x06` (observed on NEEV Ioniq 5 capture, `oem=0 modem=1 engine=1`), `0xe8/0x06`
(observed on Ioniq 6 doc sample), `0xff/0xff` (engineering / no-MICOM fallback, seen in
`optee-console-probe` logs — not a country). Old vehicle-name list
(`SK3/LX2/...KA4/NX4`) is `#if 0`'d out (`mobis_getdata_micom.h:49–52`);
LK passes the raw byte through as `VEHICLE_MAX`. Full vehicle catalogue
lives outside this OSS drop (`bootlogoinfo.dat` / `splash/bootlogoinfo.h`
is included but not vendored; table ends with `0xFF`). Make mapping in
LK is only `0 Hyundai, 1 Kia, 2 Genesis, 3 New Kia`
(`target_display.c:157`).

## Android side: what selects the amp path

`getprop` shows selectors but not their authors:

- `persist.sys.amptype`: `[2]` (observed on NEEV capture) vs `[1]` (observed on Ioniq 6 sample). **Unknown** enum:
  absent from both OSS drops (`vendormobis` is a stub), so it is set by
  closed Android (`micomd` / audio service) after reading `0x8101/0x9c` +
  `vehicle_info` + `onebin`. Two samples do not establish
  `1=Bose` / `2=internal`. File that would settle it —
  `/system/onebin/{neev_ca,ceev_ca}/mixer_paths* + audio_policy*` — is not
  in OSS drop.
- `persist.sys.spdif_setting`: `[0]` on both units. **Correction:** this is
  a display/HDMI control, not the amp selector
  (`.../drivers/char/tcc_dispman.c:849–872`,
  `MGEM_PERSIST_SPDIF_SETTING`; `hdmi_audio_out.sh` writes it). Leave it out
  of the amp model.
- `ro.mobis.onebindir`: `neev_ca` vs `ceev_ca` → `/system/onebin/...`
  (HAL config directory). `ro.product.vehicleinfo`: `NE1AE.S5BM` vs
  `CE1AE.S5BM`. `sys.product.partnumber`: `96560GI540` (observed on NEEV capture).

`0x8101` / `0x9c` wording correction: NVM `0x13A` ("sound/profile") and
`0x142` ("feature level 65") are decompiler-inferred NVM labels, not decoded
hello semantics. Keep the byte map; do not implement from the English
glosses.

## Emulator audio settings

In macOS profile editor, open **Audio** to select built-in or external
amp path, inputs that reach it, and guest sample rate. **Board ADC
Straps** accepts raw 12-bit samples for LK. **MICOM** accepts raw BSP vehicle
and country bytes in identity-only mode, or 10-bit MICOM ADC sample with
real MICOM firmware. Firmware also uses its own NVM and vehicle events.

Linux uses `audio_path` (`off`, `internal`, `external`), `audio_inputs`
(`both`, `i2s`, `spdif`), `audio_rate` (44100 Hz by default), and
`audio_backend` (`pa` or `none`). Board and MICOM overrides are illustrated
in [VM YAML example](../../supervisor/linux/vm.example.yaml).

Microphone capture is independent of amplifier path. In macOS Audio
settings, choose the system default or a named CoreAudio input. On Linux,
`microphone_source: ""` selects the default PulseAudio-compatible source.
A nonempty value selects a named source. For direct QEMU runs, use
`-M gen5w-tcc803x-v1,microphone-audiodev=mic -audiodev pa,id=mic,server=unix:$XDG_RUNTIME_DIR/pulse/native`
on Linux, or `-audiodev coreaudio,id=mic` on macOS. Respective source
options are `in.name` (PulseAudio source name) and `in-device` (CoreAudio UID).

Amp path is an explicit profile value. Set it alongside the board and
MICOM identity that stock guest should see. Available captures do
not support an automatic lookup from those inputs or an Android
`persist.sys.amptype` override. Both amp paths render as a stereo PCM sink
with the same stock-board CHMUX wiring. Input filter can isolate either
bus at the sink without changing clocking or DMA in the guest.

For direct QEMU runs, append machine options to normal command line.
For example, to capture external path with both inputs:

```sh
-M gen5w-tcc803x-v1,audio-path=external,audio-audiodev=pcm \
-audiodev wav,id=pcm,path=guest.wav
```

`audio-inputs=1/2/3` selects I2S/SPDIF/both. Set `audio-rate=48000` for a
guest stream that uses 48 kHz. Omitting `audio-audiodev` keeps the guest DMA
model active with no host output. `audio-path=off` is the compatibility
default and retains previous audio device layout. Direct identity
options are `board-adc-main`, `board-adc-hw`, `board-adc-lcd`,
`board-adc-bt` and diagnostic MICOM peer's `vehicle-code` and
`country-code` global properties.

## Implementation and remaining gaps

R7/R10 `sound/soc/tcc_tcc803x/{tcc_audio_hw.h,tcc_adma.h,tcc_adma_pcm.c}`
driver code and Mobis DTS provide the register and IRQ layout. Model exposes all seven ADMA banks and stock-enabled I2S and SPDIF
ports. It advances PCM ring pointers, honors I2S FIFO-clear holds, and raises
period interrupts on ADMA SPIs. I2S1/2/4/5/6 and other disabled SPDIF windows remain unmapped.
Playback takes primary PCM lane and sums the connected inputs to stereo.
As one validated example, CEEV V016.010 system image's `audio_policy.conf` exposes built-in
microphone as S16 mono or stereo. Its primary HAL uses card 0, PCM 2 with a
44.1 kHz stereo config on normal on-board input path. Mobis
`tcc8031-android-avn.dtsi` binds PCM 2 to I2S3 and ADMA3 at `0x16200000`
with mux port 4. A captured NEEV boot log confirms the I2S3 link at probe
time (example; other images use the same path). An ALSA test on one unmodified NEEV V016.010 kernel recorded a host
loopback signal from `/dev/snd/pcmC0D2c` in both S16 stereo and mono.

Emulator opens host input when guest enables I2S3 RX and ADMA3
with port 4 selected and FIFO clear released. It fills the guest DMA ring
from host PCM, or with silence when source is disabled or short of
samples. Other capture links receive silence. Virtual sample
rate is a profile value. Audio DCO, FIFO timing, additional TDM lanes,
IEC 61937 passthrough, Dirana firmware/DSP processing, and vehicle amp
control still need models or traces. AP I2C bus has no amp responder.

That unmodified NEEV V016.010 kernel enumerated stock ALSA card with audio
enabled (example). Android's `tinyplay` produced expected 44.1 kHz stereo samples
in a host WAV through I2S3 and SPDIF2. Synthetic MMIO test also exercises
disconnected mux and per-profile input filter.

Useful evidence for amp emulation includes Android mixer and policy files
for each onebin, a capture of MICOM↔Dirana↔amp traffic when enabling and
changing volume, and matching `0x8101/0x9c` replies from both amp trims.
