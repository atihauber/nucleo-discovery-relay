"""
Combined discovery relay -- Jellyfin (UDP 7359) + SSDP M-SEARCH
(multicast 239.255.255.250:1900), sharing one persistent loop.

This replaces running jellyfin_relay.py and ssdp_relay.py separately
(which was never actually possible simultaneously, since each ran its
own blocking `while True: recvfrom()` loop on a single-threaded
board). select() lets one loop service both sockets as data arrives on
either, without blocking on one while the other has pending traffic.

Run from boot.py (see boot.py in this directory) for unattended
operation, or manually from the REPL:
    import combined_relay
    combined_relay.run()
"""

import socket
import select
import time
import vlanrelay

# --- Shared VLAN/identity config -------------------------------------------

VLAN_TRUSTED = 9
VLAN_KIDS = 237

PREFIX_TRUSTED = "192.0.2."
PREFIX_KIDS = "198.51.100."

IDENTITY_IP = {
    VLAN_TRUSTED: "192.0.2.150",
    VLAN_KIDS: "198.51.100.150",
}

PENDING_TIMEOUT_MS = 5000

# Set DEBUG = True to restore full per-packet logging (mailbox state,
# ethernet_output tracing, DMA hex dumps come from the C layer and are
# controlled separately -- see firmware-patch/vlan_relay.c's DEBUG_PRINTS
# flag). This Python-level DEBUG only controls THIS file's own prints.
DEBUG = False


def log(*args):
    if DEBUG:
        print(*args)


def vlan_of(ip):
    if ip.startswith(PREFIX_TRUSTED):
        return VLAN_TRUSTED
    if ip.startswith(PREFIX_KIDS):
        return VLAN_KIDS
    return None


def other_vlan(vlan):
    return VLAN_KIDS if vlan == VLAN_TRUSTED else VLAN_TRUSTED


def ip_str_to_bytes(ip_str):
    parts = ip_str.split(".")
    return bytes(int(p) for p in parts)


# --- Jellyfin ----------------------------------------------------------------

JELLYFIN_PORT = 7359
JELLYFIN_QUERY = b"who is JellyfinServer?"


def handle_jellyfin(sock, pending, data, addr):
    src_ip, src_port = addr
    src_vlan = vlan_of(src_ip)
    if src_vlan is None:
        return

    if data == JELLYFIN_QUERY:
        target_vlan = other_vlan(src_vlan)
        pending[src_vlan] = (src_ip, src_port, time.ticks_ms())
        vlanrelay.set_next_vlan(target_vlan)
        sock.sendto(data, ("255.255.255.255", JELLYFIN_PORT))
        print("jellyfin: relayed query", src_ip, "-> VLAN", target_vlan)

    elif data[:1] == b"{":
        client_vlan = other_vlan(src_vlan)
        entry = pending[client_vlan]
        if entry is None:
            return
        client_ip, client_port, ts = entry
        if time.ticks_diff(time.ticks_ms(), ts) > PENDING_TIMEOUT_MS:
            pending[client_vlan] = None
            return
        vlanrelay.set_next_vlan(client_vlan)
        sock.sendto(data, (client_ip, client_port))
        print("jellyfin: relayed reply ->", client_ip, ":", client_port)
        pending[client_vlan] = None

    else:
        log("jellyfin: unhandled payload from", src_ip, len(data))


# --- SSDP ----------------------------------------------------------------

SSDP_PORT = 1900
SSDP_GROUP = "239.255.255.250"


def join_multicast_group(sock, local_ip):
    group_bytes = ip_str_to_bytes(SSDP_GROUP)
    iface_bytes = ip_str_to_bytes(local_ip)
    mreq = group_bytes + iface_bytes
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)


def switch_identity(sock, vlan_id):
    vlanrelay.set_next_vlan(vlan_id)
    join_multicast_group(sock, IDENTITY_IP[vlan_id])


def handle_ssdp(sock, pending, data, addr):
    src_ip, src_port = addr
    src_vlan = vlan_of(src_ip)
    if src_vlan is None:
        return

    if data[:8] == b"M-SEARCH":
        target_vlan = other_vlan(src_vlan)
        pending[src_vlan] = (src_ip, src_port, time.ticks_ms())
        switch_identity(sock, target_vlan)
        sock.sendto(data, (SSDP_GROUP, SSDP_PORT))
        print("ssdp: relayed M-SEARCH", src_ip, "-> VLAN", target_vlan)

    elif data[:8] == b"HTTP/1.1":
        client_vlan = other_vlan(src_vlan)
        entry = pending[client_vlan]
        if entry is None:
            return
        client_ip, client_port, ts = entry
        if time.ticks_diff(time.ticks_ms(), ts) > PENDING_TIMEOUT_MS:
            pending[client_vlan] = None
            return
        switch_identity(sock, client_vlan)
        sock.sendto(data, (client_ip, client_port))
        print("ssdp: relayed reply ->", client_ip, ":", client_port)
        pending[client_vlan] = None

    else:
        log("ssdp: unhandled payload from", src_ip, len(data))


# --- Main loop -------------------------------------------------------------

def run(wdt=None):
    """
    wdt: optional machine.WDT instance (see boot.py). If provided, fed
    once per loop iteration -- both after select() returns with data
    AND after it times out with none, so periods of total silence on
    both sockets don't starve the watchdog. If None (e.g. running
    interactively from the REPL for testing), no watchdog behavior at
    all -- safe to use this way without risking an unexpected reset
    mid-debugging session.
    """
    jf_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    jf_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    jf_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    jf_sock.bind(("0.0.0.0", JELLYFIN_PORT))

    ssdp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    ssdp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ssdp_sock.bind(("0.0.0.0", SSDP_PORT))
    try:
        switch_identity(ssdp_sock, VLAN_KIDS)
    except OSError as e:
        print("ssdp: initial join skipped:", e)

    jf_pending = {VLAN_TRUSTED: None, VLAN_KIDS: None}
    ssdp_pending = {VLAN_TRUSTED: None, VLAN_KIDS: None}

    sockets = [jf_sock, ssdp_sock]

    print("combined_relay: running (jellyfin:7359, ssdp:1900)")

    while True:
        try:
            readable, _, _ = select.select(sockets, [], [], 5.0)
        except Exception as e:
            # Broad catch deliberate here -- this is the top-level
            # unattended run loop; log and keep going rather than let
            # any single unexpected exception kill the whole relay for
            # the rest of the week.
            print("combined_relay: select() error:", e)
            if wdt is not None:
                wdt.feed()
            time.sleep(1)
            continue

        if wdt is not None:
            # Fed here unconditionally -- covers both "select returned
            # with data" and "select timed out with nothing to do"
            # paths, so genuine silence on both sockets for a while
            # doesn't itself starve the watchdog. Only a truly stuck
            # select() call or a hang inside a handler (see per-packet
            # handling below) would fail to reach this point in time.
            wdt.feed()

        for s in readable:
            try:
                data, addr = s.recvfrom(2048)
            except OSError as e:
                log("recvfrom error:", e)
                continue
            except Exception as e:
                print("combined_relay: unexpected recvfrom error:", e)
                continue

            try:
                if s is jf_sock:
                    handle_jellyfin(jf_sock, jf_pending, data, addr)
                elif s is ssdp_sock:
                    handle_ssdp(ssdp_sock, ssdp_pending, data, addr)
            except Exception as e:
                # Same reasoning: one bad packet / one transient
                # failure to relay should not take down the whole
                # relay for the rest of an unattended week.
                print("combined_relay: handler error:", e)
