# Discovery Protocol Notes

## Jellyfin discovery (implemented first)

- Transport: UDP, **limited broadcast** (`255.255.255.255`), port `7359`
- Client → server request payload: literal ASCII string
  `who is JellyfinServer?`
- Server → client response: JSON, sent **unicast** back to the
  requester's source IP:port. Contains at least the server's address,
  port, and name (exact schema TBD — capture and document once a real
  server reply is on hand).
- No multicast group, no IGMP involved — this is the simpler of the two
  protocols to relay, since a plain broadcast just needs re-tagging and
  re-transmitting on the other VLAN; no group membership tracking.
- Reply path: because the server replies unicast directly to the
  original requester's IP, the relay likely only needs to handle the
  **outbound broadcast leg** (client VLAN → server VLAN). The reply
  should route back normally via existing inter-VLAN ACLs, since it's
  a normal unicast packet once the server has the client's real IP.
  **To verify**: confirm this holds with a packet capture during
  Phase 1 testing — don't assume until observed.

Reference implementation used to validate protocol shape:
see `../prototype-micropython/` test script history / commit log.

### Real captured example (2026-07-15)

Captured via switch port mirror + tcpdump, phone on Kids VLAN (237)
running the Jellyfin Android app:

```
vlan 237, ethertype IPv4, 198.51.100.100.46443 > 255.255.255.255.7359:
UDP, length 22
```

Confirms: real client traffic matches the documented shape (limited
broadcast, port 7359, small payload consistent with the
`"who is JellyfinServer?"` string). Correctly tagged VLAN 237 on the
trunk port — this is the exact packet shape the relay firmware needs
to recognize and forward.

**Gotcha encountered getting this capture**: initially got zero packets
despite everything else (mirror, trunk config) being correct — root
cause was the Kids WiFi SSID not actually being mapped to VLAN 237 at
all, so phone traffic never reached the tagged trunk port in the first
place. Worth double-checking SSID→VLAN binding early if a similar
"nothing shows up" symptom recurs, before assuming a deeper protocol or
permission issue.

## SSDP (planned, second pass)

- Transport: UDP, **multicast**, group `239.255.255.250`, port `1900`
- Used by DLNA/UPnP discovery (e.g. NAS's DLNA Digital Media Server)
- Unlike Jellyfin's plain broadcast, multicast relay needs to account
  for group membership (IGMP) — likely need the relay to itself join
  the multicast group on each VLAN's interface, or otherwise ensure the
  switch forwards multicast traffic to the relay's trunk port at all
  (IGMP snooping behavior on the Omada switch is worth checking before
  starting this phase).
- Implemented in `prototype-micropython/relay.py` (relays `M-SEARCH`, forwards every distinct reply for the MX window, drops duplicates; `NOTIFY` announcements are not relayed).

## Related built-in functionality (checked, not overlapping)

Omada's gateway has a native **mDNS reflector** (Settings > mDNS Settings),
already in use for one rule (CUPS printing, Admin → Trusted+Kids). This
explains mDNS/Bonjour traffic (port 5353, `.local` services — AirPlay,
Bonjour, Samba, etc.) already crossing VLANs in some cases without any
custom relay.

Confirmed via the UI (Create New Rule dialog) that this feature is
strictly scoped to mDNS/DNS-SD service-type strings
(`_service._tcp.local` format) — including its "Add Service" custom
option. It has no path to relay arbitrary UDP broadcast/multicast on
other ports. **Neither SSDP (port 1900) nor Jellyfin discovery (port
7359) are mDNS-based protocols**, so neither is covered by this
built-in feature. This project's scope is not redundant with it.

## Design principle: allow-list, not general forwarding

The relay must only recognize and forward the specific (port, payload
pattern) combinations above. Everything else arriving on the trunk port
is dropped. This is what keeps the device a narrow discovery relay
rather than a general bridge between VLANs — the existing inter-VLAN
firewall/ACL rules remain the actual authority on whether a discovered
service can actually be reached.
