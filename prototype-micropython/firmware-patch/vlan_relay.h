#ifndef VLAN_RELAY_H
#define VLAN_RELAY_H

/*
 * Deliberately forward-declared rather than #including the full lwIP
 * headers (lwip/pbuf.h, lwip/prot/ethernet.h, etc.) here.
 *
 * This header gets pulled in from lwipopts.h itself, which lwIP
 * includes very early in its own bootstrap sequence -- before it's
 * necessarily safe to pull in headers that themselves depend on
 * opt.h/lwipopts.h being fully processed first. Forward declarations
 * sidestep that ordering problem entirely; the actual struct
 * definitions are only needed inside vlan_relay.c, where normal lwIP
 * headers are included in the right order.
 */
struct netif;
struct eth_hdr;
struct eth_vlan_hdr;
struct pbuf;
struct eth_addr;

/* u16_t / s32_t come from lwIP's arch.h, which IS safe to be available
 * this early (it's a leaf header with no dependency on opt.h). If the
 * build fails here with "unknown type" errors, that assumption needs
 * revisiting -- see prototype-micropython/PHASE1-BASELINE.md for where
 * to log build issues as they come up. */
#include "lwip/arch.h"

int vlan_relay_check(struct netif *netif, struct eth_hdr *ethhdr,
    struct eth_vlan_hdr *vlan);

s32_t vlan_relay_set(struct netif *netif, struct pbuf *p,
    const struct eth_addr *src, const struct eth_addr *dst,
    u16_t eth_type);

int vlan_relay_ip4_input_hook(struct pbuf *p, struct netif *inp);

#endif // VLAN_RELAY_H
