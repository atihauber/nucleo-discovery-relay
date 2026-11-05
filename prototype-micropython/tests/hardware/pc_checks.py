#!/usr/bin/env python3
"""
Checks the relay from a PC on the Trusted network (192.0.2.0/24) while the
board runs loopback_routes.py. Replies that come from the relay's Trusted
address were forwarded by the relay; replies from anything else came straight
from the server and are only counted for comparison.

    pc_checks.py MY_IP once                 one Jellyfin + one SSDP search
    pc_checks.py MY_IP burst N              N searches at the same instant
    pc_checks.py MY_IP soak COUNT SECONDS   one SSDP search every SECONDS

MY_IP is this PC's Trusted address (`ip -4 -br addr`). RELAY_IP below is the
board's Trusted lease.

What good looks like on this network: SSDP returns three distinct devices (two
DSM entries and the Synology Media Server), each once; Jellyfin returns one
reply; `burst` up to 5 returns all three devices to every client.
"""
import socket
import sys
import threading
import time

RELAY_IP = "192.0.2.118"
SSDP_GROUP = ("239.255.255.250", 1900)
MSEARCH = (b'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\n'
           b'MX: 2\r\nST: upnp:rootdevice\r\n\r\n')
JELLYFIN = b"who is JellyfinServer?"


def ssdp_socket(my_ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(my_ip))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    s.bind((my_ip, 0))
    s.settimeout(0.2)
    return s


def device_key(d):
    if b"LOCATION:" in d:
        return d.split(b"LOCATION:")[1].split(b"\r\n")[0].strip()
    return d[:40]


def collect(s, seconds):
    relayed, direct = set(), set()
    t0 = time.time()
    while time.time() - t0 < seconds:
        try:
            d, a = s.recvfrom(4096)
        except socket.timeout:
            continue
        (relayed if a[0] == RELAY_IP else direct).add(device_key(d))
    return relayed, direct


def once(my_ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.bind((my_ip, 0))
    s.settimeout(0.2)
    s.sendto(JELLYFIN, ("255.255.255.255", 7359))
    rel, dire = collect(s, 3)
    print("Jellyfin: %d reply forwarded by the relay (%d direct)  %s" %
          (len(rel), len(dire), "OK" if len(rel) == 1 else "<<< expected 1"))
    s = ssdp_socket(my_ip)
    s.sendto(MSEARCH, SSDP_GROUP)
    rel, dire = collect(s, 5)
    print("SSDP:     %d distinct devices forwarded by the relay (%d direct)  %s" %
          (len(rel), len(dire), "OK" if len(rel) == 3 else "<<< expected 3"))
    for k in sorted(rel):
        print("          ", k.decode(errors="replace"))
    return len(rel) == 3


def burst(my_ip, n):
    barrier = threading.Barrier(n)
    result = {}

    def client(i):
        s = ssdp_socket(my_ip)
        barrier.wait()
        s.sendto(MSEARCH.replace(b"\r\n\r\n", b"\r\nUSER-AGENT: client%d\r\n\r\n" % i), SSDP_GROUP)
        result[i] = collect(s, 5)

    threads = [threading.Thread(target=client, args=(i,)) for i in range(n)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    full = sum(1 for r, _ in result.values() if len(r) == 3)
    part = sum(1 for r, _ in result.values() if 0 < len(r) < 3)
    none = sum(1 for r, _ in result.values() if not r)
    dfull = sum(1 for _, d in result.values() if len(d) == 3)
    print("%d simultaneous searches: %d complete, %d partial, %d got nothing via the relay"
          "  (directly from the server: %d of %d complete)" % (n, full, part, none, dfull, n))


def soak(my_ip, count, seconds):
    t0 = time.time()
    for _ in range(count):
        s = ssdp_socket(my_ip)
        s.sendto(MSEARCH, SSDP_GROUP)
        rel, _ = collect(s, 4)
        s.close()
        print("%s  +%4.0f min  %d devices forwarded  %s" % (
            time.strftime("%H:%M:%S"), (time.time() - t0) / 60, len(rel),
            "OK" if len(rel) == 3 else "<<< multicast not reaching the relay" if not rel else "partial"),
            flush=True)
        time.sleep(seconds)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    ip, cmd = sys.argv[1], sys.argv[2]
    if cmd == "once":
        sys.exit(0 if once(ip) else 1)
    elif cmd == "burst":
        burst(ip, int(sys.argv[3]))
    elif cmd == "soak":
        soak(ip, int(sys.argv[3]), float(sys.argv[4]))
    else:
        print(__doc__)
        sys.exit(2)
