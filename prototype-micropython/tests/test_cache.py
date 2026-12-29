#!/usr/bin/env python3
"""
Host-side tests (CPython) for the reply cache: reply_cache.py on its own, and
relay.py's use of it (answering from memory, refreshing, expiry, NOTIFY in and
out, announcements). Shares the simulated sockets, clock and firmware of
test_relay.py.

Run:  python3 prototype-micropython/tests/test_cache.py

The NAS answers used here are the eight distinct replies it gave to an
`ssdp:all` search on 2026-10-15: two DSM "root device" entries (port 5000) and
the six entries of the Synology Media Server (port 50001).
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import test_relay as T  # noqa: E402  (sets up the simulated modules)
import relay  # noqa: E402
import reply_cache as rc  # noqa: E402

ALLOW = ((b"192.0.2.30", b"50001"),)
UUID = b"uuid:02112233-4455-0211-5544-554433221102"
MEDIA_LOC = b"http://192.0.2.30:50001/desc/device.xml"
ROOT = b"upnp:rootdevice"
MSERVER = b"urn:schemas-upnp-org:device:MediaServer:1"
CDIR = b"urn:schemas-upnp-org:service:ContentDirectory:1"
CMGR = b"urn:schemas-upnp-org:service:ConnectionManager:1"
MSREG = b"urn:microsoft.com:service:X_MS_MediaReceiverRegistrar:1"


def reply(st, usn, loc, server=b"Linux/4.4.302+, UPnP/1.0, Portable SDK for UPnP devices/1.12.1"):
    return (b"HTTP/1.1 200 OK\r\nCACHE-CONTROL: max-age=1900\r\nEXT:\r\nLOCATION: " + loc
            + b"\r\nSERVER: " + server + b"\r\nST: " + st + b"\r\nUSN: " + usn + b"\r\n\r\n")


MEDIA_REPLIES = [
    reply(ROOT, UUID + b"::" + ROOT, MEDIA_LOC),
    reply(UUID, UUID, MEDIA_LOC),
    reply(MSERVER, UUID + b"::" + MSERVER, MEDIA_LOC),
    reply(CMGR, UUID + b"::" + CMGR, MEDIA_LOC),
    reply(CDIR, UUID + b"::" + CDIR, MEDIA_LOC),
    reply(MSREG, UUID + b"::" + MSREG, MEDIA_LOC),
]
DSM_REPLIES = [
    reply(ROOT, b"uuid:73796E6F-6473-6D00-0000-021122334466::upnp:rootdevice",
          b"http://192.0.2.40:5000/ssdp/desc-DSM-macvlan-shim.xml", b"Synology/DSM/192.0.2.40"),
    reply(ROOT, b"uuid:73796E6F-6473-6D00-0000-021122334455::upnp:rootdevice",
          b"http://192.0.2.30:5000/ssdp/desc-DSM-bond0.xml", b"Synology/DSM/192.0.2.30"),
]


def msearch(st, mx=3):
    return (b'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\n'
            b'MX: ' + str(mx).encode() + b'\r\nST: ' + st + b'\r\n\r\n')


def notify(nts, usn, nt, loc=MEDIA_LOC):
    n = (b"NOTIFY * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nNT: " + nt
         + b"\r\nNTS: " + nts + b"\r\nUSN: " + usn + b"\r\n")
    if nts == b"ssdp:alive":
        n += b"CACHE-CONTROL: max-age=1900\r\nLOCATION: " + loc + b"\r\n"
    return n + b"\r\n"


KIDS = ("198.51.100.50", 40000)


def cached_relay(warm=True, **kw):
    r = T.fresh(cache=True, allow=ALLOW, announce=kw.get("announce", False),
                routes=kw.get("routes"))
    r.cache_due = {}
    if warm:
        for raw in MEDIA_REPLIES:
            r.ssdp_cache.learn(raw, T.NOW[0], 9)
        r.jf_cache.learn(T.JF_REPLY, T.NOW[0], 9)
    return r


def reply_sock(r, ip="198.51.100.100"):
    found = [s for s in T.FakeSocket.all if s.bound == (ip, 0) and not s.closed]
    return found[0] if found else None


def sent_to(r, client, ip="198.51.100.100"):
    s = reply_sock(r, ip)
    return [d for d, dest in s.sent if dest == client] if s else []


T.JF_REPLY = b'{"Address":"http://jellyfin.example.lan","Id":"x","Name":"nas"}'


# --- reply_cache.py alone ---------------------------------------------------

def test_parse_and_allow():
    h = rc.parse_headers(MEDIA_REPLIES[0])
    assert h[b"ST"] == ROOT and h[b"LOCATION"] == MEDIA_LOC
    assert rc.location_host_port(MEDIA_LOC) == (b"192.0.2.30", b"50001")
    assert rc.location_host_port(b"http://x/y") == (b"x", b"80")
    c = rc.SsdpCache(ALLOW)
    assert c.learn(DSM_REPLIES[0], 0, 9) is None, "DSM entry is not allowed"
    assert c.learn(MEDIA_REPLIES[0], 0, 9) is True
    assert c.learn(MEDIA_REPLIES[0], 5, 9) is False, "a repeat only refreshes"
    assert rc.SsdpCache(()).learn(DSM_REPLIES[0], 0, 9) is True, "empty allow-list allows anything"
    print("ok  cache: header parsing, the allow-list keeps the media server and hides DSM")


def test_match_by_search_type():
    c = rc.SsdpCache(ALLOW)
    for raw in MEDIA_REPLIES:
        c.learn(raw, 0, 9)
    assert len(c.match(b"ssdp:all", 0)) == 6
    assert [e.st for e in c.match(ROOT, 0)] == [ROOT]
    assert [e.st for e in c.match(b"UPnP:RootDevice", 0)] == [ROOT], "case-insensitive"
    assert [e.st for e in c.match(MSERVER, 0)] == [MSERVER]
    assert c.match(b"urn:dial-multiscreen-org:service:dial:1", 0) == []
    print("ok  cache: ssdp:all returns all six, a specific type returns just its entry, unknown returns none")


def test_cache_expiry_and_route_isolation():
    c = rc.SsdpCache(ALLOW, expire_ms=1000)
    c.learn(MEDIA_REPLIES[0], 0, 9)
    c.learn(MEDIA_REPLIES[1], 0, 50)
    assert len(c.fresh(500, [9])) == 1 and len(c.fresh(500, [50])) == 1
    assert c.fresh(500, [237]) == [], "entries are only served to VLANs whose route allows their source"
    assert c.fresh(1001) == [] and len(c.expire(1001)) == 2 and not c.entries
    print("ok  cache: entries expire after the limit and never cross to a VLAN without a route")


def test_alive_and_byebye_units():
    c = rc.SsdpCache(ALLOW, expire_ms=1000)
    for raw in MEDIA_REPLIES:
        c.learn(raw, 0, 9)
    assert c.alive(UUID + b"::" + ROOT, 900, 9) == 1
    assert len(c.fresh(1500)) == 6, "an alive for one entry refreshes the whole device"
    assert c.alive(UUID + b"::urn:x:service:New:1", 900, 9) == 0, "an unknown entry of a known device reports 0"
    assert c.alive(UUID + b"::" + ROOT, 900, 50) == 0, "another VLAN's device is not touched"
    gone = c.remove_usn(UUID, 9)
    assert len(gone) == 6, len(gone)
    assert not c.entries
    print("ok  cache: alive refreshes the whole device; byebye of the bare device removes all its entries")


def test_notify_builders():
    e = rc.SsdpCache(ALLOW)
    e.learn(MEDIA_REPLIES[2], 0, 9)
    ent = list(e.entries.values())[0]
    a = rc.notify_alive(ent, 1800)
    ha = rc.parse_headers(a)
    assert a.startswith(b"NOTIFY * HTTP/1.1\r\n")
    assert ha[b"NTS"] == b"ssdp:alive" and ha[b"NT"] == MSERVER
    assert ha[b"USN"] == UUID + b"::" + MSERVER and ha[b"LOCATION"] == MEDIA_LOC
    assert ha[b"CACHE-CONTROL"] == b"max-age=1800" and ha[b"HOST"] == b"239.255.255.250:1900"
    b = rc.parse_headers(rc.notify_byebye(ent))
    assert b[b"NTS"] == b"ssdp:byebye" and b[b"NT"] == MSERVER and b[b"USN"] == ha[b"USN"]
    print("ok  cache: ssdp:alive and ssdp:byebye announcements are well formed")


# --- relay.py with the cache ------------------------------------------------

def test_cold_cache_forwards_live_filters_and_learns():
    r = cached_relay(warm=False, announce=True)
    T.query(r, "ssdp", msearch(b"ssdp:all"), KIDS)
    (ps,) = T.pending_socks(r)
    assert r.pending[ps].purpose == "relay", "a cold cache falls back to live forwarding"
    for raw in DSM_REPLIES + MEDIA_REPLIES:
        ps.inbox.append((raw, ("192.0.2.30", 1900)))
        T.pump(r)
    got = sent_to(r, KIDS)
    assert got == MEDIA_REPLIES, "only the media server's six entries reach the client"
    assert r.counts["filtered"] == 2
    assert len(r.ssdp_cache.entries) == 6, "the live replies filled the cache"
    assert r.next_announce is not None, "learning a device schedules its announcement"
    print("ok  cold cache: live forward, DSM entries filtered, the six media entries cached")


def test_warm_cache_answers_without_touching_the_server():
    r = cached_relay()
    before = len(T.FakeSocket.all)
    T.query(r, "ssdp", msearch(b"ssdp:all"), KIDS)
    assert not r.pending, "nothing was sent to the server"
    got = sent_to(r, KIDS)
    assert sorted(got) == sorted(MEDIA_REPLIES) and len(got) == 6
    assert len(T.FakeSocket.all) == before + 1, "only the client-side reply socket was created"
    assert r.counts["cached"] == 1
    for i, (st, n) in enumerate(((ROOT, 1), (MSERVER, 1), (CDIR, 1),
                                 (b"urn:dial-multiscreen-org:service:dial:1", 0))):
        KIDS2 = ("198.51.100.51", 41000 + i)
        T.query(r, "ssdp", msearch(st), KIDS2)
        assert len(sent_to(r, KIDS2)) == n and not r.pending, st
    print("ok  warm cache: answered from memory, per search type, nothing sent to the NAS")


def test_warm_cache_dedups_retries():
    r = cached_relay()
    for _ in range(4):
        T.query(r, "ssdp", msearch(ROOT), KIDS)
    assert len(sent_to(r, KIDS)) == 1 and r.counts["cached"] == 1
    print("ok  the TV's four rapid retries produce one cached answer")


def test_cache_expires_back_to_live():
    r = cached_relay(announce=True)
    T.advance(relay.CACHE_EXPIRE_MS + 1)
    r.expire(T.NOW[0])
    assert not r.ssdp_cache.entries
    byebyes = [d for vid, d in r.outbox if rc.parse_headers(d).get(b"NTS") == b"ssdp:byebye"]
    assert len(byebyes) == 6 and all(vid == 237 for vid, _ in r.outbox), "a byebye per entry, into the client VLAN"
    T.query(r, "ssdp", msearch(ROOT), KIDS)
    assert len(r.pending) == 1, "with nothing cached the query goes live again"
    print("ok  expiry: two missed refreshes drop the entries, byebye is queued, queries go live again")


def test_lost_datagram_does_not_expire_one_entry():
    # Found 2026-12-29 while looking into VLC on a phone on Kids_Media no
    # longer listing the NAS (whether it caused that is not known: no log).
    # A refresh burst is 10 datagrams within a millisecond (6 media + 4 DSM)
    # for 5 Ethernet receive buffers. If the MediaServer:1 reply was lost in
    # two refreshes running while its five siblings arrived, per-entry expiry
    # dropped just that entry and announced its byebye (VLC removes the whole
    # server on any of its byebyes), and every later search for MediaServer:1
    # - the only type VLC asks for - was answered from the warm cache with
    # nothing.
    r = cached_relay(announce=True)
    siblings = [x for x in MEDIA_REPLIES if rc.parse_headers(x)[b"ST"] != MSERVER]
    for _ in range(2):
        T.advance(relay.CACHE_REFRESH_MS)
        for raw in siblings:
            r.ssdp_cache.learn(raw, T.NOW[0], 9)
    T.advance(relay.CACHE_EXPIRE_MS - 2 * relay.CACHE_REFRESH_MS + 1000)
    r.expire(T.NOW[0])
    assert len(r.ssdp_cache.entries) == 6, "the device answered, so none of its entries expire"
    assert not [d for _, d in r.outbox if b"ssdp:byebye" in d], "no byebye for a device that is up"
    vlc = ("198.51.100.60", 45000)
    T.query(r, "ssdp", msearch(MSERVER, 5), vlc)
    assert len(sent_to(r, vlc)) == 1, "VLC's MediaServer:1 search is answered"
    # A device that goes silent still expires as a whole, with all its byebyes.
    T.advance(relay.CACHE_EXPIRE_MS + 1)
    r.expire(T.NOW[0])
    assert not r.ssdp_cache.entries
    assert len([d for _, d in r.outbox if b"ssdp:byebye" in d]) == 6
    print("ok  a datagram lost in two refreshes does not expire one entry of a device that answers")


def test_refresh_fills_the_cache():
    r = cached_relay(warm=False)
    r.cache_due = {"ssdp": T.NOW[0], "jellyfin": T.NOW[0]}
    r.refresh_cache(T.NOW[0])
    refs = [p for p in r.pending.values() if p.purpose == "refresh"]
    assert len(refs) == 2
    by = {p.proto["name"]: p for p in refs}
    ss, jf = by["ssdp"].sock, by["jellyfin"].sock
    assert ss.bound == ("192.0.2.118", 0), "asks from the server VLAN's own address"
    assert ss.sent[0][0] == relay.REFRESH_QUERY["ssdp"] and ss.sent[0][1] == ("239.255.255.250", 1900)
    assert jf.sent[0] == (b"who is JellyfinServer?", ("255.255.255.255", 7359))
    for raw in DSM_REPLIES + MEDIA_REPLIES + MEDIA_REPLIES:
        ss.inbox.append((raw, ("192.0.2.30", 1900)))
    jf.inbox.append((T.JF_REPLY, ("192.0.2.30", 7359)))
    T.pump(r)
    assert len(r.ssdp_cache.entries) == 6 and len(r.jf_cache.items) == 1
    assert not [s for s in T.FakeSocket.all if s.bound == ("198.51.100.100", 0) and s.sent], \
        "a refresh never sends anything to a client"
    assert r.cache_due["ssdp"] == T.NOW[0] + relay.CACHE_REFRESH_MS
    T.advance(relay.CACHE_REFRESH_MS)
    print("ok  refresh: the periodic search fills the cache and talks to nobody else")


def test_empty_refresh_retries_soon():
    r = cached_relay(warm=False)
    r.cache_due = {"ssdp": T.NOW[0]}
    r.refresh_cache(T.NOW[0])
    T.advance(4000)
    r.expire(T.NOW[0])
    assert r.cache_due["ssdp"] == T.NOW[0] + relay.CACHE_RETRY_MS, "found nothing: ask again in 30 s, not 5 min"
    print("ok  a refresh that finds nothing is retried after 30 s")


def test_notify_from_the_server():
    r = cached_relay()
    nas = ("192.0.2.30", 1900)
    T.advance(relay.CACHE_EXPIRE_MS - 1000)          # everything is about to expire
    ev = UUID + b"::" + ROOT
    T.listener(r, "ssdp").inbox.append((notify(b"ssdp:alive", ev, ROOT), nas))
    T.pump(r)
    T.advance(2000)                                   # past the old expiry: the device stays
    assert len(r.ssdp_cache.fresh(T.NOW[0])) == 6, "alive refreshed every entry of the device"
    # an allowed device we do not know triggers an early refresh
    r.cache_due = {"ssdp": T.NOW[0] + 200000}
    T.listener(r, "ssdp").inbox.append((notify(b"ssdp:alive", UUID + b"::urn:x:service:New:1", b"urn:x:service:New:1"), nas))
    T.pump(r)
    assert r.cache_due["ssdp"] == T.NOW[0] + 1000, "learn the new device properly, soon"
    # a device that is not allowed is ignored
    r.cache_due = {"ssdp": T.NOW[0] + 200000}
    T.listener(r, "ssdp").inbox.append((notify(b"ssdp:alive", b"uuid:dsm::upnp:rootdevice", ROOT,
                                               b"http://192.0.2.30:5000/ssdp/desc-DSM-bond0.xml"), nas))
    T.pump(r)
    assert r.cache_due["ssdp"] == T.NOW[0] + 200000
    print("ok  notify in: alive refreshes the device or triggers a refresh; disallowed devices are ignored")


def test_byebye_removes_and_announces():
    r = cached_relay(announce=True)
    nas = ("192.0.2.30", 1900)
    T.listener(r, "ssdp").inbox.append((notify(b"ssdp:byebye", UUID, UUID), nas))
    T.pump(r)
    assert not r.ssdp_cache.entries, "a byebye for the device removes all its entries"
    assert len(r.outbox) == 6 and all(vid == 237 for vid, _ in r.outbox)
    print("ok  notify in: byebye removes the device and queues byebyes for the client VLAN")


def test_notify_from_clients_and_ourselves_ignored():
    r = cached_relay(announce=True)
    T.listener(r, "ssdp").inbox.append((notify(b"ssdp:byebye", UUID, UUID), ("198.51.100.77", 1900)))
    T.listener(r, "ssdp").inbox.append((notify(b"ssdp:byebye", UUID, UUID), ("192.0.2.118", 1900)))
    T.pump(r)
    assert len(r.ssdp_cache.entries) == 6 and not r.outbox
    print("ok  notify in: announcements from a client VLAN or from the relay itself are ignored")


def test_announcements_go_out_on_the_client_vlan():
    r = cached_relay(announce=True)
    r.next_announce = T.NOW[0]
    for _ in range(8):
        T.pump(r)
    s = reply_sock(r)
    out = [d for d, dest in s.sent if dest == ("239.255.255.250", 1900)]
    assert len(out) == 6, len(out)
    heads = [rc.parse_headers(d) for d in out]
    assert all(h[b"NTS"] == b"ssdp:alive" and h[b"LOCATION"] == MEDIA_LOC
               and h[b"CACHE-CONTROL"] == b"max-age=1800" for h in heads)
    assert sorted(h[b"NT"] for h in heads) == sorted([ROOT, UUID, MSERVER, CMGR, CDIR, MSREG])
    assert r.next_announce == T.NOW[0] + relay.ANNOUNCE_MS
    print("ok  announce: ssdp:alive for each cached device goes into the client VLAN, then every 10 min")


def test_announcements_off_means_none():
    r = cached_relay(announce=False)
    r.next_announce = T.NOW[0]
    for _ in range(8):
        T.pump(r)
    assert not r.outbox and not reply_sock(r)
    print("ok  announce off: nothing is sent into the client VLAN")


def test_jellyfin_from_cache():
    r = cached_relay()
    T.query(r, "jellyfin", T.JF_QUERY, KIDS)
    assert not r.pending and sent_to(r, KIDS) == [T.JF_REPLY]
    r2 = cached_relay(warm=False)
    T.query(r2, "jellyfin", T.JF_QUERY, KIDS)
    assert len(r2.pending) == 1, "cold: live"
    print("ok  jellyfin: answered from cache when warm, live when cold")


def test_cache_switched_off():
    r = T.fresh(cache=False, allow=ALLOW)
    T.query(r, "ssdp", msearch(ROOT), KIDS)
    assert len(r.pending) == 1
    (ps,) = T.pending_socks(r)
    for raw in DSM_REPLIES + MEDIA_REPLIES[:1]:
        ps.inbox.append((raw, ("192.0.2.30", 1900)))
    T.pump(r)
    assert not r.ssdp_cache.entries
    assert sent_to(r, KIDS) == MEDIA_REPLIES[:1], "the allow-list still applies without the cache"
    print("ok  cache off: always live, nothing stored, the allow-list still filters")


def test_joins_the_server_vlan_for_notify():
    r = cached_relay()
    vids = sorted(set(v for v, _ in T.JOINED))
    assert vids == [9, 237], vids
    print("ok  with the cache both VLANs join the SSDP group (clients' searches, servers' notifies)")


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print("ALL %d CACHE TESTS PASS" % len(tests))
