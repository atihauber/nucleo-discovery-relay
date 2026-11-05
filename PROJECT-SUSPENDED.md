# PROJECT SUSPENDED — 2026-07-19

> **RESUMED 2026-10-15.** The multi-netif rewrite was built and validated on the board the same night; see `docs/multi-netif-architecture.md` ("As built") and `prototype-micropython/build-instructions.md`. The status below describes the single-netif relay at the freeze; its code is now in `prototype-micropython/legacy-single-netif/`.

This project is paused here, deliberately, in a known-good,
working state. This document is the entry point for resuming it,
whether that's tomorrow or months from now.

## What's actually working right now, confirmed on real hardware

- **VLAN-tagged discovery relay** for Jellyfin (UDP 7359, broadcast)
  and SSDP (multicast 239.255.255.250:1900), correctly crossing the
  Trusted/Kids VLAN boundary -- confirmed with real client traffic
  (phone running VLC and the Jellyfin app) and a real server.
- **Dual-identity design** (separate MAC+IP per VLAN, see
  `dual-mac-redesign.md`) -- resolves a switch-side rejection of one
  MAC claiming two VLAN identities, root-caused via direct hardware
  testing.
- **N-identity, runtime-configurable table** (`config.h`,
  `vlanrelay.register_identity()`) -- adding a VLAN needs no firmware
  rebuild.
- **Real DHCP addressing** for both identities, including a working
  renewal cycle (light `ipconfig(dhcp4=True)` path with `verify`
  fallback to a heavy full-bounce renegotiation) -- observed
  completing successfully, unattended, mid-session.
- **Orchestrator architecture** (`orchestrator-design.md`) -- single
  writer for netif identity, race-free by construction, IRQ-safe
  critical section (`raise_irq_pri()`/`restore_irq_pri()`) protecting
  identity mutation from both the Ethernet RX interrupt and
  PendSV-dispatched DHCP timer processing -- both confirmed via direct
  source reading, not assumption.
- **Explicit, auditable allow-lists**: `PROTOCOLS` (only Jellyfin/SSDP
  are ever relayed) and `QUERY_ROUTES` (only Kids->Trusted, not
  bidirectional -- a real gap caught and fixed during testing).
- **ARP keepalive**, now a pure job producer through the orchestrator.
- **Hardware watchdog** wired through `boot.py`, including a real
  crash-loop bug (bootstrap starving the watchdog before the main loop
  could feed it) found and fixed.

## What's deliberately deferred, not forgotten

- **Multi-netif architecture** -- see `multi-netif-future-work.md` for
  the full effort estimate (~2-3 weeks) and staged plan. As of the
  2026-08-22 freeze, this is explicitly framed as speculative
  future-proofing, not a response to an observed problem: the relay's
  actual usage is one-directional client-server (Kids_Media ->
  Trusted), and the single-request limitation has never been observed
  causing a real issue in production.

## Closed out at freeze time (2026-08-22)

- **Watchdog re-armed in the repo** (`boot.py`, `machine.WDT(timeout=15000)`)
  -- **not yet live on the physical board.** This is a source change
  only; the running device still has the old no-watchdog `boot.py`
  until it's actually reflashed, which isn't planned unless/until the
  board has issues. When that reflash happens (for this reason or any
  other), it'll pick up the watchdog for free -- no separate action
  needed then. The "wait for real deployment timing data" plan below
  turned out to be unnecessary to resolve the code side of this:
  `lan.ifconfig("dhcp")`'s blocking duration is hard-bounded at
  10000ms by MicroPython's own C glue
  (`extmod/network_lwip.c`'s `mod_network_nic_ifconfig()`), confirmed
  by reading the source, not lease-dependent. The prior 8000ms guess
  was actually unsafe (shorter than that hard ceiling). 15000ms gives
  headroom above the confirmed bound.
- **`lwipopts.h` change no longer at risk of loss.** Superseded
  2026-10-14: the change is a commit on the `relay/v1.28.0` branch of
  a MicroPython fork on GitHub, pinned as the submodule
  `firmware/micropython` (see `prototype-micropython/build-instructions.md`).
  The interim patch files and the unused full-tree vendoring plan
  (`vendor_micropython.sh`, `docs/vendoring.md`) were removed.
- **ACL rules for actual media streaming** (TCP 8096, 50001/50002) and
  **moving the TVs into Kids VLAN** -- the planned rollout (relay ->
  ACLs -> move devices) never advanced past step one. The relay itself
  is proven; the broader network rebrand it was built to support is
  still pending.

## Repo cleanup performed at suspension time

- `jellyfin_relay.py` and `ssdp_relay.py` are DEAD CODE, fully
  superseded by `combined_relay.py`'s `PROTOCOLS`-table-driven design.
  **Action needed**: either delete them or add a clear deprecation
  header pointing at `combined_relay.py`, so a future reader isn't
  confused about which file is real. (Not done automatically here --
  do this as part of resuming, to avoid deleting something without a
  fresh look at whether it's still referenced anywhere.)
- `boot_recovery.py` and `chunked_copy.py` were one-off recovery tools
  from mid-session debugging (the `mpremote cp` stall investigation,
  the watchdog crash-loop recovery) -- fine to keep as documented
  tooling, but worth a one-line README note explaining they're
  recovery utilities, not part of the normal deploy path.

## To resume

1. Read `docs/architecture-reference.md` for the full component
   walkthrough, then `docs/orchestrator-design.md` for the current
   (implemented) design and its CRITICAL CORRECTION section.
2. Confirm the relay is still running correctly in its current
   deployment before building anything new on top of it.
3. Pick up either the deferred items above, or `multi-netif-future-work.md`
   if pursuing true concurrency -- both are scoped and ready to start
   without needing to re-derive context from scratch.
