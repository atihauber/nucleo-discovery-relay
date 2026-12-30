"""
Cross-VLAN discovery relay for Jellyfin (UDP 7359 broadcast) and SSDP
M-SEARCH (UDP multicast 239.255.255.250:1900), on the multi-netif firmware.

Design: docs/multi-netif-architecture.md. The firmware gives every VLAN its
own netif with its own address (vlanrelay.add_netif), all live at once, so
this file is plain socket code with no identity switching, no job queue and
no holds:

  * A client query arrives on the listening socket of its protocol (bound to
    0.0.0.0, so it hears every VLAN). The source IP says which VLAN it came
    from.
  * ROUTES is the allow-list: which VLANs a client VLAN may discover. A
    query from a VLAN that is not a key, or that is not in the allowed list,
    is dropped, as is anything that is not a recognised query payload.
  * ANSWERING FROM THE CACHE. When the reply cache is warm, the query is
    answered at once from memory (reply_cache.py) and nothing is sent to the
    servers. The cache is filled by live replies, refreshed from the server
    VLANs every CACHE_REFRESH_MS, kept alive by the servers' own NOTIFY
    announcements, and a device not heard from for two cycles is dropped
    with all its entries (and a byebye announced for each).
  * LIVE FORWARDING. When the cache is cold (just booted, or the server has
    been silent), the query is re-sent from a NEW socket bound to the target
    VLAN's own address (the firmware routes by source address). The server's
    replies come back to that socket's port, so each pending request has its
    own private reply channel: replies cannot be attributed to the wrong
    client, and concurrent clients do not wait for each other. Every reply is
    forwarded until the protocol's window ends (the SSDP MX value plus a
    margin); exact duplicates are dropped. The replies also fill the cache.
  * SSDP_ALLOW is the policy for which devices a client may see, in cached and
    live mode alike: a reply is only kept or forwarded if its description URL
    points at an allowed host and port.
  * ANNOUNCING. The cached devices are announced into the client VLANs with
    NOTIFY ssdp:alive (periodically, and when a device is learned), and with
    ssdp:byebye when one disappears, so clients that only listen find them.
  * LOG. What the relay did (client searches and their answers, cache
    changes, leases, errors) is kept in a RAM ring buffer (ramlog.py) and
    served on LOG_PORT to the VLANs in LOG_VLANS only. Read it with
    relay_log.py. Not a relayed protocol: it never crosses a VLAN.

Run from boot_relay.py (deployed as boot.py), or from the REPL:
    import network, vlanrelay, relay
    lan = network.LAN(); lan.active(True)
    vlanrelay.init()
    relay.run()
"""

import errno
import gc
import json
import socket
import select
import time
import vlanrelay
import reply_cache as rc
import heartbeat
import ramlog

# --- Configuration ----------------------------------------------------------
#
# SITE SETTINGS. VLANS, HOSTNAME, ROUTES, SSDP_ALLOW and LOG_VLANS describe one
# particular network. The values below are examples (documentation address
# ranges); on the board, load_site() replaces them from /flash/site.json,
# which deploy.sh --site copies there. Format: site.example.json. The rest of
# this section is tuning that holds for any network.
SITE_FILE = "site.json"

# (vlan_id, MAC). Locally administered, one per VLAN, never reused across
# VLANs (see dual-mac-redesign.md: the switch rejects one MAC on two VLANs).
VLANS = (
    (9, b"\x02\x00\x00\x00\x00\xA9"),
    (237, b"\x02\x00\x00\x00\x00\xAD"),
)
HOSTNAME = "mpy-relay-v%d"  # DHCP hostname, shows up in the gateway's client list

# Query routing allow-list. Key: the VLAN a query comes from. Value: the
# VLANs it may be relayed to. Anything else is dropped. Kids_Media (237) may
# discover Trusted (9); nothing on Trusted is relayed into Kids_Media.
ROUTES = {
    237: [9],
}

# Which devices a client VLAN may see: (host, port) of the device description
# URL (LOCATION) in an SSDP reply, as bytes. Replies pointing anywhere else
# are not forwarded, cached or announced. Empty = anything. This is the
# Synology Media Server on the NAS; the NAS's own DSM "root device" entries
# (port 5000) are deliberately left out.
SSDP_ALLOW = ((b"192.0.2.30", b"50001"),)

# Reply cache.
CACHE = True                        # False: always forward live, never answer from memory
CACHE_REFRESH_MS = 5 * 60 * 1000    # ask the servers for everything this often
CACHE_RETRY_MS = 30 * 1000          # after a refresh that found nothing, ask again this soon
CACHE_EXPIRE_MS = 2 * CACHE_REFRESH_MS + 60 * 1000   # two missed refreshes (+ margin)
ANNOUNCE = True                     # announce cached devices into the client VLANs
ANNOUNCE_MS = 10 * 60 * 1000        # ssdp:alive period
ANNOUNCE_MAX_AGE = 1800             # max-age (s) put in our announcements

# What the refresh asks the servers.
REFRESH_QUERY = {
    "ssdp": (b'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n'
             b'MAN: "ssdp:discover"\r\nMX: 3\r\nST: ssdp:all\r\n'
             b'USER-AGENT: discovery-relay\r\n\r\n'),
    "jellyfin": b"who is JellyfinServer?",
}
SSDP_DEST = ("239.255.255.250", 1900)

# The RAM log's read endpoint (relay_log.py). LOG_PORT None: no endpoint (the
# log is still kept and printed). Requests are answered only from LOG_VLANS,
# at most LOG_RATE a second; each answer carries up to LOG_CHUNK bytes.
LOG_PORT = 7365
LOG_VLANS = (9,)
LOG_RATE = 20
LOG_CHUNK = 1100
STATUS_LOG_MS = 3 * 60 * 60 * 1000  # a status line goes into the log this often
MAX_CLIENTS = 32                    # clients remembered for the state dump
SHED_AFTER = 10                     # receive buffers not allocated within a status
                                    # interval before the log gives its memory back

# Set True (or relay.DEBUG = True from the REPL) to print every datagram a
# relayed query's socket receives, with its source address.
DEBUG = False

# Limits.
MAX_PENDING = 12            # concurrent queries (one socket each), live and refresh
DEDUP_MS = 1500             # an identical query from the same client is a retry
BIND_TIMEOUT_MS = 60000     # how long to wait for the first DHCP leases
NETIF_POLL_MS = 2000        # how often to re-read netif addresses
STATUS_MS = 60000           # how often to print a status line
SELECT_S = 0.5              # select() timeout; the watchdog is fed every pass
MAX_DRAIN = 24              # datagrams read from one socket per pass
RECV_SIZE = 1024            # largest datagram read (SSDP and Jellyfin ones are under 600 bytes)
SEND_PER_PASS = 2           # announcements sent per pass of the main loop


SSDP_MARGIN_MS = 500


def _ssdp_window(data):
    # Servers answer at a random moment within MX seconds of the query (the
    # relay's own re-sent query starts slightly later than the client's), so
    # the window is MX plus a margin. MX is capped at 5 s, default 3 s.
    mx = 3
    for line in data.split(b"\r\n"):
        if line[:3].lower() == b"mx:":
            try:
                mx = max(1, min(int(line[3:].strip()), 5))
            except ValueError:
                pass
            break
    return mx * 1000 + SSDP_MARGIN_MS


def _ssdp_key(data):
    # Servers answer once per interface and repeat themselves; the USN and
    # LOCATION lines identify a distinct device description.
    usn = loc = b""
    for line in data.split(b"\r\n"):
        low = line[:9].lower()
        if low[:4] == b"usn:":
            usn = line[4:].strip()
        elif low[:9] == b"location:":
            loc = line[9:].strip()
    if usn or loc:
        return (usn, loc)
    return hash(data)


def _same(data):
    return hash(data)


def _short_st(st):
    # b"urn:schemas-upnp-org:device:MediaServer:1" -> "device:MediaServer:1"
    s = st.decode() if isinstance(st, bytes) else str(st)
    if s[:4].lower() == "urn:":
        s = s.split(":", 2)[-1]
    return s[:48] or "-"


def _query_st(data):
    for line in data.split(b"\r\n"):
        if line[:3].lower() == b"st:":
            return line[3:].strip()
    return b""


def _reset_cause():
    try:
        import machine
        c = machine.reset_cause()
        for name in ("PWRON_RESET", "HARD_RESET", "WDT_RESET", "DEEPSLEEP_RESET", "SOFT_RESET"):
            if getattr(machine, name, None) == c:
                return name.lower()
        return str(c)
    except Exception:
        return "unknown"


# The explicit, auditable list of what this relay will forward. Nothing
# outside it is ever relayed: no fallback path, no "relay anything on these
# ports". To allow a third protocol add an entry here.
#   name      logging only (and the cache's protocol tag)
#   port      UDP port clients send queries to (and servers answer on)
#   dest      where a relayed query is sent on the target VLAN
#   group     multicast group to join on each client VLAN (None: broadcast)
#   is_query  payload is a discovery query eligible for relay
#   is_reply  payload is a reply eligible for forwarding back
#   window    ms to keep collecting replies for a query
#   key       identity of a reply, for dropping exact duplicates
PROTOCOLS = (
    {
        "name": "jellyfin",
        "port": 7359,
        "dest": "255.255.255.255",
        "group": None,
        "is_query": lambda d: d == b"who is JellyfinServer?",
        "is_reply": lambda d: d[:1] == b"{",
        "window": lambda d: 2000,
        "key": _same,
    },
    {
        "name": "ssdp",
        "port": 1900,
        "dest": "239.255.255.250",
        "group": "239.255.255.250",
        "is_query": lambda d: d[:8] == b"M-SEARCH",
        "is_reply": lambda d: d[:8] == b"HTTP/1.1",
        "window": _ssdp_window,
        "key": _ssdp_key,
    },
)


# --- Helpers ----------------------------------------------------------------

def _ip_int(ip):
    a, b, c, d = ip.split(".")
    return (int(a) << 24) | (int(b) << 16) | (int(c) << 8) | int(d)


def _group_bytes(group):
    return bytes(int(p) for p in group.split("."))


class Vlan:
    """One VLAN's netif as last read from the firmware."""

    def __init__(self, vid):
        self.vid = vid
        self.bound = False
        self.ip = "0.0.0.0"
        self.ip_int = 0
        self.mask_int = 0
        self.rx = 0
        self.joined = False
        self.reply_sock = None
        self.reply_ip = None

    def refresh(self):
        st = vlanrelay.status(self.vid)
        bound = bool(st[0])
        if bound and st[1] != self.ip:
            self.ip = st[1]
            self.ip_int = _ip_int(st[1])
            self.mask_int = _ip_int(st[2])
        elif not bound:
            self.ip = "0.0.0.0"
        self.bound = bound
        self.rx = st[7]
        if not bound:
            self.joined = False  # a new lease means the groups need re-joining

    def contains(self, ip_int):
        return self.bound and (ip_int & self.mask_int) == (self.ip_int & self.mask_int)


class Pending:
    """One query in flight: its private socket on the target VLAN. For a
    client query (purpose "relay") also the client waiting for replies; for a
    cache refresh (purpose "refresh") there is no client."""

    def __init__(self, sock, proto, client, client_vlan, target_vlan, deadline,
                 qkey, now, purpose="relay"):
        self.sock = sock
        self.proto = proto
        self.client = client
        self.client_vlan = client_vlan
        self.target_vlan = target_vlan
        self.deadline = deadline
        self.qkey = qkey
        self.started = now
        self.purpose = purpose
        self.seen = set()
        self.forwarded = 0   # relay: replies forwarded; refresh: replies kept
        self.received = 0


class Relay:
    def __init__(self, wdt=None, routes=None, cache=None, ssdp_allow=None,
                 announce=None, beat=None, log=None):
        self.wdt = wdt
        # First, while the heap is still in one piece: the log's buffer.
        self.log = ramlog.RamLog() if log is None else log
        self.log_sock = None
        self.log_out = bytearray(LOG_CHUNK + 160)   # answers are built in here
        self.log_window = [0, 0]                     # [uptime second, requests in it]
        self.clients = {}                            # client ip -> [last seen s, queries]
        self.mqtt_up = None
        self.next_status_log = time.ticks_ms()
        self.mem_errors = 0      # receive buffers not allocated since the last status line
        # MQTT heartbeat to Home Assistant; off unless /flash/mqtt.json exists.
        self.beat = heartbeat.Heartbeat() if beat is None else beat
        self.routes = ROUTES if routes is None else routes
        self.cache_enabled = CACHE if cache is None else cache
        self.announce_enabled = ANNOUNCE if announce is None else announce
        self.vlans = {vid: Vlan(vid) for vid, _ in VLANS}
        self.listen = {}      # socket -> protocol
        self.pending = {}     # socket -> Pending
        self.recent = {}      # (client ip, port, query hash) -> ticks of last sighting
        self.ssdp_cache = rc.SsdpCache(
            SSDP_ALLOW if ssdp_allow is None else ssdp_allow, CACHE_EXPIRE_MS)
        self.jf_cache = rc.ReplyCache(CACHE_EXPIRE_MS)
        # VLANs that hold the servers (targets of any route) and VLANs that
        # hold clients (sources of a route).
        self.server_vlans = sorted(set(t for ts in self.routes.values() for t in ts))
        self.client_vlans = sorted(self.routes)
        self.cache_due = {}   # protocol name -> ticks when the next refresh starts
        self.last_ssdp_refresh = time.ticks_add(time.ticks_ms(), -60000)
        self.next_announce = None
        self.outbox = []      # (vlan id, datagram) announcements waiting to be sent
        self.counts = {"queries": 0, "relayed": 0, "cached": 0, "replies": 0,
                       "dups": 0, "dropped": 0, "filtered": 0, "refreshes": 0,
                       "announced": 0, "errors": 0}

    # -- startup -------------------------------------------------------------

    def feed(self):
        if self.wdt is not None:
            self.wdt.feed()

    def start(self):
        for vid, mac in VLANS:
            try:
                vlanrelay.add_netif(vid, mac, HOSTNAME % vid)
            except RuntimeError:
                pass  # already added: relay restarted from the REPL
        self.log.write("relay: waiting for DHCP leases on VLANs " +
                       ", ".join(str(v) for v, _ in VLANS))
        t0 = time.ticks_ms()
        while True:
            for v in self.vlans.values():
                v.refresh()
            if all(v.bound for v in self.vlans.values()):
                break
            if time.ticks_diff(time.ticks_ms(), t0) > BIND_TIMEOUT_MS:
                self.log.write("relay: not every VLAN bound yet, continuing; "
                               "the rest join when their lease arrives")
                break
            self.feed()
            time.sleep_ms(200)
        for v in self.vlans.values():
            self.log.write("relay: VLAN %d %s %s" % (v.vid, "bound" if v.bound else "NOT bound", v.ip))
        for proto in PROTOCOLS:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", proto["port"]))
            s.setblocking(False)
            self.listen[s] = proto
        if LOG_PORT:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", LOG_PORT))
            s.setblocking(False)
            self.log_sock = s
        self.join_groups()

    def join_groups(self):
        # A VLAN's netif must be a member of each multicast group, or lwIP
        # drops the group's traffic before any socket sees it: the client
        # VLANs for the clients' searches, and (with the cache) the server
        # VLANs for the servers' NOTIFY announcements.
        vids = set(self.routes)
        if self.cache_enabled:
            vids.update(self.server_vlans)
        for vid in sorted(vids):
            v = self.vlans.get(vid)
            if v is None or not v.bound or v.joined:
                continue
            for proto in PROTOCOLS:
                if proto["group"]:
                    vlanrelay.join_group(vid, _group_bytes(proto["group"]))
            v.joined = True
            self.log.write("relay: VLAN %d joined multicast groups" % vid)

    # -- helpers -------------------------------------------------------------

    def vlan_of(self, ip):
        n = _ip_int(ip)
        for v in self.vlans.values():
            if v.contains(n):
                return v
        return None

    def own_ip(self, ip):
        for v in self.vlans.values():
            if v.bound and v.ip == ip:
                return True
        return False

    def reply_socket(self, vlan):
        # One socket per VLAN, bound to its own address, for forwarding
        # replies to clients and for announcements. Recreated if the lease
        # changed the address.
        if vlan.reply_sock is not None and vlan.reply_ip != vlan.ip:
            vlan.reply_sock.close()
            vlan.reply_sock = None
        if vlan.reply_sock is None:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind((vlan.ip, 0))
            vlan.reply_sock = s
            vlan.reply_ip = vlan.ip
        return vlan.reply_sock

    def close(self, p):
        try:
            p.sock.close()
        except OSError:
            pass
        self.pending.pop(p.sock, None)

    def open_query(self, proto, data, target, now, window, client=None,
                   client_vlan=None, qkey=None, purpose="relay"):
        """Sends `data` from a new socket bound to the target VLAN's address
        and registers it to collect replies. Returns True, or False (counted
        and logged) if the table is full or the send failed."""
        if len(self.pending) >= MAX_PENDING:
            self.counts["dropped"] += 1
            self.log.note("%s: too many queries in flight, dropped %s" % (
                proto["name"], client[0] if client else "cache refresh"))
            return False
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            if proto["group"] is None:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.bind((target.ip, 0))
            s.setblocking(False)
            s.sendto(data, (proto["dest"], proto["port"]))
        except OSError as e:
            if s is not None:
                s.close()
            self.counts["errors"] += 1
            self.log.note("%s: could not query VLAN %d - %r" % (proto["name"], target.vid, e))
            return False
        self.pending[s] = Pending(s, proto, client, client_vlan, target,
                                  time.ticks_add(now, window), qkey, now, purpose)
        return True

    # -- query path ----------------------------------------------------------

    def on_query(self, proto, data, addr):
        src_ip, src_port = addr[0], addr[1]
        if proto["name"] == "ssdp" and data[:6] == b"NOTIFY":
            self.on_notify(data, src_ip)
            return
        if not proto["is_query"](data):
            return  # not a recognised query: dropped, never forwarded
        if self.own_ip(src_ip):
            return  # our own re-sent query heard on the wire
        src = self.vlan_of(src_ip)
        if src is None:
            return
        targets = self.routes.get(src.vid)
        if not targets:
            self.counts["dropped"] += 1
            return  # no route from this VLAN
        self.counts["queries"] += 1
        self.seen_client(src_ip)
        now = time.ticks_ms()
        qkey = (src_ip, src_port, hash(data))
        last = self.recent.get(qkey)
        if last is not None and time.ticks_diff(now, last) < DEDUP_MS:
            return  # a retry of a query already being served
        self.recent[qkey] = now
        client = (src_ip, src_port)
        if self.serve_cached(proto, data, src, targets, client, now):
            return
        window = proto["window"](data)
        for vid in targets:
            target = self.vlans.get(vid)
            if target is None or not target.bound:
                continue
            if not self.open_query(proto, data, target, now, window, client,
                                   src, qkey):
                continue
            self.counts["relayed"] += 1
            self.log.note("%s: query %s %s -> VLAN %d live" % (
                proto["name"], src_ip, self.what(proto, data), vid))

    def serve_cached(self, proto, data, src, targets, client, now):
        """Answers a client query from memory. Returns False when the cache
        is cold for this client's targets (the query is then forwarded live).
        A warm cache with nothing matching answers with nothing, which is
        correct: it holds everything the allowed servers have."""
        if not self.cache_enabled:
            return False
        if proto["name"] == "ssdp":
            if not self.ssdp_cache.fresh(now, targets):
                return False
            st = rc.parse_headers(data).get(b"ST", b"")
            replies = [e.raw for e in self.ssdp_cache.match(st, now, targets)]
        else:
            replies = self.jf_cache.fresh(now, targets)
            if not replies:
                return False
        sock = self.reply_socket(src)
        sent = 0
        for raw in replies:
            try:
                sock.sendto(raw, client)
                sent += 1
            except OSError as e:
                self.counts["errors"] += 1
                self.log.note("%s: could not answer %s - %r" % (proto["name"], client[0], e))
                break
        self.counts["cached"] += 1
        self.counts["replies"] += sent
        self.log.note("%s: query %s %s -> cache, %d of %d sent" % (
            proto["name"], client[0], self.what(proto, data), sent, len(replies)))
        return True

    # -- notify path ---------------------------------------------------------

    def on_notify(self, data, src_ip):
        """A server's own announcement, heard on a server VLAN: refresh the
        cache from it. Announcements from client VLANs are never used."""
        if not self.cache_enabled or self.own_ip(src_ip):
            return
        src = self.vlan_of(src_ip)
        if src is None or src.vid not in self.server_vlans:
            return
        h = rc.parse_headers(data)
        usn = h.get(b"USN")
        nts = h.get(b"NTS")
        if not usn:
            return
        now = time.ticks_ms()
        if nts == b"ssdp:alive":
            if not self.ssdp_cache.allowed(h):
                return
            if self.ssdp_cache.alive(usn, now, src.vid) == 0:
                # An allowed device we do not know: learn it properly (and
                # not more often than every 20 s, whatever it announces).
                due = self.cache_due.get("ssdp")
                soon = time.ticks_add(now, 1000)
                if due is None or time.ticks_diff(due, soon) > 0:
                    if time.ticks_diff(now, self.last_ssdp_refresh) > 20000:
                        self.cache_due["ssdp"] = soon
        elif nts == b"ssdp:byebye":
            for e in self.ssdp_cache.remove_usn(usn, src.vid):
                self.log.write("ssdp: byebye from %s - cache - %s" % (src_ip, _short_st(e.st)))
                self.queue_byebye(e)

    # -- announcements -------------------------------------------------------

    def queue_alive(self, now):
        for e in self.ssdp_cache.fresh(now):
            if e.vid in self.server_vlans:
                for vid in self.client_vlans:
                    self.outbox.append((vid, rc.notify_alive(e, ANNOUNCE_MAX_AGE)))

    def queue_byebye(self, e):
        if not self.announce_enabled:
            return
        for vid in self.client_vlans:
            self.outbox.append((vid, rc.notify_byebye(e)))

    def send_outbox(self):
        for _ in range(SEND_PER_PASS):
            if not self.outbox:
                return
            vid, payload = self.outbox.pop(0)
            v = self.vlans.get(vid)
            if v is None or not v.bound:
                continue
            try:
                self.reply_socket(v).sendto(payload, SSDP_DEST)
                self.counts["announced"] += 1
            except OSError as e:
                self.counts["errors"] += 1
                self.log.note("ssdp: could not announce on VLAN %d - %r" % (vid, e))

    # -- reply path ----------------------------------------------------------

    def on_reply(self, p, data, addr=None):
        if DEBUG:
            print(p.proto["name"], ": datagram from", addr, len(data), "bytes",
                  data[:24])
        if not p.proto["is_reply"](data):
            return
        p.received += 1
        now = time.ticks_ms()
        vid = p.target_vlan.vid
        if p.proto["name"] == "ssdp":
            if not self.ssdp_cache.allowed_reply(data):
                self.counts["filtered"] += 1
                return  # a device this client VLAN may not see
            if self.cache_enabled:
                if self.ssdp_cache.learn(data, now, vid):
                    self.log.write("ssdp: cache + %s (VLAN %d, %d entries)" % (
                        _short_st(rc.parse_headers(data).get(b"ST", b"")), vid,
                        len(self.ssdp_cache.entries)))
                    self.schedule_announce(now)
        elif self.cache_enabled:
            if self.jf_cache.learn(data, now, vid):
                self.log.write("jellyfin: cache + reply from VLAN %d (%d entries)" % (
                    vid, len(self.jf_cache.items)))
        if p.purpose == "refresh":
            p.forwarded += 1
            return
        key = p.proto["key"](data)
        if key in p.seen:
            self.counts["dups"] += 1
            return
        try:
            self.reply_socket(p.client_vlan).sendto(data, p.client)
        except OSError as e:
            # Not marked as seen, so a repeat of this reply gets another try.
            self.counts["errors"] += 1
            self.log.note("%s: could not forward a reply to %s - %r" % (
                p.proto["name"], p.client[0], e))
            return
        p.seen.add(key)
        p.forwarded += 1
        self.counts["replies"] += 1

    def schedule_announce(self, now):
        if self.announce_enabled:
            soon = time.ticks_add(now, 1000)
            if self.next_announce is None or time.ticks_diff(self.next_announce, soon) > 0:
                self.next_announce = soon

    def expire(self, now):
        for p in list(self.pending.values()):
            if time.ticks_diff(now, p.deadline) >= 0:
                if p.purpose == "refresh":
                    print(p.proto["name"], ": cache refresh from VLAN",
                          p.target_vlan.vid, "-", p.forwarded,
                          "reply(ies) kept, cache has",
                          self.cache_size(p.proto["name"]), "entries")
                    if p.forwarded == 0:
                        # Nothing answered: look again soon, not in 5 minutes.
                        self.cache_due[p.proto["name"]] = time.ticks_add(now, CACHE_RETRY_MS)
                        self.log.note("%s: cache refresh from VLAN %d got no answer" % (
                            p.proto["name"], p.target_vlan.vid))
                else:
                    self.log.note("%s: query %s done live, %d forwarded" % (
                        p.proto["name"], p.client[0], p.forwarded))
                self.close(p)
        if self.cache_enabled:
            for e in self.ssdp_cache.expire(now):
                self.log.write("ssdp: cache - %s expired (VLAN %d)" % (_short_st(e.st), e.vid))
                self.queue_byebye(e)
            if self.jf_cache.expire(now):
                self.log.write("jellyfin: cache - reply expired")
        for k in list(self.recent):
            if time.ticks_diff(now, self.recent[k]) > DEDUP_MS * 4:
                del self.recent[k]

    # -- log -----------------------------------------------------------------

    def what(self, proto, data):
        return _short_st(_query_st(data)) if proto["name"] == "ssdp" else "who-is"

    def seen_client(self, ip):
        c = self.clients.get(ip)
        if c is None:
            if len(self.clients) >= MAX_CLIENTS:
                oldest = min(self.clients, key=lambda k: self.clients[k][0])
                del self.clients[oldest]
            c = self.clients[ip] = [0, 0]
        c[0] = self.log.uptime()
        c[1] += 1

    def watch_vlans(self, before):
        # Lease changes, from what refresh() read: (bound, ip) before and now.
        for v in self.vlans.values():
            was = before[v.vid]
            if was == (v.bound, v.ip):
                continue
            if not v.bound:
                self.log.write("relay: VLAN %d lost its lease (was %s)" % (v.vid, was[1]))
            elif not was[0]:
                self.log.write("relay: VLAN %d bound %s" % (v.vid, v.ip))
            else:
                self.log.write("relay: VLAN %d address %s -> %s" % (v.vid, was[1], v.ip))

    def watch_mqtt(self):
        if not self.beat.enabled:
            return
        up = self.beat.connected
        if up != self.mqtt_up:
            self.mqtt_up = up
            self.log.note("mqtt: heartbeat %s (%s)" % ("up" if up else "down", self.beat.status()))

    def state_text(self):
        # What a reader sees with `relay_log.py --state`: built only on request.
        now = time.ticks_ms()
        up = self.log.uptime()
        out = [self.status_line()]
        for e in sorted(self.ssdp_cache.entries.values(), key=lambda e: e.usn):
            out.append("cache ssdp VLAN %d %-34s seen %d s ago" % (
                e.vid, _short_st(e.st), time.ticks_diff(now, e.seen) // 1000))
        for (raw, vid), seen in self.jf_cache.items.items():
            out.append("cache jellyfin VLAN %d %d bytes, seen %d s ago" % (
                vid, len(raw), time.ticks_diff(now, seen) // 1000))
        for ip in sorted(self.clients):
            last, n = self.clients[ip]
            out.append("client %s: %d queries, last %d s ago" % (ip, n, up - last))
        out.append("log: %d bytes written, %d kept, uptime %d s%s" % (
            self.log.total, min(self.log.total, self.log.size), up,
            ", OFF: " + self.log.broken if self.log.broken else ""))
        return "\n".join(out) + "\n"

    def on_log_request(self, data, addr):
        # Read-only, and only for LOG_VLANS: the log shows which Kids devices
        # searched, so it is not served into the client VLANs.
        v = self.vlan_of(addr[0])
        if v is None or v.vid not in LOG_VLANS or self.own_ip(addr[0]):
            return
        up = self.log.uptime()
        if self.log_window[0] != up:
            self.log_window[0] = up
            self.log_window[1] = 0
        self.log_window[1] += 1
        if self.log_window[1] > LOG_RATE:
            return
        words = data.split()
        cmd = words[0] if words else b""
        if cmd == b"log":
            try:
                offset = int(words[1].decode()) if len(words) > 1 else 0
            except ValueError:
                offset = 0
            start, n = self.log.span(offset, LOG_CHUNK)
            head = ("RELAYLOG log up=%d total=%d from=%d size=%d\n" % (
                up, self.log.total, start, self.log.size)).encode()
            out = self.log_out
            out[0:len(head)] = head
            self.log.copy(out, len(head), start, n)
            self.log_sock.sendto(memoryview(out)[:len(head) + n], addr)
        elif cmd == b"state":
            gc.collect()
            text = self.state_text().encode()
            parts = (len(text) + LOG_CHUNK - 1) // LOG_CHUNK or 1
            for i in range(parts):
                head = ("RELAYLOG state part=%d/%d up=%d\n" % (i + 1, parts, up)).encode()
                self.log_sock.sendto(head + text[i * LOG_CHUNK:(i + 1) * LOG_CHUNK], addr)

    def cache_size(self, name):
        return len(self.ssdp_cache.entries) if name == "ssdp" else len(self.jf_cache.items)

    # -- cache refresh -------------------------------------------------------

    def refresh_cache(self, now):
        """Starts the periodic refresh: ask each server VLAN for everything,
        like a client would, and keep what the allowed devices answer."""
        if not self.cache_enabled:
            return
        for proto in PROTOCOLS:
            name = proto["name"]
            due = self.cache_due.get(name)
            if due is None or time.ticks_diff(now, due) < 0:
                continue
            query = REFRESH_QUERY[name]
            started = 0
            for vid in self.server_vlans:
                target = self.vlans.get(vid)
                if target is None or not target.bound:
                    continue
                if self.open_query(proto, query, target, now, proto["window"](query),
                                   purpose="refresh"):
                    started += 1
            self.cache_due[name] = time.ticks_add(
                now, CACHE_REFRESH_MS if started else CACHE_RETRY_MS)
            if name == "ssdp":
                self.last_ssdp_refresh = now
            if started:
                self.counts["refreshes"] += 1

    # -- main loop -----------------------------------------------------------

    def status_line(self):
        gc.collect()  # so "heap free" is the real figure, not garbage not yet collected
        parts = []
        for v in self.vlans.values():
            parts.append("v%d %s rx=%d" % (v.vid, v.ip if v.bound else "UNBOUND", v.rx))
        c = self.counts
        return ("status: %s | pending=%d q=%d cached=%d live=%d replies=%d dups=%d "
                "filtered=%d dropped=%d errors=%d | cache ssdp=%d jellyfin=%d "
                "refreshes=%d announced=%d | mqtt %s | fw %s | heap free %d") % (
            " ".join(parts), len(self.pending), c["queries"], c["cached"],
            c["relayed"], c["replies"], c["dups"], c["filtered"], c["dropped"],
            c["errors"], len(self.ssdp_cache.entries), len(self.jf_cache.items),
            c["refreshes"], c["announced"], self.beat.status(), vlanrelay.stats(),
            gc.mem_free())

    def step(self):
        now = time.ticks_ms()
        self.log.uptime()   # keeps the log's clock across ticks_ms wrap-around
        if time.ticks_diff(now, self.next_refresh) >= 0:
            before = {v.vid: (v.bound, v.ip) for v in self.vlans.values()}
            for v in self.vlans.values():
                v.refresh()
            self.watch_vlans(before)
            self.join_groups()
            self.next_refresh = time.ticks_add(now, NETIF_POLL_MS)
            if not self.pending:
                gc.collect()  # idle: collect now rather than mid-reply
        if time.ticks_diff(now, self.next_status) >= 0:
            line = self.status_line()
            print(line)
            self.next_status = time.ticks_add(now, STATUS_MS)
            self.mem_errors = 0
            self.log.prune()
            if time.ticks_diff(now, self.next_status_log) >= 0:
                self.log._store(line)
                self.next_status_log = time.ticks_add(now, STATUS_LOG_MS)
        self.expire(now)
        self.refresh_cache(now)
        if (self.announce_enabled and self.cache_enabled
                and self.next_announce is not None
                and time.ticks_diff(now, self.next_announce) >= 0):
            self.queue_alive(now)
            self.next_announce = time.ticks_add(now, ANNOUNCE_MS)
        self.send_outbox()
        # From inside the loop on purpose: a hung loop stops the heartbeat.
        # "Healthy" is the relay's job being possible: every VLAN has a lease.
        self.beat.tick(now, all(v.bound for v in self.vlans.values()))
        self.watch_mqtt()
        socks = list(self.listen) + list(self.pending)
        if self.log_sock is not None:
            socks.append(self.log_sock)
        readable, _, _ = select.select(socks, [], [], SELECT_S)
        self.feed()
        for s in readable:
            if s is self.log_sock:
                for _ in range(4):
                    try:
                        data, addr = s.recvfrom(64)
                    except OSError:
                        break
                    try:
                        self.on_log_request(data, addr)
                    except (OSError, MemoryError):
                        self.counts["errors"] += 1
                        self.log.note("relay: log request failed")
                continue
            proto = self.listen.get(s)
            p = None if proto is not None else self.pending.get(s)
            if proto is None and p is None:
                continue
            # Read everything that is waiting, not one datagram per pass: a
            # search draws a burst of replies within a millisecond, and each
            # queued datagram holds one of lwIP's few receive buffers until
            # it is read.
            for _ in range(MAX_DRAIN):
                try:
                    try:
                        data, addr = s.recvfrom(RECV_SIZE)
                    except MemoryError:
                        # No free block big enough (a fragmented heap): collect
                        # and try once more; the datagram stays queued if not.
                        gc.collect()
                        data, addr = s.recvfrom(RECV_SIZE)
                except OSError as e:
                    if e.args and e.args[0] == errno.EAGAIN:
                        break
                    self.counts["errors"] += 1
                    self.log.note("relay: socket error: %r" % (e,))
                    break
                except MemoryError:
                    # Constant text: formatting could fail again for want of
                    # memory. The status line carries the heap figure.
                    self.counts["errors"] += 1
                    self.mem_errors += 1
                    self.log.note("relay: no memory for a receive buffer")
                    if self.mem_errors >= SHED_AFTER and self.log.size:
                        # The relay's job comes first: the log's buffer is
                        # one contiguous block, exactly what is missing.
                        self.log.shed("shed: no memory for receive buffers")
                        gc.collect()
                    break
                try:
                    if proto is not None:
                        self.on_query(proto, data, addr)
                    else:
                        self.on_reply(p, data, addr)
                except OSError as e:
                    self.counts["errors"] += 1
                    self.log.note("relay: socket error: %r" % (e,))

    def run(self):
        self.log.write("boot: reset cause %s, log %d bytes" % (_reset_cause(), self.log.size))
        self.start()
        now = time.ticks_ms()
        self.next_refresh = time.ticks_add(now, NETIF_POLL_MS)
        self.next_status = time.ticks_add(now, STATUS_MS)
        self.next_status_log = time.ticks_add(now, STATUS_MS)
        self.last_ssdp_refresh = time.ticks_add(now, -60000)
        if self.cache_enabled:
            for proto in PROTOCOLS:
                self.cache_due[proto["name"]] = time.ticks_add(now, 1000)
        if self.announce_enabled and self.cache_enabled:
            self.next_announce = time.ticks_add(now, ANNOUNCE_MS)
        self.log.write("relay: running (%s) cache %s, log on udp:%s" % (
            ", ".join("%s:%d" % (p["name"], p["port"]) for p in PROTOCOLS),
            "on" if self.cache_enabled else "off", LOG_PORT or "off"))
        while True:
            try:
                self.step()
            except Exception as e:
                # The whole iteration is guarded, not just packet handling:
                # one failure must not stop an unattended relay.
                self.counts["errors"] += 1
                try:
                    self.log.note("relay: error in main loop: %r" % (e,))
                except Exception:
                    pass   # e.g. no memory to format it; never let it out of run()
                self.feed()
                time.sleep_ms(500)


def _mac(text):
    """'02:00:00:00:00:A9' -> b'\x02\x00\x00\x00\x00\xa9'."""
    mac = bytes([int(x, 16) for x in text.split(":")])
    if len(mac) != 6:
        raise ValueError("MAC needs 6 bytes: %s" % text)
    return mac


def load_site(path=SITE_FILE):
    """Replaces the example site settings with the ones in path (format:
    site.example.json). Returns a line for the log. A missing or broken file
    leaves the examples in place: the relay still runs and says so, rather
    than stopping unattended (deploy.sh checks the file before copying it)."""
    global VLANS, HOSTNAME, ROUTES, SSDP_ALLOW, LOG_VLANS
    try:
        with open(path) as f:
            site = json.load(f)
        vlans = tuple((int(v), _mac(m)) for v, m in site["vlans"])
        routes = {int(k): [int(t) for t in ts] for k, ts in site["routes"].items()}
        allow = tuple((h.encode(), str(p).encode()) for h, p in site.get("ssdp_allow", ()))
        log_vlans = tuple(int(v) for v in site.get("log_vlans", ()))
        hostname = site.get("hostname", HOSTNAME)
        hostname % 1   # must take the VLAN id
    except OSError:
        return "site: no %s, running with the built-in EXAMPLE settings" % path
    except Exception as e:
        return "site: %s unusable (%r), running with the built-in EXAMPLE settings" % (path, e)
    VLANS, ROUTES, SSDP_ALLOW, LOG_VLANS, HOSTNAME = vlans, routes, allow, log_vlans, hostname
    return "site: %s loaded, VLANs %s, %d allowed device(s)" % (
        path, ", ".join(str(v) for v, _ in VLANS), len(SSDP_ALLOW))


def run(wdt=None, routes=None, cache=None, ssdp_allow=None, announce=None, beat=None):
    note = load_site()
    r = Relay(wdt, routes, cache, ssdp_allow, announce, beat)
    r.log.write(note)
    r.run()
