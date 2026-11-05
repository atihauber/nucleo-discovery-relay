# RESOLVED: Cross-VLAN transmit issue (see known-issue-cross-vlan-transmit.md for the original investigation)

> **Historical (paths moved 2026-10-15).** The user C module is now `firmware/user-modules/vlan_relay/` (in this repo, no `mp-user-modules` copy or symlink), and the single-netif relay Python (`combined_relay.py`, `arp_keepalive.py`, `sync_large_file.sh`, ...) is in `prototype-micropython/legacy-single-netif/`. See `prototype-micropython/build-instructions.md` for the current build and deploy steps.

**Date resolved:** 2026-07-16

## Final result

```
user@nas:/$ sudo ping -c 4 198.51.100.101
PING 198.51.100.101 (198.51.100.101) 56(84) bytes of data.
64 bytes from 198.51.100.101: icmp_seq=1 ttl=254 time=26.3 ms
64 bytes from 198.51.100.101: icmp_seq=2 ttl=254 time=26.1 ms
64 bytes from 198.51.100.101: icmp_seq=3 ttl=254 time=26.9 ms
64 bytes from 198.51.100.101: icmp_seq=4 ttl=254 time=26.7 ms
--- 198.51.100.101 ping statistics ---
4 packets transmitted, 4 received, 0% packet loss, time 7ms
```

A real, DHCP-leased IP on Kids VLAN, obtained under the board's
**synthetic Kids identity** (`02:00:00:00:00:AD`), fully reachable
from Trusted VLAN (the NAS). Confirmed with clean round-trip times, no
packet loss, no anomalies.

## Root cause (as far as this investigation could determine)

The original single-MAC design (one MAC address, dynamically retagged
between VLAN 9 and VLAN 237 per packet) was rejected somewhere in the
network infrastructure -- every layer of our own software was proven
byte-correct via direct instrumentation (mailbox, hook, lwIP tag
insertion, STM32 DMA buffer contents, gratuitous ARP), yet traffic
under the "flip-flopping" MAC never reached its destination when
claiming a second VLAN. The exact mechanism was never conclusively
identified (multiple candidate switch/controller features were
checked and ruled out: DHCP Snooping, IP-MAC Binding, ARP Spoofing
Defense, all trunk port configs, gateway ACLs, gateway routing table)
-- but empirically, a **fresh MAC address that has only ever claimed
one VLAN** works immediately and cleanly, while the original MAC
(which had claimed multiple VLAN identities over the course of this
session's testing) never did, even after extensive attempts to reset
switch/gateway state.

## What actually fixed it

Two changes, both required:

1. **Dual identity, not shared identity** (`docs/dual-mac-redesign.md`)
   -- each VLAN gets its own permanent MAC + IP pairing
   (`02:00:00:00:00:A9` / Trusted, `02:00:00:00:00:AD` / Kids), rather
   than one MAC claiming both over time. Implemented as an atomic
   three-way swap (VLAN tag + MAC + IP) inside
   `vlanrelay.set_next_vlan()` / `vlanrelay.announce()`.

2. **Sticky mailbox, not consume-after-read** -- the original mailbox
   design reset itself after every read, which broke any traffic lwIP
   generates autonomously (ARP resolution, ARP replies, DHCP retries)
   since none of that goes through an explicit Python `sendto()` call
   to set the mailbox first. Making the mailbox persist until
   explicitly changed meant autonomous background traffic correctly
   inherited whichever identity was last selected, rather than falling
   back to untagged/native-VLAN every time.

Both fixes are visible in `firmware-patch/vlan_relay.c` in this repo.

## What remains true from the original investigation

The single-MAC approach may still work fine on different switch
hardware -- this appears to be specific to this Omada "Agile (Easy
Managed)" tier switch's behavior (undocumented, never fully
identified). If this project is ever deployed against different
network equipment, the dual-identity design is a safe, portable
choice regardless -- it doesn't rely on understanding or working
around this specific switch's quirk.
