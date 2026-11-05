#ifndef VLAN_RELAY_H
#define VLAN_RELAY_H

/*
 * Deliberately forward-declared rather than #including the full lwIP
 * headers here.
 *
 * This header gets pulled in from lwipopts.h itself, which lwIP includes
 * very early in its own bootstrap sequence -- before it's necessarily safe
 * to pull in headers that depend on opt.h/lwipopts.h being fully processed
 * first. Forward declarations sidestep that ordering problem; the actual
 * struct definitions are only needed inside vlan_relay.c, where normal lwIP
 * headers are included in the right order.
 */
struct netif;
struct eth_hdr;
struct eth_vlan_hdr;
struct pbuf;
struct eth_addr;
struct ip4_addr;

/* u16_t / s32_t come from lwIP's arch.h, a leaf header that is safe this
 * early. */
#include "lwip/arch.h"

/* LWIP_HOOK_VLAN_CHECK: accept a tagged frame only if its VLAN ID is the
 * one this netif belongs to. */
int vlan_relay_check(struct netif *netif, struct eth_hdr *ethhdr,
    struct eth_vlan_hdr *vlan);

/* LWIP_HOOK_VLAN_SET: the VLAN ID of the sending netif (always tagged). */
s32_t vlan_relay_set(struct netif *netif, struct pbuf *p,
    const struct eth_addr *src, const struct eth_addr *dst,
    u16_t eth_type);

/* LWIP_HOOK_IP4_ROUTE_SRC: the netif that owns the source address, or NULL
 * to fall back to lwIP's own routing. */
struct netif *vlan_relay_route_src(const struct ip4_addr *src,
    const struct ip4_addr *dest);

/* LWIP_HOOK_IP4_INPUT: non-zero (packet freed) for unicast addressed to a
 * different netif's IP. Read-only; never changes any state. */
int vlan_relay_ip4_input(struct pbuf *p, struct netif *inp);

#endif // VLAN_RELAY_H
