# Orchestrator Design (supersedes the RX auto-swap approach)

**Status: DESIGNED, NOT YET IMPLEMENTED.** The currently-running
firmware still uses the RX auto-swap hook
(`LWIP_HOOK_IP4_INPUT`/`vlan_relay_ip4_input_hook()`) and
`arp_keepalive.py`'s direct `announce()` calls. This document
describes the design that will REPLACE both, not something already
built. See "What this replaces" at the end for exactly what needs to
be reverted/changed when this is implemented.

## Why this exists

The RX auto-swap hook (`docs/sequence-ip4-input-autoswap-planned.puml`,
implemented 2026-07-17) fixed a real problem -- unicast/multicast
reception failing when the wrong identity happened to be active -- but
introduced a structural risk in the process: it made the RX path a
second, independent *writer* of shared identity state (MAC/IP), when
every other part of the system assumed there was exactly one writer
(`set_next_vlan()`/`announce()`, always changing the VLAN-tag mailbox
and MAC/IP together). A concrete bug was found and fixed the same
night (RX swap forgetting to update the mailbox, causing a possible
VLAN-tag/MAC-IP mismatch on the next autonomous send) -- but fixing
that one instance doesn't remove the underlying structural risk: RX
mutating shared state at all is the wrong shape, not just a
one-off bug to patch.

This design removes the category of bug entirely, rather than fixing
individual instances of it, by enforcing a strict single-writer
principle throughout.

## The core principle: single writer, no exceptions

Exactly one component ever mutates the netif's current identity
(MAC/IP/VLAN tag) and the reply-expectation table: **the orchestrator
(TX queue consumer)**. Every other component either only *reads* that
state, or only *requests* a change by enqueueing a job -- never
mutates directly.

## Components

### RX: pure content filter

Matches incoming frames against `(VLAN, query-shape)` -- exactly what
it already does for the "is this a Jellyfin/SSDP query or reply"
determination in `PROTOCOLS`. Additionally checks incoming replies
against the orchestrator's expectation table, but **read-only** --
reporting a match, never clearing or creating an entry itself. No
identity awareness, no mutation rights, ever.

### Orchestrator / TX queue consumer

Owns, exclusively:
- The netif's current identity (MAC/IP/VLAN tag) -- the only code path
  that ever calls `apply_identity()`/`set_next_vlan()`, outside the
  one documented exception below.
- The reply-expectation table -- setup, success-clear, and
  timeout-clear are all performed here, and only here.

Drains a single job queue. Job types:

1. **Discovery query relay** -- send a query under the target
   identity, register an expectation (with timeout), hold until the
   matching reply arrives (reported by RX) or the timeout fires, then
   relay the reply and clear the expectation. Short-lived hold
   (observed: well under a second in practice).

2. **ARP reannouncement** -- what `arp_keepalive.py` currently does by
   calling `announce()` directly; under this design it becomes a pure
   *job producer*, periodically enqueueing a reannouncement job for
   each registered identity rather than mutating identity itself.
   Short-lived hold, same order of magnitude as a discovery query.

3. **DHCP renewal, two-tier:**
   - **Normal (at T1, ~50% of lease lifetime):** enqueued as an
     ordinary job, takes its turn in the queue like anything else. No
     special priority needed -- the margin between T1 and actual
     expiry is hours, comfortably larger than any realistic queue
     backlog of short discovery/keepalive jobs.
   - **Escalated (renewal failed once, approaching T2 or actual
     expiry):** the orchestrator stops accepting NEW discovery jobs
     for that identity, lets any already-in-flight job finish (they're
     short), and makes renewal the sole priority until it succeeds or
     the lease is unavoidably lost. This is the only case where
     "priority" means preemption rather than queue-ordering -- see
     "Hold semantics" below for why that distinction matters.

### Hold semantics (the part that actually makes this race-free)

A "hold" means: the orchestrator has committed the current identity to
a specific in-flight job (most commonly, "waiting for a reply to a
query just sent") and will not advance to the next queued job, or let
anything else change identity, until that hold resolves (success or
timeout).

**Priority only ever governs ORDERING of jobs that are not currently
held against** -- e.g. "when the orchestrator is free to pick its next
job, a keepalive job may jump ahead of a lower-priority one." Priority
must NEVER mean preemption of an active hold, with exactly one
documented exception: the escalated DHCP-renewal case above, which is
deliberately allowed to suspend acceptance of new discovery jobs (not
preempt an ALREADY-active hold, but refuse new ones) specifically
because the alternative -- losing the lease entirely -- is worse than
briefly delaying discovery relay.

This distinction (queue-ordering priority vs. preemption) was the
specific thing clarified during design discussion -- an earlier,
looser phrasing ("ARP reannouncement should have high priority") could
have been read either way, and only one reading is actually safe.

## The one documented exception: DHCP bootstrap

`_resolve_identity_dhcp()` calls `apply_identity()` (via
`set_next_vlan()`) once per identity at startup, before the
orchestrator/queue exists at all. This is a deliberate, narrow
exception, not a violation of the single-writer principle -- there is
nothing else running to race against during bootstrap, since the whole
point of that phase is sequential setup that completes before the main
loop (and therefore the orchestrator) starts.

## CRITICAL CORRECTION (2026-07-18): RX runs in true interrupt context

Everything above was designed assuming RX processing is effectively
cooperative with the orchestrator's own foreground code (justified by
this board's `NO_SYS=1` single-threaded model, the same reasoning that
made the original TX mailbox design safe -- see
`python-c-bridge-design.md`). **This assumption was checked directly
against the actual vendored `eth.c` and found to be wrong for RX.**

Confirmed by reading the real source:
```c
void ETH_IRQHandler(void) {
    // ...
    eth_process_frame(&eth_instance, len, buf);   // called DIRECTLY from the ISR
    // ...
}

static void eth_process_frame(eth_t *self, size_t len, const uint8_t *buf) {
    // ...
    netif->input(p, netif) // -> ethernet_input() -> ip4_input() -> OUR HOOKS
    // ...
}
```

`netif->input()` -- and therefore `vlan_relay_check()` and (in the
now-superseded design) `vlan_relay_ip4_input_hook()` -- runs
**synchronously inside the hardware Ethernet interrupt handler**, not
deferred to a poll loop. This is a genuine, preemptive interrupt: it
can fire and run at essentially any instruction boundary in the
orchestrator's own foreground code, not just at points the foreground
code chooses to yield.

### Why this still matters even with RX made read-only

Making RX purely read-only (as this design already specifies) removes
the "two independent writers" race described earlier. But it does NOT
by itself remove every risk, because of a narrower, easy-to-miss
hazard: **a read-only interrupt-context reader can still observe a
TORN (partially-written) state if the foreground writer's update isn't
atomic.**

Concretely: `apply_identity()` performs multiple separate writes in
sequence (MAC via `memcpy`, then IP/mask/gw via `netif_set_addr()`).
If an RX interrupt fires and runs `ip4_input_accept()` (or whatever
successor logic replaces the reverted auto-swap hook) **between** the
MAC write and the IP write, it would evaluate the accept-check against
a netif that has the NEW MAC but the OLD IP (or some other
inconsistent partial combination) -- a real, if narrow, source of
incorrect accept/reject decisions on whatever frame happens to arrive
in that exact window.

### The concrete, hard requirement this creates

**`apply_identity()`'s writes must be protected by disabling the
Ethernet interrupt for their duration** -- not just "the orchestrator's
scheduling decision must be atomic" (the earlier, looser framing), but
specifically: no RX interrupt may observe the netif mid-mutation,
partially updated. In MicroPython terms, this likely means wrapping
the actual field writes in `machine.disable_irq()` /
`machine.enable_irq()` (or whatever this port's equivalent primitive
is -- NOT YET CONFIRMED, needs the same direct-source-verification
treatment as everything else in this section before being trusted).

This is now a **hard requirement for the implementation**, not an
optional hardening pass -- found specifically because "let's verify
against the real source instead of trusting the earlier reasoning" was
followed through on, rather than accepting a plausible-sounding
cooperative-safety argument a second time.

## What this replaces

When implemented, this design requires:

1. **Revert `vlan_relay_ip4_input_hook()`** and the
   `LWIP_HOOK_IP4_INPUT` registration in `lwipopts.h` -- this hook's
   entire purpose (RX-side identity mutation) is exactly what this
   design eliminates. Once the orchestrator correctly holds an
   identity for as long as a reply is expected against it, the
   unmodified `ip4_input_accept()` succeeds naturally -- no swap
   needed at receive time. Keeping the hook alongside the orchestrator
   would reintroduce a second writer, the same class of bug this whole
   redesign exists to prevent.
2. **Rewrite `arp_keepalive.py`** to enqueue jobs on the orchestrator's
   queue instead of calling `vlanrelay.announce()` directly.
3. **Add DHCP renewal scheduling** (T1/T2 tracking, per identity) --
   does not exist in any form today; today's firmware only resolves
   each lease once, at bootstrap, with no renewal at all.
4. **Build the orchestrator/job-queue itself** -- does not exist yet;
   today's `combined_relay.py` handles each packet inline,
   synchronously, with no queue or hold concept.
5. **Wrap `apply_identity()`'s writes in an IRQ-disabled critical
   section** (see the CRITICAL CORRECTION section above) -- does not
   exist in any version of the code so far, including the reverted
   auto-swap hook. This is a new requirement discovered specifically
   during this design review, not carried over from anything
   previously built. The exact MicroPython primitive to use
   (`machine.disable_irq()`/`enable_irq()` or a port-specific
   equivalent) has not yet been confirmed against source and should be
   verified the same way everything else in this document was, before
   being trusted.

See `docs/sequence-ip4-input-autoswap-planned.puml` for the design this
supersedes (left in place, marked superseded, not deleted -- it's real
work that happened and taught real lessons, worth keeping as history).
