# PHASE 1 COMPLETE: End-to-end Jellyfin discovery relay working

**Date:** 2026-07-16

## Confirmed

Real Jellyfin app on a real phone (Kids VLAN), discovering and
connecting to the real Jellyfin server (Trusted VLAN), via this
board's relay, with zero manual IP entry:

```
relayed query 198.51.100.100 -> VLAN 9 sendto returned 22
relayed reply -> 198.51.100.100 : 49994
relayed query 198.51.100.100 -> VLAN 9 sendto returned 22
relayed reply -> 198.51.100.100 : 42997
```

Phone confirmed to actually list and connect to the server. This is
the original goal of the entire project, achieved.

## What it took to get here (high-level)

1. Baseline MicroPython + Ethernet + DHCP validation (stock firmware).
2. `LWIP_HOOK_VLAN_CHECK`/`LWIP_HOOK_VLAN_SET` patch -- custom
   MicroPython build, validated via a real DHCP lease over a tagged
   trunk port.
3. `vlanrelay` Python-callable C module (the "mailbox" bridge) --
   extensive debugging saga around stale build-tooling copies, fixed
   by switching to a symlinked `USER_C_MODULES` directory.
4. Jellyfin relay logic in Python (`jellyfin_relay.py`) -- query/reply
   rendezvous proxy, since naive retransmission can't forge source IP.
5. A long investigation into a silent cross-VLAN transmit failure that
   turned out to be switch-side rejection of one MAC claiming two VLAN
   identities over time (see `RESOLVED-cross-vlan-transmit.md`).
6. The actual fix: dual-identity redesign (separate MAC+IP per VLAN)
   plus a sticky (not consume-after-read) mailbox, so both explicit
   Python sends AND lwIP's own autonomous background traffic (ARP,
   DHCP retries) correctly inherit the active identity.

## Known loose ends, worth cleaning up before calling this "done done"

- **Static IP for the Trusted identity** (`192.0.2.150`, hardcoded
  in `vlan_relay.c`) should either use real DHCP (like the Kids
  identity already does) or be moved to a deliberately-reserved,
  collision-safe static address. Currently a real (if so-far
  unrealized) collision risk.
- **Debug printf statements** throughout `vlan_relay.c` (mailbox
  state, ethernet_output tracing, DMA buffer hex dumps) were
  essential for this investigation but are verbose for normal
  operation -- worth trimming or gating behind a compile-time debug
  flag before this is considered production-ready.
- **Port 5's native network** should be double-checked that it's back
  on `_unused(999)`, not left on `Mgmt(107)` from earlier diagnostic
  work (see `known-issue-cross-vlan-transmit.md` for why this
  matters).
- **SSDP** (the originally-planned second protocol) is still not
  implemented -- Jellyfin discovery was deliberately built first as
  the simpler case. The dual-identity architecture built here should
  generalize to it without needing to revisit the hard parts again.
- **Phase 2 (C port)** -- the whole point of the MicroPython prototype
  phase was to validate the approach before a from-scratch C rewrite
  for the portfolio-facing firmware. That work has not started yet;
  everything in this milestone is still the MicroPython prototype.

## Reflection

This ended up being a far deeper investigation than the original
scope implied -- what looked like it might be a simple protocol relay
turned into genuine systems-level debugging across five layers (
Python, MicroPython's C module system, lwIP, STM32 HAL/DMA, and
finally the switch's own undocumented behavior), with rigorous,
falsifiable hypothesis testing at each layer, several confirmed dead
ends properly ruled out and documented rather than just abandoned, and
a working, well-reasoned fix at the end. Worth being proud of this
one.
