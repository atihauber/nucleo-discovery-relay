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

# A DHCP bind now includes RFC 5227 address-conflict detection (ACD,
# enabled in the firmware's lwipopts.h): 6-9 s of ARP probes and
# announcements before lwIP accepts the offered address, on top of the
# DHCP exchange itself, and a declined (conflicting) offer adds a 10 s
# back-off before the next one. lan.ifconfig("dhcp") gives up after a
# hard 10 s (extmod/network_lwip.c), which is too tight for that, so
# binds wait with this longer deadline via _dhcp_bind() instead.
DHCP_BIND_TIMEOUT_MS = 30 * 1000
DHCP_POLL_MS = 100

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


def _dhcp_bind(lan, wdt=None, timeout_ms=DHCP_BIND_TIMEOUT_MS):
    """
    Starts DHCP on the current identity and blocks until lwIP reports
    a bound address (which, with ACD enabled, only happens after the
    offered address has been probed and found free). Raises OSError on
    timeout, like lan.ifconfig("dhcp") did, but with a deadline that
    fits ACD. Feeds the watchdog while waiting, so a long bind cannot
    starve it.

    Same start logic as ifconfig("dhcp"): an existing lease is renewed,
    otherwise DHCP is restarted from scratch.
    """
    lan.ipconfig(dhcp4=True)
    start = time.ticks_ms()
    while not lan.ipconfig("has_dhcp4"):
        if time.ticks_diff(time.ticks_ms(), start) > timeout_ms:
            raise OSError("timeout waiting for DHCP to get IP address")
        if wdt is not None:
            wdt.feed()
        time.sleep_ms(DHCP_POLL_MS)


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
    _dhcp_bind(lan, wdt)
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


# --- Orchestrator -----------------------------------------------------------
#
# Implements docs/orchestrator-design.md: single-writer principle for
# netif identity and the reply-expectation ("hold") state. RX (see
# handle_incoming below) NEVER calls vlanrelay.set_next_vlan() or
# apply_identity() itself -- it only enqueues new work (queries,
# via .enqueue()) or reports a potential reply match (via
# .report_reply_match(), which is the Orchestrator's OWN method doing
# its own mutation -- RX just triggers it, the same way a producer
# triggers job execution by enqueueing).
#
# Why replies get immediate-check treatment instead of being queued
# like everything else: a reply isn't new work to schedule -- it's the
# resolution of work already in flight. If it had to wait its turn in
# the normal queue, it could sit behind unrelated jobs while the hold
# it's meant to resolve keeps timing out. So replies bypass the queue
# and are checked directly against whatever hold is currently active.

JOB_QUERY = "query"
JOB_KEEPALIVE = "keepalive"
JOB_DHCP_RENEW = "dhcp_renew"

# Fixed, conservative DHCP renewal interval. NOTE: this is a
# placeholder, not derived from the DHCP server's actual T1 (the
# standard ~50% of lease lifetime) -- MicroPython's network.LAN/DHCP
# client API was not confirmed to expose real lease-remaining-time
# during this project's development, so a fixed interval well inside
# ANY typical lease duration (commonly hours) is used instead. If this
# board's actual lease duration is ever confirmed to be unusually
# short, this constant needs revisiting.
DHCP_RENEW_INTERVAL_MS = 30 * 60 * 1000  # 30 minutes

# On a FAILED renewal attempt, retry much sooner (escalated tier) --
# see Orchestrator._run_dhcp_renew_job().
DHCP_RENEW_RETRY_MS = 60 * 1000  # 1 minute


class Orchestrator:
    def __init__(self, lan, wdt=None):
        self.lan = lan
        self.wdt = wdt  # fed while a (long) heavy DHCP bind blocks
        self.queue = []
        self.hold = None  # dict describing the active hold, or None
        self.dhcp_escalated = set()  # vlan_ids currently retrying urgently

    def enqueue(self, job, priority=False):
        if priority:
            self.queue.insert(0, job)
        else:
            self.queue.append(job)

    def report_reply_match(self, proto, src_vlan, data):
        """
        Called by RX when an incoming packet matches proto's is_reply()
        pattern. Returns True if it was consumed (matched an active
        hold), False otherwise (RX should treat it as unmatched/drop).
        This IS the orchestrator's own mutation of its own hold state
        -- RX never touches self.hold directly.
        """
        if self.hold is None:
            return False
        if self.hold["vlan"] != src_vlan:
            return False
        if self.hold["proto"] is not proto:
            return False

        client_vlan = self.hold["client_vlan"]
        switch_identity(self.hold["sock"], client_vlan, proto["group"])
        self.hold["sock"].sendto(data,
            (self.hold["client_ip"], self.hold["client_port"]))
        print(proto["name"], ": relayed reply ->",
            self.hold["client_ip"], ":", self.hold["client_port"])
        self.hold = None
        return True

    def tick(self, now):
        if self.hold is not None:
            if time.ticks_diff(now, self.hold["ts"]) > self.hold["timeout_ms"]:
                log("orchestrator: hold on VLAN", self.hold["vlan"],
                    "timed out, releasing")
                self.hold = None
            else:
                return  # still holding -- do not advance the queue

        if not self.queue:
            return

        job = self.queue.pop(0)
        kind = job["kind"]
        if kind == JOB_QUERY:
            self._run_query_job(job, now)
        elif kind == JOB_KEEPALIVE:
            self._run_keepalive_job(job)
        elif kind == JOB_DHCP_RENEW:
            self._run_dhcp_renew_job(job, now)

    def _run_query_job(self, job, now):
        proto = job["proto"]
        switch_identity(job["sock"], job["target_vlan"], proto["group"])
        job["sock"].sendto(job["payload"], (proto["dest"], proto["port"]))
        print(proto["name"], ": relayed query", job["client_ip"],
            "-> VLAN", job["target_vlan"])
        self.hold = {
            "vlan": job["target_vlan"],
            "client_vlan": job["client_vlan"],
            "client_ip": job["client_ip"],
            "client_port": job["client_port"],
            "proto": proto,
            "sock": job["sock"],
            "ts": now,
            "timeout_ms": PENDING_TIMEOUT_MS,
        }

    def _run_keepalive_job(self, job):
        vlanrelay.announce(job["vlan_id"])
        print("arp_keepalive: re-announced VLAN", job["vlan_id"])

    def _run_dhcp_renew_job(self, job, now):
        vlan_id = job["vlan_id"]
        tier = job.get("tier", "normal")

        if tier == "normal":
            # Light path: lwIP's dhcp4 ipconfig setter calls dhcp_renew()
            # directly if an address is already held (a fast, unicast
            # REQUEST straight to the original server -- see
            # extmod/network_lwip.c, confirmed by reading the actual
            # source), rather than the full bounce+rediscover our
            # original implementation always did. Confirmed against
            # official MicroPython docs: AbstractNIC.ipconfig(dhcp4=True)
            # is the real API.
            #
            # IMPORTANT: per the docs, "this method does not block and
            # wait for an address to be obtained" -- unlike
            # lan.ifconfig('dhcp'), which we've relied on all session
            # for its blocking + OSError-on-failure behavior. This call
            # gives NO synchronous success/failure signal. So we can't
            # just try/except here the way the original heavy-path
            # implementation did -- we schedule a separate verification
            # job a short time later instead.
            vlanrelay.set_next_vlan(vlan_id)
            print("dhcp: requesting renewal for VLAN", vlan_id,
                "(non-blocking)")
            try:
                self.lan.ipconfig(dhcp4=True)
            except Exception as e:
                # If even ISSUING the request fails outright, that's a
                # clear, immediate signal -- skip straight to escalation
                # rather than waiting for the verify step.
                print("dhcp: renewal request itself failed for VLAN",
                    vlan_id, "--", e)
                self._escalate(vlan_id)
                return

            self.enqueue({
                "kind": JOB_DHCP_RENEW,
                "vlan_id": vlan_id,
                "tier": "verify",
            }, priority=True)

        elif tier == "verify":
            # NOT YET CONFIRMED against source which method actually
            # exposes 'has_dhcp4' (status() vs ipconfig() as a getter --
            # the network_lwip.c grep that found this QSTR didn't
            # unambiguously show which function it belongs to). Treat
            # this call itself as something to verify empirically before
            # trusting it, same as everything else in this project.
            try:
                has_lease = self.lan.ipconfig("has_dhcp4")
            except Exception as e:
                print("dhcp: could not verify renewal for VLAN", vlan_id,
                    "--", e, "-- falling back to heavy renewal path")
                self._escalate(vlan_id)
                return

            if has_lease:
                print("dhcp: VLAN", vlan_id, "renewal confirmed:",
                    self.lan.ifconfig()[0])
                self.dhcp_escalated.discard(vlan_id)
            else:
                print("dhcp: VLAN", vlan_id,
                    "renewal NOT confirmed -- falling back to heavy path")
                self._escalate(vlan_id)

        elif tier == "heavy":
            # Original, fully blocking implementation -- the guaranteed-
            # correct fallback when the light path fails or can't be
            # verified. Also still the right choice for the DHCP
            # BOOTSTRAP case (see _resolve_identity_dhcp), which is
            # cross-identity and genuinely needs the full interface
            # bounce to clear stale lwIP state, not just a renewal.
            print("dhcp: heavy renewal (full bounce) for VLAN", vlan_id,
                "...")
            try:
                self.lan.active(False)
                self.lan.active(True)
                vlanrelay.set_next_vlan(vlan_id)
                _dhcp_bind(self.lan, self.wdt)
                real_ip = self.lan.ifconfig()[0]
                print("dhcp: VLAN", vlan_id, "renewed (heavy):", real_ip)
                self.dhcp_escalated.discard(vlan_id)
            except OSError as e:
                print("dhcp: heavy renewal FAILED for VLAN", vlan_id,
                    "--", e, "-- will keep retrying at the escalated "
                    "interval")
                self.dhcp_escalated.add(vlan_id)
                self.enqueue({
                    "kind": JOB_DHCP_RENEW,
                    "vlan_id": vlan_id,
                    "tier": "heavy",
                }, priority=True)

    def _escalate(self, vlan_id):
        print("dhcp: escalating VLAN", vlan_id, "-- refusing new "
            "discovery jobs for this VLAN until it resolves")
        self.dhcp_escalated.add(vlan_id)
        self.enqueue({
            "kind": JOB_DHCP_RENEW,
            "vlan_id": vlan_id,
            "tier": "heavy",
        }, priority=True)


class DhcpRenewScheduler:
    """
    Job producer only -- enqueues renewal jobs on the orchestrator's
    queue, never touches identity or DHCP itself directly. Mirrors
    ArpKeepalive's shape (see arp_keepalive.py).
    """
    def __init__(self, vlan_ids, orchestrator):
        self.orchestrator = orchestrator
        self._next_renew_at = {
            vid: time.ticks_add(time.ticks_ms(), DHCP_RENEW_INTERVAL_MS)
            for vid in vlan_ids
        }

    def tick(self):
        now = time.ticks_ms()
        for vlan_id, due_at in self._next_renew_at.items():
            if vlan_id in self.orchestrator.dhcp_escalated:
                continue  # already queued/retrying via the escalated path
            if time.ticks_diff(now, due_at) >= 0:
                self.orchestrator.enqueue(
                    {"kind": JOB_DHCP_RENEW, "vlan_id": vlan_id})
                self._next_renew_at[vlan_id] = time.ticks_add(
                    now, DHCP_RENEW_INTERVAL_MS)


def join_multicast_group(sock, group, local_ip):
    group_bytes = ip_str_to_bytes(group)
    iface_bytes = ip_str_to_bytes(local_ip)
    mreq = group_bytes + iface_bytes
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)


def switch_identity(sock, vlan_id, group):
    vlanrelay.set_next_vlan(vlan_id)
    if group is not None:
        join_multicast_group(sock, group, _IDENTITY_IP[vlan_id])


def handle_incoming(proto, sock, data, addr, orch):
    """
    RX entry point. PURE READ-ONLY with respect to identity -- only
    ever calls orch.enqueue() (new work) or orch.report_reply_match()
    (delegates the actual mutation to the orchestrator's own method).
    Never calls switch_identity()/vlanrelay.set_next_vlan() itself.
    """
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
        if target_vlan in orch.dhcp_escalated:
            log(proto["name"], ": dropped query -- VLAN", target_vlan,
                "is in escalated DHCP renewal, not accepting new "
                "discovery jobs until it resolves")
            return
        orch.enqueue({
            "kind": JOB_QUERY,
            "proto": proto,
            "sock": sock,
            "payload": data,
            "client_vlan": src_vlan,
            "client_ip": src_ip,
            "client_port": src_port,
            "target_vlan": target_vlan,
        })

    elif proto["is_reply"](data):
        matched = orch.report_reply_match(proto, src_vlan, data)
        if not matched:
            log(proto["name"], ": reply from", src_ip,
                "did not match any active hold -- dropped")

    else:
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

    orch = Orchestrator(lan, wdt)

    sock_by_proto = {}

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

    keepalive = arp_keepalive.ArpKeepalive(_ALL_VLAN_IDS, orch)
    dhcp_scheduler = DhcpRenewScheduler(_ALL_VLAN_IDS, orch)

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

        # Non-blocking, cheap producers -- only actually enqueue work
        # once per their own interval. Neither touches identity
        # directly; both only call orch.enqueue().
        keepalive.tick()
        dhcp_scheduler.tick()

        # Drain at most one orchestrator job per loop iteration --
        # keeps each iteration bounded and responsive to incoming
        # sockets, rather than potentially draining a large backlog
        # before ever checking select() again.
        orch.tick(time.ticks_ms())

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
                handle_incoming(proto, s, data, addr, orch)
            except Exception as e:
                # Same reasoning: one bad packet / one transient
                # failure to relay should not take down the whole
                # relay for the rest of an unattended week.
                print("combined_relay: handler error:", e)

        # Tick again after processing this iteration's incoming
        # packets -- without this, a query job enqueued just above
        # would sit until the NEXT select() cycle before actually
        # being sent, adding unnecessary latency to every relayed
        # query.
        orch.tick(time.ticks_ms())
