#!/usr/bin/env python3
"""
Host-side tests (CPython) for the RAM log: ramlog.py on its own, what
relay.py writes into it, the read endpoint (LOG_PORT) and relay_log.py's
side of the protocol. Shares the simulated sockets, clock and firmware of
test_relay.py.

Run:  python3 prototype-micropython/tests/test_log.py
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import gc  # noqa: E402

import test_relay as T  # noqa: E402  (sets up the simulated modules)
import test_cache as C  # noqa: E402
import relay  # noqa: E402
import ramlog  # noqa: E402
import relay_log  # noqa: E402

if not hasattr(gc, "mem_free"):
    gc.mem_free = lambda: 0      # MicroPython-only; status_line() prints it

TRUSTED_READER = ("192.0.2.116", 50000)


def lines(log):
    start, n = log.span(0, log.size)
    out = bytearray(n)
    log.copy(out, 0, start, n)
    return bytes(out).decode().splitlines()


# --- ramlog.py alone --------------------------------------------------------

def test_ring_keeps_the_newest_and_reads_across_the_wrap():
    log = ramlog.RamLog(size=1024, echo=False, min_free=0)
    for i in range(100):
        log.write("line %03d" % i)
    assert log.total > log.size
    got = lines(log)
    assert got[-1].endswith("line 099"), got[-1]
    start, n = log.span(0, 10**6)
    assert start == log.total - log.size and n == log.size, "an overwritten offset starts at the oldest byte"
    whole = [l for l in got[1:]]   # the first may be cut by the ring
    nums = [int(l.split()[-1]) for l in whole]
    assert nums == list(range(nums[0], 100)), "nothing lost or reordered inside what is kept"
    assert log.span(log.total, 100) == (log.total, 0), "nothing new: empty read"
    print("ok  ramlog: the ring keeps the newest lines, readable across the wrap")


def test_lines_carry_uptime():
    T.NOW[0] = 0
    log = ramlog.RamLog(size=1024, echo=False, min_free=0)
    T.advance(61500)
    log.write("a")
    T.advance(1000)
    log.write("b")
    assert lines(log) == ["61 a", "62 b"]
    print("ok  ramlog: each line starts with the uptime in seconds")


def test_note_merges_repeats_but_shows_a_change_at_once():
    T.NOW[0] = 0
    log = ramlog.RamLog(size=4096, echo=False, quiet_s=100, min_free=0)
    for _ in range(5):
        log.note("q 1.2.3.4 MediaServer -> cache, 1 of 1 sent")
        T.advance(1000)
    log.note("q 1.2.3.4 MediaServer -> cache, 0 of 0 sent")
    assert [l.split(" ", 1)[1] for l in lines(log)] == [
        "q 1.2.3.4 MediaServer -> cache, 1 of 1 sent",
        "q 1.2.3.4 MediaServer -> cache, 0 of 0 sent"], lines(log)
    T.advance(200 * 1000)
    log.note("q 1.2.3.4 MediaServer -> cache, 0 of 0 sent")   # past the quiet period
    assert lines(log)[-1].endswith("0 of 0 sent"), "first repeat after the quiet period is logged"
    log.prune()
    assert lines(log)[-1].endswith("1 of 1 sent [repeated 4x, last 201 s ago]"), lines(log)[-1]
    assert len(log.seen) == 1
    print("ok  ramlog: repeats are counted, a changed outcome is logged at once, counts are flushed")


def test_a_steady_stream_costs_one_line_per_quiet_period():
    T.NOW[0] = 0
    log = ramlog.RamLog(size=8192, echo=False, quiet_s=100, min_free=0)
    for _ in range(30):                  # every 10 s for 300 s
        log.note("q tv rootdevice -> cache, 1 of 1 sent")
        log.prune()
        T.advance(10000)
    got = [l.split(" ", 1)[1] for l in lines(log)]
    assert got == ["q tv rootdevice -> cache, 1 of 1 sent"] + [
        "q tv rootdevice -> cache, 1 of 1 sent [also 9x since the previous line]"] * 2, got
    T.advance(100000)
    log.prune()
    assert lines(log)[-1].endswith("[repeated 9x, last 110 s ago]"), lines(log)[-1]
    print("ok  ramlog: a steady stream is one line per quiet period, plus one when it stops")


def test_a_failing_log_never_raises_into_the_relay():
    r = C.cached_relay()
    class Bad(bytearray):
        def __setitem__(self, k, v):
            raise TypeError("no slice assignment")
    r.log.buf = Bad(r.log.size)
    T.query(r, "ssdp", C.msearch(C.MSERVER, 5), C.KIDS)
    assert len(C.sent_to(r, C.KIDS)) == 1, "the search is still answered"
    assert r.log.size == 0 and "no slice assignment" in r.log.broken
    assert "OFF: TypeError" in r.state_text()
    print("ok  ramlog: a log that fails switches itself off and the relay carries on")


def test_log_gives_its_memory_back_when_receives_fail():
    r = C.cached_relay()
    s = T.listener(r, "ssdp")
    class Starved(T.FakeSocket):
        def recvfrom(self, n):
            raise MemoryError()
    s.__class__ = Starved
    s.inbox.append((C.msearch(C.MSERVER), C.KIDS))
    for _ in range(relay.SHED_AFTER - 1):
        r.step()
    assert r.log.size > 0, "a few failures: the log stays"
    r.step()
    assert r.log.size == 0 and r.log.broken.startswith("shed:")
    assert "OFF: shed: no memory for receive buffers" in r.state_text()
    s.__class__ = T.FakeSocket
    r.step()
    assert len(C.sent_to(r, C.KIDS)) == 1, "the relay carries on without its log"
    print("ok  ramlog: after repeated receive failures the log frees its buffer for the relay")


def test_buffer_shrinks_to_leave_heap_free():
    real = gc.mem_free
    gc.mem_free = lambda: 10000
    try:
        log = ramlog.RamLog(size=16384, echo=False, min_free=24576)
    finally:
        gc.mem_free = real
    assert log.size == 2048, log.size
    print("ok  ramlog: a short heap shrinks the buffer instead of starving the relay")


# --- relay.py writing into it -----------------------------------------------

def test_relay_logs_queries_with_their_answers():
    r = C.cached_relay()
    vlc = ("198.51.100.60", 45000)
    T.query(r, "ssdp", C.msearch(C.MSERVER, 5), vlc)
    T.query(r, "ssdp", C.msearch(b"urn:dial-multiscreen-org:service:dial:1"), ("198.51.100.109", 1900))
    got = lines(r.log)
    assert any("ssdp: query 198.51.100.60 device:MediaServer:1 -> cache, 1 of 1 sent" in l for l in got), got
    assert any("198.51.100.109 service:dial:1 -> cache, 0 of 0 sent" in l for l in got), got
    assert r.clients["198.51.100.60"][1] == 1
    print("ok  relay log: every client search is logged with its type and what it was answered")


def test_relay_logs_cache_changes_and_leases():
    r = C.cached_relay(warm=False, announce=True)
    T.query(r, "ssdp", C.msearch(b"ssdp:all"), C.KIDS)
    (ps,) = T.pending_socks(r)
    for raw in C.MEDIA_REPLIES:
        ps.inbox.append((raw, ("192.0.2.30", 1900)))
    T.pump(r)
    T.advance(relay.CACHE_EXPIRE_MS + 10000)
    r.expire(T.NOW[0])
    T.FW[237].update(bound=False)
    r.next_refresh = T.NOW[0]
    T.pump(r)
    T.FW[237].update(bound=True, ip="198.51.100.140")
    r.next_refresh = T.NOW[0]
    T.pump(r)
    got = "\n".join(lines(r.log))
    assert "query 198.51.100.50 ssdp:all -> VLAN 9 live" in got
    assert "ssdp: cache + device:MediaServer:1 (VLAN 9" in got
    assert "ssdp: cache - device:MediaServer:1 expired (VLAN 9)" in got
    assert "query 198.51.100.50 done live, 6 forwarded" in got
    assert "relay: VLAN 237 lost its lease (was 198.51.100.100)" in got
    assert "relay: VLAN 237 bound 198.51.100.140" in got
    print("ok  relay log: cache learned/expired, live queries and lease changes are logged")


# --- the read endpoint ------------------------------------------------------

def answers(r):
    return [(d, dest) for d, dest in r.log_sock.sent]


def request(r, payload, src):
    r.log_sock.inbox.append((payload, src))
    r.step()


def test_endpoint_serves_trusted_only():
    r = C.cached_relay()
    assert r.log_sock is not None and r.log_sock.bound == ("0.0.0.0", relay.LOG_PORT)
    request(r, b"log 0", ("198.51.100.60", 50000))
    request(r, b"state", ("198.51.100.60", 50000))
    request(r, b"log 0", ("192.0.2.118", 50000))     # ourselves
    assert not answers(r), "never answered into the client VLAN or to itself"
    request(r, b"log 0", TRUSTED_READER)
    ((d, dest),) = answers(r)
    assert dest == TRUSTED_READER and d.startswith(b"RELAYLOG log up=")
    print("ok  endpoint: answers Trusted readers only, never the Kids VLAN")


def test_endpoint_rate_limit():
    r = C.cached_relay()
    for _ in range(relay.LOG_RATE + 10):
        r.log_sock.inbox.append((b"log 0", TRUSTED_READER))
    for _ in range(10):
        r.step()
    assert len(answers(r)) == relay.LOG_RATE
    print("ok  endpoint: at most LOG_RATE answers a second")


def fake_ask(r):
    def ask(sock, host, payload, parts=1):
        before = len(r.log_sock.sent)
        request(r, payload, TRUSTED_READER)
        out = []
        for d, _ in r.log_sock.sent[before:]:
            head, _, body = d.partition(b"\n")
            h = dict(kv.split("=", 1) for kv in head.decode().split()[2:])
            h["_from"], h["_t"] = "192.0.2.118", 1700000000.0
            out.append((h, body))
        return out
    return ask


def test_reader_reassembles_a_wrapped_log():
    r = C.cached_relay()
    r.log = ramlog.RamLog(size=4096, echo=False, min_free=0)
    for i in range(400):
        r.log.write("event %04d" % i)
    real = relay_log.ask
    relay_log.ask = fake_ask(r)
    import io
    import contextlib
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            relay_log.show_log(None, "192.0.2.118", raw=True)
            relay_log.show_state(None, "192.0.2.118")
    finally:
        relay_log.ask = real
    out = buf.getvalue().splitlines()
    ev = [int(l.split()[-1]) for l in out if "event" in l]
    assert ev[-1] == 399 and ev == list(range(ev[0], 400)), "complete, in order, no cut line"
    assert len(r.log_sock.sent) > 3, "read in several chunks"
    assert any(l.startswith("cache ssdp VLAN 9 device:MediaServer:1") for l in out), out[-12:]
    assert any(l.startswith("status:") for l in out)
    print("ok  reader: a wrapped log comes back whole over several chunks; state shows the cache")


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print("ALL %d LOG TESTS PASS" % len(tests))
