# PROJECT SUSPENDED — 2026-07-19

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
  the full effort estimate (~2-3 weeks) and staged plan. Needed only
  for genuine concurrent multi-request handling, which this project's
  actual usage pattern is not expected to require in practice.
- **Watchdog timeout tuning for the `heavy` DHCP path** -- deliberately
  NOT tuned yet; a watchdog that silently resets during active
  development hides the evidence needed to debug real issues. Revisit
  this specifically once actually walking away from active
  development, with real-world DHCP renewal timing data from the
  deployment period informing the choice, rather than the worst-case
  theoretical numbers available during initial design.
- **`lwipopts.h`'s patch is still only tracked as manual instructions**
  (`firmware-patch/lwipopts-patch.md`), not an enforceable diff file or
  vendored snapshot. A real, if lower-urgency, version-control gap --
  see the "monorepo"/vendoring conversation from earlier in this
  project's history if picking this up.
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
