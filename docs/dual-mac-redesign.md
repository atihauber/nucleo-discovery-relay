# Dual-MAC Redesign

> **Note (2026-10-15):** the one-MAC-per-VLAN rule still holds and is now implemented as one netif per VLAN, each with its own MAC (`multi-netif-architecture.md`). The mailbox and `hwaddr` swapping described here are gone, and the `ethernet_input()` patch proposed below was never needed.

## Why

Extensive session-long investigation (see `known-issue-cross-vlan-transmit.md`)
found that this switch appears to silently drop unicast traffic when a
**single MAC address** claims two different VLAN identities over time,
even though every layer of our own software was proven correct (VLAN
tagging, hook chain, DMA buffer contents, gratuitous ARP -- all
confirmed byte-correct via direct hardware-level instrumentation).

The fix: stop presenting one identity that changes VLANs. Instead,
present **two separate, internally-consistent identities** on the same
physical port -- each with its own MAC, each *always* tagged with the
same one VLAN, never flipping. This is unremarkable, completely normal
switch behavior (equivalent to a hub or unmanaged switch sitting
behind one port), unlike a single MAC claiming multiple VLANs.

## Two halves of the problem

### Transmit (straightforward)

`vlanrelay.set_next_vlan(vlan_id)` is extended to also overwrite
`netif->hwaddr` with the MAC corresponding to that VLAN, in addition
to the existing tag-mailbox write. Same safe-timing argument as
`python-c-bridge-design.md`: this board is `NO_SYS=1`
(single-threaded, cooperative), so "write state, then immediately
`sendto()` on the same call stack" is race-free here, same as the
original mailbox design.

### Receive (the new problem)

lwIP's `ethernet_input()` normally accepts a unicast frame only if its
destination MAC matches `netif->hwaddr` exactly (see
`lib/lwip/src/netif/ethernet.c`). Since we're now dynamically flipping
that field between two values, whichever identity *isn't* currently
active would have ITS replies silently rejected at this layer --
recreating the exact "reply never arrives" symptom this whole redesign
is meant to fix, just self-inflicted this time instead of switch-side.

**Fix:** patch `ethernet_input()` to accept frames destined to EITHER
of our two synthetic MACs, not just whatever `netif->hwaddr` currently
holds. This is a direct edit to a vendored lwIP file (same category of
controlled, documented patch as our `lwipopts.h` change originally
was) -- there is no `LWIP_HOOK_*` macro for "accept additional
unicast destination addresses" the way there is for VLAN tag
filtering, so this can't be done as cleanly as the VLAN hooks were.

## MAC addresses chosen

- `02:00:00:00:00:A9` -- VLAN 9 (Trusted) identity
- `02:00:00:00:00:AD` -- VLAN 237 (Kids) identity

Both use the `02:` prefix (locally-administered address bit set, per
IEEE 802 convention) -- same pattern already used for the board's own
default MAC scheme, avoids any collision risk with real
vendor-assigned hardware on the network.

## What changes for the relay script itself

Nothing. `jellyfin_relay.py` already calls `vlanrelay.set_next_vlan()`
before every `sendto()` -- the MAC swap now happens automatically as
part of that same call, transparent to the Python relay logic.

## Known limitation of this design

If the relay ever needs to have TWO packets "in flight" concurrently
across both VLANs at once (not just sequential request/reply pairs),
this single-mailbox, single-hwaddr-field approach would not support
that -- there's only one active identity at any instant. Given the
observed traffic pattern (one query, one reply, roughly sequential),
this is not expected to be a practical limitation for this project's
scope, but is worth remembering if the relay's usage pattern changes
later (e.g. handling many simultaneous clients).
