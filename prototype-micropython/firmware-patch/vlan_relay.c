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
#include "lwip/prot/ip4.h"

#include <stdio.h>
#include <string.h>
#include <stdbool.h>

#include "vlan_relay.h"
#include "config.h"

/* MicroPython C API, needed for the vlanrelay.set_next_vlan() binding. */
#include "py/obj.h"
#include "py/runtime.h"

#if VLAN_RELAY_DEBUG_PRINTS
#define DBG_PRINTF(...) printf(__VA_ARGS__)
#else
#define DBG_PRINTF(...) do { } while (0)
#endif

/* See docs/n-identity-generalization.md for the full design rationale
 * of what follows -- this used to be a hardcoded 2-identity
 * (Trusted/Kids) design; it's now a runtime-configurable table of up
 * to VLAN_RELAY_MAX_IDENTITIES (see config.h), registered from Python
 * via vlanrelay.register_identity(), no firmware rebuild needed to
 * add a new VLAN. */

typedef struct {
    bool in_use;
    int32_t vlan_id;
    uint8_t mac[VLAN_RELAY_MAC_LEN];
    ip4_addr_t ip, mask, gw;
} identity_t;

static identity_t identities[VLAN_RELAY_MAX_IDENTITIES];

/* Finds an existing entry for vlan_id, or the first free slot if none
 * exists yet. Returns NULL only if the table is completely full and
 * vlan_id isn't already registered. */
static identity_t *
find_or_alloc_identity(int32_t vlan_id) {
    identity_t *free_slot = NULL;
    for (int i = 0; i < VLAN_RELAY_MAX_IDENTITIES; i++) {
        if (identities[i].in_use && identities[i].vlan_id == vlan_id) {
            return &identities[i];
        }
        if (!identities[i].in_use && free_slot == NULL) {
            free_slot = &identities[i];
        }
    }
    return free_slot;
}

static identity_t *
find_identity(int32_t vlan_id) {
    for (int i = 0; i < VLAN_RELAY_MAX_IDENTITIES; i++) {
        if (identities[i].in_use && identities[i].vlan_id == vlan_id) {
            return &identities[i];
        }
    }
    return NULL;
}

/* Needed for raise_irq_pri()/restore_irq_pri() -- see the critical
 * section in apply_identity() below. */
#include "irq.h"

/* Applies an identity's MAC/IP/mask/gw to the netif. Does NOT touch
 * the VLAN tag mailbox -- callers set that separately (see
 * vlanrelay_set_next_vlan below), since the mailbox and the
 * MAC/IP swap are conceptually two different things that happen to
 * always be done together in this codebase so far.
 *
 * IRQ-SAFETY (added 2026-07-18, see docs/orchestrator-design.md's
 * "CRITICAL CORRECTION" section for the full investigation that led
 * here): this board's ETH_IRQHandler calls netif->input() -- and
 * therefore our own hooks -- SYNCHRONOUSLY, confirmed by reading the
 * real vendored eth.c. Separately, DHCP's periodic renewal timer
 * (sys_check_timeouts()) is dispatched via PendSV, a DIFFERENT
 * interrupt source than Ethernet's. Either one firing mid-write here
 * (between the MAC memcpy and netif_set_addr()'s IP/mask/gw writes)
 * could let a hook observe a torn, partially-updated netif -- MAC
 * already changed, IP not yet, or vice versa -- leading to an
 * incorrect accept/reject decision on whatever frame happens to
 * arrive in that exact window.
 *
 * raise_irq_pri(1) masks every interrupt with NVIC priority 1 or
 * worse (numerically higher = less urgent) via BASEPRI, which covers
 * BOTH Ethernet's RX interrupt and PendSV (PendSV is explicitly
 * configured as the LOWEST priority in this port, see
 * IRQ_PRI_PENDSV in irq.h) -- regardless of Ethernet's own exact
 * configured priority number, since priority 1 is the most inclusive
 * valid argument this function accepts. SysTick (priority 0) is
 * deliberately left unmasked, so mp_hal_ticks_ms() (which
 * arp_keepalive.py's timing depends on) doesn't drift during this
 * short critical section.
 *
 * This is the same raise_irq_pri()/restore_irq_pri() pattern already
 * used elsewhere in this port for similar short critical sections
 * (see irq.h's own comments referencing flash/storage cache
 * flushing) -- not a new or unusual technique for this codebase. */
static void
apply_identity(identity_t *id) {
    if (netif_default == NULL) {
        return;
    }
    uint32_t irq_state = raise_irq_pri(1);
    memcpy(netif_default->hwaddr, id->mac, VLAN_RELAY_MAC_LEN);
    netif_set_addr(netif_default, &id->ip, &id->mask, &id->gw);
    restore_irq_pri(irq_state);
}

/*
 * REVERTED 2026-07-18 (see docs/orchestrator-design.md).
 *
 * This used to hold vlan_relay_ip4_input_hook(), an RX-side identity
 * auto-swap triggered by LWIP_HOOK_IP4_INPUT. It worked, and a real
 * bug in it was found and fixed (mailbox/MAC-IP desync) -- but the
 * underlying approach (RX mutating shared identity state) was judged
 * structurally risky even after that fix: it made RX a second writer
 * alongside the TX path, when every other part of this codebase
 * assumes exactly one writer.
 *
 * Replaced by the orchestrator design: RX is now a pure read-only
 * filter (see combined_relay.py), and a single TX queue consumer
 * (the orchestrator) owns all identity mutation, including holding
 * an identity for as long as a reply is expected against it -- which
 * makes the unmodified, stock ip4_input_accept() succeed naturally,
 * with no swap needed at receive time.
 *
 * The LWIP_HOOK_IP4_INPUT registration in lwipopts.h has also been
 * removed (see firmware-patch/lwipopts-patch.md) -- this hook is no
 * longer registered with lwIP at all, not just emptied out.
 */

/* Sentinel meaning "no VLAN has been explicitly set for the next
 * send" -- if vlan_relay_set is called while this is still the
 * sentinel (VLAN_RELAY_MAILBOX_UNSET, see config.h), it means Python
 * forgot to call set_next_vlan() before sendto(). We fail loudly
 * (send untagged, which the switch's dead-end native VLAN will
 * swallow) rather than silently reusing a stale value from a
 * previous, unrelated send. */
static int32_t next_vlan_mailbox = VLAN_RELAY_MAILBOX_UNSET;

/*
 * Accept only frames tagged for one of our registered identities'
 * VLANs. Everything else -- including untagged frames, which land on
 * the dead-end native VLAN and never reach this hook at all -- is
 * dropped.
 */
int
vlan_relay_check(struct netif *netif, struct eth_hdr *ethhdr,
    struct eth_vlan_hdr *vlan) {
    LWIP_UNUSED_ARG(netif);
    LWIP_UNUSED_ARG(ethhdr);

    u16_t vlan_id = VLAN_ID(vlan);

    return find_identity((int32_t)vlan_id) != NULL;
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

    if (find_identity(vlan_id) != NULL) {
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

/*
 * vlanrelay.register_identity(vlan_id, mac, ip, netmask, gw)
 *
 * mac: 6-byte bytes object.
 * ip, netmask, gw: 4-byte bytes objects (raw network-order bytes --
 * Python already needs an IP-string-to-bytes helper for the SSDP
 * multicast-join code, see combined_relay.py's ip_str_to_bytes(), so
 * parsing is done there rather than duplicating a string parser here
 * in C).
 *
 * Can be called again for an already-registered vlan_id to update its
 * identity; registering a new vlan_id when the table is full raises
 * RuntimeError.
 */
static mp_obj_t
vlanrelay_register_identity(size_t n_args, const mp_obj_t *args) {
    mp_int_t vlan_id = mp_obj_get_int(args[0]);

    mp_buffer_info_t mac_buf, ip_buf, mask_buf, gw_buf;
    mp_get_buffer_raise(args[1], &mac_buf, MP_BUFFER_READ);
    mp_get_buffer_raise(args[2], &ip_buf, MP_BUFFER_READ);
    mp_get_buffer_raise(args[3], &mask_buf, MP_BUFFER_READ);
    mp_get_buffer_raise(args[4], &gw_buf, MP_BUFFER_READ);

    if (mac_buf.len != VLAN_RELAY_MAC_LEN) {
        mp_raise_ValueError(MP_ERROR_TEXT("mac must be 6 bytes"));
    }
    if (ip_buf.len != VLAN_RELAY_IPV4_LEN
        || mask_buf.len != VLAN_RELAY_IPV4_LEN
        || gw_buf.len != VLAN_RELAY_IPV4_LEN) {
        mp_raise_ValueError(MP_ERROR_TEXT(
            "ip/netmask/gw must each be 4 bytes"));
    }

    identity_t *id = find_or_alloc_identity((int32_t)vlan_id);
    if (id == NULL) {
        mp_raise_msg(&mp_type_RuntimeError, MP_ERROR_TEXT(
            "identity table full (VLAN_RELAY_MAX_IDENTITIES reached)"));
    }

    id->in_use = true;
    id->vlan_id = (int32_t)vlan_id;
    memcpy(id->mac, mac_buf.buf, VLAN_RELAY_MAC_LEN);
    IP4_ADDR(&id->ip,
        ((uint8_t *)ip_buf.buf)[0], ((uint8_t *)ip_buf.buf)[1],
        ((uint8_t *)ip_buf.buf)[2], ((uint8_t *)ip_buf.buf)[3]);
    IP4_ADDR(&id->mask,
        ((uint8_t *)mask_buf.buf)[0], ((uint8_t *)mask_buf.buf)[1],
        ((uint8_t *)mask_buf.buf)[2], ((uint8_t *)mask_buf.buf)[3]);
    IP4_ADDR(&id->gw,
        ((uint8_t *)gw_buf.buf)[0], ((uint8_t *)gw_buf.buf)[1],
        ((uint8_t *)gw_buf.buf)[2], ((uint8_t *)gw_buf.buf)[3]);

    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_VAR_BETWEEN(vlanrelay_register_identity_obj,
    5, 5, vlanrelay_register_identity);

/* ------------------------------------------------------------------ */
/* MicroPython-callable binding: vlanrelay.set_next_vlan(vlan_id)     */
/* ------------------------------------------------------------------ */

static mp_obj_t
vlanrelay_set_next_vlan(mp_obj_t vlan_id_obj) {
    mp_int_t vlan_id = mp_obj_get_int(vlan_id_obj);

    identity_t *id = find_identity((int32_t)vlan_id);
    if (id == NULL) {
        mp_raise_ValueError(MP_ERROR_TEXT(
            "vlan_id not registered -- call register_identity() first"));
    }

    next_vlan_mailbox = (int32_t)vlan_id;
    apply_identity(id);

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
 * Call this explicitly, once, immediately after registering (or
 * re-registering) an identity. This does NOT need to be called before
 * every send -- unlike set_next_vlan(), which is consumed per-packet,
 * this is a one-shot "announce myself" operation.
 */
static mp_obj_t
vlanrelay_announce(mp_obj_t vlan_id_obj) {
    mp_int_t vlan_id = mp_obj_get_int(vlan_id_obj);

    identity_t *id = find_identity((int32_t)vlan_id);
    if (id == NULL) {
        mp_raise_ValueError(MP_ERROR_TEXT(
            "vlan_id not registered -- call register_identity() first"));
    }

    if (netif_default == NULL) {
        mp_raise_msg(&mp_type_RuntimeError, MP_ERROR_TEXT(
            "no default netif -- is the interface active?"));
    }

    next_vlan_mailbox = (int32_t)vlan_id;
    apply_identity(id);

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
    { MP_ROM_QSTR(MP_QSTR_register_identity),
        MP_ROM_PTR(&vlanrelay_register_identity_obj) },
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
