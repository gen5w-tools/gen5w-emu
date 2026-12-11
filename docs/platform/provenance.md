# Provenance classes — canonical taxonomy

Every emulated value, reply and initial state carries exactly one of these
labels, stated in its contract's `classification` fields and findings. Labels
are never mixed: a value is not "measured-ish". When a contract combines
sources, each item is labeled separately.

## Evidence classes

- **measured** — read directly from the physical unit or its captured output
  (register capture, dmesg line, LK log) and reproduced in the model byte for
  byte. Example: `SIP_CHIP_REV → a0=1` from the printed `system_rev = 1`.
- **measured-post-boot-derived** — computed from a post-boot capture, valid
  only as post-boot state. It never establishes reset or pre-kernel state.
  Example: CKC+0x2c bit22 from the secure CKC window.
- **measured-via-printed-decode** — the raw value is unrecovered, but a pinned
  driver decode plus the physical print uniquely determine the reply the guest
  observed. Example: `SIP_SVC_VERSION(0)` from the `v0.1.26-g91a5a33` banner
  and the `chip_info.c` field layout.
- **monitor-decoded** — semantics recovered by static disassembly of the
  pinned monitor image (SHA in `bl1.json`). Proves behavior (polarities,
  orderings, encodings), never register contents held at any moment.
- **OSS-derived** — behavior taken from the vendor open-source tree for the
  same or a sibling SoC generation. The generation gap is always named
  (e.g. TCC802x mirror vs TCC803x target); agreement and disagreement with
  monitor decodes are recorded explicitly.
- **profiled assumption** — no source covers the value; a deterministic
  emulator profile stands in (usually zero). Labeled as unmeasured and
  unreconstructed. Upgrade path, where one exists, is named (usually a
  queued capture).
- **observable-equivalent** — underlying state is unrecovered, but
  chosen value reproduces every guest-observable effect byte for byte.
  Example: non-magic `SIP_SVC_VERSION(1/2)` replies that zero the unused date
  fields and yield the reference print. Not a silicon claim.
- **diagnostic policy** — an owned-harness choice with no hardware counterpart
  (register preservation across SMC replies, transaction bounds, handoff
  fixtures). Labeled as policy, never as evidence.

## Synthesized identity — platform emulator, not a unit clone

This project emulates Gen5W platform: it must boot *a* car, never *that
guy's car*. Values in this class are known from captures and **deliberately
replaced**:

- **Platform identity** (kept from evidence): part models (`S0J59X`, 118 GiB,
  HS200), partition labels and layout families, peripheral revisions as
  documented differences, printed banner strings. Image creation offers
  measured non-secure 128 GB and secure 64 GB geometries plus derived 64/128 GB
  counterparts; layout-specific sizes stay fixed and capacity changes are split
  between `navi` and `navi2`.
- **Unit identity** (synthesized, never propagated): disk and partition unique
  GUIDs, eMMC CID serial/manufacturing date, `androidboot.serialno`, Wi-Fi/BT
  MAC addresses, vehicle identity fields, dm-verity material, any owner data
  in captures. GPT synthesis uses authentic labels, fresh random GUIDs and
  valid recomputed CRCs — names boot the system (`by-name` symlinks derive
  from GPT labels); GUIDs only need well-formedness.

All synthesized identity derives from a single documented seed so
emulator's identity is self-consistent wherever it surfaces. Identity-bearing
captures (live cmdline/getprop dumps, CID serial/date, ...) are **source-only**: kept to prove synthesis differs,
never fed into the model or advertised boot path. Standing
advertised `/chosen` bootargs carry no unit identifiers; any future change
that would advertise one must reclassify it here first.

Explicit `--lk-emmc-handoff` loader profile supplies
`androidboot.hardware=tcc803x` and `androidboot.mode=emmc` as **measured**
platform selectors from physical command-line capture. Mode selects
the supplied init action that creates `bdm`; no unit identity fields are
included. Profile selection and DT staging are **diagnostic policy**.

## Contract-authoring rule

New contracts state each value's class at introduction, name the upgrade path
for every `profiled assumption`, and record disagreements between sources
rather than smoothing them. A capture arriving later upgrades the label; it
does not retroactively change what the old label claimed.
