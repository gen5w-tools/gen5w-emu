# TrustZone and TZC-400 contract

## Scope

Full `r5-rom` machine has separate A53 secure and non-secure physical
address spaces. Both contain ordinary system map, with independent reset
vector aliases. Secure and non-secure transactions retain their ARM security
attributes through TZC-400 filter. GICv2 security extensions and native
AArch64 EL3 monitor remain enabled.

Secure-only programming banks are:

| Controller | Base | Current filtering role |
|---|---:|---|
| DMC TZC-400 | `0xe8330000` | A53 low-DRAM filter |
| IMC TZC-400 | `0xe8340000` | Programming interface only |
| PERI TZC-400 | `0xe8350000` | Programming interface only |

Each bank implements ARM CoreLink TZC-400 r0p1 one-filter, 32-bit-address,
nine-region programming interface, including component/peripheral IDs read
by OP-TEE. Non-secure programming accesses fail.

## A53 DRAM enforcement

DMC filter covers `0x20000000..0xbfffffff` in both A53 views. It implements:

- Region 0 as the default region and regions 1–8 with 4 KiB-aligned inclusive
  base/top addresses
- Independent secure read/write permissions and non-secure read/write NSAID
  masks
- Synchronous gatekeeper request/status
- `ACTION` values 0–3
- First-failure address, direction, security and privilege capture, `FAIL_ID`,
  interrupt status, overrun and clear behavior
- Zero read data and discarded writes on denial. `DECERR` is returned only when
  selected by `ACTION.bit0`; otherwise denial completes with `OKAY`
- `TZCINT` assertion when both failure status and `ACTION.bit1` are present

A53 NSAID value is architectural default zero. Actual
TCC803x master-ID assignment has not been established; no different value is
invented. Overlapping enabled regions stop the machine because their bus result
is architecturally undefined. DMC resets with an open gate and permissive region
zero. This is an explicit integration inference required by two observations:
early loader accesses DRAM before programming TZC, and captured OP-TEE
never opens the gate. It is not a measured reset-value claim. A later closed
gate stops the machine: hardware would leave the transaction outstanding, while
QEMU has no retryable stalled MMIO result. It is not silently converted into a
successful access or an ordinary guest bus error.

A conservative I/O filter is overlaid with direct-RAM aliases for intervals
whose current policy permits both reads and writes. On every gate, address,
enable or permission write, the model recomputes intervals independently for
secure and non-secure A53 views. Addresses, sizes and policies come from
live registers, not a preconfigured OP-TEE layout. Restricted, overlapping and
closed-gate intervals remain on the authoritative callback. Reset and VM-state
load rebuild the same derived map. Thus permitted Android/OP-TEE RAM retains
QEMU's direct-RAM path without weakening enforcement.

`test_r5_tzc.py` executes owned A64 secure and A32 non-secure instructions to
verify permitted secure and adjacent ordinary RAM access, denied non-secure
reads/writes, both response types, first-failure/overrun state, all three
component-ID banks and debug stop. It also moves regions, applies different
policies in each view, checks direct-alias coalescing and verifies closed-gate
and all-access transitions.

## Debug stop setting

Machine option `pause-tzc-violation=on` and desktop **Pause on TZC
interrupt violations** setting stop after a denied access asserts TZCINT and
after its failure state is published. A `DECERR`-only action does not stop and
reaches REE as its normal external abort. Option is a debugger aid; it
does not emulate a reset or decide how secure firmware handles the interrupt.
CLI equivalent is `r5_bringup.py --pause-tzc-violation`.

## Actual OP-TEE payload selection

Captured descriptor has BL32 disabled. This is why both physical capture
and unchanged emulator report OP-TEE UID mismatch even though secure
partition contains an OP-TEE image. Default preserves that behavior.

**Enable OP-TEE** (Linux `--enable-optee`) selects stock BL32 load and
handoff. Builder validates main descriptor's zero-key seal, sets bit 16
in the descriptor flags and updates the seal before any TCSB provisioning.
A stock descriptor that already enables BL32 keeps its flags. TCSB provisioning
wraps resulting descriptor using selected AP keys.

OP-TEE selects 31-partition GPT, including `sest` and `sest_backup`. Builder requires a raw 64 MiB `sest_backup.img` with factory TA
certificates, installs it unchanged and creates an empty `sest`. Stock firmware
restores the backup when it finds empty partition. Later writes persist in
the VM overlay.

## Deliberately unclaimed

- IMC/PERI data-path filtering, high-DRAM filtering, and R5/CM4/peripheral DMA
  security attribution are not established by current model. Captured
  OP-TEE calls generic `tzc_init()` only for DMC, not for IMC or PERI.
- OP-TEE configures DMC region 1 as `0x0e000000..0x0fdfffff`, secure read/write,
  NSAID zero. OP-TEE/DT reservation is the same 32 MiB at
  `0x2e000000..0x2fdfffff`. Filter evaluates DMC-local addresses as CPU
  physical address minus `0x20000000`. This is an explicit board-map inference,
  not a rewrite of guest's region registers or a measured manual citation.
- Captured OP-TEE does not write `ACTION` or `GATE_KEEPER` and supplies no
  DMC interrupt ID. TZCINT GIC routing and exact TCC803x reset-versus-report
  policy must come from board evidence; a reset is not synthesized from an SMC
  or `DECERR`.
- Wrapper/PPU security policy, DMC scrambling/security side effects and complete
  peripheral firewalls remain separate hardware blocks.
- OTP capture/HSM semantics, secure provisioning and authenticated RPMB are not
  supplied by TZC filtering.
- OP-TEE initialization or service availability is not claimed until an actual
  run verifies entry and replies. Descriptor enablement alone is not such a
  claim. `r5_bringup.py --stop-at-optee` verifies entry bytes and handoff;
  `--verify-optee-smc` uses an owned debugger stub at LK entry to check actual
  UID and revision replies. Entry and identity checks pass: captured OP-TEE
  returns standard UID and revision `3.12 (88c73087)`.
  These debugger receipts do not prove complete TA, shared-memory, RPMB or
  secure-storage support.

Primary behavior reference: Arm CoreLink TZC-400 r0p1, DDI0504C.
