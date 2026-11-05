# Phase 1 — Baseline Validation

> **Historical (paths moved 2026-10-15).** The user C module is now `firmware/user-modules/vlan_relay/` (in this repo, no `mp-user-modules` copy or symlink), and the single-netif relay Python (`combined_relay.py`, `arp_keepalive.py`, `sync_large_file.sh`, ...) is in `prototype-micropython/legacy-single-netif/`. See `prototype-micropython/build-instructions.md` for the current build and deploy steps.

Confirms stock, unmodified MicroPython works end-to-end on this board
before any VLAN-hook patching begins.

**Date:** 2026-07-15
**Firmware:** MicroPython v1.28.0 (2026-04-06), official NUCLEO_F429ZI build
**Flash method:** `st-flash` via ST-Link (stlink-tools), not DFU/drag-and-drop

## Confirmed working

- [x] `st-flash erase` + `st-flash --format ihex write` — clean flash, verified
- [x] `mpremote connect /dev/ttyACM0` — REPL access
      (note: board needed a physical hard reset after first flash before
      the REPL responded to input — soft reset via Ctrl-D was not
      sufficient, needed the board's own RESET button)
- [x] `network.LAN` class present in stock build — no custom firmware
      needed just for basic Ethernet
- [x] `lan.active(True)` — PHY link up (after confirming an Ethernet
      cable was actually connected — first attempt without a cable
      raised `OSError: [Errno 110] ETIMEDOUT`)
- [x] `lan.ifconfig('dhcp')` — real DHCP lease obtained from the network
      (tested on a normal, non-trunked access port)
- [x] `socket.socket(...).sendto(...)` — UDP send succeeds at the socket
      layer

## Not yet tested

- [ ] Receiving UDP (only send confirmed so far)
- [ ] Whether stock lwIP (no `ETHARP_SUPPORT_VLAN`) drops tagged frames
      silently or errors visibly — next milestone to test, before
      writing any hook code

## Trunk port negative-control test (2026-07-15)

Switch port configured as 802.1Q trunk: Trusted(9) + Kids(237) tagged,
native/untagged network pointed at a dedicated dead-end VLAN (`_unused`,
VLAN 999, no gateway, no DHCP — pure L2, unreachable from anywhere).

Result on **stock, unpatched** MicroPython:
```
>>> lan.ifconfig('dhcp')
OSError: timeout waiting for DHCP to get IP address
```

This is the expected/correct result — confirms:
- Switch-side trunk config is correct (no untagged leak into Trusted or
  Kids; the board genuinely lands on the dead-end native VLAN when
  sending untagged frames, and gets nothing, as designed).
- Stock lwIP cannot parse 802.1Q tags at all (no `ETHARP_SUPPORT_VLAN`),
  so it has no path to a real VLAN through this trunk port as-is.

**Open question, not yet answered:** does this failure mean tagged
frames are being silently dropped *after* reaching the MCU (i.e. lwIP
receives them but can't parse the tag and discards), or dropped earlier
at the HAL/DMA receive stage before ever reaching lwIP's
`ethernet_input()`? This distinction matters for the hook patch — if
frames never even reach lwIP, the hook alone won't be sufficient and
the HAL Ethernet driver itself may need attention too. Next step: get
lower-level visibility (e.g. raw driver/DMA-level frame counters, or a
promiscuous capture on the switch side to confirm frames are actually
being transmitted onto this port at all) before writing the
`LWIP_HOOK_VLAN_CHECK` patch.

## Known quirks encountered

- `NUCLEO_F429ZI-latest.bin` / `.dfu` aliases do not exist on
  micropython.org — must reference the exact dated filename from the
  download page for each release.
- ST-Link raw USB access (`st-info --probe`) requires udev rules from
  `stlink-tools`, separate from the `dialout` group needed for
  `/dev/ttyACM0`. A `udevadm control --reload-rules && udevadm trigger`
  plus a physical USB replug was needed after installing the package.

## Update 2026-07-17: N-identity, DHCP-based architecture confirmed working

The relay was substantially reworked since initial completion:
generalized from 2 hardcoded identities to a runtime-configurable
N-identity table (`config.h`, `vlanrelay.register_identity()`),
DHCP-sourced addresses instead of static IPs (fixing both the
collision risk noted earlier and matching how a real network actually
assigns addresses), an explicit `PROTOCOLS` allow-list replacing
duplicated per-protocol handler functions, and an ARP keepalive
mechanism keeping every registered identity's ARP/MAC-table entry
fresh without needing true simultaneous hardware presence.

Confirmed working end-to-end with this full stack, live, against real
client traffic:
```
dhcp: VLAN 9 got 192.0.2.150
dhcp: VLAN 237 got 198.51.100.105
combined_relay: running ( jellyfin:7359, ssdp:1900 )
jellyfin : relayed query 198.51.100.106 -> VLAN 9
jellyfin : relayed reply -> 198.51.100.106 : 43866
arp_keepalive: re-announced VLAN 9
ssdp : relayed query 198.51.100.106 -> VLAN 9
ssdp : relayed reply -> 198.51.100.106 : 40553
```

Notably: the ARP keepalive fired in the middle of live relay traffic
with no disruption -- confirming the earlier theoretical concern about
keepalive interrupting an in-flight wait wasn't actually a problem in
practice for this traffic pattern (query+reply cycles complete fast
enough, and/or the 60s keepalive interval is coarse enough, that a
collision didn't manifest here) -- though the more robust TX
job-queue design discussed in the architecture diagrams remains
un-implemented and would eliminate this as a theoretical risk
entirely, not just an empirically-unobserved one.

Real bug found and fixed during this work: a second sequential DHCP
negotiation on the same netif (for a different identity) silently
returned 0.0.0.0 instead of a real lease or a clean timeout, traced to
stale lwIP DHCP client state carrying over between negotiations. Fixed
with an explicit `lan.active(False)` / `lan.active(True)` bounce
before each identity's negotiation, with the fix's ordering relative
to the MAC swap verified empirically (bounce must precede
`set_next_vlan()`, not follow it, since re-activating the interface
resets `hwaddr` to the hardware default).

Also discovered and fixed: `boot.py` arming the watchdog before the
(now multi-second, DHCP-negotiating) bootstrap phase caused a genuine
crash-loop -- indistinguishable from random USB instability at first
glance, confirmed via a repeating disconnect/reconnect pattern in
`dmesg`. Fixed by threading `wdt.feed()` calls through the bootstrap
phase, not just the main loop.

Also discovered: `mpremote cp` stalls reliably on files above roughly
10KB on this board/setup (confirmed reproducible, cause not fully
diagnosed -- possibly a raw-paste flow-control edge case). Worked
around with `sync_large_file.sh` (split into small chunks, `cp` each
individually, reassemble on-device via pure flash I/O, verify final
size matches).
