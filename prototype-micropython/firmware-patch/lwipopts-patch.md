# lwipopts.h change (lives in the MicroPython fork)

This change is no longer a patch applied by hand. It is a commit on the
`relay/v1.28.0` branch of the MicroPython fork
(`https://github.com/atihauber/micropython`), which this repo pins as
the git submodule `firmware/micropython` -- see `build-instructions.md`.
`git -C firmware/micropython diff v1.28.0 HEAD` shows it. This file keeps
the rationale and history; the code itself is in the fork.

What it does, in `ports/stm32/lwip_inc/lwipopts.h` before the
`lwipopts_common.h` include: define `ETHARP_SUPPORT_VLAN 1`, include
`vlan_relay.h`, and register `LWIP_HOOK_VLAN_CHECK` /
`LWIP_HOOK_VLAN_SET` to `vlan_relay_check` / `vlan_relay_set`. It
touches the STM32 port's opts file only, not the shared
`extmod/lwip-include/lwipopts_common.h`.

**REVISION NOTE (2026-07-18):** the `LWIP_HOOK_IP4_INPUT` line
previously in this change was REMOVED, not just had its C function
emptied out -- see `docs/orchestrator-design.md`.

## Why here, not the common file

- Keeps the patch scoped to the STM32 port only -- other ports (ESP32,
  RP2, etc.) are untouched.
- `vlan_relay.h`/`vlan_relay.c` need to be on the STM32 port's include
  path and build sources anyway (see build-instructions.md), so
  including the header from the STM32-specific opts file keeps
  everything co-located.

## Note on PBUF_LINK_HLEN

lwIP's `opt.h` automatically increases `PBUF_LINK_HLEN` from 14 to 18
bytes when `LWIP_HOOK_VLAN_SET` is defined (accounts for the extra
4-byte 802.1Q tag on outgoing packets). This happens automatically --
no manual change needed, just noting it here so it's not a mystery if
buffer-size-related behavior changes after this patch.

## Note on LWIP_HOOK_IP4_INPUT (added 2026-07-17, REVERTED 2026-07-18)

This hook briefly existed to let the relay receive unicast/multicast
traffic for ANY registered identity, not just whichever one was
currently active on the netif. It was implemented, build-tested, and
confirmed working -- see `docs/sequence-ip4-input-autoswap-planned.puml`
(now marked superseded) for the original design.

**It was reverted the following day** in favor of the orchestrator
design (`docs/orchestrator-design.md`) -- the hook made RX a second
writer of shared identity state alongside the TX path, which was
judged structurally risky even after a real bug in it (mailbox/MAC-IP
desync) was found and fixed. The orchestrator achieves the same
practical result (reliable reception regardless of prior identity)
by having a single component hold the correct identity for as long as
a reply is expected, rather than reactively swapping on arrival.

This section is left here as a historical record, matching this
project's general practice of marking superseded designs rather than
deleting them -- the `#define LWIP_HOOK_IP4_INPUT(...)` line is NOT
part of the current patch (see the REVISION NOTE at the top of this
file).

## Current state of the fork's changes (2026-10-15)

The fork (`relay/v1.28.0`) now carries more than the VLAN hooks described
above; all of it is in `ports/stm32/lwip_inc/lwipopts.h` unless noted. The
reasons are in `docs/multi-netif-architecture.md` ("As built").

- The VLAN hooks (`LWIP_HOOK_VLAN_CHECK`, `LWIP_HOOK_VLAN_SET`) now delegate to
  the per-netif module; no `LWIP_HOOK_IP4_INPUT` auto-swap any more. A new,
  read-only `LWIP_HOOK_IP4_INPUT` only drops unicast addressed to another
  netif's IP, and `LWIP_HOOK_IP4_ROUTE_SRC` routes by source address.
- DHCP address conflict detection on (`LWIP_DHCP_DOES_ACD_CHECK`), set after the
  common header, which turns it off unconditionally.
- `MEMP_NUM_UDP_PCB` 21 (stock: 4 + 1) and `LWIP_INCOMING_PACKET_QUEUE_LEN` 16
  (stock: 4, hard-coded in `extmod/modlwip.c`, made overridable there).
- `ports/stm32/eth.c`, `eth.h`: a weak `eth_rx_netif_select()` hook in the
  receive interrupt, and `eth_netif_output` made non-static.

`git -C firmware/micropython diff v1.28.0` shows all of it.
