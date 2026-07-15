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

## SSDP (planned, second pass)

- Transport: UDP, **multicast**, group `239.255.255.250`, port `1900`
- Used by DLNA/UPnP discovery (e.g. NAS's DLNA Digital Media Server)
- Unlike Jellyfin's plain broadcast, multicast relay needs to account
  for group membership (IGMP) — likely need the relay to itself join
  the multicast group on each VLAN's interface, or otherwise ensure the
  switch forwards multicast traffic to the relay's trunk port at all
  (IGMP snooping behavior on the Omada switch is worth checking before
  starting this phase).
- Not yet implemented. Stub only in `firmware/src/protocols/ssdp_relay.*`.

## Design principle: allow-list, not general forwarding

The relay must only recognize and forward the specific (port, payload
pattern) combinations above. Everything else arriving on the trunk port
is dropped. This is what keeps the device a narrow discovery relay
rather than a general bridge between VLANs — the existing inter-VLAN
firewall/ACL rules remain the actual authority on whether a discovered
service can actually be reached.
