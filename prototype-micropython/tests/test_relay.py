#!/usr/bin/env python3
"""
Host-side tests (CPython) for relay.py, with the MicroPython-only modules
(socket, select, vlanrelay, time.ticks_*) replaced by simulations.

Run:  python3 prototype-micropython/tests/test_relay.py

The SSDP burst replayed in test_ssdp_burst is the one captured on the NAS on
2026-10-14: four DSM "root device" replies (two interfaces, each repeated)
followed by the Synology Media Server's reply.
"""

import errno
import os
import sys
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

# --- simulated clock --------------------------------------------------------

NOW = [0]
time.ticks_ms = lambda: NOW[0]
time.ticks_diff = lambda a, b: a - b
time.ticks_add = lambda a, b: a + b
time.sleep_ms = lambda ms: NOW.__setitem__(0, NOW[0] + ms)


def advance(ms):
    NOW[0] += ms


# --- simulated sockets ------------------------------------------------------

class FakeSocket:
    all = []

    def __init__(self, *a):
        self.bound = None
        self.opts = {}
        self.sent = []      # (data, dest)
        self.inbox = []     # (data, addr)
        self.closed = False
        FakeSocket.all.append(self)

    def setsockopt(self, level, opt, val):
        self.opts[(level, opt)] = val

    def bind(self, addr):
        self.bound = addr

    def sendto(self, data, dest):
        self.sent.append((bytes(data), dest))

    def setblocking(self, flag):
        self.blocking = flag

    def recvfrom(self, n):
        if not self.inbox:
            raise OSError(errno.EAGAIN, "EAGAIN")
        return self.inbox.pop(0)

    def close(self):
        self.closed = True


sock_mod = types.ModuleType("socket")
sock_mod.AF_INET = 2
sock_mod.SOCK_DGRAM = 2
sock_mod.SOL_SOCKET = 1
sock_mod.SO_REUSEADDR = 4
sock_mod.SO_BROADCAST = 6
sock_mod.socket = FakeSocket
sys.modules["socket"] = sock_mod

sel_mod = types.ModuleType("select")
sel_mod.select = lambda socks, w, x, t: ([s for s in socks if s.inbox], [], [])
sys.modules["select"] = sel_mod

# --- simulated firmware -----------------------------------------------------

FW = {
    9: {"bound": True, "ip": "192.0.2.118", "mask": "255.255.255.0", "rx": 0},
    237: {"bound": True, "ip": "198.51.100.100", "mask": "255.255.255.0", "rx": 0},
}
JOINED = []

vr = types.ModuleType("vlanrelay")
vr.add_netif = lambda vid, mac, host: None
vr.join_group = lambda vid, group: JOINED.append((vid, bytes(group)))
vr.stats = lambda: (0, 0)
vr.status = lambda vid: (FW[vid]["bound"], FW[vid]["ip"], FW[vid]["mask"],
                         "0.0.0.0", 10, 5, 0, FW[vid]["rx"])
sys.modules["vlanrelay"] = vr

import relay  # noqa: E402


# --- harness ----------------------------------------------------------------

def fresh(routes=None, cache=False, allow=(), announce=False):
    FakeSocket.all.clear()
    JOINED.clear()
    NOW[0] = 100000
    FW[9].update(bound=True, ip="192.0.2.118")
    FW[237].update(bound=True, ip="198.51.100.100")
    r = relay.Relay(routes=routes, cache=cache, ssdp_allow=allow, announce=announce)
    r.start()
    r.next_refresh = NOW[0] + 10**9
    r.next_status = NOW[0] + 10**9
    return r


def listener(r, name):
    return [s for s, p in r.listen.items() if p["name"] == name][0]


def pending_socks(r):
    return list(r.pending)


MSEARCH = (b'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n'
           b'MAN: "ssdp:discover"\r\nMX: 4\r\nST: upnp:rootdevice\r\n\r\n')
JF_QUERY = b"who is JellyfinServer?"


def ssdp_reply(usn, loc):
    return (b"HTTP/1.1 200 OK\r\nCACHE-CONTROL: max-age=1900\r\nST: upnp:rootdevice\r\n"
            b"USN: " + usn + b"\r\nLOCATION: " + loc + b"\r\n\r\n")


DSM_SHIM = ssdp_reply(b"uuid:73796E6F-6473-6D00-0000-021122334466::upnp:rootdevice",
                      b"http://192.0.2.40:5000/ssdp/desc-DSM-macvlan-shim.xml")
DSM_BOND = ssdp_reply(b"uuid:73796E6F-6473-6D00-0000-021122334455::upnp:rootdevice",
                      b"http://192.0.2.30:5000/ssdp/desc-DSM-bond0.xml")
MEDIA = ssdp_reply(b"uuid:02112233-4455-0211-5544-554433221102::upnp:rootdevice",
                   b"http://192.0.2.30:50001/desc/device.xml")


def query(r, name, data, src):
    s = listener(r, name)
    s.inbox.append((data, src))
    r.step()


def pump(r):
    r.step()


# --- tests ------------------------------------------------------------------

def test_vlan_of_and_start():
    r = fresh()
    assert r.vlan_of("198.51.100.55").vid == 237
    assert r.vlan_of("192.0.2.30").vid == 9
    assert r.vlan_of("10.0.0.1") is None
    assert (237, bytes([239, 255, 255, 250])) in JOINED, "client VLAN joins the SSDP group"
    assert all(v == 237 for v, _ in JOINED), "target VLAN needs no group"
    print("ok  start: both VLANs resolved, only the client VLAN joined multicast")


def test_ssdp_burst():
    r = fresh()
    query(r, "ssdp", MSEARCH, ("198.51.100.50", 40000))
    (ps,) = pending_socks(r)
    assert ps.bound == ("192.0.2.118", 0), "query leaves from the target VLAN's own address"
    assert ps.sent == [(MSEARCH, ("239.255.255.250", 1900))]
    # the captured burst, in order: shim x2, bond x2, media server
    for d in (DSM_SHIM, DSM_BOND, DSM_SHIM, DSM_BOND, MEDIA):
        ps.inbox.append((d, ("192.0.2.30", 1900)))
        pump(r)
    (rs,) = [s for s in FakeSocket.all if s.bound == ("198.51.100.100", 0)]
    got = [d for d, dest in rs.sent]
    assert all(dest == ("198.51.100.50", 40000) for _, dest in rs.sent)
    assert got == [DSM_SHIM, DSM_BOND, MEDIA], "every distinct device is forwarded, duplicates are not"
    assert r.counts["dups"] == 2
    advance(4499)
    pump(r)
    assert ps in r.pending, "window (MX 4 s + margin) still open"
    advance(2)
    pump(r)
    assert ps.closed and not r.pending, "socket released when the window ends"
    print("ok  ssdp: captured burst -> media server reply reaches the client, 2 duplicates dropped")


def test_concurrent_clients():
    r = fresh()
    query(r, "ssdp", MSEARCH, ("198.51.100.50", 40000))
    query(r, "ssdp", MSEARCH.replace(b"upnp:rootdevice", b"ssdp:all"), ("198.51.100.60", 41000))
    a, b = pending_socks(r)
    assert a is not b and len(r.pending) == 2
    b.inbox.append((MEDIA, ("192.0.2.30", 1900)))
    pump(r)
    a.inbox.append((DSM_BOND, ("192.0.2.30", 1900)))
    pump(r)
    (rs,) = [s for s in FakeSocket.all if s.bound == ("198.51.100.100", 0)]
    assert (MEDIA, ("198.51.100.60", 41000)) in rs.sent
    assert (DSM_BOND, ("198.51.100.50", 40000)) in rs.sent
    assert len(rs.sent) == 2, "each reply went only to the client whose query it answered"
    print("ok  two concurrent clients: replies cannot cross over, nobody waits for anybody")


def test_allow_list():
    r = fresh()
    query(r, "ssdp", MSEARCH, ("192.0.2.77", 5000))      # from Trusted: no route
    assert not r.pending
    query(r, "ssdp", MSEARCH, ("172.16.0.5", 5000))        # unknown subnet
    assert not r.pending
    query(r, "ssdp", b"NOTIFY * HTTP/1.1\r\n\r\n", ("198.51.100.50", 40000))
    query(r, "jellyfin", b"hello", ("198.51.100.50", 40001))
    assert not r.pending
    print("ok  allow-list: Trusted->Kids, unknown subnets, NOTIFY and junk are all dropped")


def test_own_address_ignored():
    r = fresh(routes={237: [9], 9: [9]})
    query(r, "ssdp", MSEARCH, ("192.0.2.118", 1900))    # our own re-sent query
    assert not r.pending
    print("ok  loop guard: a query from the relay's own address is ignored")


def test_retry_dedup():
    r = fresh()
    for _ in range(4):
        query(r, "ssdp", MSEARCH, ("198.51.100.50", 40000))
    assert len(r.pending) == 1, "the TV's rapid retries produce one relayed query"
    advance(1600)
    query(r, "ssdp", MSEARCH, ("198.51.100.50", 40000))
    assert len(r.pending) == 2, "after the dedup window a repeat is a new query"
    print("ok  retries: 4 identical queries in a burst -> 1 relayed query")


def test_pending_cap():
    r = fresh()
    for i in range(relay.MAX_PENDING + 3):
        query(r, "ssdp", MSEARCH + bytes([65 + i % 26]) * i, ("198.51.100.%d" % (10 + i), 40000))
    assert len(r.pending) == relay.MAX_PENDING
    assert r.counts["dropped"] >= 3
    print("ok  cap: at most %d queries in flight, the rest dropped" % relay.MAX_PENDING)


def test_jellyfin():
    r = fresh()
    query(r, "jellyfin", JF_QUERY, ("198.51.100.50", 46443))
    (ps,) = pending_socks(r)
    assert ps.bound == ("192.0.2.118", 0)
    assert ps.opts.get((sock_mod.SOL_SOCKET, sock_mod.SO_BROADCAST)) == 1
    assert ps.sent == [(JF_QUERY, ("255.255.255.255", 7359))]
    reply = b'{"Address":"http://jellyfin.example.lan","Id":"x","Name":"nas"}'
    ps.inbox.append((reply, ("192.0.2.30", 7359)))
    pump(r)
    (rs,) = [s for s in FakeSocket.all if s.bound == ("198.51.100.100", 0)]
    assert rs.sent == [(reply, ("198.51.100.50", 46443))]
    advance(2001)
    pump(r)
    assert not r.pending
    print("ok  jellyfin: broadcast out of the target VLAN, JSON reply back to the client")


def test_unbound_target_and_garbage_reply():
    r = fresh()
    FW[9]["bound"] = False
    r.vlans[9].refresh()
    query(r, "ssdp", MSEARCH, ("198.51.100.50", 40000))
    assert not r.pending, "no relay into a VLAN that has no lease"
    FW[9]["bound"] = True
    r.vlans[9].refresh()
    query(r, "ssdp", MSEARCH, ("198.51.100.50", 40009))
    (ps,) = pending_socks(r)
    ps.inbox.append((b"garbage", ("192.0.2.30", 1900)))
    pump(r)
    assert not [s for s in FakeSocket.all if s.bound == ("198.51.100.100", 0) and s.sent]
    print("ok  an unbound target is skipped; a non-reply payload is not forwarded")


def test_mx_parsing():
    w = relay._ssdp_window
    assert w(b"M-SEARCH * HTTP/1.1\r\nMX: 2\r\n\r\n") == 2500
    assert w(b"M-SEARCH * HTTP/1.1\r\nmx: 10\r\n\r\n") == 5500, "MX capped at 5 s"
    assert w(b"M-SEARCH * HTTP/1.1\r\nMX: 0\r\n\r\n") == 1500, "at least 1 s"
    assert w(b"M-SEARCH * HTTP/1.1\r\nHOST: x\r\n\r\n") == 3500, "default 3 s"
    assert w(b"M-SEARCH * HTTP/1.1\r\nMX: abc\r\n\r\n") == 3500
    print("ok  MX parsing: clamped to 1-5 s plus a 0.5 s margin, bad values tolerated")


def test_lease_change_rebinds_reply_socket():
    r = fresh()
    query(r, "ssdp", MSEARCH, ("198.51.100.50", 40000))
    (ps,) = pending_socks(r)
    ps.inbox.append((MEDIA, ("192.0.2.30", 1900)))
    pump(r)
    old = r.vlans[237].reply_sock
    FW[237]["ip"] = "198.51.100.101"
    r.vlans[237].refresh()
    ps.inbox.append((DSM_BOND, ("192.0.2.30", 1900)))
    pump(r)
    assert old.closed and r.vlans[237].reply_sock.bound == ("198.51.100.101", 0)
    print("ok  a changed lease recreates the reply socket on the new address")


def test_failed_forward_is_retried():
    r = fresh()
    query(r, "ssdp", MSEARCH, ("198.51.100.50", 40000))
    (ps,) = pending_socks(r)
    ps.inbox.append((MEDIA, ("192.0.2.30", 1900)))
    pump(r)                                   # creates the reply socket
    (rs,) = [s for s in FakeSocket.all if s.bound == ("198.51.100.100", 0)]
    rs.sent.clear()
    real = rs.sendto
    def broken(data, dest):
        raise OSError(12)
    rs.sendto = broken
    ps.inbox.append((DSM_BOND, ("192.0.2.30", 1900)))
    pump(r)
    assert r.counts["errors"] == 1 and r.pending[ps].forwarded == 1
    rs.sendto = real
    ps.inbox.append((DSM_BOND, ("192.0.2.30", 1900)))
    pump(r)
    assert rs.sent == [(DSM_BOND, ("198.51.100.50", 40000))], "the reply that failed is forwarded on the next try"
    print("ok  a failed forward is not remembered as done, the next copy is forwarded")


def test_socket_creation_failure_is_contained():
    r = fresh()
    real = FakeSocket.__init__
    def boom(self, *a):
        raise OSError(12)
    FakeSocket.__init__ = boom
    try:
        query(r, "ssdp", MSEARCH, ("198.51.100.50", 40000))
    finally:
        FakeSocket.__init__ = real
    assert not r.pending and r.counts["errors"] == 1
    print("ok  running out of sockets is counted and survived, no exception escapes")


def test_burst_is_drained_in_one_pass():
    r = fresh()
    query(r, "ssdp", MSEARCH, ("198.51.100.50", 40000))
    (ps,) = pending_socks(r)
    for d in (DSM_SHIM, DSM_BOND, DSM_SHIM, DSM_BOND, MEDIA):
        ps.inbox.append((d, ("192.0.2.30", 1900)))
    pump(r)                                   # ONE pass of the main loop
    assert not ps.inbox, "all five queued datagrams read in a single pass"
    (rs,) = [s for s in FakeSocket.all if s.bound == ("198.51.100.100", 0)]
    assert [d for d, _ in rs.sent] == [DSM_SHIM, DSM_BOND, MEDIA]
    print("ok  a burst of five replies is drained and forwarded in one pass")


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print("ALL %d TESTS PASS" % len(tests))
