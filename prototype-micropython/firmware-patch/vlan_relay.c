/*
 * VLAN hook implementation for the discovery relay, PLUS a small
 * Python-callable "mailbox" module (vlanrelay.set_next_vlan) that lets
 * Python tell the C transmit hook which VLAN the next outgoing packet
 * should be tagged with.
 *
 * See docs/python-c-bridge-design.md in the project repo for the full
 * design rationale, including why the single-slot mailbox pattern is
 * safe under this board's NO_SYS=1 (single-threaded, cooperative)
 * execution model.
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
 *     -> return < 0 to send untagged.
 */

#include "lwip/opt.h"
#include "lwip/netif.h"
#include "lwip/prot/ethernet.h"
#include "netif/ethernet.h"
#include "lwip/etharp.h"
#include "lwip/ip4_addr.h"

#include <stdio.h>
#include <string.h>
#include <stdbool.h>

#include "vlan_relay.h"

/* MicroPython C API, needed for the vlanrelay.set_next_vlan() binding. */
#include "py/obj.h"
#include "py/runtime.h"

/* Set to 1 to restore the full per-packet debug tracing used during
 * the original transmit-path investigation (see
 * PHASE1-VLANRELAY-MODULE-MILESTONE.md / relay-core-design.md).
 * Default OFF for normal/unattended operation -- printing on every
 * single packet is useful for debugging but wasteful (and slow, given
 * this goes out over a UART-speed USB CDC console) for real traffic
 * over a week-long run. */
#ifndef DEBUG_PRINTS
#define DEBUG_PRINTS 0
#endif

#if DEBUG_PRINTS
#define DBG_PRINTF(...) printf(__VA_ARGS__)
#else
#define DBG_PRINTF(...) do { } while (0)
#endif

/* Configure these to match the Omada trunk port config on Port 5.
 * See docs/vlan-hook-design.md and hardware/wiring-notes.md in the
 * project repo for the switch-side configuration these must match. */
#define VLAN_ID_TRUSTED   9
#define VLAN_ID_KIDS      237

/* Dual-MAC redesign: see docs/dual-mac-redesign.md for the full
 * rationale. Each VLAN identity gets its own consistent MAC, rather
 * than one MAC claiming two VLANs over time. */
static const uint8_t MAC_TRUSTED[6] = {0x02, 0x00, 0x00, 0x00, 0x00, 0xA9};
static const uint8_t MAC_KIDS[6]    = {0x02, 0x00, 0x00, 0x00, 0x00, 0xAD};

/* Each identity also needs its own consistent IP address -- lwIP's
 * ip4_input_accept() checks the netif's single configured IP address
 * directly, with no awareness of MAC at all (confirmed by reading
 * ip4.c during this investigation). Since network.LAN only supports
 * one IP address on the netif at a time, "dual identity" here means
 * atomically swapping VLAN tag + MAC + IP together on every
 * set_next_vlan() call, rather than truly simultaneous dual-IP.
 * Safe under this board's NO_SYS=1 synchronous execution model, same
 * reasoning as docs/python-c-bridge-design.md. */
static ip4_addr_t ip_trusted, mask_trusted, gw_trusted;
static ip4_addr_t ip_kids, mask_kids, gw_kids;
static bool ips_initialized = false;

static void
init_identity_ips_once(void) {
    if (ips_initialized) {
        return;
    }
    IP4_ADDR(&ip_trusted, 192, 0, 2, 150);
    IP4_ADDR(&mask_trusted, 255, 255, 255, 0);
    IP4_ADDR(&gw_trusted, 192, 0, 2, 1);
    IP4_ADDR(&ip_kids, 198, 51, 100, 150);
    IP4_ADDR(&mask_kids, 255, 255, 255, 0);
    IP4_ADDR(&gw_kids, 198, 51, 100, 1);
    ips_initialized = true;
}

/* Sentinel meaning "no VLAN has been explicitly set for the next
 * send" -- if vlan_relay_set is called while this is still the
 * sentinel, it means Python forgot to call set_next_vlan() before
 * sendto(). We fail loudly (send untagged, which the switch's
 * dead-end native VLAN will swallow) rather than silently reusing a
 * stale value from a previous, unrelated send. */
#define VLAN_MAILBOX_UNSET  (-1)

static int32_t next_vlan_mailbox = VLAN_MAILBOX_UNSET;

/*
 * Accept only frames tagged for one of our two whitelisted VLANs.
 * Everything else -- including untagged frames, which land on the
 * dead-end native VLAN and never reach this hook at all -- is dropped.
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
 * Reads the currently-active identity, set by Python's
 * vlanrelay.set_next_vlan() / vlanrelay.announce().
 *
 * IMPORTANT: this is now STICKY, not consumed-after-read. Earlier
 * versions reset the mailbox to the sentinel after every read, which
 * worked for a single explicit sendto() but broke for any traffic
 * lwIP generates AUTONOMOUSLY (ARP resolution for the gateway, ARP
 * replies to incoming requests, DHCP retries, IGMP reports, mDNS
 * announcements) -- none of that goes through set_next_vlan() first,
 * so it always fell back to the sentinel (untagged), landing on the
 * dead-end native VLAN. See docs/dual-mac-redesign.md.
 *
 * With a sticky mailbox, once Python calls set_next_vlan()/announce()
 * for an identity, EVERYTHING (explicit sends and autonomous
 * background traffic alike) uses that identity until Python
 * explicitly switches it again.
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

    int32_t vlan_id = next_vlan_mailbox; /* NOT reset after read -- sticky */

    DBG_PRINTF("vlan_relay_set: mailbox was %d, pbuf len=%d, eth_type=0x%04x, "
        "PBUF_LINK_HLEN=%d\n",
        (int)vlan_id, (int)p->tot_len, (unsigned int)eth_type,
        (int)PBUF_LINK_HLEN);

    if (vlan_id == VLAN_ID_TRUSTED || vlan_id == VLAN_ID_KIDS) {
        return vlan_id; /* PCP=0, VID=vlan_id */
    }

    /* Mailbox was unset or held an unexpected value: send untagged.
     * On our trunk port config this lands on the dead-end native
     * VLAN (_unused, 999) and goes nowhere -- a safe failure mode. */
    return -1;
}

/* ------------------------------------------------------------------ */
/* MicroPython-callable binding: vlanrelay.set_next_vlan(vlan_id)     */
/* ------------------------------------------------------------------ */

static mp_obj_t
vlanrelay_set_next_vlan(mp_obj_t vlan_id_obj) {
    mp_int_t vlan_id = mp_obj_get_int(vlan_id_obj);

    if (vlan_id != VLAN_ID_TRUSTED && vlan_id != VLAN_ID_KIDS) {
        mp_raise_ValueError(MP_ERROR_TEXT(
            "vlan_id must be a whitelisted VLAN (see vlan_relay.c)"));
    }

    next_vlan_mailbox = (int32_t)vlan_id;

    /* Dual-MAC/dual-IP redesign: swap MAC and IP together so this
     * send goes out under the identity consistently associated with
     * this VLAN. See docs/dual-mac-redesign.md. */
    if (netif_default != NULL) {
        init_identity_ips_once();
        const uint8_t *mac = (vlan_id == VLAN_ID_TRUSTED) ? MAC_TRUSTED : MAC_KIDS;
        memcpy(netif_default->hwaddr, mac, 6);
        if (vlan_id == VLAN_ID_TRUSTED) {
            netif_set_addr(netif_default, &ip_trusted, &mask_trusted, &gw_trusted);
        } else {
            netif_set_addr(netif_default, &ip_kids, &mask_kids, &gw_kids);
        }
    }

    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_1(vlanrelay_set_next_vlan_obj,
    vlanrelay_set_next_vlan);

/*
 * vlanrelay.announce(vlan_id) -- send a gratuitous ARP, correctly
 * tagged for vlan_id, so switches/gateways along the path immediately
 * learn/update this board's MAC<->IP association for that VLAN.
 *
 * This exists because lwIP's OWN autonomous background traffic (ARP
 * resolution for the gateway, DHCP retries, etc.) is generated
 * internally and bypasses the set_next_vlan() mailbox entirely --
 * there is no Python sendto() call to hook timing off of for that
 * traffic, so it always goes out untagged, landing on the native
 * VLAN. See docs/known-issue-cross-vlan-transmit.md and
 * PHASE1-VLANRELAY-MODULE-MILESTONE.md for the investigation that led
 * here.
 *
 * Call this explicitly, once, immediately after setting a static IP
 * via lan.ifconfig(), for whichever VLAN that IP actually belongs to.
 * This does NOT need to be called before every send -- unlike
 * set_next_vlan(), which is consumed per-packet, this is a one-shot
 * "announce myself" operation.
 */
static mp_obj_t
vlanrelay_announce(mp_obj_t vlan_id_obj) {
    mp_int_t vlan_id = mp_obj_get_int(vlan_id_obj);

    if (vlan_id != VLAN_ID_TRUSTED && vlan_id != VLAN_ID_KIDS) {
        mp_raise_ValueError(MP_ERROR_TEXT(
            "vlan_id must be a whitelisted VLAN (see vlan_relay.c)"));
    }

    if (netif_default == NULL) {
        mp_raise_msg(&mp_type_RuntimeError, MP_ERROR_TEXT(
            "no default netif -- is the interface active?"));
    }

    next_vlan_mailbox = (int32_t)vlan_id;

    init_identity_ips_once();
    const uint8_t *mac = (vlan_id == VLAN_ID_TRUSTED) ? MAC_TRUSTED : MAC_KIDS;
    memcpy(netif_default->hwaddr, mac, 6);
    if (vlan_id == VLAN_ID_TRUSTED) {
        netif_set_addr(netif_default, &ip_trusted, &mask_trusted, &gw_trusted);
    } else {
        netif_set_addr(netif_default, &ip_kids, &mask_kids, &gw_kids);
    }

    err_t result = etharp_gratuitous(netif_default);

    DBG_PRINTF("vlanrelay_announce: vlan=%d, etharp_gratuitous returned %d\n",
        (int)vlan_id, (int)result);

    if (result != ERR_OK) {
        mp_raise_msg(&mp_type_RuntimeError, MP_ERROR_TEXT(
            "etharp_gratuitous failed"));
    }

    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_1(vlanrelay_announce_obj, vlanrelay_announce);

static const mp_rom_map_elem_t vlanrelay_module_globals_table[] = {
    { MP_ROM_QSTR(MP_QSTR___name__), MP_ROM_QSTR(MP_QSTR_vlanrelay) },
    { MP_ROM_QSTR(MP_QSTR_set_next_vlan),
        MP_ROM_PTR(&vlanrelay_set_next_vlan_obj) },
    { MP_ROM_QSTR(MP_QSTR_announce),
        MP_ROM_PTR(&vlanrelay_announce_obj) },
};
static MP_DEFINE_CONST_DICT(vlanrelay_module_globals,
    vlanrelay_module_globals_table);

const mp_obj_module_t vlanrelay_user_cmodule = {
    .base = { &mp_type_module },
    .globals = (mp_obj_dict_t *)&vlanrelay_module_globals,
};

/* Two-argument form (module enabled by default, no build-time feature
 * flag needed) -- confirmed correct for MicroPython v1.19+, which
 * includes our target v1.28.0. Older third-party examples online show
 * a 3-argument form; that's for pre-1.19 MicroPython and would be
 * wrong here. */
MP_REGISTER_MODULE(MP_QSTR_vlanrelay, vlanrelay_user_cmodule);
