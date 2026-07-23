# Known Issue: VLAN-tagged transmit silently dropped for "foreign" VLAN

**Status:** Unresolved, investigation paused 2026-07-15/16.

## Symptom

`vlanrelay.set_next_vlan(237)` (matching the board's own currently
DHCP/statically-configured subnet) → frames transmit correctly,
confirmed on the wire via two independent capture points (switch
mirror + a real host on the target VLAN).

`vlanrelay.set_next_vlan(9)` (a VLAN the board's own IP is *not*
currently on) → the exact same code path executes, hook returns the
correct value, lwIP's `ethernet_output` confirms successful VLAN tag
insertion, the STM32 driver's DMA buffer is confirmed (via hex dump)
to contain the byte-correct tagged frame (`81 00 00 09 ...`) -- yet
**nothing arrives on the wire**, on either capture point, every time.

## What's been definitively ruled out

- **Software correctness, all the way down to the hardware handoff.**
  Every layer we can instrument (Python mailbox, `vlan_relay_set` hook,
  lwIP's `ethernet_output`, the STM32 `eth_netif_output` driver's DMA
  buffer contents) shows byte-correct, successful VLAN 9 tagging. The
  bug is not in this project's code, nor in lwIP's generic VLAN
  support, nor (as far as we can instrument) in the STM32 HAL driver's
  buffer handling.
- **DHCP Snooping** -- confirmed disabled on the Omada gateway.
- **IP-MAC Binding / ARP Spoofing Defense** -- confirmed disabled,
  empty binding list.
- **Mirror-direction blindness** -- ruled out by independently
  confirming absence of the frame on a real Trusted-VLAN host (the
  NAS), not just the switch mirror.
- **Wrong port test** -- attempted a port-swap test to check if the
  block is port-scoped vs. MAC-scoped, but the cable was not actually
  physically moved during that attempt (Omada's client table still
  showed the same source port) -- **this test was never actually
  completed** and remains a real open avenue if picked back up.

## Leading hypothesis (unconfirmed)

Undocumented anti-loop or anti-spoofing heuristic in the switch's
switching silicon/firmware, specific to the "Agile (Easy Managed)"
tier hardware (as opposed to Omada's higher JetStream/Enterprise
tier) -- something along the lines of "if a source MAC that has
already been learned/associated with one VLAN on this port sends a
frame tagged for a *different* VLAN, silently drop it as a probable
loop/spoof attempt." This would explain every observed data point:
- The board's DHCP-learned VLAN (whichever it was assigned) always
  works.
- Any other VLAN tag from the same MAC, same port, is silently
  dropped.
- No user-facing Omada setting was found controlling this (checked
  the two most likely candidates, both ruled out).

**This is a hypothesis, not a confirmed root cause.** The port-swap
test (see above, not completed) would be the most direct way to
confirm or refute it.

## If picking this back up later

Reasonable next steps, roughly in order of effort:
1. **Complete the port-swap test properly** -- physically move the
   cable to a different, freshly-configured trunk port, and retest
   VLAN 9 from a "clean" port context (same MAC, no prior VLAN-237
   activity on that port).
2. **Check Omada firmware changelogs / TP-Link community forums** for
   any documented "MAC learning" or "loop prevention" behavior
   specific to this switch model -- may be a known, named feature we
   simply haven't found the right search terms for yet.
3. **Try a genuinely different switch** (if available) to see if the
   behavior is Omada/TP-Link-specific at all, or a more general
   phenomenon.
4. **Contact TP-Link/Omada community support directly**, since this
   project's use case (one MAC, deliberately multi-VLAN by design) is
   unusual enough that this may simply not be a supported scenario on
   Easy-Managed-tier hardware, and support may confirm or deny this
   directly rather than more trial and error.

## What still stands, unaffected by this issue

Everything in `PHASE1-VLAN-HOOK-MILESTONE.md` and
`PHASE1-VLANRELAY-MODULE-MILESTONE.md` remains valid and proven:
- The VLAN-tagged *receive* path works correctly for both VLANs.
- The `vlanrelay.set_next_vlan()` Python-C bridge works correctly.
- Transmit tagging works correctly **for the VLAN matching the
  board's current IP** -- the query-relay logic in `jellyfin_relay.py`
  did successfully relay a real client query (see REPL log from
  2026-07-15, `relayed query 198.51.100.100 -> VLAN 9`, which sent
  successfully at the software layer even though we now know the
  frame likely didn't reach the wire).

The relay's fundamental design is validated; what remains blocked is
specifically the switch's apparent unwillingness to forward a second
VLAN identity from the same source MAC on the same port.
