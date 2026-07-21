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

#include "vlan_relay.h"

/* MicroPython C API, needed for the vlanrelay.set_next_vlan() binding. */
#include "py/obj.h"
#include "py/runtime.h"

/* Configure these to match the Omada trunk port config on Port 5.
 * See docs/vlan-hook-design.md and hardware/wiring-notes.md in the
 * project repo for the switch-side configuration these must match. */
#define VLAN_ID_TRUSTED   9
#define VLAN_ID_KIDS      237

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
 * Reads the mailbox set by Python's vlanrelay.set_next_vlan() call
 * immediately prior to sendto(). Resets the mailbox to the sentinel
 * after reading, so a missed set_next_vlan() call fails loudly (sends
 * untagged -> dead-end native VLAN) rather than silently reusing a
 * stale VLAN from a previous send.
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

    int32_t vlan_id = next_vlan_mailbox;
    next_vlan_mailbox = VLAN_MAILBOX_UNSET; /* consume it */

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
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_1(vlanrelay_set_next_vlan_obj,
    vlanrelay_set_next_vlan);

static const mp_rom_map_elem_t vlanrelay_module_globals_table[] = {
    { MP_ROM_QSTR(MP_QSTR___name__), MP_ROM_QSTR(MP_QSTR_vlanrelay) },
    { MP_ROM_QSTR(MP_QSTR_set_next_vlan),
        MP_ROM_PTR(&vlanrelay_set_next_vlan_obj) },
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
