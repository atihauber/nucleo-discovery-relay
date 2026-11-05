# Phase 1 — VLAN Hook Validation (MAJOR MILESTONE)

> **Historical (paths moved 2026-10-15).** The user C module is now `firmware/user-modules/vlan_relay/` (in this repo, no `mp-user-modules` copy or symlink), and the single-netif relay Python (`combined_relay.py`, `arp_keepalive.py`, `sync_large_file.sh`, ...) is in `prototype-micropython/legacy-single-netif/`. See `prototype-micropython/build-instructions.md` for the current build and deploy steps.

**Date:** 2026-07-15
**Firmware:** custom build, MicroPython v1.28.0-dirty, patched per
`firmware-patch/` (lwipopts.h + vlan_relay.c/h via USER_C_MODULES)

## Result

Confirmed the full `LWIP_HOOK_VLAN_CHECK` / `LWIP_HOOK_VLAN_SET` chain
works end-to-end, on real hardware, against the actual home network:

```python
>>> import network
>>> lan = network.LAN()
>>> lan.active(True)
>>> lan.ifconfig('dhcp')
>>> print(lan.ifconfig())
('198.51.100.102', '255.255.255.0', '198.51.100.1', '198.18.0.12')
```

A real DHCP lease from **Kids VLAN (237)**, obtained over a trunk port
whose native/untagged VLAN is the dead-end `_unused` (999). This is
only possible if:

1. Outgoing frames were correctly tagged VLAN 237 by `vlan_relay_set`
   (currently hardcoded to always tag 237 -- see TODO in vlan_relay.c).
2. The switch correctly passed the tagged DHCP discover through the
   trunk to the real Kids VLAN's DHCP server.
3. The DHCP server's tagged VLAN-237 response was accepted by
   `vlan_relay_check` (which whitelists both VLAN 9 and 237) rather
   than being silently dropped as stock/unpatched lwIP would have done.

Compare against the Phase 1 baseline negative control (same trunk port,
**stock** unpatched firmware): `OSError: timeout waiting for DHCP to
get IP address`. Same port, same switch config, same board -- the only
variable changed was this firmware patch.

## What this proves

- The `LWIP_HOOK_VLAN_CHECK`/`LWIP_HOOK_VLAN_SET` mechanism, as
  documented in lwIP's own source, works correctly on this exact
  MicroPython version / STM32 HAL / board combination.
- The `USER_C_MODULES` approach for adding `vlan_relay.c` cleanly,
  without touching the port's core Makefile, works.
- The forward-declaration approach in `vlan_relay.h` (avoiding a
  circular-include problem with lwipopts.h's early bootstrap position)
  compiled without issue -- no header-ordering problems encountered in
  practice, despite this being flagged as an open risk beforehand.
- `VLAN_ID()` macro and the exact hook signatures pulled from lwIP
  source (via web research, not assumption) were correct as documented.

## What this does NOT yet prove

- No actual relay logic exists. `vlan_relay_set` is still a hardcoded
  stub that always tags outgoing frames VLAN 237 -- it doesn't yet
  decide "which VLAN should this packet go out on" based on where a
  corresponding inbound packet came from. That's the next real piece
  of work (relay_core logic).
- Only tested with DHCP/broadcast traffic incidentally proving the
  mechanism works. Not yet tested with the actual target protocols
  (Jellyfin discovery, port 7359) end-to-end through the relay.

## Build friction encountered (routine, not patch-related)

Two missing git submodules caused early build failures, unrelated to
the VLAN patch itself:
- `lib/mbedtls` (TLS/crypto support)
- `lib/micropython-lib` (frozen Python library modules)

Both resolved with `git submodule update --init <path>`. Worth just
running `git submodule update --init --recursive` up front next time
to avoid this one-at-a-time discovery pattern.
