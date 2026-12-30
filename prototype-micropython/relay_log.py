#!/usr/bin/env python3
"""
Reads the discovery relay's RAM log and live state over the network, from a
machine on the Trusted VLAN (the relay answers nobody else). Host-side tool,
plain CPython, no dependencies.

    ./relay_log.py            state, then the whole log, with wall-clock times
    ./relay_log.py --state    only what the relay holds right now
    ./relay_log.py --log      only the log
    ./relay_log.py --host IP  skip finding the relay
    ./relay_log.py --site FILE  MAC and broadcast address from the site file
                                (or set RELAY_SITE; without either, the
                                example values below are used)

Finding the relay: its address floats in the DHCP pool, but its MAC on
Trusted is fixed (02:00:00:00:00:a9), so the address is taken from this
machine's neighbour table. If it is not there, a probe goes to the VLAN's
broadcast address: the relay answers directly (or, behind a host firewall
that drops an answer to a broadcast, its ARP request for us puts it in the
neighbour table) and the address is looked up again.

The relay keeps no clock; each line carries its uptime in seconds, and the
time shown is worked out from the uptime it reports when read (a few seconds
of drift a day). Protocol: relay.py on_log_request().
"""

import argparse
import os
import re
import socket
import subprocess
import sys
import time

PORT = 7365
MAC = "02:00:00:00:00:a9"
BROADCAST = "192.0.2.255"
TIMEOUT_S = 1.0
TRIES = 3


def neighbour_ip(mac=MAC):
    try:
        out = subprocess.run(["ip", "-4", "neigh", "show"], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        if ("lladdr " + mac) in line.lower() and "FAILED" not in line:
            return line.split()[0]
    return None


def ask(sock, host, payload, parts=1):
    """Sends payload, returns [(header dict, data bytes)] of the answers."""
    for _ in range(TRIES):
        sock.sendto(payload, (host, PORT))
        got = []
        deadline = time.time() + TIMEOUT_S
        while time.time() < deadline and len(got) < parts:
            sock.settimeout(max(0.05, deadline - time.time()))
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                break
            head, _, body = data.partition(b"\n")
            if not head.startswith(b"RELAYLOG"):
                continue
            h = dict(kv.split("=", 1) for kv in head.decode().split()[2:])
            h["_from"] = addr[0]
            h["_t"] = time.time()
            got.append((h, body))
            if "part" in h:
                parts = int(h["part"].split("/")[1])
        if got:
            return got
    return []


def find(sock, broadcast, mac=MAC):
    ip = neighbour_ip(mac)
    if ip:
        return ip
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    got = ask(sock, broadcast, b"state")
    if got:
        return got[0][0]["_from"]
    return neighbour_ip(mac)


def wall(up_now, t_now, sec):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t_now - (up_now - sec)))


def show_state(sock, host):
    got = ask(sock, host, b"state", parts=1)
    if not got:
        sys.exit("no answer from %s:%d" % (host, PORT))
    got.sort(key=lambda g: int(g[0]["part"].split("/")[0]))
    h = got[0][0]
    print("== state of %s, up %s s (since %s)" % (host, h["up"], wall(int(h["up"]), h["_t"], 0)))
    sys.stdout.write(b"".join(body for _, body in got).decode(errors="replace"))


def show_log(sock, host, raw=False):
    data = b""
    offset = 0
    first = None
    while True:
        got = ask(sock, host, b"log %d" % offset)
        if not got:
            sys.exit("no answer from %s:%d at offset %d" % (host, PORT, offset))
        h, body = got[0]
        start, total = int(h["from"]), int(h["total"])
        offset = start + len(body)
        if first is None:
            first = h
            if start > 0:
                body = body.partition(b"\n")[2]   # the ring cut the oldest line
        data += body
        if offset >= total or not got[0][1]:
            break
    up, t = int(first["up"]), first["_t"]
    print("== log of %s: %s bytes written, %s kept" % (host, first["total"], min(int(first["total"]), int(first["size"]))))
    for line in data.decode(errors="replace").splitlines():
        m = re.match(r"(\d+) (.*)", line)
        if not m:
            continue
        sec, msg = int(m.group(1)), m.group(2)
        print("%s  %s" % (("%8d" % sec) if raw else wall(up, t, sec), msg))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--host", help="relay's Trusted address (default: find it)")
    ap.add_argument("--site", default=os.environ.get("RELAY_SITE"),
                    help="site file (default: $RELAY_SITE): the MAC and broadcast address to find the relay by")
    ap.add_argument("--broadcast", help="broadcast address for finding it (default: from the site file)")
    ap.add_argument("--state", action="store_true", help="only the live state")
    ap.add_argument("--log", action="store_true", help="only the log")
    ap.add_argument("--raw", action="store_true", help="uptime seconds instead of times")
    a = ap.parse_args()
    mac, broadcast = MAC, BROADCAST
    if a.site:
        import site_check
        try:
            site = site_check.load(a.site)
        except site_check.SiteError as e:
            sys.exit("site: %s" % e)
        mac = site_check.log_mac(site) or mac
        broadcast = site.get("log_broadcast", broadcast)
    broadcast = a.broadcast or broadcast
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", 0))
    host = a.host or find(sock, broadcast, mac)
    if not host:
        sys.exit("relay not found (MAC %s not in the neighbour table, no answer on %s); "
                 "give --host, or --site if you haven't" % (mac, broadcast))
    if not a.log:
        show_state(sock, host)
    if not a.state:
        show_log(sock, host, a.raw)


if __name__ == "__main__":
    main()
