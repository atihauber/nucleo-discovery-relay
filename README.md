# Nucleo Discovery Relay

A cross-VLAN discovery-protocol relay running on a STM32 NUCLEO-F429ZI,
built to let broadcast/multicast discovery protocols (Jellyfin discovery
and SSDP) cross an otherwise-isolated VLAN boundary without opening
general routing between the two networks.

## Why this exists

Home network is segmented into VLANs (Trusted, Kids, IoT, etc.) with
inter-VLAN traffic denied by default. Discovery protocols like SSDP and
Jellyfin's UDP broadcast discovery rely on broadcast/multicast, which
routers don't forward across subnets by design — so devices on one VLAN
can't discover services (e.g. Jellyfin) running on another, even though
normal routed TCP traffic between them is otherwise permitted by ACL.

This device sits on a single RJ45 port configured as an 802.1Q trunk,
carrying both VLANs tagged. It inspects only the specific discovery
protocols it's scoped to handle, and re-transmits matching packets onto
the other VLAN — nothing else crosses. It is deliberately not a general
bridge or router.

## How it works

In this network the media servers (Jellyfin and a DLNA media server) run on a NAS in the Trusted VLAN, and the TV, the Kodi box and the kids' phones are in Kids_Media. A client has to find the server before it can play anything, and its search never leaves its own VLAN. The relay carries just those searches and their replies across:

![How the relay lets media clients find the NAS](docs/how-it-works.svg)

1. A client on Kids_Media sends a discovery search: an SSDP `M-SEARCH` to 239.255.255.250:1900, or a Jellyfin broadcast to UDP 7359.
2. The relay sends the same search on Trusted, from its own address there. It keeps the NAS's replies in a cache, refreshed in the background, so most searches are answered from memory within a few milliseconds.
3. The NAS answers the relay.
4. The relay passes on only the replies the site file allows (for example the media server, not the NAS's own DSM entries), back to the client that asked.
5. The client now knows the server's address and connects to it directly. Playback is ordinary routed unicast that the router's ACL allows; the relay plays no part in it.

Routes go one way: Kids_Media may discover devices on Trusted, not the reverse. The addresses are examples from the documentation ranges (RFC 5737).

The diagram's source is `docs/how-it-works.puml`. GitHub doesn't render PlantUML, so the SVG next to it is committed: render it again after changing the source (`plantuml -tsvg docs/how-it-works.puml`).

## Scope

- **Jellyfin discovery** (UDP broadcast, port 7359) — implemented
- **SSDP** (multicast 239.255.255.250:1900) — implemented

## Structure

- `prototype-micropython/` — Phase 1: rapid prototyping on stock/patched
  MicroPython, used to validate protocol behavior and VLAN-hook design
  before committing to a full C rewrite.
- `firmware/` — Phase 2: the production firmware, pure C on STM32 HAL /
  LwIP, no MicroPython runtime. This is the actual deliverable.
- `docs/` — protocol notes and design rationale.
- `hardware/` — physical setup, trunk port config, power notes.

## Development environment

Developed natively on Linux Mint — no containerized/browser IDE. Needed
tools: `stlink-tools` (flashing via ST-Link), `mpremote` (MicroPython
REPL/file access, Phase 1), and PlatformIO via VS Code (Phase 2, C
firmware). See `prototype-micropython/PHASE1-BASELINE.md` for the exact
setup steps and gotchas encountered getting this running.

**Local pre-push hook** -- `.githooks/pre-push` runs the host-side Python tests
(`prototype-micropython/tests/`), compiles the board-side files with the fork's
`mpy-cross`, and, only when the push touches `firmware/`, builds the firmware
with zero warnings, before `git push` leaves your machine. It aborts the push
if anything fails. Not active by default -- enable it once per clone:
```bash
git config core.hooksPath .githooks
```
Override in a pinch with `git push --no-verify`, or skip just the build with
`SKIP_FIRMWARE_BUILD=1 git push`. A missing tool (`arm-none-eabi-gcc`, the built
`mpy-cross`, MicroPython's nested submodules) skips that step with a hint instead
of blocking. The hardware tests (`prototype-micropython/tests/hardware/`) need the
board and stay manual.

## Status

Multi-netif firmware built and validated on hardware (2026-10-15): one lwIP
netif per VLAN, each with its own MAC and DHCP client (with address conflict
detection), receive dispatch by VLAN ID in the Ethernet interrupt, and a
Python relay (`prototype-micropython/relay.py`) that forwards every reply to
Jellyfin and SSDP searches. Confirmed with the real TV on Kids_Media. Open:
the address-conflict test and arming the watchdog for unattended running. Details
and results: `docs/multi-netif-architecture.md`. How to build, flash and
deploy: `prototype-micropython/build-instructions.md`.

Your own network's settings (VLANs, MACs, routes, which devices may be seen,
the MQTT broker) go in a site file kept outside the repo, in the format of
`prototype-micropython/site.example.json`; `deploy.sh --site FILE` checks it
and puts it on the board. The addresses in this repo are examples from the
documentation ranges (RFC 5737).

Earlier: Phase 1 (MicroPython prototype) baseline, VLAN hooks and the
single-netif relay, kept in `prototype-micropython/legacy-single-netif/`.

## Related

Part of a larger home network project. The diagram under "How it works"
shows the part of that network this device connects.
