# MICOM emulator development

This component runs offline. Never connect to or control a vehicle or physical
head unit. Preserved firmware is external and read-only. Package firmware with
`package.py` and execute it only using the native `gen5w-micom` runner in
this directory. Device-model unit tests live in this crate.

Put derived artifacts under `analysis-output/<topic>-<YYYY-MM-DD>/`; use fresh
output directories. Do not commit firmware, memory dumps, decrypted binaries,
or Android disks. Record hashes, commands, versions, and observed limitations.
Keep application firmware untouched: simulate hardware registers, interrupts,
and driver boundaries; never force application state or replace its handlers.

For Android integration, use this repository's macOS or Linux supervisor with a
private VM and disposable overlay. The supervisors start MICOM before QEMU and
connect UART2/GPA22 directly; the retired external `emuctl` workflow is not part
of the current integration.

Run this crate's cargo tests
when execution or device behavior changes. Run the opt-in stock TCC803x
integration test for UART/GPIO or supervisor lifecycle changes.
