#ifndef VLAN_RELAY_CONFIG_H
#define VLAN_RELAY_CONFIG_H

/*
 * Central configuration for the discovery relay firmware. All tunable
 * constants live here; vlan_relay.c should not contain bare sizes or magic
 * numbers.
 *
 * See docs/multi-netif-architecture.md for the design this supports.
 */

/* Maximum number of VLAN netifs (one lwIP netif plus one DHCP client per
 * VLAN). Each slot costs roughly 350 bytes of static RAM (struct netif,
 * struct dhcp with its ACD state, a hostname buffer), so the default of 8
 * is a comfortable fit for this board's 256 KB SRAM. The Ethernet receive
 * interrupt scans this table linearly for every frame, so keep it small. */
#ifndef VLAN_RELAY_MAX_NETIFS
#define VLAN_RELAY_MAX_NETIFS 8
#endif

/* Longest DHCP hostname (including the terminating NUL) for one netif. */
#ifndef VLAN_RELAY_HOSTNAME_LEN
#define VLAN_RELAY_HOSTNAME_LEN 24
#endif

/* Ethernet MAC address length in bytes. A hardware constant (IEEE 802
 * defines 6-byte MAC-48 addresses); named here for readability only. */
#define VLAN_RELAY_MAC_LEN 6

/* IPv4 address length in bytes. */
#define VLAN_RELAY_IPV4_LEN 4

/* Set to 1 for per-event debug prints from the module (netif creation,
 * isolation drops). Default OFF: printing from the receive path is slow.
 * Override at build time with CFLAGS_EXTRA=-DVLAN_RELAY_DEBUG_PRINTS=1. */
#ifndef VLAN_RELAY_DEBUG_PRINTS
#define VLAN_RELAY_DEBUG_PRINTS 0
#endif

#endif // VLAN_RELAY_CONFIG_H
