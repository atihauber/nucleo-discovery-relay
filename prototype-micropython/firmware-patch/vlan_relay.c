/*
 * VLAN hook implementation for the discovery relay.
 *
 * Enables a single netif to accept and originate 802.1Q-tagged frames
 * for TWO whitelisted VLANs (Trusted + Kids), rather than the more
 * common single-VLAN-per-netif pattern most lwIP VLAN examples assume.
 *
 * Hook signatures confirmed against lwIP source
 * (src/netif/ethernet.c, src/include/lwip/opt.h):
 *
 *   LWIP_HOOK_VLAN_CHECK(netif, ethhdr, vlan)
 *     -> called on receive of a tagged frame.
 *     -> return non-zero to accept, 0 to drop.
 *
 *   LWIP_HOOK_VLAN_SET(netif, p, src, dst, eth_type)
 *     -> called on transmit.
 *     -> return >= 0 to tag with that value (PCP in upper bits, VID in
 *        lower 12 bits -- we only use VID, PCP is always 0).
 *     -> return < 0 to send untagged (never used in this design; we
 *        always retag outgoing packets to the *other* whitelisted VLAN).
 */

#include "lwip/opt.h"
#include "lwip/netif.h"
#include "lwip/prot/ethernet.h"
#include "netif/ethernet.h"

#include "vlan_relay.h"

/* Configure these to match the Omada trunk port config on Port 5.
 * See docs/vlan-hook-design.md and hardware/wiring-notes.md in the
 * project repo for the switch-side configuration these must match. */
#define VLAN_ID_TRUSTED   9
#define VLAN_ID_KIDS      237

/*
 * Accept only frames tagged for one of our two whitelisted VLANs.
 * Everything else -- including untagged frames, which land on the
 * dead-end native VLAN and never reach this hook at all -- is dropped.
 *
 * This is the "narrow allow-list" behavior documented in
 * docs/protocol-notes.md: at the VLAN layer we accept both VLANs, but
 * the actual protocol-matching (Jellyfin/SSDP payload filtering) is a
 * separate, later stage -- this hook only decides "is this frame even
 * worth handing to the netif at all."
 */
int
vlan_relay_check(struct netif *netif, struct eth_hdr *ethhdr,
    struct eth_vlan_hdr *vlan) {
    LWIP_UNUSED_ARG(netif);
    LWIP_UNUSED_ARG(ethhdr);

    u16_t vlan_id = VLAN_ID(vlan);

    if (vlan_id == VLAN_ID_TRUSTED || vlan_id == VLAN_ID_KIDS) {
        return 1;
    }
    return 0;
}

/*
 * Called on every outgoing packet. The actual "which VLAN should this
 * go out on" decision is made by relay_core.c (not yet implemented --
 * this is Phase 1 scaffolding) based on which VLAN the corresponding
 * inbound packet arrived on. For now, this stub always tags with
 * VLAN_ID_KIDS as a placeholder so the build compiles and basic
 * tagged-transmit behavior can be tested in isolation before the real
 * relay logic exists.
 *
 * TODO(phase1): wire this up to relay_core's actual VLAN-swap decision
 * once the receive path is confirmed working.
 */
s32_t
vlan_relay_set(struct netif *netif, struct pbuf *p,
    const struct eth_addr *src, const struct eth_addr *dst,
    u16_t eth_type) {
    LWIP_UNUSED_ARG(netif);
    LWIP_UNUSED_ARG(p);
    LWIP_UNUSED_ARG(src);
    LWIP_UNUSED_ARG(dst);
    LWIP_UNUSED_ARG(eth_type);

    return VLAN_ID_KIDS;
}
