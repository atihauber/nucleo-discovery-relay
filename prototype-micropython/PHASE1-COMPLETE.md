# PHASE 1 COMPLETE: End-to-end Jellyfin discovery relay working

> **Historical (paths moved 2026-10-15).** The user C module is now `firmware/user-modules/vlan_relay/` (in this repo, no `mp-user-modules` copy or symlink), and the single-netif relay Python (`combined_relay.py`, `arp_keepalive.py`, `sync_large_file.sh`, ...) is in `prototype-micropython/legacy-single-netif/`. See `prototype-micropython/build-instructions.md` for the current build and deploy steps.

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

## Known loose ends (updated 2026-07-16, day after initial completion)

**Resolved since initial completion:**
- ~~Static IP for the Trusted identity~~ -- no longer a loose end, it's
  an intentional design constraint: the dual-identity architecture
  requires fixed, known IPs per VLAN (see `docs/dual-mac-redesign.md`);
  DHCP was only ever used for diagnostic validation, not the real
  runtime path. `192.0.2.150` / `198.51.100.150` are the correct,
  permanent values.
- ~~Debug printf statements~~ -- gated behind `DEBUG_PRINTS` (default
  off) in `vlan_relay.c`. The temporary tracing added to *vendored*
  files (`lib/lwip/src/netif/ethernet.c`, `ports/stm32/eth.c`) during
  the original investigation has been reverted entirely (those aren't
  part of this repo, just local build-tree state).
- ~~Port 5's native network~~ -- confirmed reverted back to
  `_unused(999)`.
- ~~SSDP~~ -- implemented and confirmed working end-to-end (see
  `SSDP-SUCCESS.md`).

**New infrastructure added for unattended week-long deployment:**
- `combined_relay.py` -- both protocols (Jellyfin + SSDP) sharing one
  `select()`-based loop, since only one `while True: recvfrom()` loop
  can run at a time on this single-threaded board.
- `boot.py` -- auto-starts the interface + relay on every power-up/
  reset, no manual REPL interaction needed.
- Hardware watchdog (`machine.WDT`, 8s timeout, fed once per loop
  iteration) -- force-resets the MCU if it hangs or an exception
  somehow escapes the loop's own broad exception handling.
  **CAVEAT: only the happy path (normal feeding) has been confirmed
  in real testing so far -- the actual failure path (does it really
  reset when starved) has NOT yet been deliberately tested.** Worth
  doing that test early in the week's run while still paying
  attention, rather than trusting it blind for the full week.

**Still open:**
- **Phase 2 (C port)** -- the whole point of the MicroPython prototype
  phase was to validate the approach before a from-scratch C rewrite
  for the portfolio-facing firmware. Not started; everything so far is
  still the MicroPython prototype, now deployed for real-world
  validation over a week-long trial before that rewrite begins.
- **ACL rules for actual streaming** (not just discovery) not yet
  added -- discovery relay is being tested standalone first, per the
  planned rollout order (test relay -> add ACLs -> move the TVs).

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
