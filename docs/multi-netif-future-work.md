# Multi-Netif Architecture (Future Work -- Not Started)

> **DONE (2026-10-15).** This was the plan; the work is described in `multi-netif-architecture.md` ("As built") and tracked in the private tracker's issue #2. Stage 1 to 3 went much faster than estimated here, mostly because the interrupt dispatch only needed one small hook in the stock driver. The routing question in Stage 3 turned out to need an explicit `LWIP_HOOK_IP4_ROUTE_SRC`, as suspected. The "speculative" framing below is out of date: the single-netif design caused an observed DHCP address collision and the dropped SSDP replies.

**Status: NOT STARTED.** This document exists so this work can be
picked up later -- tomorrow, or months from now -- without needing to
re-derive the reasoning that led here. It captures WHY this is needed,
WHAT it actually involves, and a realistic effort estimate, based on
what was learned building the (working, deployed) single-netif
orchestrator design in `orchestrator-design.md`.

## Framing: this is speculative future-proofing, not a fix for an observed problem

The relay's actual usage is client->server and one-directional:
discovery queries originate on the Kids_Media VLAN and are routed to
the Trusted VLAN, where the services (Jellyfin, etc.) live (see
`protocol-notes.md`). There is no current pattern of the relay needing
to serve multiple VLANs *simultaneously* -- one query, one reply, one
boundary crossing at a time, which is exactly what the deployed
single-identity orchestrator already handles correctly and
race-free.

**No instance of this has ever been observed as a real problem in
practice.** There is also no logging/telemetry in the relay that would
have caught request contention even if it had occurred, so this is
genuinely unconfirmed demand, not a confirmed non-issue -- but as of
writing, nothing in the deployment history (see `PROJECT-SUSPENDED.md`)
records the single-request serialization actually delaying a client.

Multi-netif support would only become relevant if the topology grows
to need genuinely simultaneous multi-VLAN service (e.g. a second
client VLAN also querying Trusted at the same time, or services living
on more than one VLAN). Until then, this is poorly-motivated
future-proofing rather than a response to a real limitation -- a fine
thing to keep scoped and ready, just worth being honest that the
motivation is speculative, not evidenced.

## Why this exists: three recurrences of the same race

Over the course of implementing the discovery relay, three separate
attempts were made to give the relay some form of multi-VLAN
concurrency without a full multi-netif rewrite:

1. **RX auto-swap hook** (`LWIP_HOOK_IP4_INPUT`) -- implemented,
   worked, but made RX a second identity writer alongside TX.
   Reverted.
2. **Orchestrator with single-identity hold** -- the current, deployed
   design. Correctly race-free, but only supports ONE in-flight
   request at a time, full stop.
3. **Same-route concurrency relaxation** -- an attempt to let multiple
   requests targeting the SAME VLAN skip queuing behind each other,
   since no identity swap would be needed between them. Surfaced a
   genuine conflict: delivering a completed reply still requires
   swapping to the CLIENT's VLAN, which conflicts with a second
   request still waiting to RECEIVE its own reply under the current
   VLAN. No workaround was found that didn't sacrifice either
   responsiveness or the race-free guarantee.

**The pattern across all three: each fix worked around one symptom of
"there is exactly one identity, ever, on one netif" without removing
the constraint -- and the constraint kept resurfacing elsewhere.**
This is the concrete evidence that true concurrency requires actually
having more than one netif, not another workaround attempt.

## What "an identity as an object, instantiated N times" would look like

The current `identity_t` struct (`vlan_relay.c`) already has
everything needed per identity: MAC, IP, mask, gw. The natural
extension is genuinely straightforward and matches prior
object/pointer-based refactoring experience: each identity becomes not
just a config record but an actual live `struct netif` instance,
created via lwIP's own `netif_add()` -- which is DESIGNED for multiple
simultaneous netifs (this is normal, well-trodden lwIP usage; think a
router with separate WAN/LAN interfaces, not something being forced
onto the stack).

## Effort estimate, by stage

### Stage 1: Identity-as-netif-instance -- 1-2 days, LOW risk

Wiring each registered identity through `netif_add()` instead of just
storing config data and swapping fields on ONE shared netif. This is
the comfortable, familiar part -- structurally similar to prior
object-oriented C work using pointers, and lwIP's API already expects
this usage pattern.

### Stage 2: RX dispatch inside the ISR -- 3-5 days, HIGH risk

The genuinely hard part, and structurally different from Stage 1.
Confirmed via direct source reading (see `orchestrator-design.md`'s
CRITICAL CORRECTION section): `eth_process_frame()` runs **inside the
hardware Ethernet interrupt** and unconditionally calls
`netif_default->input()`. True simultaneous multi-netif reception
means THIS function needs to inspect the incoming frame's VLAN tag and
route it to the CORRECT netif instance -- before any of today's hooks
even run. This means editing a vendored, core driver function, in
interrupt context, where mistakes hang or crash the board rather than
raising a catchable Python exception.

Given how many subtle issues the SIMPLER single-netif design surfaced
during actual implementation (DHCP state leakage between sequential
negotiations, the mailbox/MAC-IP desync bug, the IRQ-safety gap
requiring `raise_irq_pri()`), a comparable density of surprises should
be expected here, with a worse failure mode while debugging.

### Stage 3: lwIP multi-netif routing behavior -- 1-3 days, GENUINE UNKNOWN

Worth investigating before assuming it "just works": if each netif has
its own correctly-scoped subnet, lwIP's own `ip4_route()` might
automatically select the correct outgoing netif based on destination
IP -- which could mean the current `set_next_vlan()` mailbox mechanism
becomes unnecessary for TX entirely under this design, a genuine
simplification.

**This is speculation, not confirmed.** lwIP's multi-netif routing is
normally designed for netifs on genuinely SEPARATE physical links (two
different Ethernet ports, or Ethernet + WiFi) -- not multiple netifs
multiplexed onto ONE physical link via externally-applied VLAN tags,
which is what this project's topology actually is. Whether
`ip4_route()`'s selection logic behaves correctly for that specific,
somewhat unusual setup needs to be checked against real source before
being relied on, the same way every other lwIP assumption in this
project was checked (and was wrong roughly half the time before
verification).

### Stage 4: Testing tail -- 3-5 sessions

Based on this project's actual track record building the single-netif
version (multiple real bugs found only through live hardware testing,
not caught by compilation or design review alone), plan for a
debugging tail of comparable density, not a one-shot "build and done."

## Total estimate: roughly 2-3 weeks of evenings/weekends-paced work

The object-modeling part (Stage 1) -- the part matching prior C
refactoring experience -- is genuinely only about 15-20% of the total
effort. The majority is ISR-level driver work and an unresolved
routing question, a different skill/risk profile than Stage 1's
familiar territory.

## Before starting this: worth re-confirming it's actually needed

The deployed single-netif orchestrator's limitation (one in-flight
request at a time, ~5s worst case for a second request to be served)
is NOT expected to matter for this project's actual real-world usage
pattern -- a household's occasional discovery queries, not sustained
concurrent load. Before investing 2-3 weeks in this, worth checking
whether the limitation has ever actually been OBSERVED as a real
problem during the deployment period, rather than building this
speculatively. If it's never once been noticed in practice, that's
useful evidence this may be more of an interesting engineering project
than a necessary one -- which is a fine reason to do it, just worth
being honest about the actual motivation going in.

## Prerequisites before picking this up

- Read `orchestrator-design.md` in full first, especially the
  CRITICAL CORRECTION section -- the interrupt-context findings there
  apply directly and are the foundation Stage 2 builds on.
- Confirm the single-netif orchestrator is still working correctly in
  production before starting (don't build on top of an already-broken
  baseline).
- Budget real, uninterrupted debugging time -- this project's history
  strongly suggests this is not a "quick evening" undertaking, even
  for the parts that look simple on paper.
