"""
Jellyfin discovery relay -- Phase 1 (MicroPython prototype).

See docs/relay-core-design.md in the project repo for the full design
rationale, especially why this can't be a naive "just retransmit the
bytes" relay (source-IP forgery isn't available; replies need to be
explicitly routed back to the original client).

Run from the MicroPython REPL:
    import jellyfin_relay
    jellyfin_relay.run()
"""

import socket
import time
import vlanrelay

LISTEN_PORT = 7359
QUERY_PAYLOAD = b"who is JellyfinServer?"

VLAN_TRUSTED = 9
VLAN_KIDS = 237

# Simple prefix check -- avoids depending on the `ipaddress` module,
# which may not be present in a minimal MicroPython build.
PREFIX_TRUSTED = "192.0.2."
PREFIX_KIDS = "198.51.100."

# How long a pending (unanswered) query stays valid, in milliseconds.
# Generous, but bounded -- observed client behavior (Phase 1 capture)
# is rapid retries every ~20-40ms in a burst, so a stale reply arriving
# seconds later is almost certainly unrelated to a still-relevant
# request.
PENDING_TIMEOUT_MS = 5000


def vlan_of(ip):
    """Return VLAN_TRUSTED, VLAN_KIDS, or None if ip isn't recognized."""
    if ip.startswith(PREFIX_TRUSTED):
        return VLAN_TRUSTED
    if ip.startswith(PREFIX_KIDS):
        return VLAN_KIDS
    return None


def other_vlan(vlan):
    return VLAN_KIDS if vlan == VLAN_TRUSTED else VLAN_TRUSTED


def run():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.bind(("0.0.0.0", LISTEN_PORT))

    # One pending slot per VLAN direction -- see docs/relay-core-design.md
    # for why a single most-recent-wins slot per direction is sufficient
    # rather than a full request-ID-keyed table.
    #   pending[VLAN_TRUSTED] = (client_ip, client_port, timestamp_ms)
    #   -- holds a query that ORIGINATED on Trusted, forwarded to Kids,
    #      awaiting a reply to route back to Trusted.
    pending = {VLAN_TRUSTED: None, VLAN_KIDS: None}

    print("jellyfin_relay: listening on UDP", LISTEN_PORT)

    while True:
        try:
            data, addr = sock.recvfrom(1024)
        except OSError:
            continue  # non-blocking/timeout paths, if configured later

        src_ip, src_port = addr
        src_vlan = vlan_of(src_ip)

        if src_vlan is None:
            # Not from either whitelisted subnet -- shouldn't normally
            # happen given vlan_relay_check's filtering, but guard
            # anyway rather than assume.
            continue

        if data == QUERY_PAYLOAD:
            # --- This is a client query ---
            target_vlan = other_vlan(src_vlan)

            pending[src_vlan] = (src_ip, src_port, time.ticks_ms())

            vlanrelay.set_next_vlan(target_vlan)
            n = sock.sendto(data, ("255.255.255.255", LISTEN_PORT))

            print("relayed query", src_ip, "->", "VLAN", target_vlan,
                  "sendto returned", n)

        elif data[:1] == b"{":
            # --- This looks like a JSON reply from a Jellyfin server ---
            # The server replied to OUR broadcast (sent under the
            # relay's own identity), so this arrives with src_vlan =
            # whichever VLAN we forwarded the query onto. The pending
            # entry we need is the one for the OTHER vlan (the client's
            # original vlan).
            client_vlan = other_vlan(src_vlan)
            entry = pending[client_vlan]

            if entry is None:
                continue  # no one waiting, nothing to forward

            client_ip, client_port, ts = entry
            if time.ticks_diff(time.ticks_ms(), ts) > PENDING_TIMEOUT_MS:
                pending[client_vlan] = None
                continue  # stale, drop

            vlanrelay.set_next_vlan(client_vlan)
            sock.sendto(data, (client_ip, client_port))

            print("relayed reply ->", client_ip, ":", client_port)

            # Consumed -- clear so a second, possibly duplicate reply
            # doesn't get forwarded again to a now-satisfied client.
            pending[client_vlan] = None

        else:
            print("unhandled payload from", src_ip, ":", src_port,
                  "len=", len(data), "first20=", data[:20])
