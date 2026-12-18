# HVF fast mode: ARM32 → AArch64 block translator (design brief)

The implementation status below records the current macOS runtime and its
measurements. The remaining sections describe the original design.

## Current implementation

The macOS runtime executes linked AArch64 monitor regions and hot AArch32
ARM and Thumb regions in Hypervisor.framework. After the nonsecure AArch32
MMU handoff, it samples executed backward branches and indirect targets.
It can publish straight-line AArch32 regions with 12 or more translated guest
instructions. The hardware frontend covers integer instructions, including
Thumb-2 modified immediates and shifted operands, paired register transfers,
selected NEON arithmetic, and contiguous NEON loads and stores. It can link
local call and return paths within a region. A shared register frame transfers
AArch32 general-purpose registers and flags across the hardware boundary.

The hardware backend retains shadow roots per vCPU across slices and ASID
switches. Root keys include the guest translation context and QEMU TLB
generation. A root installs AArch64 mappings on demand after QEMU validates
the guest access. Writable mappings require ordinary RAM already marked dirty
by QEMU and an unchanged dirty generation. A writable slice that reaches an
untranslatable memory access commits the completed prefix and returns the
faulting instruction to TCG. QEMU also handles MMIO, exclusive operations,
guest system instructions, and the remaining instruction forms.

TCG extends eligible ARM and Thumb blocks through forward branches, shortens
indirect dispatch, and retains eligible global TTBR1 entries on process
switches. It also accelerates generic timer reads, SVC entry and grouped RAM
loads. The guest clock runs at its normal rate.

The rear-camera model caches the converted frame by source generation,
dimensions and format. A WDMA tick still transfers the frame into guest RAM
and delivers the configured interrupt. Planar and packed transfers map each
validated RAM span once and preserve guest row padding. This removes repeated
image conversion and per-row DMA setup from the device lock during boot.

In Fast Mode, an R5 load/compare/backward-branch loop can park when its load
targets the running TC32 counter and the device can calculate a virtual
deadline. It resumes at the load, so the firmware still reads the actual
counter. Interrupts and timer reprogramming can wake the R5 earlier. The
display model also serves eligible configuration reads and already-effective
writes from atomically published state, reducing MMIO serialization. Mailbox
status snapshots and main GPIO latch reads use the same lock-free MMIO path;
queue mutation and IRQ updates remain under the BQL. In the late-boot host
sample, this removed the four A53 cores' global-lock waits that had accounted
for roughly 45% of samples per core.

A single stage-2 alias now maps the board's contiguous 4 GiB DDR allocation
once per Hypervisor VM. Shadow leaves reference that alias directly instead of
calling `hv_vm_map` for every newly validated guest page. QEMU still validates
each guest translation and controls writability, dirty state and faults.

Eligible direct edges link natively between non-SIMD regions on the same guest
code page. A link checks the guest PC, ISA and FP state, the host source page,
and the mirror-root generation. The link entry preserves live registers and
flags; the final exit commits all GPRs and NZCV after a multi-region chain.
Single-region slices revalidate their instruction bytes as before, while a
chain validates the whole code page. Cross-page edges, SIMD regions, cold code,
and cache misses continue to use the ordinary QEMU path.

Before the downstream HVF backend, two untraced boots per mode of stock
NEEV V016.010 from reset on fresh overlays produced these medians.

| Milestone | Precision | Fast Mode |
|---|---:|---:|
| First lowmemorykiller message | 41.06 s | 36.98 s |
| First framebuffer lock | 77.22 s | 71.15 s |
| Android boot complete | 77.08 s | 71.03 s |
| QEMU CPU time at the final marker | 243.52 s | 221.47 s |

In an untraced NEEV pair with read-only RAM mirroring, Android boot
completion took 76.03 s in Precision and 72.15 s in Fast Mode from the
architectural handoff. Fast Mode completed 46,982 AArch32 HVF slices.
The signed bundle took 78.16 s in Precision and 72.81 s in Fast Mode
from the same handoff, with 20,260 completed AArch32 HVF slices.
The optimized TCG control using the bundled runtime signed without the
hypervisor entitlement took 73.08 s. The 0.27 s difference in these
single runs is too small to establish a hardware-only boot speedup.
The earlier dispatcher tried cold regions frequently and missed the 180 s
deadline. The benchmark records the architectural handoff and completed
AArch32 HVF slices without tracing.

The signed NEEV V016.010 build with the shared frame, writable mirrors and
NEON transfers produced these single-run handoff-to-completion measurements.
Each mode started from reset on a fresh overlay. The optimized TCG control
used the same binary signed without the hypervisor entitlement.

| Mode | Seconds to Android boot complete | AArch32 HVF slices |
|---|---:|---:|
| Precision | 79.132 | 0 |
| Optimized TCG | 72.384 | 0 |
| Fast Mode with HVF | 74.854 | 172,004 |

The additional hardware coverage did not demonstrate an end-to-end speedup
over optimized TCG. The signed build with writable-root recycling verified
against a 256-page guest reached stock boot completion in a separate run
in 73.658 s from handoff with 163,362 AArch32 HVF slices. The 2.5× target
remains open.

The differential guest exercises ARM and Thumb hardware loops, a straight-line
Thumb-2 region, mirrored RAM reads and writes, precise faults after stores,
shadow-root capacity, LPAE ASID changes, guest TLB invalidation, self-modifying
code, Thumb SVC, VFP and NEON. Stock CV_E V016.010 also
reached Android completion with 23,047 AArch32 HVF slices. On the latest NEEV
build, a stock Precision checkpoint resumed to Android completion with 140,935
AArch32 HVF slices. The resulting Fast Mode checkpoint restored in Precision
and produced an Android framebuffer.

### Stock boot after device-path optimization

The camera cache and R5 timer optimization came from sampling unmodified
NEEV boot. The camera conversion ran under QEMU's global device lock. The
R5 was executing a three-instruction timer wait while Android booted. An
experimental inline A32 jump-cache probe regressed stock boot to 81.10 s
from handoff and was removed.

Two fresh-overlay runs per mode on the Apple M3 Max yielded these medians
after caching camera conversions, mapping DMA planes, parking the R5 poll
loop and bypassing repeated VIOC control writes. The optimized TCG control
used the same runtime without the HVF entitlement.

| Mode | Handoff to Android boot complete | QEMU CPU time at final marker |
|---|---:|---:|
| Precision | 67.70 s | 227.59 s |
| Optimized TCG | 58.49 s | 141.04 s |
| Fast Mode with HVF | 61.44 s | 149.86 s |

Most of the CPU-time savings came from eliminating repeated camera
conversion and polling work. With the VIOC geometry registers added to the
fast path, the signed bundle reached Android completion in 58.914 s from
handoff with 143,520 AArch32 HVF slices. The paired Precision and optimized
TCG runs took 67.352 s and 60.532 s respectively. This last comparison used
one fresh overlay per mode. The 2.5× wall-clock target remains open.

### Direct DDR alias and same-page native links

The final development runtime used a four-way region cache, sparse register
loads, direct DDR aliases and same-page native links. A fresh-overlay stock
NEEV boot reached Android completion 58.978 s after handoff and used 144.47 s
of QEMU CPU time. The counter recorded 64,065 A32 region executions, including
linked regions. A separate run of the same implementation reached completion
in 58.279 s. These results are close to the previous 58.914 s Fast run and the
60.532 s optimized-TCG control; they do not establish a 2.5× speedup. The
signed bundle passes the differential guest and the stock-boot, AP-reset,
camera, R5-wakeup and GPIO tests.

Several alternatives were measured and removed: a 2× virtual clock, a larger
TCG jump cache, inline indirect dispatch, C-level region chaining, denser HVF
sampling, larger mirror-page retention, and straight-line thresholds of 8 and
24 instructions. None produced a material improvement over the direct-alias
result.

## Goal

Add an opt-in **fast mode** for Apple Silicon macOS: an AArch32→AArch64 block
translator that runs translated code inside Hypervisor.framework vCPUs,
invoked only after the stock boot chain has reached a defined starting point
(below). Precision mode (QEMU TCG, current default) remains unchanged and
remains the fallback everywhere, including for debugging, snapshots taken
under TCG semantics, and Linux hosts.

This is not a replacement for TCG. It is a performance path for the segment of
boot and UI work that tracing showed to be execution-bound.

## Why now (measured evidence)

All numbers from disposable-overlay boots of the stock image, headless,
production settings (`-smp 6 -m 4G -accel tcg,thread=multi`), compared with
on-device captures in `on-device captures`.

| Milestone (kernel-relative guest time) | Real device | TCG today |
|---|---|---|
| LK `booting linux` tick | 642 | 1748 (wall 2.3s) |
| `cam_i2c_probe0` | 0.99s | 1.54s |
| `get_lcd_type` (serdes) | 3.99s | 4.54s |
| first `lowmemorykiller` | 6.54s | 39.0s |
| `fb_lock` ioctl | 10.90s | ~70s |
| `sys.boot_completed=1` | 10.80s | ~80–84s |

Cold boot to guest t=90s costs ~92s wall and ~310 host CPU-seconds under TCG.
Two genuine device-model readiness stalls were found by MMIO tracing and have
been fixed since (camera TW9990 ACK model on I2C bus3; RDMA1 SDEOF with IEN
clear). What remains in the long silent window (guest ~10.3s
`random: nonblocking pool is initialized` → 39.0s lowmemorykiller) is, by
elimination and sampling, **real guest execution**: kernel ring buffer is
empty, no AP MMIO address is hot, APs sample ~75% kernel SVC / ~15% userspace,
host runs ~3.3 cores busy. That is the workload a JIT+HVF translator attacks.
SDHCI PIO (2.26M buffer-port reads during LK load) and CM4's early-camera
mailbox loop are known remaining exit/CPU taxes; neither gates AP guest time
directly.

Do not re-litigate these measurements. If your implementation contradicts
them, re-measure with the protocol in "Measurement" below before concluding
the design is wrong.

## Non-goals and invariants

- Precision mode (TCG) stays default and fully functional: snapshots
  (`-loadvm`), GDB, QMP, ADB, MICOM companion, Linux supervisors.
- Fast mode sacrifices, by design: R5F/BL1/secure-boot verification, EL3
  monitor semantics (SMC stubbed to the default profile's UID-mismatch
  replies; OP-TEE-enabled images unsupported), CM4 execution, exact CP15
  cache/TLB-maintenance side effects, exact timer frequencies if scaling is
  later enabled. Document every such stub in code.
- No code copied from Epicycle/Ptolemy (GPL-2.0-or-later). Study the design,
  write our own. New code lives in the QEMU tree (GPLv2, consistent with the
  bundled runtime); the Swift supervisor only gains an opt-in flag.

## Starting state: architectural hand-off, not a guest-time trigger

**Hand-off boundary (per AP core): the first exception return from EL3
(MON mode) into non-secure SVC, with the guest MMU enabled (SCTLR.M=1) and
SCR.NS=1.** Everything before it — reset, EL3/BL1, secure EL1, MMU-off
identity phase — runs on the interpreter/TCG. Everything after it is the
regime JIT+HVF handles: non-secure EL1/EL0 with guest MMU on. Fallback for
firmware that never enters EL3 (diagnostic direct-kernel boot): first
SCTLR.M=0→1 transition in SVC while SCR.NS=1 (or SCR never programmed).

Why this boundary and not a snapshot at a guest-time milestone:

- It is an **architectural event in the boot contract** (BL1→next-stage
  handoff), identical for any firmware on this SoC — stock Hyundai, Lada
  EnJoy, or an upstream kernel booted directly. A dmesg-line trigger
  (`random: nonblocking pool is initialized`, guest ≈10.3s in one Hyundai
  build) is specific to one kernel build and breaks the moment the software
  changes; the EL3-exit boundary does not.
- It is the latest point at which the guest is still in a regime the
  interpreter handles cheaply, and the earliest point at which the regime
  JIT+HVF is good at (NS EL1/EL0, MMU on) begins. The segment before it
  (R5/BL1/LK, SDHCI PIO load, kernel init) is only ~2× stretched under TCG
  and is not where the time is.
- Per-core: secondary cores enter NS SVC via the kernel's release path
  (spin table / PSCI) and cross the same boundary individually. R5F
  (ARMv7-R) and CM4 (ARMv7-M) are different profiles and stay on
  interpreter/TCG permanently — out of scope for this translator.

Two ways to reach the boundary, same definition:

1. **Product path (runtime hand-off):** interpreter/TCG executes from reset;
   on boundary detection for a core, that core's execution switches to
   JIT+HVF. No snapshot involved. Accel mode switching mid-run is our fork's
   problem to solve (upstream QEMU cannot switch accels live).
2. **Spike path (snapshot cache):** boot under TCG, detect the boundary in
   the harness (monitor guest CPSR/SCR/SCTLR via gdbstub or QMP `info
   registers` polling — or simply take the snapshot when LK prints its
   first line, which is at/after hand-off on this firmware), `snapshot-save`
   (existing QMP job, see `GuestControl.swift`), quit. Load with
   `-loadvm`, new accel. The snapshot is an iteration-speed cache keyed to
   the boundary event, **not** a guest-time milestone; regenerate it per
   firmware image. CPU/device state comes from VMState; the accel must sync
   translator state in/out so save/restore and GDB keep working (Epicycle's
   `jit_restore` pattern: reconstruct precise guest state from host PC on
   any exit).

Executed in fast mode: 4× Cortex-A53 in NS EL1/EL0. Devices: existing QEMU
models via exits (below). No device reimplementation.

If in-QEMU accel plumbing proves to be the long pole, a standalone spike
harness loading equivalent RAM+register state is acceptable for M1–M2
measurement, provided the state contract (above) is preserved so results
transfer.

## What to build (sketch, deliberately not a straitjacket)

### Pattern: interpreter first, translator second

Follow Epicycle's structure: a complete-enough **interpreter** is the
semantic reference and the fallback for anything the JIT declines. The JIT is
then differentially tested against the interpreter (and against Unicorn's
ARMv7 model) instruction-by-instruction and with randomized programs
(Epicycle's `lab.py` + `PT_CHECK` pattern). Do not start with the JIT.

### Frontend (arch-neutral — this is the portability seam)

- Decode ARM + Thumb-2; block formation that never crosses a guest 4KB page
  initially; direct block linking + jump cache for indirect branches.
- Per-block register cache policy is a backend decision (see below); the
  frontend owns block keys (PC, mode/privilege, CPSR-relevant state,
  translation regime), invalidation (guest writes to code pages, TLB
  maintenance, ART JIT code generation in-guest), and exit taxonomy.
- Exit reasons shared across backends: `mmio_read/write`, `cp15_access`,
  `svc`, `smc`, `timer_irq_due`, `wfi`, `tlb_maintenance`, `fallback_interp`,
  `guest_fault` (precise fault for guest page-table walks).

### Backend: AArch64-HVF

- One HVF vCPU per AP core, translated AArch64 code at EL1. Leave the vCPU
  with `brk #imm`, **not `hvc`** — Epicycle found HVF sometimes handles HVC
  itself on macOS without exiting (`epicycle/hvc_matrix.c` in their tree;
  reproduce before relying on either).
- **MMU mirroring is the core mechanism.** Guest kernel is LPAE
  (`CONFIG_ARM_LPAE=y`, 3-level tables, NS only in fast mode). Walk guest
  TTBR0/TTBR1 host-side and mirror into AArch64 stage-1 tables (separate
  roots per TTBR + ASID), stage-2 identity for RAM, guard/unmapped for MMIO
  so device accesses fault out (stage-2 data abort, decode via ISV or
  re-execute helper). DACR domains and TEX/CAB cacheability: decide
  explicitly; fast mode may simplify (e.g. treat TEX as normal-cache) if
  documented. Guest faults that are genuine must be delivered to the guest
  precisely (vector, FAR/DFAR, DFSR) — restore exact state from host PC.
- **CP15**: accesses exit (or inline-check + exit). SCTLR/TTBR/DACR/TLBIVM
  writes affect mirroring/invalidation; DC/ZVA etc. are no-ops (host memory
  is coherent; DMA devices write the same RAM). Generic-timer regs
  (CNTVCT/CNTFRQ/CNTPS_TVAL…) need a policy: read host counter scaled to
  guest 24MHz CNTFRQ, interrupts via block-boundary polling. Time scaling is
  a later, separately-gated feature — spike measures with scaling **off**.
- **SVC/syscalls**: exit to host; interpreter/TCG-experienced handlers in
  QEMU already model Linux/Android kernel entry — translated code must
  present identical register/PC state at that boundary.
- **SMP**: ARM barriers → A64 barriers (`dmb ish`, `isb`, …); LDREX/STREX →
  host exclusives with per-page reservation tracking invalidated by device
  DMA writes; one engine lock for translator+device exits (Epicycle SMP
  lesson: contention cost when exits are frequent — measure, don't assume).
- **VFP/NEON**: A32 D/Q regs ↔ A64 V regs (mind the D-register aliasing
  rules); FPSCR/FPCR mapping with lazy flush initially; denormals and
  enabled-exception cases fall back to interpreter.
- **WFI/SEV**: park the vCPU thread; wake on interrupt/SEV exit to host.
  (Existing `apply_arm_wfe_events.py` hook shows the guest's WFE patterns.)

### Future x86-64 backend (design for, don't build yet)

Keep the frontend/backend seam clean: no AArch64 encodings, register names,
or HVF assumptions above the emitter layer. Known deltas to accommodate:
13 usable GPRs (different register-cache policy), EFLAGS ≠ APSR (explicit
flag materialization), 16 XMM vs 32 V regs, in-process execution instead of
HVF (no stage-2; SIGSEGV/guard-page MMIO like Epicycle's Linux stand), TSO
memory model (barrier translation differs). FEX-Emu's IR is the reference
for how a shared frontend targets both.

## Measurement (protocol matters — traced runs lie)

- **Timing runs are untraced.** QEMU `-trace` to a file on this volume slows
  MMIO exits ~4× and inflates guest timestamps (virtual clock = host clock).
  Use traces only for counts/identification, never for timing claims.
- Segment metric: from hand-off boundary (or snapshot load, spike path),
  wall time to firmware-defined completion markers (for this firmware:
  `lowmemorykiller` line, `fb_lock`, `boot_completed` property; for other
  firmware: the equivalent init-complete / launcher-ready events — define
  per image in M0, do not hardcode Hyundai log strings into the harness
  logic), plus host user+sys CPU (rusage). Baseline (TCG, same start
  state): fill in during M0; prior full-boot numbers above are the reference
  (roughly: boundary→`boot_completed` ≈ 87s wall, ≈86 guest-seconds).
- Correctness gates before any perf claim: differential lab vs interpreter
  and Unicorn (random instruction streams incl. Thumb-2, NEON ops, CP15
  exits); dmesg milestone sequence identical to TCG run from same start
  state (modulo timing); follower tests in `tests/qemu/` still pass in
  precision mode.
- **Performance target:** ≥2.5× wall improvement on the boundary-to-completion
  segment vs TCG from the same start state, with clock scaling off. Time
  optimized TCG separately to quantify how much HVF contributes.

## Milestones

- **M0 — Harness & baselines.** Boundary detection (per-core EL3-exit →
  NS SVC + SCTLR.M) in the harness; snapshot-at-boundary creation/load
  script; timing harness; differential oracle setup (Unicorn ARMv7, QEMU
  TCG trace comparison). Exit: reproducible baseline table from the
  boundary for the Hyundai image, and the same harness demonstrated
  reaching the boundary on a second, different boot image (e.g. recovery
  or another vendor build) without code changes to the trigger.
- **M1 — Interpreter-in-accel.** New accel loads snapshot (or takes over at
  boundary), executes guest via interpreter fallback only, devices via
  existing models. Exit: reaches lowmemorykiller with dmesg identical to
  TCG. (Proves state sync, exits, snapshot compatibility.)
- **M2 — JIT core.** ARM integer/load-store/branch + Thumb-2 subset, block
  linking, MMU mirroring (kernel direct map + TTBR walks), CP15 exits.
  Exit: differential lab green; reaches lowmemorykiller without fallback
  except enumerated cases.
- **M3 — Completeness.** Full Thumb-2 subset needed by Android, VFP/NEON
  subset, SMP barriers/exclusives, TLB maintenance, self-modifying-code
  invalidation (ART JIT). Exit: reaches `boot_completed` from snapshot.
- **M4 — Performance pass & verdict.** Register-cache tuning, exit-rate
  reduction (timer reads, IAR polls), measurement report vs go/no-go.

## References

Primary technique:
- **Epicycle** (Ptolemy): <https://github.com/dadanobel/ptolemy/blob/main/epicycle/README.md>
  — block translator without IR, interpreter fallback, HVF execution with
  mirrored MMU tables, `brk` exits, jump cache, SMP engine lock, differential
  testing (`lab.py`, `PT_CHECK`). Read `hvf.c`/`jit.c` for mechanism, do not
  copy code (GPL-2.0-or-later; clean-room requirement).
- **QEMU TCG `target/arm`** (in-tree): semantic reference for ARMv7-A/Thumb-2,
  LPAE page walks (`target/arm/ptw.c`), CP15, timers. Also the performance
  baseline to beat.

Portability / alternative mechanisms:
- **FEX-Emu** (<https://github.com/FEX-Emu/FEX>): AArch64→x86-64 JIT with a
  shared IR — the model for our frontend/backend seam and its costs.
- **Box86/Box64**: userspace dynarec (in-process, SIGSEGV-based MMIO) — the
  x86/Linux backend shape.
- **Unicorn**: differential-testing oracle only (it is TCG-based; not a
  performance reference).
- Apple **Hypervisor.framework** docs (vCPU sysregs, exit reasons, stage-2
  faults, `MAP_JIT` W^X toggling cost — visible in our host profiles as
  `pthread_jit_write_protect_np`).

Guest/hardware truth:
- ARMv7-A Architecture Reference Manual (ARM/Thumb-2, VFPv3, NEON, LPAE,
  CP15, barriers) and ARM AArch64 ARM (host encodings, barriers, FPSR/FPCR).
- Stock kernel config: `on-device captures`
  (LPAE, VFPv3, NEON, `LOG_BUF_SHIFT=17`, SMP).
- On-device logs for milestone comparisons: same capture dir `dmesg.txt`,
  `lk_log.txt`.
- LK source (sensor/camera sequences, I2C timing):
  `AVNT5W_DaudioKK_kernellk`
  (note: may differ from the stock LK binary in the emulator — trust traces
  over source where they conflict).

In-repo integration points:
- Machine/device models: `runtime/qemu/hw/arm/gen5w-tcc803x.c`, `gen5w-*.c`;
  build sync via `scripts/runtime/build.py` (external QEMU tree).
- Existing exit-reduction hooks as behavior references:
  `apply_timer_polling.py`, `apply_arm_wfe_events.py`, `apply_emmc_bulk_reads.py`.
- Accel precedent in-tree: `docs/BIFROST-METAL.md` (host offload with CPU
  fallback), `scripts/runtime/kernel_function_trace.py` (gdbstub kernel
  introspection if attribution is needed).

## Risks and open questions

- **Q1 (CM4/R5 coexistence):** at the hand-off boundary LK has not yet run
  `startEarlyCamera()` (it loads the CM4 earlycam binary during LK). In the
  product path CM4/R5 simply keep running on interpreter/TCG alongside the
  JIT cores sharing device models — verify mailbox/IPI interactions in M1.
  In the spike snapshot path, decide explicitly: run CM4's interpreter
  thread in the harness, or stub its mailbox responses; a frozen CM4 that
  the kernel waits on will stall the spike in ways that look like JIT bugs.
- **Q2 (LPAE mirroring cost):** 3-level guest walks → 4-level host tables,
  ASID/TTBR switching at context switches (Android swaps TTBR0 per process).
  Cache of mirrored roots (Epicycle caches SR configurations similarly).
- **Q3 (ART JIT in guest):** guest writes executable code at runtime;
  translated-block invalidation must catch it (write-protect code pages via
  stage-2 + exit, or flush on relevant guest syscalls). Missed invalidation
  = silent corruption; differential tests must include SMC.
- **Q4 (exit rate):** Android startup is syscall/binder heavy; if exits
  dominate, gains cap at ~1.5× and go/no-go fails honestly.
- **Q5 (snapshot compatibility):** cpu VMState fields are TCG-shaped;
  translator state must reconstruct from guest regs on load in both
  directions (TCG→fast and fast→TCG save/restore). Test both.
