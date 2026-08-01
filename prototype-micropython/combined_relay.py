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
    import network
    lan = network.LAN()
    lan.active(True)
    import combined_relay
    combined_relay.run(lan=lan)
"""

import socket
import select
import time
import vlanrelay
import arp_keepalive

# --- Identity configuration -------------------------------------------------
#
# This is now the single source of truth for registered VLAN
# identities -- add an entry here (and, separately, add the matching
# switch trunk-port tag + Omada gateway/ACL config) to bring a new
# VLAN into the relay. No firmware rebuild needed; vlan_relay.c's
# identity table is populated at runtime via register_identity() below.
#
# NOTE (routing policy, see docs/n-identity-generalization.md): the
# relay logic further down still uses a simple "toggle to the other
# VLAN" rule, which is only well-defined for exactly 2 identities.
# Adding a 3rd+ entry here will register it (and keep its ARP entry
# alive via arp_keepalive), but the actual query/reply RELAY logic
# will need a real routing-policy decision before a 3rd VLAN can
# meaningfully participate in discovery relay -- not yet implemented.

IDENTITIES = [
    {
        "vlan_id": 9,
        "mac": b"\x02\x00\x00\x00\x00\xA9",
        "dhcp": True,
    },
    {
        "vlan_id": 237,
        "mac": b"\x02\x00\x00\x00\x00\xAD",
        "dhcp": True,
    },
]

PLACEHOLDER_IP = b"\x00\x00\x00\x00"

PENDING_TIMEOUT_MS = 5000

# --- Query routing allow-list ------------------------------------------------
#
# Explicit control over WHICH DIRECTION a query is allowed to be
# relayed. Without this, the relay would symmetrically forward a query
# from ANY registered VLAN to the other -- meaning a Trusted-VLAN
# device (or anything that compromises one) could trigger discovery
# INTO Kids VLAN too, not just the intended direction (Kids devices
# discovering Trusted's media server). That's a real, unnecessary
# widening of the relay's surface, and contradicts this project's own
# stated design principle (see docs/protocol-notes.md: "allow-list,
# not general forwarding").
#
# Key: source VLAN. Value: list of VLANs a query from that source is
# allowed to be relayed to. A query from a VLAN not listed here as a
# key, or whose target isn't in that VLAN's allowed list, is dropped
# -- not relayed anywhere, regardless of what PROTOCOLS would
# otherwise match.
QUERY_ROUTES = {
    237: [9],   # Kids -> Trusted only. Trusted -> Kids is NOT allowed:
                # nothing on Kids VLAN is meant to be discoverable
                # FROM Trusted, and Trusted has no need to reach into
                # Kids for anything this relay handles.
}

# --- Protocol allow-list -----------------------------------------------------
#
# This is the single, explicit, auditable list of what this relay is
# willing to forward. Nothing outside this table is ever relayed --
# there is no fallback path, no "relay anything on these ports", and
# no implicit behavior. To allow a third protocol, add an entry here;
# to confirm ONLY Jellyfin + SSDP are relayed, this table IS the
# answer (read it, don't go hunting through handler logic).
#
# Each entry:
#   name       -- for logging only
#   port       -- local UDP port this protocol listens on
#   dest       -- where to resend a matched query: either a literal
#                 ("255.255.255.255" for broadcast) or "MULTICAST_GROUP"
#                 meaning use the protocol's own multicast group
#                 (only meaningful when group is also set)
#   group      -- multicast group to join for receiving (None = no
#                 join needed, e.g. plain broadcast protocols)
#   is_query   -- function(data) -> bool, True if this payload is a
#                 discovery query eligible for relay
#   is_reply   -- function(data) -> bool, True if this payload is a
#                 reply eligible for relay back to a pending requester
#
# Anything that matches neither is_query nor is_reply is logged (if
# DEBUG) and dropped -- never forwarded, never queued, never acted on.

PROTOCOLS = [
    {
        "name": "jellyfin",
        "port": 7359,
        "dest": "255.255.255.255",
        "group": None,
        "is_query": lambda d: d == b"who is JellyfinServer?",
        "is_reply": lambda d: d[:1] == b"{",
    },
    {
        "name": "ssdp",
        "port": 1900,
        "dest": "239.255.255.250",
        "group": "239.255.255.250",
        "is_query": lambda d: d[:8] == b"M-SEARCH",
        "is_reply": lambda d: d[:8] == b"HTTP/1.1",
    },
]

# Set DEBUG = True to restore full per-packet logging (mailbox state,
# ethernet_output tracing, DMA hex dumps come from the C layer and are
# controlled separately -- see firmware-patch/config.h's
# VLAN_RELAY_DEBUG_PRINTS). This Python-level DEBUG only controls THIS
# file's own prints.
DEBUG = False


def log(*args):
    if DEBUG:
        print(*args)


def ip_str_to_bytes(ip_str):
    parts = ip_str.split(".")
    return bytes(int(p) for p in parts)


def ip_bytes_to_str(ip_bytes):
    return ".".join(str(b) for b in ip_bytes)


# Populated by register_all_identities() once real addresses are known
# (either the static config below, or whatever DHCP actually handed
# back) -- everything else in this file reads FROM this, never from
# IDENTITIES directly, since IDENTITIES may not contain a real IP at
# all for DHCP-sourced entries.
_IDENTITY_IP = {}
_PREFIX_TO_VLAN = {}
_ALL_VLAN_IDS = [ident["vlan_id"] for ident in IDENTITIES]


def _resolve_identity_dhcp(ident, lan, wdt=None):
    """
    Bootstrap sequence for a DHCP-sourced identity:
    1. Register with a placeholder address (0.0.0.0) -- just enough
       to make this vlan_id/MAC taggable at all, since tagging
       requires an already-registered identity (see module docstring
       discussion / commit message for the chicken-and-egg reasoning).
    2. Switch to it (applies the MAC + placeholder IP + VLAN tag).
    3. Run DHCP under that now-correctly-tagged identity. Thanks to
       the sticky mailbox (see docs/dual-mac-redesign.md), the WHOLE
       multi-packet DORA exchange -- not just the first packet --
       stays correctly tagged, unlike the original single-shot mailbox
       design that broke on DHCP retries.
    4. Re-register the SAME vlan_id with the real, obtained address --
       register_identity() updates an existing table entry in place
       rather than erroring on a duplicate vlan_id, so this just works
       with no new C code needed.
    """
    # Bounce the interface before registering/switching. CONFIRMED VIA
    # TESTING (2026-07-17): without this, a SECOND sequential DHCP
    # negotiation on the same netif (for a different identity)
    # silently returns 0.0.0.0 instead of either a real lease or a
    # timeout error -- lwIP's DHCP client appears to retain state
    # across negotiations that a plain identity swap (MAC/IP/VLAN via
    # set_next_vlan) does not clear. A full lan.active(False)/
    # lan.active(True) cycle does clear it.
    #
    # ORDER MATTERS: the bounce must happen BEFORE set_next_vlan(),
    # not after -- lan.active(True) re-reads the board's hardware
    # default MAC into netif.hwaddr, which would silently undo our
    # synthetic identity MAC if applied first. Verified against a
    # manual REPL test where bounce-then-switch produced a correct
    # lease and switch-then-bounce (the original, wrong order) did
    # not.
    lan.active(False)
    lan.active(True)

    vlanrelay.register_identity(
        ident["vlan_id"], ident["mac"],
        PLACEHOLDER_IP, PLACEHOLDER_IP, PLACEHOLDER_IP,
    )
    vlanrelay.set_next_vlan(ident["vlan_id"])

    print("dhcp: negotiating for VLAN", ident["vlan_id"], "...")
    if wdt is not None:
        # Feed immediately before the blocking call -- DHCP
        # negotiation alone can approach the watchdog timeout, so this
        # gives it a fresh full budget rather than whatever's left
        # over from earlier bootstrap steps.
        wdt.feed()
    lan.ifconfig("dhcp")
    real_ip, real_mask, real_gw, _dns = lan.ifconfig()
    print("dhcp: VLAN", ident["vlan_id"], "got", real_ip)

    vlanrelay.register_identity(
        ident["vlan_id"], ident["mac"],
        ip_str_to_bytes(real_ip), ip_str_to_bytes(real_mask),
        ip_str_to_bytes(real_gw),
    )
    return real_ip


def register_all_identities(lan=None, wdt=None):
    """
    Pushes every entry in IDENTITIES down into the C layer's identity
    table, resolving DHCP-sourced entries first if needed. Must be
    called once at startup before any set_next_vlan()/announce() call
    references a VLAN ID.

    lan: the network.LAN() instance -- required if any IDENTITIES
    entry has "dhcp": True, since DHCP negotiation goes through it.
    wdt: optional machine.WDT instance. IMPORTANT: this function can
    block for several seconds per DHCP-sourced identity (real DHCP
    negotiation, not instant) -- this happens BEFORE the main loop in
    run() ever starts, meaning the main loop's own wdt.feed() calls
    haven't begun yet. Without feeding here too, a watchdog armed
    before calling this (see boot.py) can starve and force-reset the
    MCU mid-bootstrap -- which looks exactly like a random USB
    disconnect/reconnect, and was in fact happening (see repo history/
    commit message for the dmesg log that caught this).
    """
    for ident in IDENTITIES:
        if ident.get("dhcp"):
            if lan is None:
                raise ValueError(
                    "IDENTITIES has a dhcp entry but no lan object was "
                    "passed to register_all_identities()")
            real_ip = _resolve_identity_dhcp(ident, lan, wdt)
        else:
            vlanrelay.register_identity(
                ident["vlan_id"], ident["mac"],
                ip_str_to_bytes(ident["ip"]),
                ip_str_to_bytes(ident["netmask"]),
                ip_str_to_bytes(ident["gw"]),
            )
            real_ip = ident["ip"]

        _IDENTITY_IP[ident["vlan_id"]] = real_ip
        prefix = ".".join(real_ip.split(".")[:3]) + "."
        _PREFIX_TO_VLAN[prefix] = ident["vlan_id"]
        print("registered identity: VLAN", ident["vlan_id"], "->", real_ip)

        if wdt is not None:
            wdt.feed()


def vlan_of(ip):
    for prefix, vlan_id in _PREFIX_TO_VLAN.items():
        if ip.startswith(prefix):
            return vlan_id
    return None


# --- Generic relay engine ---------------------------------------------------
#
# One implementation, driven entirely by PROTOCOLS above. There is
# deliberately no protocol-specific code path here -- if it's not
# expressible as (port, dest, group, is_query, is_reply), it doesn't
# get relayed. This replaces what used to be two separate,
# hand-duplicated handle_jellyfin()/handle_ssdp() functions.


def join_multicast_group(sock, group, local_ip):
    group_bytes = ip_str_to_bytes(group)
    iface_bytes = ip_str_to_bytes(local_ip)
    mreq = group_bytes + iface_bytes
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)


def switch_identity(sock, vlan_id, group):
    vlanrelay.set_next_vlan(vlan_id)
    if group is not None:
        join_multicast_group(sock, group, _IDENTITY_IP[vlan_id])


def handle_protocol(proto, sock, pending, data, addr):
    src_ip, src_port = addr
    src_vlan = vlan_of(src_ip)
    if src_vlan is None:
        return

    if proto["is_query"](data):
        allowed_targets = QUERY_ROUTES.get(src_vlan, [])
        if not allowed_targets:
            log(proto["name"], ": dropped query from VLAN", src_vlan,
                "-- no allowed route for this source VLAN")
            return
        target_vlan = allowed_targets[0]
        pending[src_vlan] = (src_ip, src_port, time.ticks_ms())
        switch_identity(sock, target_vlan, proto["group"])
        sock.sendto(data, (proto["dest"], proto["port"]))
        print(proto["name"], ": relayed query", src_ip, "-> VLAN", target_vlan)

    elif proto["is_reply"](data):
        # The reply's own source VLAN tells us which "target_vlan" this
        # was relayed to a moment ago -- so client_vlan is whichever
        # VLAN had a pending entry matching where this reply arrived
        # FROM. Look across all pending entries whose relay target was
        # src_vlan, rather than assuming a fixed "other" relationship
        # (which no longer holds now that routing isn't symmetric).
        client_vlan = None
        for candidate_vlan, entry in pending.items():
            if entry is not None and src_vlan in QUERY_ROUTES.get(candidate_vlan, []):
                client_vlan = candidate_vlan
                break
        if client_vlan is None:
            return
        entry = pending[client_vlan]
        if entry is None:
            return
        client_ip, client_port, ts = entry
        if time.ticks_diff(time.ticks_ms(), ts) > PENDING_TIMEOUT_MS:
            pending[client_vlan] = None
            return
        switch_identity(sock, client_vlan, proto["group"])
        sock.sendto(data, (client_ip, client_port))
        print(proto["name"], ": relayed reply ->", client_ip, ":", client_port)
        pending[client_vlan] = None

    else:
        # Deliberately silent drop, not a fallback relay path. Only
        # logged in DEBUG mode -- this is the "everything else is
        # dropped" enforcement point for the allow-list above.
        log(proto["name"], ": dropped non-matching payload from", src_ip,
            "len=", len(data))


# --- Main loop -------------------------------------------------------------

def run(lan=None, wdt=None):
    """
    lan: the network.LAN() instance, already active(). Required if any
    IDENTITIES entry uses "dhcp": True. If omitted and no entries need
    DHCP, an inactive placeholder is fine.
    wdt: optional machine.WDT instance (see boot.py). If provided, fed
    once per loop iteration -- both after select() returns with data
    AND after it times out with none, so periods of total silence on
    both sockets don't starve the watchdog. If None (e.g. running
    interactively from the REPL for testing), no watchdog behavior at
    all -- safe to use this way without risking an unexpected reset
    mid-debugging session.
    """
    register_all_identities(lan, wdt)

    # One socket + one pending-request table per PROTOCOLS entry --
    # built generically, nothing hardcoded per-protocol here.
    sock_by_proto = {}
    pending_by_proto = {}

    for proto in PROTOCOLS:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if proto["group"] is None:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind(("0.0.0.0", proto["port"]))
        if proto["group"] is not None:
            try:
                switch_identity(s, _ALL_VLAN_IDS[-1], proto["group"])
            except OSError as e:
                print(proto["name"], ": initial join skipped:", e)
        sock_by_proto[proto["name"]] = s
        pending_by_proto[proto["name"]] = {vid: None for vid in _ALL_VLAN_IDS}

    keepalive = arp_keepalive.ArpKeepalive(_ALL_VLAN_IDS)

    sockets = list(sock_by_proto.values())
    sock_to_proto = {sock_by_proto[p["name"]]: p for p in PROTOCOLS}

    print("combined_relay: running (", ", ".join(
        p["name"] + ":" + str(p["port"]) for p in PROTOCOLS), ")")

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

        # Non-blocking, cheap -- only actually does anything once per
        # REANNOUNCE_INTERVAL_MS per identity. See arp_keepalive.py
        # for why this keeps every registered VLAN's ARP/MAC-table
        # entry alive without needing true simultaneous hardware
        # presence.
        keepalive.tick()

        for s in readable:
            try:
                data, addr = s.recvfrom(2048)
            except OSError as e:
                log("recvfrom error:", e)
                continue
            except Exception as e:
                print("combined_relay: unexpected recvfrom error:", e)
                continue

            proto = sock_to_proto[s]
            try:
                handle_protocol(proto, s, pending_by_proto[proto["name"]],
                    data, addr)
            except Exception as e:
                # Same reasoning: one bad packet / one transient
                # failure to relay should not take down the whole
                # relay for the rest of an unattended week.
                print("combined_relay: handler error:", e)
