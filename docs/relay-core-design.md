# Relay Core Design (Jellyfin discovery)

## The problem naive retransmission doesn't solve

A UDP discovery exchange has two legs:

1. **Client → broadcast**: `"who is JellyfinServer?"` to `255.255.255.255:7359`
2. **Server → client (unicast)**: JSON reply, sent back to whatever
   source IP:port the query appeared to come from

If the relay simply re-sends the client's query bytes onto the other
VLAN, it does so using **its own IP** as the source (MicroPython's
`socket` module has no raw-socket/IP_HDRINCL access to forge a
different source address). The Jellyfin server then replies to the
**relay's** IP, not the original client's IP -- the client never sees
a response, even though the query technically "got through."

## The fix: a small stateful rendezvous proxy

The relay must:

1. On receiving a **query** (matched by payload content) from a client
   on one of our two VLANs:
   - Remember `(client_ip, client_port)`, keyed by something we can
     look the request back up by later (see below).
   - Re-broadcast the same query onto the *other* VLAN, using
     `vlanrelay.set_next_vlan()` + `sendto()`.
2. On receiving a **reply** (matched by payload content -- JSON,
   starts with `{`) on the same listening socket:
   - This is a Jellyfin server answering a query the relay itself
     forwarded a moment earlier.
   - Look up the pending client(s) waiting for a reply.
   - Forward this exact reply payload to the original client's real
     `(client_ip, client_port)`, setting `vlanrelay.set_next_vlan()` to
     the *client's own* VLAN so it routes back correctly.

## Distinguishing query vs. reply

No extra framing needed -- Jellyfin's own wire format already
disambiguates:
- Query: literal ASCII `"who is JellyfinServer?"`
- Reply: JSON object, first byte is `{`

## Pending-request bookkeeping

Since there's no reliable per-request ID in Jellyfin's protocol, the
simplest correct approach: keep a **single pending-request slot per
VLAN direction** (Trusted-origin, Kids-origin), holding the most
recent unanswered query's `(client_ip, client_port)` and a timestamp.
A new query from the same direction overwrites the old pending entry
(if the previous one never got a reply, it's stale/lost anyway --
Jellyfin clients retry on their own, as seen in the Phase 1 capture,
which showed the phone sending several queries in quick succession).

Expire pending entries after a few seconds (`time.ticks_diff`) so a
reply that arrives implausibly late doesn't get misattributed to a
newer, unrelated query.

This is intentionally simple (not a full request-ID-keyed table) --
matches the actual behavior observed in the Phase 1 capture (clients
retry rapidly, don't wait for a single definitive answer), and keeps
the relay's memory footprint trivial, appropriate for this board.

## Determining which VLAN a packet came from

Since Trusted (192.0.2.x) and Kids (198.51.100.x) are different
subnets, a simple string-prefix check on the source IP is sufficient
-- no need for the `ipaddress` module (which may not be present in a
minimal MicroPython build; safer to avoid the dependency).

## Why the relay's own broadcast doesn't cause a loop

The re-broadcast query, once tagged for the *other* VLAN and
transmitted, goes out the same physical trunk port -- but standard
Ethernet switch behavior never reflects a frame back out the port it
arrived on, so the relay won't receive its own broadcast a second
time. This wasn't verified by us directly (it's standard switching
behavior, not specific to Omada), but worth keeping in mind if
something behaves unexpectedly during testing.
