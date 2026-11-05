# Multi-netif architecture

**Status: IMPLEMENTED and validated on hardware (2026-10-15), including delivery to a real Kids_Media client: the LG TV (198.51.100.109) lists both the DLNA server and the Jellyfin server.** Supersedes the single-netif orchestrator (`orchestrator-design.md`). Tracked in the private tracker's issues #2 (the rewrite) and #1 (DHCP address-conflict detection, which the rewrite alone does not fix), and by the Hobby-board ticket "Relay: multi-netif rewrite + MicroPython fork on GitHub (winter project)". Component diagram: `component-diagram-multi-netif.puml`. Sections below the horizontal rule at the end are the as-built notes and results.

## Decision

Replace the single lwIP netif, whose MAC and IP are swapped per VLAN, with one `struct netif` per VLAN identity. Each netif has its own MAC, its own DHCP client and its own routing; all share the one Ethernet MAC and DMA ring.

This is not a workaround for one symptom. The single netif is the root cause of the observed failures:

- **DHCP:** lwIP keeps one DHCP client per netif, so the second lease wipes the first and VLAN 9 was never really renewed. The address was re-issued and conflicted with another client.
- **SSDP and concurrency:** while one identity is live, traffic for the other is dropped, so only one request can be in flight (three earlier workarounds each re-created the race elsewhere; see `orchestrator-design.md`, "Scope decision").

With one netif per identity, the orchestrator, the job queue, hold semantics, the identity mailbox, the IRQ critical section and the ARP keepalive have nothing left to manage and are retired.

## Repo layout

- **MicroPython fork:** `https://github.com/atihauber/micropython`, branch `relay/v1.28.0` (off tag `v1.28.0`), pinned as the submodule `firmware/micropython`. Fork delta stays minimal (about 15 lines):
  - the `lwipopts.h` hooks (done)
  - a netif-select hook in `eth_process_frame()`
  - a non-static `eth_netif_output`, reused by the module as `linkoutput`
  - registration of `LWIP_HOOK_IP4_ROUTE_SRC` in `lwipopts.h`
- **User C module:** moves from `prototype-micropython/firmware-patch/` to `firmware/user-modules/vlan_relay/`. `USER_C_MODULES` then points at `firmware/user-modules`, which removes the out-of-repo `mp-user-modules` symlink (it exists only because `USER_C_MODULES` globs `*/micropython.mk`).
- **All logic** lives in the module and in Python. `prototype-micropython/` stays as history.

## Firmware architecture

### RX path (interrupt context)

`eth_process_frame()` runs inside the Ethernet ISR (verified in `eth.c`; see `orchestrator-design.md`, CRITICAL CORRECTION). The new hook reads the 802.1Q VID (frame offsets 12 to 15) and returns the netif from a small static table indexed by VID, or `NULL`, in which case the frame is dropped before any pbuf is allocated.

- The table is written only at netif registration, under `raise_irq_pri`. That is the only structure shared between the ISR and foreground code; it is read-only afterwards.
- The MAC runs promiscuous (`MACFFR_RA` in `eth.c`), so the hardware address filter does not limit the number of identities.
- `LWIP_HOOK_VLAN_CHECK` becomes "frame VID equals this netif's VID".

### TX path

- `LWIP_HOOK_VLAN_SET` returns the VID stored on the sending netif. The mailbox is deleted, so autonomous lwIP traffic (ARP, DHCP, IGMP) is tagged correctly without any sticky-state workaround.
- Every netif uses the shared `eth_netif_output` as `linkoutput`.

### Addressing

- One distinct MAC per netif (`dual-mac-redesign.md`).
- DHCP only, no static fallback. Address conflict detection (ACD) must be enabled (`LWIP_DHCP_DOES_ACD_CHECK 1`, off in MicroPython's default config) so a bind or lease change is probed by ARP and declined on conflict; see #1. One `dhcp_struct` per netif, driven by lwIP's own timers, so renewal, rebinding and expiry work as designed.
- The existing `LWIP_NETIF_EXT_STATUS_CALLBACK` triggers a gratuitous ARP whenever a lease binds or changes. Python only reads state via `vlanrelay.status(vlan)`.
- The stock `e0` netif stays only so `network.LAN` can start the MAC; the module stops its DHCP client at boot.

### Routing and multicast

Stock lwIP selects the outgoing netif by destination subnet only, and a broadcast goes out the default netif. Binding a UDP socket to an identity's IP does not steer it (verified: `ip4_route_src()` only calls `LWIP_HOOK_IP4_ROUTE_SRC`). The module therefore implements that hook as "the netif whose IP equals the source address", and selects the multicast netif the same way (`udp.c:574` already routes through it). IGMP joins are per netif. This corrects the "may just work" guess in `multi-netif-future-work.md`.

### Relay logic (Python)

- Per route (Kids_Media to Trusted for Jellyfin 7359 and SSDP 1900) there are two UDP sockets, each bound to one identity's IP.
- A query received on the client-side socket is re-sent from the service-side socket; the reply arriving there is forwarded out the client-side socket to the original client.
- Pending requests are keyed by client address and port with a timeout, so concurrent clients no longer queue.
- The `PROTOCOLS` and `QUERY_ROUTES` allow-lists are unchanged.

### Retired and kept

- **Retired:** orchestrator and job queue, `next_vlan_mailbox`, `apply_identity()` and its IRQ section, `announce()`, `arp_keepalive.py`, the Python DHCP renewal tiers (and with them all four known bugs), `jellyfin_relay.py`, `ssdp_relay.py`.
- **Kept:** watchdog, allow-lists, `config.h`; `register_identity()` shrinks to `add_netif(vlan, mac)`.

## Migration

Each phase is flashable on its own and has a rollback. Test setup is the switch-mirror `tcpdump` from Phase 1; a short DHCP lease on the test VLAN (temporarily, in Omada) makes renewal observable in minutes.

0. **Baseline.** Tag the repo and firmware as `single-netif-final` (rollback target for every later phase); capture reference Jellyfin and SSDP discovery traces.
1. **Fork hooks only, no behaviour change.** Add the select hook and exported symbols, move the module to `firmware/user-modules/`. Build is unchanged; discovery still works.
2. **One netif, one VLAN.** DHCP by lwIP, no swapping. Confirm the lease renews at T1.
3. **Second netif.** Both leases live and renewing, ARP correct on both VLANs, no address conflicts.
4. **Routing and multicast spike.** Source routing for broadcast, SSDP multicast joins and replies leave on the right VLAN.
5. **Relay rewrite** on socket pairs; test concurrent clients (the case that fails today).
6. **Retire** the old code; mark `orchestrator-design.md` superseded, rewrite the motivation in `multi-netif-future-work.md`; flash with the re-armed watchdog.

## Risks and open items

| Risk | Plan |
|---|---|
| Source routing for broadcast and multicast across same-link netifs | Phase 4 spike, before the relay rewrite |
| `network.LAN` may remove or recreate netifs on `active()` toggles (`eth_lwip_deinit` walks `netif_list`) | Check in phase 2; add netifs after `active(True)` and re-add on restart |
| lwIP timers (PendSV) versus the ISR dispatch table | Table is read-only after setup; recheck in phase 3 |
| lwIP accepts a unicast packet arriving on netif A that is addressed to netif B's IP (`ip4.c` "walking the list of configured netifs"), so VLANs are not isolated at the IP layer | Register a read-only `LWIP_HOOK_IP4_INPUT` that drops unicast whose destination is not the receiving netif's own IP. It mutates nothing, so it does not repeat the reverted auto-swap hook's mistake. Test with a crafted packet in phase 3 |
| RAM: a netif plus DHCP struct costs a few hundred bytes each | Negligible against 256 KB |
| DHCP at boot: no fallback if the server is down | Accepted; watchdog plus lwIP retry |

---

# As built (2026-10-15)

## What was built

| Where | What |
|---|---|
| Fork `ports/stm32/eth.c`, `eth.h` | A weak `eth_rx_netif_select()` the Ethernet interrupt calls for every frame (default: the stock netif), and `eth_netif_output` made non-static so extra netifs can share it as `linkoutput`. |
| Fork `ports/stm32/lwip_inc/lwipopts.h` | The VLAN hooks, plus `LWIP_HOOK_IP4_ROUTE_SRC` and `LWIP_HOOK_IP4_INPUT`; DHCP address conflict detection on; `MEMP_NUM_UDP_PCB` 21; `LWIP_INCOMING_PACKET_QUEUE_LEN` 16; `PBUF_POOL_SIZE` 32; ARP queueing on (8 per unresolved address). |
| Fork `extmod/modlwip.c` | The UDP/raw receive queue length made overridable (`#ifndef`). |
| `firmware/user-modules/vlan_relay/` | The module: the strong `eth_rx_netif_select()` (VLAN ID scan in the interrupt, drop on no match), the four lwIP hooks, and the Python API `init()`, `add_netif(vlan, mac, hostname)`, `join_group(vlan, group)`, `status(vlan)`, `stats()`. About 400 lines, with no mutable "current identity". |
| `prototype-micropython/relay.py` | The relay: allow-listed `ROUTES` and `PROTOCOLS`, one socket per relayed query bound to the target VLAN's own address, replies collected for the protocol's window, duplicates dropped, whole-loop error guard, status line every 60 s. |
| `prototype-micropython/boot_relay.py` | Deployed as `boot.py`; watchdog only if `/flash/wdt.on` exists. |
| `prototype-micropython/board_deploy.py` | Reliable file deploy (see `build-instructions.md`). |
| `prototype-micropython/tests/test_relay.py` | 14 host-side tests of `relay.py` with simulated sockets and clock, including a replay of the SSDP burst captured on the NAS. |

## Where the build differs from the design above

- **No `arp_keepalive`, no orchestrator, no mailbox, no IRQ critical section.** All of it existed to manage one shared identity.
- **`vlanrelay.init()`** stops the stock netif's DHCP client and brings it down; otherwise `network.LAN().active(True)` leaves a stray client under the hardware MAC (it showed up as a third device in Omada).
- **Query sockets are per query**, not per route: each relayed query gets its own socket on the target VLAN, so the reply port is the correlation key. Simpler and safer than the pending table sketched earlier.
- **The reply window is `MX + 0.5 s`** (MX capped at 5 s, default 3 s): servers answer at a random moment within MX and the relay's copy of the query starts a little after the client's.
- **Multicast joins are done at netif level** (`join_group`), once per client VLAN; sockets just bind `0.0.0.0:<port>`.
- **A loop guard** ignores queries whose source is one of the relay's own addresses.
- **Not done:** relaying `NOTIFY` announcements, and the reply cache. Both remain as listed below.

## Hardware results (2026-10-15, NUCLEO-F429ZI on the real network)

| Test | Result |
|---|---|
| Both netifs boot | Two DHCP clients with address conflict probing run in parallel: both VLANs bound 9 s after start, whole boot 14 s (the single-netif design took 30 s, sequentially). Same leases as before: `192.0.2.118`, `198.51.100.100`. |
| Both identities live at once | Ping to `192.0.2.118` from the PC: 8/8, 0.13 ms; the PC's ARP table shows `02:00:00:00:00:a9`. The old firmware answered only for whichever identity was current. |
| No stray client | The hardware-MAC client (`mpy-stm32`) no longer appears. |
| Interrupt dispatch | The per-netif receive counters grow on both VLANs; 0 isolation drops, so the read-only filter drops nothing legitimate. |
| Jellyfin through the relay | A broadcast query from the PC (relay routed Trusted to Trusted for the test) came back as one forwarded reply, the duplicate dropped. 6/6 rounds. |
| SSDP through the relay | All three distinct devices (two DSM entries and the Synology Media Server) forwarded, the three duplicates dropped. 6/6 rounds. This is the reply the TV needs and the old relay dropped. |
| Media server answer rate | A controlled loop of 15 searches sent by the board: 11 of 15 answered with the stock socket queue, 15 of 15 with the queue of 16 (the PC: 15 of 15 throughout). |
| Multicast over time | The relay in test mode answered an SSDP search from the PC every 4 minutes for 40 minutes: 11 of 11 returned all three devices. So the netif keeps its multicast group membership alive (the gateway's IGMP queries are answered, tagged for the right VLAN), which was an open question about snooping on the switch. |
| Concurrency | Searches sent at the same instant from 1 to 5 clients were all served completely (each client got all three devices, 0 lost); at 6 and above replies start to be lost (8 at once: 5 complete, 3 partial; 10: 4 complete). The same clients got every reply when asking the NAS directly, so the loss is on the board: the Ethernet DMA has only `RX_BUF_NUM` = 5 receive buffers (stock), and ten searches draw about 60 replies in a few milliseconds. A household sends one search at a time (the TV's retries are merged into one), so this is documented, not fixed; each extra buffer would cost 1.5 KB of RAM. |
| Real Kids_Media client | The LG TV on VLAN 237 (198.51.100.109): its SSDP search was relayed and all three devices forwarded back, its Jellyfin broadcast got a reply, and the TV lists both the DLNA and the Jellyfin server. |
| Resources | Heap about 66 KB free after collection with the relay running (about 84 KB before the receive pool was enlarged); no errors in the counters. |

## Problems found on the way, and the fixes

1. **lwIP allows only 4 UDP sockets (plus 1 for mDNS).** The DHCP client, mDNS and the relay's listening sockets used them all, so creating a reply socket failed with `ENOMEM` although RAM was plentiful. Pool raised to 21.
2. **MicroPython's UDP sockets queue only 4 datagrams and drop the rest silently.** One SSDP search draws five replies from the NAS within a millisecond (four DSM entries, then the media server), so the media server's reply, the one that matters, was the fifth and was lost. Queue raised to 16. This also affected the old relay and is the likeliest reason the TV never saw the NAS: it was a build limit, not a relay design flaw alone.
3. **Window too tight** (exactly MX): fixed with the margin above.
4. **Failed forwards were marked as done**, and a socket creation failure escaped the handler: both fixed, with regression tests.
5. **Flashing erases the Python filesystem, and `mpremote cp` cannot write it** (slow internal flash, 10 s timeout, orphaned FAT clusters): `board_deploy.py`.
6. **The relay read one datagram per socket per pass**, so a reply burst sat in lwIP's few receive buffers. It now drains every waiting datagram, and the receive buffer pool is 32 instead of 16.
7. **lwIP keeps only the last packet for an address whose MAC is still being resolved** (`ARP_QUEUEING 0`). The relay forwards a burst of replies to a client it usually has not spoken to for minutes. On a wired PC this does not bite (resolving takes about 0.3 ms, less than the relay needs between two forwards; a cold-cache test returned all three replies), but a Wi-Fi client in power-save can take tens of milliseconds to answer an ARP request, and then only the last reply of the burst would survive. ARP queueing (8 packets per unresolved address) is on as a precaution; it could not be tested with a power-saving client from the Trusted side.
8. **DHCP binds take about 10 s with address conflict probing**, over the old `ifconfig("dhcp")` hard limit of 10 s; the new relay waits for `status()` instead.

## Still open

- **A hardware test kit** for all of the above is in `prototype-micropython/tests/hardware/` (`README.md` there); the results here were produced with it or with its earlier versions.
- ~~Delivery to a real Kids_Media client~~ **Done (2026-10-15, morning).** The TV's search (198.51.100.109) was relayed to Trusted and all three SSDP devices, including the Synology Media Server, were forwarded back (`ssdp : query 198.51.100.109 -> VLAN 9`, `done: 3 reply(ies) forwarded`), and its Jellyfin broadcast got its reply; the TV shows both servers. Over the first night the board ran about six hours with no errors, a constant free heap (67,216 bytes) and no ping failures.
- **Address conflict test.** Put the board's last address on the PC (`sudo ip addr add 192.0.2.118/24 dev <interface>`), reset the board and check that it declines it and takes another within about 30 s (`status()` shows `acd_conflicts`). Needs root on the PC.
- **Watchdog for unattended running**: deploy `wdt.on` (see `build-instructions.md`).
- **`NOTIFY`**: passive listeners never see the NAS's announcements. Decide deliberately; relaying them would need its own allow-list entry.
- **Reply cache** (answer from a refreshed cache instead of forwarding each query, for sub-second discovery): not started, as agreed.
- **NAS side**: DSM's `ssdp` service still advertises a second, useless root device for the `macvlan-shim` address. It does not break the relay (all distinct devices are forwarded, and the TV lists both servers), and it was decided on 2026-10-15 to leave it as it is.
- **Git**: committed and pushed on 2026-10-15 (fork first, then the relay repo).
