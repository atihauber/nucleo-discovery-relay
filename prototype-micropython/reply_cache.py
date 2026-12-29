"""
Reply cache for the discovery relay: what the allowed devices on the server
VLANs answered, remembered so a client's search can be answered from memory
instead of being forwarded and waited for.

Pure logic: no sockets and no firmware calls, so it runs on the host in the
tests as well as on the board. Times are `time.ticks_ms()` values, compared
with `ticks_diff`, as in relay.py. Entries and replies are tagged with the VLAN
they were learned on (`vid`), so a client VLAN is only ever answered from the
VLANs its route allows.

Design: docs/multi-netif-architecture.md ("Reply cache").
"""

import time

_HOST = b"HOST: 239.255.255.250:1900\r\n"


def parse_headers(data):
    """Header name (upper-case bytes) -> value (bytes) of an SSDP datagram.
    The start line is skipped; the first colon of each line splits it."""
    h = {}
    for line in data.split(b"\r\n")[1:]:
        i = line.find(b":")
        if i > 0:
            h[line[:i].strip().upper()] = line[i + 1:].strip()
    return h


def location_host_port(loc):
    """b'http://192.0.2.30:50001/desc/device.xml' -> (b'192.0.2.30', b'50001')."""
    rest = loc.split(b"//", 1)[-1].split(b"/", 1)[0]
    host, _, port = rest.partition(b":")
    return (host, port or b"80")


def device_of(usn):
    """b'uuid:X::urn:...:MediaServer:1' -> b'uuid:X': the device an entry
    belongs to (a bare b'uuid:X' is its own device)."""
    return usn.split(b"::", 1)[0]


class Entry:
    """One cached SSDP reply: the device's own answer, verbatim."""

    def __init__(self, st, usn, loc, server, raw, seen, vid):
        self.st = st
        self.usn = usn
        self.loc = loc
        self.server = server
        self.raw = raw
        self.seen = seen
        self.vid = vid


class SsdpCache:
    """SSDP replies keyed by (search type, USN, VLAN).

    allow: tuple of (host, port) byte pairs; a reply is kept only if its
    LOCATION (the device description URL) points at one of them. Empty means
    anything is allowed. This one list is the policy for which devices a
    client VLAN may see, in cached and live mode alike.
    expire_ms: a device not heard from for this long is dropped, with all its
    entries. Freshness is per device, not per entry: any reply or announcement
    from the device refreshes every entry it has, so one lost datagram in a
    refresh burst cannot expire one entry of a device that is still answering
    (and the byebye announced for it would make clients such as VLC drop the
    whole server).
    """

    def __init__(self, allow=(), expire_ms=660000):
        self.allow = allow
        self.expire_ms = expire_ms
        self.entries = {}

    def allowed(self, headers):
        if not self.allow:
            return True
        loc = headers.get(b"LOCATION")
        return loc is not None and location_host_port(loc) in self.allow

    def allowed_reply(self, raw):
        return self.allowed(parse_headers(raw))

    def learn(self, raw, now, vid):
        """Store (or refresh) a reply. Returns None if it was not kept (not
        allowed, or not a usable reply), True if it is a new entry, False if
        it refreshed an existing one."""
        h = parse_headers(raw)
        st = h.get(b"ST")
        usn = h.get(b"USN")
        if not st or not usn or not self.allowed(h):
            return None
        key = (st.lower(), usn, vid)
        new = key not in self.entries
        self.entries[key] = Entry(st, usn, h.get(b"LOCATION", b""),
                                  h.get(b"SERVER", b""), raw, now, vid)
        self.touch(usn, now, vid)
        return new

    def touch(self, usn, now, vid):
        """Marks every entry of `usn`'s device as seen now. Returns how many
        entries have exactly this USN."""
        dev = device_of(usn)
        n = 0
        for e in self.entries.values():
            if e.vid == vid and device_of(e.usn) == dev:
                e.seen = now
                if e.usn == usn:
                    n += 1
        return n

    def alive(self, usn, now, vid):
        """A NOTIFY ssdp:alive for `usn`: the device is up, so all its entries
        are refreshed. Returns how many entries have exactly this USN (0: this
        one is not known yet, and the caller should learn it)."""
        return self.touch(usn, now, vid)

    def fresh(self, now, vids=None):
        return [e for e in self.entries.values()
                if time.ticks_diff(now, e.seen) <= self.expire_ms
                and (vids is None or e.vid in vids)]

    def match(self, st, now, vids=None):
        """Fresh entries that answer a search for `st` ('ssdp:all' matches
        every entry), in a stable order."""
        want = (st or b"").lower()
        out = [e for e in self.fresh(now, vids)
               if want == b"ssdp:all" or e.st.lower() == want]
        out.sort(key=lambda e: e.usn)
        return out

    def expire(self, now):
        """Drops stale entries; returns them (so byebyes can be announced)."""
        gone = [k for k, e in self.entries.items()
                if time.ticks_diff(now, e.seen) > self.expire_ms]
        return [self.entries.pop(k) for k in gone]

    def remove_usn(self, usn, vid):
        """A NOTIFY ssdp:byebye. `usn` may be one entry's USN or a bare device
        (uuid:...), which removes all of that device's entries."""
        gone = [k for k, e in self.entries.items()
                if e.vid == vid and (e.usn == usn or e.usn.startswith(usn + b"::"))]
        return [self.entries.pop(k) for k in gone]


class ReplyCache:
    """Distinct replies of a protocol whose replies say nothing about the
    search type (Jellyfin's JSON answer): payload -> last seen, per VLAN."""

    def __init__(self, expire_ms=660000):
        self.expire_ms = expire_ms
        self.items = {}

    def learn(self, raw, now, vid):
        key = (raw, vid)
        new = key not in self.items
        self.items[key] = now
        return new

    def fresh(self, now, vids=None):
        return [k[0] for k, seen in self.items.items()
                if time.ticks_diff(now, seen) <= self.expire_ms
                and (vids is None or k[1] in vids)]

    def expire(self, now):
        gone = [k for k, seen in self.items.items()
                if time.ticks_diff(now, seen) > self.expire_ms]
        for k in gone:
            del self.items[k]
        return gone


def notify_alive(e, max_age_s):
    """The ssdp:alive announcement for a cached device, as the device itself
    would send it (our own max-age, the cached LOCATION, NT and USN)."""
    return (b"NOTIFY * HTTP/1.1\r\n" + _HOST
            + b"CACHE-CONTROL: max-age=" + str(max_age_s).encode() + b"\r\n"
            + b"LOCATION: " + e.loc + b"\r\n"
            + b"NT: " + e.st + b"\r\n"
            + b"NTS: ssdp:alive\r\n"
            + b"SERVER: " + e.server + b"\r\n"
            + b"USN: " + e.usn + b"\r\n\r\n")


def notify_byebye(e):
    return (b"NOTIFY * HTTP/1.1\r\n" + _HOST
            + b"NT: " + e.st + b"\r\n"
            + b"NTS: ssdp:byebye\r\n"
            + b"USN: " + e.usn + b"\r\n\r\n")
