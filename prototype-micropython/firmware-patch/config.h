#ifndef VLAN_RELAY_CONFIG_H
#define VLAN_RELAY_CONFIG_H

/*
 * Central configuration for the discovery relay firmware. All
 * tunable constants live here -- vlan_relay.c should not contain any
 * hardcoded sizes, buffer lengths, or magic numbers; it should only
 * reference names defined in this file.
 *
 * See docs/n-identity-generalization.md for the design this supports.
 */

/* Maximum number of simultaneously-registered VLAN identities.
 * Each identity costs sizeof(identity_t) bytes of static RAM
 * (roughly 40 bytes as of this writing: bool + int32_t + 6-byte MAC +
 * 3x ip4_addr_t) -- MAX_IDENTITIES=8 is a comfortable default for
 * this board's 256KB SRAM budget with a lot of headroom to spare, not
 * a tight constraint. Raise if you genuinely need more than 8 VLANs
 * with media/discovery relay simultaneously. */
#ifndef VLAN_RELAY_MAX_IDENTITIES
#define VLAN_RELAY_MAX_IDENTITIES 8
#endif

/* Sentinel value for "no VLAN currently selected in the mailbox".
 * Must not collide with any real VLAN ID -- valid 802.1Q VLAN IDs are
 * 1-4094, so -1 is always safe. See vlan_relay.c's vlan_relay_set()
 * for how this is used. */
#ifndef VLAN_RELAY_MAILBOX_UNSET
#define VLAN_RELAY_MAILBOX_UNSET (-1)
#endif

/* Ethernet MAC address length in bytes. This is a hardware constant
 * (IEEE 802 defines 6-byte MAC-48 addresses), not something meant to
 * be tuned -- named here rather than left as a bare "6" scattered
 * through vlan_relay.c, purely for readability. */
#define VLAN_RELAY_MAC_LEN 6

/* IPv4 address length in bytes -- likewise a protocol constant, named
 * for readability rather than left as a bare "4" in the code. */
#define VLAN_RELAY_IPV4_LEN 4

/* Set to 1 to restore full per-packet debug tracing (mailbox state,
 * ethernet_output tracing) used during the original transmit-path
 * investigation (see PHASE1-VLANRELAY-MODULE-MILESTONE.md /
 * relay-core-design.md). Default OFF for normal/unattended operation
 * -- printing on every single packet is useful for debugging but
 * wasteful (and slow, given this goes out over a UART-speed USB CDC
 * console) for real traffic over a week-long run.
 *
 * Override at build time with:
 *   make ... CFLAGS_EXTRA=-DVLAN_RELAY_DEBUG_PRINTS=1
 * rather than editing this file, if you want a debug build without
 * permanently changing the checked-in default. */
#ifndef VLAN_RELAY_DEBUG_PRINTS
#define VLAN_RELAY_DEBUG_PRINTS 0
#endif

#endif // VLAN_RELAY_CONFIG_H
