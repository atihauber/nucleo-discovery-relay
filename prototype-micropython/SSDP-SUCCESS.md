# SSDP M-SEARCH relay: confirmed working end-to-end

**Date:** 2026-07-16 (day after the main Jellyfin breakthrough)

## What was fixed

The multicast join bug documented in `ssdp_relay.py`'s docstring:
pre-joining both identity IPs at startup failed with `EINVAL`, since
only one IP can be live on the netif at a time. Fixed by introducing
`switch_identity()`, which always pairs a `vlanrelay.set_next_vlan()`
call with a matching multicast join using the SAME address, called
fresh on every identity switch rather than once up front.

## Confirmed

Real IGMP membership report observed leaving the board correctly:
```
01 00 5e 7f ff fa  <- correct multicast MAC for 239.255.255.250
02 00 00 00 00 ad  <- Kids identity MAC
81 00 00 ed        <- VLAN 237 tag
```

VLC (Android, on the Pixel phone, Kids VLAN) successfully discovered
and related to a server across the VLAN boundary via the relay --
user-confirmed working.

## Summary

Both target protocols (Jellyfin discovery, SSDP M-SEARCH) now work
end-to-end through the same dual-identity relay architecture. The
architecture generalizes cleanly: adding SSDP required no changes to
the core VLAN hook / Python-C bridge / dual-identity design from
`RESOLVED-cross-vlan-transmit.md` -- only protocol-specific relay
logic (`ssdp_relay.py`, mirroring `jellyfin_relay.py`'s pattern) plus
one new piece of protocol-specific plumbing (multicast group
membership, which Jellyfin's plain-broadcast design didn't need).

This is a strong signal the underlying architecture is sound and
reusable, not a one-off hack that happened to work for one protocol.

## Remaining known limitations (see ssdp_relay.py docstring for detail)

- Only reliably catches a NEW M-SEARCH from whichever VLAN the relay
  happens to be idle-parked listening on (defaults to Kids). True
  simultaneous dual-VLAN listening would need the bigger dual-netif
  architecture, deliberately deferred as out of scope.
- NOTIFY (passive/unsolicited announcements) is not handled -- this
  was a deliberate scope decision after establishing M-SEARCH-only
  covers VLC's actual discovery behavior.
