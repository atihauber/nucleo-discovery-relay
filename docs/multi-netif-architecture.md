# Multi-netif architecture

**Status: DESIGN PROPOSED (2026-10-14), not implemented.** Supersedes the single-netif orchestrator (`orchestrator-design.md`) once built. Tracked in the private tracker's issues #2 (the rewrite, with the phase checklist) and #1 (DHCP address-conflict detection and success check, which the rewrite alone does not fix), and by the Hobby-board ticket "Relay: multi-netif rewrite + MicroPython fork on GitHub (winter project)". Component diagram: `component-diagram-multi-netif.puml`.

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
