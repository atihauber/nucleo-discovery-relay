#!/usr/bin/env python3
"""
Checks the relay from a PC on the Trusted network (192.0.2.0/24) while the
board runs loopback_routes.py. Replies that come from the relay's Trusted
address were forwarded by the relay; replies from anything else came straight
from the server and are only counted for comparison.

    pc_checks.py MY_IP once                 one Jellyfin + one SSDP search
    pc_checks.py MY_IP burst N              N searches at the same instant
    pc_checks.py MY_IP soak COUNT SECONDS   one SSDP search every SECONDS
    pc_checks.py MY_IP listen SECONDS       print the NOTIFY announcements seen

MY_IP is this PC's Trusted address (`ip -4 -br addr`). The relay's own address
is found by its MAC address, since it is a floating DHCP lease.

What good looks like on this network (SSDP_ALLOW in relay.py lets only the
Synology Media Server through; the two DSM root-device entries are hidden):
`ssdp:all` returns six entries, `upnp:rootdevice` one, Jellyfin one reply;
`burst` up to 5 returns every entry to every client. With the reply cache warm
the answers arrive within milliseconds (the latency is printed); with it cold
they arrive as the NAS answers (up to the search's MX).
"""
import socket
import subprocess
import sys
import threading
import time

RELAY_MAC = "02:00:00:00:00:a9"   # the relay's Trusted identity; its IP floats (DHCP)
RELAY_IP = None                   # found by MAC at start (find_relay_ip)
SSDP_GROUP = ("239.255.255.250", 1900)
def msearch(st=b"upnp:rootdevice", mx=2):
    return (b'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\n'
            b'MX: ' + str(mx).encode() + b'\r\nST: ' + st + b'\r\n\r\n')


MSEARCH = msearch()
JELLYFIN = b"who is JellyfinServer?"


def _neighbours():
    out = subprocess.run(["ip", "neigh", "show"], capture_output=True, text=True).stdout
    return {line.split()[0]: line.split()[line.split().index("lladdr") + 1].lower()
            for line in out.splitlines() if "lladdr" in line}


def find_relay_ip(my_ip):
    """The relay's address is a DHCP lease, so find it by its fixed MAC in this
    PC's neighbour table. If it is not there yet, nudge the table: one UDP
    packet to every host of the /24 makes the PC ARP for each."""
    for _ in range(2):
        for ip, mac in _neighbours().items():
            if mac == RELAY_MAC:
                return ip
        prefix = my_ip.rsplit(".", 1)[0]
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind((my_ip, 0))
        for host in range(1, 255):
            try:
                s.sendto(b"", ("%s.%d" % (prefix, host), 9))
            except OSError:
                pass
        time.sleep(2)
    sys.exit("relay (MAC %s) not found on %s.0/24: is it running?" % (RELAY_MAC, prefix))


def ssdp_socket(my_ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(my_ip))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    s.bind((my_ip, 0))
    s.settimeout(0.2)
    return s


def device_key(d):
    for name in (b"USN:", b"LOCATION:"):
        if name in d:
            return d.split(name)[1].split(b"\r\n")[0].strip()
    return d[:40]


def collect(s, seconds):
    """Returns (relayed, direct, times): the distinct entries the relay
    forwarded, those that came straight from a server, and the arrival times
    (seconds after the call started) of the relayed ones."""
    relayed, direct, times = set(), set(), []
    t0 = time.time()
    while time.time() - t0 < seconds:
        try:
            d, a = s.recvfrom(4096)
        except socket.timeout:
            continue
        k = device_key(d)
        if a[0] == RELAY_IP:
            if k not in relayed:
                times.append(time.time() - t0)
            relayed.add(k)
        else:
            direct.add(k)
    return relayed, direct, times


def once(my_ip):
    ok = True
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.bind((my_ip, 0))
    s.settimeout(0.2)
    t0 = time.time()
    s.sendto(JELLYFIN, ("255.255.255.255", 7359))
    rel, dire, times = collect(s, 3)
    good = len(rel) == 1
    ok &= good
    print("Jellyfin:               %d reply forwarded by the relay, last after %3.0f ms  %s" %
          (len(rel), 1000 * max(times or [0]), "OK" if good else "<<< expected 1"))
    for label, st, want in (("SSDP upnp:rootdevice:   ", b"upnp:rootdevice", 1),
                            ("SSDP ssdp:all:          ", b"ssdp:all", 6)):
        s = ssdp_socket(my_ip)
        s.sendto(msearch(st), SSDP_GROUP)
        rel, dire, times = collect(s, 5)
        good = len(rel) == want
        ok &= good
        print("%s%d entries forwarded by the relay, last after %3.0f ms  %s" %
              (label, len(rel), 1000 * max(times or [0]), "OK" if good else "<<< expected %d" % want))
        s.close()
    return ok


def burst(my_ip, n):
    barrier = threading.Barrier(n)
    result = {}

    def client(i):
        s = ssdp_socket(my_ip)
        barrier.wait()
        s.sendto(msearch(b"ssdp:all").replace(b"\r\n\r\n", b"\r\nUSER-AGENT: client%d\r\n\r\n" % i), SSDP_GROUP)
        result[i] = collect(s, 5)[:2]

    threads = [threading.Thread(target=client, args=(i,)) for i in range(n)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    full = sum(1 for r, _ in result.values() if len(r) == 6)
    part = sum(1 for r, _ in result.values() if 0 < len(r) < 6)
    none = sum(1 for r, _ in result.values() if not r)
    dfull = sum(1 for _, d in result.values() if len(d) >= 6)
    print("%d simultaneous searches: %d complete, %d partial, %d got nothing via the relay"
          "  (directly from the server: %d of %d complete)" % (n, full, part, none, dfull, n))


def listen(my_ip, seconds):
    """Joins the SSDP group and prints every NOTIFY, marking those sent by the
    relay (its announcements of the cached devices)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("", 1900))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                 socket.inet_aton(SSDP_GROUP[0]) + socket.inet_aton(my_ip))
    s.settimeout(0.5)
    t0 = time.time()
    n = 0
    while time.time() - t0 < seconds:
        try:
            d, a = s.recvfrom(4096)
        except socket.timeout:
            continue
        if not d.startswith(b"NOTIFY"):
            continue
        h = {}
        for line in d.split(b"\r\n")[1:]:
            if b":" in line:
                k, v = line.split(b":", 1)
                h[k.strip().upper()] = v.strip()
        mine = a[0] == RELAY_IP
        n += 1 if mine else 0
        print("%s  %s  %-9s %s  NT=%s" % (time.strftime("%H:%M:%S"),
              "RELAY" if mine else a[0], h.get(b"NTS", b"?").decode().replace("ssdp:", ""),
              h.get(b"USN", b"?").decode()[-40:], h.get(b"NT", b"?").decode()[-44:]), flush=True)
    print("%d announcement(s) from the relay in %d s" % (n, seconds))


def soak(my_ip, count, seconds):
    t0 = time.time()
    for _ in range(count):
        s = ssdp_socket(my_ip)
        s.sendto(msearch(b"ssdp:all"), SSDP_GROUP)
        rel, _, _ = collect(s, 4)
        s.close()
        print("%s  +%4.0f min  %d entries forwarded  %s" % (
            time.strftime("%H:%M:%S"), (time.time() - t0) / 60, len(rel),
            "OK" if len(rel) == 6 else "<<< multicast not reaching the relay" if not rel else "partial"),
            flush=True)
        time.sleep(seconds)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    ip, cmd = sys.argv[1], sys.argv[2]
    RELAY_IP = find_relay_ip(ip)
    print("relay found at %s (MAC %s)" % (RELAY_IP, RELAY_MAC))
    if cmd == "once":
        sys.exit(0 if once(ip) else 1)
    elif cmd == "burst":
        burst(ip, int(sys.argv[3]))
    elif cmd == "listen":
        listen(ip, int(sys.argv[3]))
    elif cmd == "soak":
        soak(ip, int(sys.argv[3]), float(sys.argv[4]))
    else:
        print(__doc__)
        sys.exit(2)
