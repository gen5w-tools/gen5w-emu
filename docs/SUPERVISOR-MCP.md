# Shared VM supervisor, CLI and MCP

The desktop app, the `gen5w` command-line tool and the MCP server all talk
to one supervisor per host, which owns the shared VM library. Start a VM
from any client and control it from the others; closing a client leaves
its VMs running.

## Connect an MCP client

The macOS app bundles the CLI and MCP adapter at
`Contents/Helpers/gen5w`. Configure a local stdio MCP server with that
path as the command and `["mcp"]` as its arguments. For example, in a
client that accepts `mcpServers` JSON:

```json
{
  "mcpServers": {
    "gen5w": {
      "command": "/Applications/Gen5W Emulator.app/Contents/Helpers/gen5w",
      "args": ["mcp"]
    }
  }
}
```

For a standalone macOS development build, point `GEN5W_QEMU_DIR` at the
QEMU build directory. On Linux, use the installed `gen5w` binary and put
the QEMU tools and the optional MICOM companion on `PATH`.

Use the same library environment for all clients on a host:

- `GEN5W_SUPERVISOR_HOME` (macOS) selects an alternate VM library.
- `GEN5W_HOME` (Linux) selects a non-default library.
- `GEN5W_SUPERVISOR_DIR` overrides the private socket directory on either
  platform.

## Use the CLI

```sh
gen5w vm ls
gen5w vm create '{"name":"Stock Android","machineImage":"/path/to/immutable-emmc.qcow2","debugger":true,"startPaused":true}'
gen5w vm start "Stock Android"
gen5w vm inspect "Stock Android"
gen5w vm pause "Stock Android"
gen5w vm stop "Stock Android"
gen5w vm fork "Stock Android" '{"name":"Disposable Android"}'
gen5w vm rm "Disposable Android"
```

VMs are selected by ID or unique name. Commands against a running VM may
carry the expected run ID, so a client acting on a stale view cannot
accidentally control a newer boot of the same VM.

## MCP tools

The MCP adapter exposes eight tools, which call the same supervisor
operations as the desktop app and CLI:

| Tool | What it does |
| --- | --- |
| `vm_session` | List, inspect, create, start, attach to, stop, fork and delete VMs. |
| `vm_run_until` | Pause, resume, step, or wait for a PC, GPU boundary, UART/trace marker or paused state. A wait pauses on timeout and returns the evidence collected up to the stop. |
| `vm_inspect` | Capture CPU registers, disassembly, display and device state, or compare a bounded slice of stopped-VM memory against an image. |
| `vm_observe` | Discover or toggle QEMU trace groups, or correlate A32 function entries and returns for a pinned kernel build. |
| `vm_read` | Read AP, R5, MICOM, host or trace output by byte cursor; with no cursor it reads the tail. |
| `vm_console` | Send bytes to a UART, or run a guest shell command after the expected prompt and return a bounded transcript with its exit status. |
| `vm_checkpoint` | List, check, save and restore checkpoints. |
| `vm_peripheral` | Attach virtual USB storage, report the USB ADB endpoint, and send touch input. |

## Good to know

- The supervisor starts on demand and keeps running between clients.
  Disconnecting the app, CLI or MCP client does not stop its VMs.
- Forking takes a stopped VM, copies its overlay and OTP state, and
  shares the immutable base image with the original.
- Deleting a VM requires it to be stopped.
- A pause or stop from any client takes precedence over another client's
  pending `vm_run_until` wait, which then returns with the reason it
  stopped and whatever evidence it had collected.
- Direct local GDB remains available — from the macOS app, or with
  `gen5w inspect` on Linux. Disconnect it before arming an MCP debugger
  operation on the same VM.
