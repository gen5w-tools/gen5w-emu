# Changelog

## v0.2.0 (2026-12-17)

- **Fast Mode on Apple Silicon:** hot 32-bit guest code runs natively through Hypervisor.framework, with automatic fallback to emulation for anything the hardware frontend can't execute — Android boots considerably faster, and the R5 timer loop can now park instead of busy-spinning. See the [Fast Mode notes](docs/HVF-FAST-MODE.md).
- **Rear camera support:** the TW9990 rear camera and its VIOC capture path are now emulated, with fast-path frame handling during boot.
- **MCP server:** Gen5W Emulator can now be driven by MCP-capable AI tools. The bundled `gen5w mcp` server exposes VM lifecycle, breakpoints and run conditions, CPU/memory/display inspection, tracing, UART and log reading, guest console commands, checkpoints, and USB/touch peripherals, so an assistant can boot, observe and debug a guest directly. See the [supervisor and MCP guide](docs/SUPERVISOR-MCP.md) for setup.
- **One shared supervisor:** the desktop app, CLI and MCP server now operate on the same VMs, and saved states can be deleted without restoring them first.

### Fixes

- Fixed several Mali faults and disabled-region RDMA handling
- Corrected R5 mailbox routing
- PMU and watchdog cold resets with reset-cause reporting
- Empty firmware filesystems sized to their full GPT partitions
- USB passthrough gained a privileged helper for capturing devices that macOS has already claimed (developer-signed supervisor only)
- Linux packages are built from the same tree as the desktop app and now include the Gen5WRemote components.

## v0.1.0 (2026-12-11)

- Initial public release.
