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

## Reply cache (added 2026-10-15)

The relay answers Kids_Media searches from memory instead of forwarding each one and waiting for the NAS. Built in `prototype-micropython/reply_cache.py` (pure logic, host-tested) and used by `relay.py`.

**Rules**
- **What is kept:** the NAS's own replies, verbatim, keyed by (search type, USN, VLAN), but only if the reply's description URL (`LOCATION`) points at an address in `SSDP_ALLOW` (`192.0.2.30:50001`, the Synology Media Server). That one list is the policy for which devices Kids may see, and it applies in live mode too: the two DSM "root device" entries (including the `macvlan-shim` one) are never forwarded, cached or announced. Jellyfin's JSON reply is cached the same way (any JSON reply).
- **Answering:** with a warm cache a Kids search is answered at once from memory and nothing is sent to the NAS. `ssdp:all` returns every entry, a specific type returns just its entry, and a type the NAS does not have (DIAL, Belkin) returns nothing immediately instead of holding a socket open for the whole MX window. A cold cache (just booted, or the server silent) forwards live exactly as before and learns from the replies, so nothing breaks while it fills.
- **Refreshing:** every 5 minutes the relay asks each server VLAN for everything (`ssdp:all`, and the Jellyfin broadcast) from that VLAN's own address, like a client would. A refresh that finds nothing is retried after 30 s.
- **Expiry:** freshness is per device (the `uuid:` part of the USN), not per entry: any reply or announcement from the device refreshes all its entries, and a device not heard from for two cycles (11 minutes) is dropped with all its entries, a `byebye` announced for each. Per-entry expiry was a bug, found on 2026-12-29 while looking into VLC on a phone on Kids_Media no longer listing the NAS (whether it caused that incident is not known; the relay keeps no log): a refresh burst is 10 datagrams within a millisecond for 5 receive buffers, so one entry could be lost in two refreshes running while its siblings arrived, and it then expired alone. Its `byebye` made VLC drop the whole server (VLC removes a server on any `byebye` for its device), and the warm cache answered VLC's only search type, `MediaServer:1`, with nothing until a later refresh caught it. Entries are tagged with the VLAN they were learned on and only served to client VLANs whose route allows that VLAN.
- **Passive updates:** the NAS's own `NOTIFY ssdp:alive` refreshes the device's entries (an allowed entry the cache does not know triggers an early refresh, at most every 20 s), and its `ssdp:byebye` removes the device at once. The relay therefore joins the SSDP group on the server VLAN as well. Announcements from client VLANs, or from the relay itself, are never used.
- **Announcing:** each cached device is announced into the client VLANs with `NOTIFY ssdp:alive` (our own `max-age=1800`, the cached `LOCATION`, `NT` and `USN`) every 10 minutes and shortly after it is learned, and with `ssdp:byebye` when it expires or the NAS says goodbye, so clients that only listen find the NAS. Two datagrams per pass of the main loop, so a burst never blocks the relay.
- **Switches:** `CACHE`, `ANNOUNCE`, `SSDP_ALLOW`, `CACHE_REFRESH_MS`, `ANNOUNCE_MS` in `relay.py`. `relay.run(cache=False)` restores pure live forwarding.

**Results on the board (2026-10-15)**

| Test | Result |
|---|---|
| Latency | Jellyfin 1 ms, `upnp:rootdevice` 2 ms, all six `ssdp:all` entries within 2-4 ms (measured from the PC). Before: the media server's reply arrived anywhere from instantly to about a second after the search (up to MX). |
| Learning | First refresh 3-5 s after boot: Jellyfin 1 reply, SSDP 12 replies (each device answers twice) kept as 6 entries; the two DSM entries filtered. |
| The real TV | Its searches (198.51.100.109) were answered from the cache: replies for the media-server types, an immediate empty answer for the types the NAS lacks. Confirmed by eye on 2026-10-15: the TV's list of servers appears instantly. |
| Announcements | Six `ssdp:alive` (one per cached entry) with the right `NT`, `USN`, `LOCATION` and `max-age`, seen from a PC listening on the group. |
| Burst limit | Kids searches no longer make the NAS answer, so the Ethernet receive-ring limit found earlier (6 or more simultaneous searches) only affects the refresh. |
| Tests | 19 cache tests (cold, warm, per-type answers, retry merging, expiry and byebye, refresh, empty refresh, NOTIFY in and out, announcements, Jellyfin, route isolation, cache off) and the 14 relay tests, all on the host. A 20th cache test (2026-12-29) covers a datagram lost in two refreshes running. |

**Two problems found while building it**
1. **The 30 KB `relay.py` fragmented the board's heap when compiled there**: a 2 KB receive buffer could not be allocated although 51 KB were free (`memory allocation failed, allocating 2049 bytes` every few seconds). The relay now ships precompiled (`.mpy`, `deploy.sh`), reads datagrams into a 1 KB buffer, and retries once after a collection. With that: no errors, a constant 51 KB free.
2. **A software reset left the board dead**, which looked like a firmware problem and would have made an armed watchdog harmful. It was caused by the debugger sessions used for development (see `prototype-micropython/build-instructions.md`, "Resets"); once the debug state is cleared, `machine.reset()` and a watchdog reset both recover the relay in about 15 s. `clear_debug.py` does it.

## Heartbeat to Home Assistant (added 2026-10-15)

So that a dead relay shows up on the family dashboard instead of as a TV that quietly stops listing the media servers, the relay publishes an MQTT heartbeat to a Mosquitto broker on the NAS. Built in `prototype-micropython/heartbeat.py` (host-tested, 6 tests) and driven from `relay.py`'s main loop. The broker, the Home Assistant side and the reasoning live in home-infra `docs/50-platform-operations/service-availability/mqtt-broker.adoc`.

- **What it sends:** `online` (retained) on topic `homeinfra/discovery-relay/status` every 60 s. The broker holds an MQTT last will `offline` (retained) for the topic and publishes it when the connection dies without a DISCONNECT (power loss, crash, cable pulled). Home Assistant additionally expires the sensor after 180 s, which covers a board that hangs with its connection still up.
- **Network:** the relay connects from its Trusted netif to the NAS (192.0.2.30:1883), the same VLAN as the NAS, so no firewall rule is involved. The Kids_Media netif never touches the broker.
- **Truthful signal:** the heartbeat is sent from inside the relay's loop, and only while every VLAN has a lease (`healthy`). A hung loop stops sending, and so does a relay that lost a lease. A timer running beside the loop would have kept saying `online`.
- **It must not hurt the relay:** every socket call has a one-second timeout, a failure closes the connection and retries after 30 s, and nothing raises into the loop. A dead broker costs one short stall per retry. MQTT 3.1.1, QoS 0, publish-only, three packets built by hand: the library client has no connect timeout.
- **Credentials:** `/flash/mqtt.json`, written by `deploy.sh` from the `pass` store; the repo holds none. The account can only write the one status topic, so a stolen board password buys nothing else.
- **Switches:** none in `relay.py`; no `mqtt.json`, no heartbeat. `INTERVAL_MS`, `KEEPALIVE_S`, `CONNECT_TIMEOUT_S`, `RETRY_MS` in `heartbeat.py`.
- **Verified (2026-10-15):**
  - *Packets:* against a real Mosquitto 2.1.2: accepted, retained `online` received by a reader, `offline` delivered when the connection is aborted without a DISCONNECT.
  - *On the board, broker up:* heartbeat sent within about 35 s of boot (after both leases), `mqtt up sent=1 fail=0` in the status line, 48 KB heap free (the same as without MQTT), cache and announcements unchanged. The board's reset left its connection open without a DISCONNECT, so the broker published the last will (`offline`, retained) and the next boot's `online` replaced it: seen by a reader as `offline` then `online`.
  - *On the board, broker unreachable* (`mqtt.json` pointed at an unused address for 2 minutes): no errors, retries counted (`mqtt down sent=0 fail=2`), 250 of 250 pings answered with a worst round trip of 0.76 ms, heap steady. The relay's UDP sockets are unaffected by the one-second connect stall because lwIP keeps receiving while the main loop waits.
  - *Not tested:* a Kids_Media search during a connect stall (the stall is at most 1 s per 30 s and the 16-deep UDP queue absorbs a normal burst), and the dashboard's full chain, which belongs to the home-infra docs.

## RAM log (added 2026-12-29)

Added after an incident that could not be explained: VLC on a phone on Kids_Media stopped listing the NAS, and the only record of what the relay did was the serial console, which nothing captures. The heartbeat says the relay is alive, not what it answered.

- **What is kept:** a 4 KB ring buffer in RAM (`prototype-micropython/ramlog.py`), lines of `<uptime s> <message>`. Nothing goes to flash, so a reset clears it; the first line after a reset is `boot: reset cause ...` (`pwron_reset`, `wdt_reset`, `soft_reset`, ...), so the log still tells whether the relay restarted.
- **What goes in:** every client search with its type and its answer (`ssdp: query 198.51.100.60 device:MediaServer:1 -> cache, 1 of 1 sent`, or `-> VLAN 9 live` and `done live, N forwarded`), every cache change (`cache +` learned, `cache -` expired, `byebye from` the NAS), a refresh that got no answer, lease changes on either VLAN, MQTT up/down, errors, and the status line every 3 hours. The console still prints everything as before.
- **Repeats are merged** (`note()`): the same message within an hour is only counted; one that keeps coming is written once an hour with `[also Nx since the previous line]`, one that stops gets `[repeated Nx, last S s ago]`. The outcome is part of the message, so a search that starts getting 0 replies is written at once. A TV searching every minute for five types costs about five lines an hour, so 4 KB holds a few hours; the real figure depends on how many devices search.
- **Heap:** the buffer is one block taken at start-up and written in place (no reallocation, so no fragmentation). If less than 24 KB of heap would be left, it halves (down to 2 KB); the `boot:` line says what it got, the status line shows heap free.
- **Live state** (`state` request): the status line, every cache entry with its age, every client seen (queries, last seen) and the log's fill. Built only when asked.
- **Reading:** `prototype-micropython/relay_log.py` from any machine on Trusted (`--state`, `--log`, `--host`, `--raw`). It finds the relay by its fixed Trusted MAC in the neighbour table, or by a broadcast probe; times are worked out from the uptime the relay reports.
- **Endpoint:** UDP `LOG_PORT` 7365 on all netifs, but answered only for sources in `LOG_VLANS` (Trusted), never for the relay's own addresses, at most `LOG_RATE` (20) answers a second, up to `LOG_CHUNK` (1100) bytes each. Read-only, no credentials. It is not a relayed protocol and is not in `PROTOCOLS`. The log names Kids_Media devices by address, which is why Kids_Media cannot read it. `LOG_PORT = None` turns the endpoint off; the log is still kept.
- **Tested:** 11 host tests (`tests/test_log.py`: ring and wrap, uptime, merging, heap guard, a failing log never stopping the relay, what the relay writes, Trusted-only and rate limit, the reader reassembling a wrapped log), and the reader over real UDP on localhost against the relay code.
- **On the board (2026-12-29): 16 KB broke the relay.** The first deploy had a 16 KB buffer; once running, 22 KB of heap was left (48 KB before the log), and fragmented. Every received datagram needs a fresh 1 KB block (`recvfrom` allocates its buffer; this lwIP binding has no `recvfrom_into`), and from 11:35 most refreshes could not read the NAS's answers: 625,000 errors in 3.6 hours, counted on a path that did not log yet. The log itself showed the pattern: every refresh between two expiries failed ("got no answer", about 100 an hour), the cache expired exactly 11 minutes after it was last filled, and a refresh 8 s later succeeded, because expiring the entries had freed a block. Each expiry announced a byebye, so VLC dropped the NAS for about 8 s every 11 minutes. The `MIN_FREE` check runs at start-up, before the leases, sockets and MQTT take their share, so it let 16 KB through. Now: 4 KB (about 37 KB of heap expected), at most 32 merged messages, every error path logs (constant text where memory may be short), and after `SHED_AFTER` (10) failed receive allocations within a status minute the log frees its buffer (`shed()`) and the state dump says `OFF: shed: ...`. Verified on the board: answers come from the relay's Trusted address, and `relay_log.py` finds the relay from the ZBook. To check after the next deploy: heap free, that the cache no longer expires every 11 minutes (no `cache -` lines while the NAS is up), and finding the relay from the Beelink.

## Boot without an Ethernet link (fixed 2026-12-29)

`lan.active(True)` waits at most 10 s for a link (`PHY_INIT_TIMEOUT_MS` in `ports/stm32/eth.c`) and then raises `ETIMEDOUT`. `boot.py` did not catch it, so a board that booted with no link (seen when the board was moved with its network cable out; a switch that comes up after the board after a power cut or an update would do the same) stopped at the REPL, the relay never started, and nothing brought it back. `boot_relay.py` now retries every 5 s and prints each attempt; the watchdog is armed only after the link is up, so the wait cannot trip it.

## Still open

- **A hardware test kit** for all of the above is in `prototype-micropython/tests/hardware/` (`README.md` there); the results here were produced with it or with its earlier versions.
- ~~Delivery to a real Kids_Media client~~ **Done (2026-10-15, morning).** The TV's search (198.51.100.109) was relayed to Trusted and all three SSDP devices, including the Synology Media Server, were forwarded back (`ssdp : query 198.51.100.109 -> VLAN 9`, `done: 3 reply(ies) forwarded`), and its Jellyfin broadcast got its reply; the TV shows both servers. Over the first night the board ran about six hours with no errors, a constant free heap (67,216 bytes) and no ping failures.
- **Address conflict test.** Put the board's last address on the PC (`sudo ip addr add 192.0.2.118/24 dev <interface>`), reset the board and check that it declines it and takes another within about 30 s (`status()` shows `acd_conflicts`). Needs root on the PC.
- **Watchdog for unattended running**: now known to work (a 2 s test watchdog brought the relay back in about 15 s), provided no debugger session has left the chip halting at reset (see "Resets" in `build-instructions.md`). Arm it by deploying `wdt.on`; an armed watchdog cannot be stopped, so only do it when you are done developing.
- ~~`NOTIFY` and the reply cache~~ **Done (2026-10-15)**, see "Reply cache" above.
- **NAS side**: DSM's `ssdp` service still advertises a second, useless root device for the `macvlan-shim` address. It does not break the relay (all distinct devices are forwarded, and the TV lists both servers), and it was decided on 2026-10-15 to leave it as it is.
- **Git**: committed and pushed on 2026-10-15 (fork first, then the relay repo).
