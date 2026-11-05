/*
 * VLAN relay module: one lwIP netif per VLAN identity.
 *
 * Design: docs/multi-netif-architecture.md. In short, every VLAN the relay
 * serves gets its own struct netif with its own MAC address and its own DHCP
 * client (so lwIP renews, rebinds and conflict-checks each lease itself), all
 * sharing the one Ethernet MAC/DMA. The Ethernet receive interrupt picks the
 * netif for each frame from its 802.1Q VLAN ID (eth_rx_netif_select), the
 * transmit hook tags each frame with the sending netif's VLAN, and routing
 * is by source address, so a socket bound to a VLAN's IP sends on that VLAN.
 *
 * There is no mutable "current identity" any more: nothing here is written
 * after a netif has been added, except lwIP's own state, so the interrupt
 * and foreground code do not race on shared data of ours.
 *
 * lwIP hook signatures confirmed against the lwIP source in the fork
 * (src/netif/ethernet.c, src/core/ipv4/ip4.c, src/include/lwip/opt.h).
 */

#include <stddef.h>
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>

#include "py/obj.h"
#include "py/runtime.h"
#include "py/mphal.h"
#include "py/mperrno.h"
#include "irq.h"

#include "lwip/opt.h"
#include "lwip/err.h"
#include "lwip/netif.h"
#include "lwip/pbuf.h"
#include "lwip/prot/ethernet.h"
#include "netif/ethernet.h"
#include "lwip/etharp.h"
#include "lwip/ip4_addr.h"
#include "lwip/prot/ip4.h"
#include "lwip/dhcp.h"
#include "lwip/acd.h"
#include "lwip/igmp.h"

#include "eth.h"
#include "vlan_relay.h"
#include "config.h"

#if VLAN_RELAY_DEBUG_PRINTS
#define DBG_PRINTF(...) printf(__VA_ARGS__)
#else
#define DBG_PRINTF(...) do { } while (0)
#endif

/* The shared transmit function of the stock Ethernet driver (made non-static
 * in the fork's eth.c). netif->state must be &eth_instance. */
extern err_t eth_netif_output(struct netif *netif, struct pbuf *p);

typedef struct {
    /* Written last, under raise_irq_pri(), by add_netif(); read by the
     * Ethernet interrupt. Everything else in the slot is complete before it
     * is set. */
    bool in_use;
    int32_t vlan_id;
    struct netif netif;
    struct dhcp dhcp;
    char hostname[VLAN_RELAY_HOSTNAME_LEN];
    volatile uint32_t rx_frames; /* frames the interrupt dispatched here */
} relay_netif_t;

static relay_netif_t relays[VLAN_RELAY_MAX_NETIFS];
static volatile uint32_t rx_unmatched;   /* frames with no netif: dropped */
static volatile uint32_t rx_isolation;   /* unicast for another netif's IP */
static const uint8_t *pending_mac;       /* handed to relay_netif_init() */

static relay_netif_t *
by_netif(const struct netif *netif) {
    for (int i = 0; i < VLAN_RELAY_MAX_NETIFS; i++) {
        if (relays[i].in_use && &relays[i].netif == netif) {
            return &relays[i];
        }
    }
    return NULL;
}

static relay_netif_t *
by_vlan(int32_t vlan_id) {
    for (int i = 0; i < VLAN_RELAY_MAX_NETIFS; i++) {
        if (relays[i].in_use && relays[i].vlan_id == vlan_id) {
            return &relays[i];
        }
    }
    return NULL;
}

/* ------------------------------------------------------------------ */
/* Receive: choose the netif for a frame (called from the Ethernet ISR) */
/* ------------------------------------------------------------------ */

/*
 * Overrides the weak default in the fork's eth.c. Runs inside the Ethernet
 * interrupt for every frame, so it only reads the frame header and scans a
 * small table. A frame that is untagged, or tagged for a VLAN without a
 * netif, is dropped before any pbuf is allocated.
 */
struct netif *
eth_rx_netif_select(eth_t *self, size_t len, const uint8_t *buf) {
    (void)self;
    /* dst(6) src(6) TPID(2) TCI(2): the TPID is 0x8100 for 802.1Q. */
    if (len >= 18 && buf[12] == 0x81 && buf[13] == 0x00) {
        int32_t vid = ((buf[14] & 0x0F) << 8) | buf[15];
        for (int i = 0; i < VLAN_RELAY_MAX_NETIFS; i++) {
            relay_netif_t *r = &relays[i];
            if (r->in_use && r->vlan_id == vid) {
                r->rx_frames++;
                return &r->netif;
            }
        }
    }
    rx_unmatched++;
    return NULL;
}

/* Accept a tagged frame only if it belongs to this netif's VLAN. */
int
vlan_relay_check(struct netif *netif, struct eth_hdr *ethhdr,
    struct eth_vlan_hdr *vlan) {
    LWIP_UNUSED_ARG(ethhdr);
    relay_netif_t *r = by_netif(netif);
    return r != NULL && (int32_t)VLAN_ID(vlan) == r->vlan_id;
}

/* Transmit: tag every frame with the sending netif's VLAN. This covers
 * lwIP's own background traffic (ARP, DHCP, IGMP, ACD probes) as well as
 * socket sends, with no per-send state to set. PCP is always 0. */
s32_t
vlan_relay_set(struct netif *netif, struct pbuf *p,
    const struct eth_addr *src, const struct eth_addr *dst,
    u16_t eth_type) {
    LWIP_UNUSED_ARG(p);
    LWIP_UNUSED_ARG(src);
    LWIP_UNUSED_ARG(dst);
    LWIP_UNUSED_ARG(eth_type);
    relay_netif_t *r = by_netif(netif);
    return r != NULL ? r->vlan_id : -1; /* -1: untagged, a dead end */
}

/* ------------------------------------------------------------------ */
/* IP layer hooks                                                       */
/* ------------------------------------------------------------------ */

/*
 * Stock lwIP chooses the output netif by destination subnet only, so a
 * limited broadcast or a multicast would leave on no usable netif. A socket
 * bound to a VLAN's IP address passes that address as `src`; return the
 * netif that owns it. NULL (no source, or not ours) falls back to lwIP's
 * normal routing, which is right for unicast to a directly connected subnet.
 */
struct netif *
vlan_relay_route_src(const struct ip4_addr *src, const struct ip4_addr *dest) {
    LWIP_UNUSED_ARG(dest);
    if (src == NULL || ip4_addr_isany(src)) {
        return NULL;
    }
    for (int i = 0; i < VLAN_RELAY_MAX_NETIFS; i++) {
        relay_netif_t *r = &relays[i];
        if (r->in_use && netif_is_up(&r->netif) && netif_is_link_up(&r->netif)
            && ip4_addr_eq(src, netif_ip4_addr(&r->netif))) {
            return &r->netif;
        }
    }
    return NULL;
}

/*
 * lwIP accepts a unicast packet that arrives on netif A but is addressed to
 * netif B's IP (it walks the whole netif list), which would let a host on one
 * VLAN reach the relay's address on another. Drop exactly that case. This
 * hook only reads, and only frees the packet it consumes; it never touches
 * any shared state, unlike the receive-side identity swap it replaces.
 * Broadcast, multicast and the DHCP replies a netif without an address yet
 * must accept are untouched: they never match another netif's configured IP.
 */
int
vlan_relay_ip4_input(struct pbuf *p, struct netif *inp) {
    if (p->len < sizeof(struct ip_hdr)) {
        return 0;
    }
    const struct ip_hdr *iph = (const struct ip_hdr *)p->payload;
    ip4_addr_t dest;
    ip4_addr_copy(dest, iph->dest);
    for (int i = 0; i < VLAN_RELAY_MAX_NETIFS; i++) {
        relay_netif_t *r = &relays[i];
        if (r->in_use && &r->netif != inp
            && !ip4_addr_isany_val(*netif_ip4_addr(&r->netif))
            && ip4_addr_eq(&dest, netif_ip4_addr(&r->netif))) {
            rx_isolation++;
            pbuf_free(p);
            return 1;
        }
    }
    return 0;
}

/* ------------------------------------------------------------------ */
/* Python API                                                           */
/* ------------------------------------------------------------------ */

static err_t
relay_netif_init(struct netif *netif) {
    netif->linkoutput = eth_netif_output;
    netif->output = etharp_output;
    netif->mtu = 1500;
    netif->flags = NETIF_FLAG_BROADCAST | NETIF_FLAG_ETHARP
        | NETIF_FLAG_ETHERNET | NETIF_FLAG_IGMP;
    /* As the stock driver: only incoming frames need checking. */
    NETIF_SET_CHECKSUM_CTRL(netif,
        NETIF_CHECKSUM_CHECK_IP
        | NETIF_CHECKSUM_CHECK_UDP
        | NETIF_CHECKSUM_CHECK_TCP
        | NETIF_CHECKSUM_CHECK_ICMP
        | NETIF_CHECKSUM_CHECK_ICMP6);
    netif->hwaddr_len = VLAN_RELAY_MAC_LEN;
    memcpy(netif->hwaddr, pending_mac, VLAN_RELAY_MAC_LEN);
    return ERR_OK;
}

/*
 * vlanrelay.init()
 *
 * Quiet the stock netif. network.LAN().active(True) starts lwIP's DHCP
 * client under the board's hardware MAC; that netif receives nothing any
 * more (the interrupt dispatches by VLAN) but would keep sending DHCP
 * requests and show up as a stray client. Call once after active(True),
 * before add_netif().
 */
static mp_obj_t
vlanrelay_init(void) {
    struct netif *stock = eth_netif(&eth_instance);
    MICROPY_PY_LWIP_ENTER
    dhcp_stop(stock);
    netif_set_down(stock);
    MICROPY_PY_LWIP_EXIT
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_0(vlanrelay_init_obj, vlanrelay_init);

/*
 * vlanrelay.add_netif(vlan_id, mac, hostname)
 *
 * Creates the netif for one VLAN and starts its DHCP client (with address
 * conflict detection). mac: 6 bytes, locally administered, unique per VLAN
 * (see dual-mac-redesign.md). hostname: sent in DHCP, shows up in the
 * gateway's client list. Must be called after network.LAN().active(True).
 */
static mp_obj_t
vlanrelay_add_netif(mp_obj_t vlan_obj, mp_obj_t mac_obj, mp_obj_t host_obj) {
    mp_int_t vlan_id = mp_obj_get_int(vlan_obj);
    if (vlan_id < 1 || vlan_id > 4094) {
        mp_raise_ValueError(MP_ERROR_TEXT("vlan_id must be 1-4094"));
    }
    mp_buffer_info_t mac;
    mp_get_buffer_raise(mac_obj, &mac, MP_BUFFER_READ);
    if (mac.len != VLAN_RELAY_MAC_LEN) {
        mp_raise_ValueError(MP_ERROR_TEXT("mac must be 6 bytes"));
    }
    size_t host_len;
    const char *host = mp_obj_str_get_data(host_obj, &host_len);
    if (host_len == 0 || host_len >= VLAN_RELAY_HOSTNAME_LEN) {
        mp_raise_ValueError(MP_ERROR_TEXT("hostname too long or empty"));
    }
    if (by_vlan((int32_t)vlan_id) != NULL) {
        mp_raise_msg(&mp_type_RuntimeError, MP_ERROR_TEXT("vlan already added"));
    }

    int slot = -1;
    for (int i = 0; i < VLAN_RELAY_MAX_NETIFS; i++) {
        if (!relays[i].in_use) {
            slot = i;
            break;
        }
    }
    if (slot < 0) {
        mp_raise_msg(&mp_type_RuntimeError,
            MP_ERROR_TEXT("netif table full (VLAN_RELAY_MAX_NETIFS)"));
    }

    relay_netif_t *r = &relays[slot];
    memset(&r->netif, 0, sizeof(r->netif));
    memset(&r->dhcp, 0, sizeof(r->dhcp));
    r->rx_frames = 0;
    r->vlan_id = (int32_t)vlan_id;
    memcpy(r->hostname, host, host_len);
    r->hostname[host_len] = '\0';

    ip4_addr_t zero;
    ip4_addr_set_zero(&zero);
    pending_mac = mac.buf;

    MICROPY_PY_LWIP_ENTER
    struct netif *n = netif_add(&r->netif, &zero, &zero, &zero, &eth_instance,
        relay_netif_init, ethernet_input);
    if (n == NULL) {
        MICROPY_PY_LWIP_EXIT
        mp_raise_msg(&mp_type_RuntimeError, MP_ERROR_TEXT("netif_add failed"));
    }
    n->name[0] = 'v';
    n->name[1] = (char)('0' + slot);
    netif_set_hostname(n, r->hostname);
    netif_set_up(n);
    dhcp_set_struct(n, &r->dhcp);

    /* Visible to the Ethernet interrupt and to the transmit hook (the DHCP
     * client's first frame needs its VLAN) only once the slot is complete. */
    uint32_t irq_state = raise_irq_pri(1);
    r->in_use = true;
    restore_irq_pri(irq_state);

    dhcp_start(n);
    netif_set_link_up(n); /* after dhcp_start, as the stock driver does */
    MICROPY_PY_LWIP_EXIT

    DBG_PRINTF("vlanrelay: netif v%d for VLAN %d added\n", slot, (int)vlan_id);
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_3(vlanrelay_add_netif_obj, vlanrelay_add_netif);

/*
 * vlanrelay.join_group(vlan_id, group)
 *
 * Joins an IPv4 multicast group (4 raw bytes, e.g. 239.255.255.250 for SSDP)
 * on one VLAN's netif and sends the IGMP report tagged for that VLAN. This is
 * a netif-level join; sockets only need to bind 0.0.0.0:<port>.
 */
static mp_obj_t
vlanrelay_join_group(mp_obj_t vlan_obj, mp_obj_t group_obj) {
    relay_netif_t *r = by_vlan((int32_t)mp_obj_get_int(vlan_obj));
    if (r == NULL) {
        mp_raise_ValueError(MP_ERROR_TEXT("unknown vlan_id"));
    }
    mp_buffer_info_t group;
    mp_get_buffer_raise(group_obj, &group, MP_BUFFER_READ);
    if (group.len != VLAN_RELAY_IPV4_LEN) {
        mp_raise_ValueError(MP_ERROR_TEXT("group must be 4 bytes"));
    }
    const uint8_t *g = group.buf;
    ip4_addr_t addr;
    IP4_ADDR(&addr, g[0], g[1], g[2], g[3]);
    MICROPY_PY_LWIP_ENTER
    err_t err = igmp_joingroup_netif(&r->netif, &addr);
    MICROPY_PY_LWIP_EXIT
    if (err != ERR_OK) {
        mp_raise_OSError(err == ERR_MEM ? MP_ENOMEM : MP_EINVAL);
    }
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_2(vlanrelay_join_group_obj, vlanrelay_join_group);

static mp_obj_t
ip_to_str(const ip4_addr_t *addr) {
    char buf[IP4ADDR_STRLEN_MAX];
    ip4addr_ntoa_r(addr, buf, sizeof(buf));
    return mp_obj_new_str(buf, strlen(buf));
}

/*
 * vlanrelay.status(vlan_id) -> (bound, ip, netmask, gw, dhcp_state,
 *                               acd_state, acd_conflicts, rx_frames)
 *
 * bound: lwIP holds a leased address (lwIP only says so after the address
 * passed the ARP conflict probe). dhcp_state / acd_state: lwIP's numeric
 * states (DHCP_STATE_BOUND is 10; ACD_STATE_ONGOING is 4 once the address
 * is accepted), -1 if unavailable. rx_frames: frames the interrupt has
 * dispatched to this netif.
 */
static mp_obj_t
vlanrelay_status(mp_obj_t vlan_obj) {
    relay_netif_t *r = by_vlan((int32_t)mp_obj_get_int(vlan_obj));
    if (r == NULL) {
        mp_raise_ValueError(MP_ERROR_TEXT("unknown vlan_id"));
    }
    struct netif *n = &r->netif;
    struct dhcp *d = netif_dhcp_data(n);
    mp_int_t dhcp_state = d != NULL ? d->state : -1;
    mp_int_t acd_state = -1;
    mp_int_t acd_conflicts = -1;
    #if LWIP_DHCP_DOES_ACD_CHECK
    if (d != NULL) {
        acd_state = d->acd.state;
        acd_conflicts = d->acd.num_conflicts;
    }
    #endif
    mp_obj_t items[8] = {
        mp_obj_new_bool(dhcp_supplied_address(n)),
        ip_to_str(netif_ip4_addr(n)),
        ip_to_str(netif_ip4_netmask(n)),
        ip_to_str(netif_ip4_gw(n)),
        MP_OBJ_NEW_SMALL_INT(dhcp_state),
        MP_OBJ_NEW_SMALL_INT(acd_state),
        MP_OBJ_NEW_SMALL_INT(acd_conflicts),
        mp_obj_new_int_from_uint(r->rx_frames),
    };
    return mp_obj_new_tuple(8, items);
}
static MP_DEFINE_CONST_FUN_OBJ_1(vlanrelay_status_obj, vlanrelay_status);

/*
 * vlanrelay.stats() -> (rx_unmatched, isolation_drops)
 * Frames dropped for having no netif (untagged or an unknown VLAN), and
 * unicast packets dropped for being addressed to another netif's IP.
 */
static mp_obj_t
vlanrelay_stats(void) {
    mp_obj_t items[2] = {
        mp_obj_new_int_from_uint(rx_unmatched),
        mp_obj_new_int_from_uint(rx_isolation),
    };
    return mp_obj_new_tuple(2, items);
}
static MP_DEFINE_CONST_FUN_OBJ_0(vlanrelay_stats_obj, vlanrelay_stats);

static const mp_rom_map_elem_t vlanrelay_module_globals_table[] = {
    { MP_ROM_QSTR(MP_QSTR___name__), MP_ROM_QSTR(MP_QSTR_vlanrelay) },
    { MP_ROM_QSTR(MP_QSTR_init), MP_ROM_PTR(&vlanrelay_init_obj) },
    { MP_ROM_QSTR(MP_QSTR_add_netif), MP_ROM_PTR(&vlanrelay_add_netif_obj) },
    { MP_ROM_QSTR(MP_QSTR_join_group), MP_ROM_PTR(&vlanrelay_join_group_obj) },
    { MP_ROM_QSTR(MP_QSTR_status), MP_ROM_PTR(&vlanrelay_status_obj) },
    { MP_ROM_QSTR(MP_QSTR_stats), MP_ROM_PTR(&vlanrelay_stats_obj) },
};
static MP_DEFINE_CONST_DICT(vlanrelay_module_globals,
    vlanrelay_module_globals_table);

const mp_obj_module_t vlanrelay_user_cmodule = {
    .base = { &mp_type_module },
    .globals = (mp_obj_dict_t *)&vlanrelay_module_globals,
};

/* Two-argument form (module enabled by default, no build-time feature flag
 * needed) -- correct for MicroPython v1.19+, which includes the fork's
 * v1.28.0. */
MP_REGISTER_MODULE(MP_QSTR_vlanrelay, vlanrelay_user_cmodule);
