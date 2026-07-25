"""
SSDP M-SEARCH relay -- Phase 1 (MicroPython prototype).

Same rendezvous-proxy pattern as jellyfin_relay.py: a naive retransmit
can't forge source IP, so the relay remembers who asked and explicitly
forwards the reply back to them. See docs/relay-core-design.md for the
general pattern; this is the SSDP-specific instance of it.

IMPORTANT, CONFIRMED BUG (not just untested -- actually observed):
SSDP's M-SEARCH request goes to a MULTICAST group (239.255.255.250:1900),
unlike Jellyfin's plain broadcast. Receiving multicast requires the
socket to explicitly join that group via IP_ADD_MEMBERSHIP.

Confirmed via real testing (2026-07-16): pre-joining using BOTH
identity IPs up front at startup fails with `OSError: [Errno 22]
EINVAL` for whichever IP isn't the netif's CURRENT actual address --
since this board can only have one IP live on the netif at a time (see
docs/dual-mac-redesign.md), a join request using the "other" identity's
address is invalid at that moment, and lwIP correctly rejects it.

NEXT STEP (not yet implemented): join the multicast group AFTER each
vlanrelay.set_next_vlan() call, using whichever address just became
active, rather than pre-joining both up front. This likely means
calling join_multicast_group() with the correct address inside the
main loop, right after each set_next_vlan() call -- not once at
startup as currently written below.

Real M-SEARCH traffic from a real device (VLC on Android, via a Pixel
phone on Kids VLAN) WAS confirmed reaching the switch trunk correctly
tagged -- so the client side of this is proven fine; the join-timing
bug above is the only known blocker before testing end-to-end.

KNOWN LIMITATION (inherent to the sequential single-identity design,
not a bug): since the relay can only be joined to the multicast group
on ONE identity's address at any given instant, it can only reliably
catch a *new, independent* M-SEARCH query while genuinely idle from
whichever VLAN it happens to be "parked" listening on -- currently
defaulted to Kids at startup, matching the expected primary direction
(phone/VLC on Kids searching for a Trusted-side server). A query
originating from Trusted while idle-parked-on-Kids could be missed.
Once a query IS being actively relayed, the identity-switch dance
during that relay cycle does briefly visit the other side, but the
relay doesn't durably "stay" listening on both. A true fix for this
would need the dual-simultaneous-netif architecture that was
deliberately deferred as out of scope earlier in this project (see
docs/dual-mac-redesign.md's discussion of that tradeoff).

Run from the MicroPython REPL:
    import ssdp_relay
    ssdp_relay.run()
"""

import socket
import struct
import time
import vlanrelay

SSDP_PORT = 1900
SSDP_GROUP = "239.255.255.250"

VLAN_TRUSTED = 9
VLAN_KIDS = 237

PREFIX_TRUSTED = "192.0.2."
PREFIX_KIDS = "198.51.100."

# Must match the hardcoded IPs in firmware-patch/vlan_relay.c exactly --
# vlanrelay.set_next_vlan() forces the netif to these addresses every
# time it's called, unconditionally overwriting anything else (e.g. a
# prior DHCP lease). Multicast joins must use whichever of these is
# actually active at the moment of the join, or lwIP rejects it with
# EINVAL (confirmed via testing, see module docstring above).
IDENTITY_IP = {
    VLAN_TRUSTED: "192.0.2.150",
    VLAN_KIDS: "198.51.100.150",
}

PENDING_TIMEOUT_MS = 5000


def vlan_of(ip):
    if ip.startswith(PREFIX_TRUSTED):
        return VLAN_TRUSTED
    if ip.startswith(PREFIX_KIDS):
        return VLAN_KIDS
    return None


def other_vlan(vlan):
    return VLAN_KIDS if vlan == VLAN_TRUSTED else VLAN_TRUSTED


def ip_str_to_bytes(ip_str):
    """
    MicroPython's socket module doesn't provide inet_aton -- build the
    4-byte representation manually.
    """
    parts = ip_str.split(".")
    return bytes(int(p) for p in parts)


def join_multicast_group(sock, local_ip):
    """
    Joins the SSDP multicast group using local_ip as the interface
    address. Must be called with whichever IP is CURRENTLY active on
    the netif -- calling with the "other" identity's address fails
    with EINVAL. See switch_identity() below, which always pairs a
    set_next_vlan() call with a matching join using the same address.
    """
    group_bytes = ip_str_to_bytes(SSDP_GROUP)
    iface_bytes = ip_str_to_bytes(local_ip)
    mreq = group_bytes + iface_bytes
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)


def switch_identity(sock, vlan_id):
    """
    The fix for the confirmed EINVAL bug: always join the multicast
    group immediately after switching identity, using the address that
    JUST became active -- never pre-join both identities up front.
    """
    vlanrelay.set_next_vlan(vlan_id)
    join_multicast_group(sock, IDENTITY_IP[vlan_id])


def run():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", SSDP_PORT))

    # Join on whichever identity happens to already be active right
    # now (whatever the last set_next_vlan() call in this REPL session
    # left it as), so we can receive traffic immediately without
    # waiting for the first switch_identity() call inside the loop.
    # If neither identity has been set yet this session, this join may
    # itself fail -- that's fine, the loop's own switch_identity()
    # calls will establish correct joins as traffic is relayed.
    try:
        switch_identity(sock, VLAN_KIDS)
    except OSError as e:
        print("ssdp_relay: initial join skipped:", e)

    pending = {VLAN_TRUSTED: None, VLAN_KIDS: None}

    print("ssdp_relay: listening on UDP", SSDP_PORT)

    while True:
        try:
            data, addr = sock.recvfrom(2048)
        except OSError:
            continue

        src_ip, src_port = addr
        src_vlan = vlan_of(src_ip)

        if src_vlan is None:
            continue

        if data[:8] == b"M-SEARCH":
            target_vlan = other_vlan(src_vlan)
            pending[src_vlan] = (src_ip, src_port, time.ticks_ms())

            switch_identity(sock, target_vlan)
            sock.sendto(data, (SSDP_GROUP, SSDP_PORT))

            print("relayed M-SEARCH", src_ip, "->", "VLAN", target_vlan)

        elif data[:8] == b"HTTP/1.1":
            client_vlan = other_vlan(src_vlan)
            entry = pending[client_vlan]

            if entry is None:
                continue

            client_ip, client_port, ts = entry
            if time.ticks_diff(time.ticks_ms(), ts) > PENDING_TIMEOUT_MS:
                pending[client_vlan] = None
                continue

            switch_identity(sock, client_vlan)
            sock.sendto(data, (client_ip, client_port))

            print("relayed SSDP reply ->", client_ip, ":", client_port)

            pending[client_vlan] = None

        # else: unrecognized payload (e.g. NOTIFY, which this
        # M-SEARCH-only relay deliberately does not handle), ignore.
