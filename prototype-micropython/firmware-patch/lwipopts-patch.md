# lwipopts.h patch

**REVISION NOTE (2026-07-18):** the `LWIP_HOOK_IP4_INPUT` line
previously in this patch has been REMOVED, not just had its C function
emptied out -- see `docs/orchestrator-design.md`. If you applied an
earlier version of this patch with that line present, remove it from
your `lwipopts.h` too; leaving a stale `#define` pointing at a
function that no longer exists will fail to compile.

Apply this to `ports/stm32/lwip_inc/lwipopts.h` in the MicroPython
source tree (NOT the shared `extmod/lwip-include/lwipopts_common.h` --
that file is shared across all ports and should stay untouched).

Insert before the line `#include "extmod/lwip-include/lwipopts_common.h"`:

```c
// --- VLAN relay project: enable 802.1Q tagged frame support ---
#define ETHARP_SUPPORT_VLAN              1
#include "vlan_relay.h"
#define LWIP_HOOK_VLAN_CHECK(netif, ethhdr, vlan) \
    vlan_relay_check(netif, ethhdr, vlan)
#define LWIP_HOOK_VLAN_SET(netif, p, src, dst, eth_type) \
    vlan_relay_set(netif, p, src, dst, eth_type)
// --- end VLAN relay project ---
```

Resulting file should look like:

```c
#ifndef MICROPY_INCLUDED_STM32_LWIP_LWIPOPTS_H
#define MICROPY_INCLUDED_STM32_LWIP_LWIPOPTS_H
#include STM32_HAL_H
#define LWIP_NETIF_EXT_STATUS_CALLBACK  1
#define LWIP_LOOPIF_MULTICAST           1
#define LWIP_LOOPBACK_MAX_PBUFS         8
#define LWIP_IPV6                       0
#define LWIP_RAND() rng_get()

// --- VLAN relay project: enable 802.1Q tagged frame support ---
#define ETHARP_SUPPORT_VLAN              1
#include "vlan_relay.h"
#define LWIP_HOOK_VLAN_CHECK(netif, ethhdr, vlan) \
    vlan_relay_check(netif, ethhdr, vlan)
#define LWIP_HOOK_VLAN_SET(netif, p, src, dst, eth_type) \
    vlan_relay_set(netif, p, src, dst, eth_type)
// --- end VLAN relay project ---

#if defined(STM32N6)
#define MEM_SIZE                        (64 * 1024)
#define PBUF_POOL_SIZE                  (32)
#define TCP_MSS                         (1460)
#define TCP_WND                         (16 * TCP_MSS)
#define TCP_SND_BUF                     (16 * TCP_MSS)
#define MEMP_NUM_TCP_SEG                (64)
#endif
// Include common lwIP configuration.
#include "extmod/lwip-include/lwipopts_common.h"
extern uint32_t rng_get(void);
#endif // MICROPY_INCLUDED_STM32_LWIP_LWIPOPTS_H
```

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

## Note on LWIP_HOOK_IP4_INPUT (added 2026-07-17)

This hook is what lets the relay receive unicast/multicast traffic for
ANY registered identity, not just whichever one is currently active on
the netif -- see `docs/sequence-ip4-input-autoswap-planned.puml` for
the full design and `vlan_relay_ip4_input_hook()`'s own comments in
`vlan_relay.c` for implementation notes. Broadcast traffic
(255.255.255.255, e.g. Jellyfin's discovery protocol) already worked
without this hook; it specifically closes the gap for SSDP's multicast
replies and any future non-broadcast protocol.

**Not yet build-tested as of this note being added** -- if the build
fails on this specific include/hook, that's the first place to look,
not the existing VLAN hooks (which were separately validated already).
