#!/usr/bin/env python3
"""
Host-side tests (CPython) for heartbeat.py: the MQTT packets, when it
publishes, and that a broker problem never reaches the relay. Shares the
simulated clock and firmware of test_relay.py.

Run:  python3 prototype-micropython/tests/test_heartbeat.py
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import gc  # noqa: E402

import test_relay as T  # noqa: E402  (sets up the simulated modules)
import heartbeat as hb  # noqa: E402

if not hasattr(gc, "mem_free"):
    gc.mem_free = lambda: 0      # MicroPython-only; status_line() prints it

CFG = {"host": "192.0.2.30", "user": "discovery-relay", "password": "s3cret"}


class Conn:
    """A fake broker connection: records what was sent, can be made to fail."""
    def __init__(self):
        self.sent = []
        self.fail = False
        self.closed = False

    def send(self, data):
        if self.fail:
            raise OSError(104)
        self.sent.append(bytes(data))

    def close(self):
        self.closed = True


class Broker:
    """connect() stand-in: hands out a Conn, or refuses while `down`."""
    def __init__(self):
        self.down = False
        self.conns = []

    def __call__(self):
        if self.down:
            raise OSError(110)
        c = Conn()
        self.conns.append(c)
        return c


def beat(broker=None):
    T.NOW[0] = 100000
    return hb.Heartbeat(CFG, connect=broker or Broker())


def test_packets_match_the_mqtt_spec():
    # PUBLISH, QoS 0, retain: 0x31, remaining length, topic, payload
    p = hb.publish_packet()
    assert p[0] == 0x31 and p[1] == len(p) - 2
    assert p[2:4] == (len(hb.TOPIC)).to_bytes(2, "big") and p[4:4 + len(hb.TOPIC)] == hb.TOPIC
    assert p.endswith(b"online")
    c = hb.connect_packet("discovery-relay", "s3cret")
    assert c[0] == 0x10 and c[1] == len(c) - 2
    assert c[2:9] == b"\x00\x04MQTT\x04"          # protocol name and level 4 (3.1.1)
    assert c[9] == 0xE6                            # user, pass, will retain, will, clean session
    assert c[10:12] == (hb.KEEPALIVE_S).to_bytes(2, "big")
    assert hb.TOPIC in c and b"offline" in c and b"discovery-relay" in c and b"s3cret" in c
    assert hb._remaining(127) == b"\x7f" and hb._remaining(128) == b"\x80\x01"
    print("ok  CONNECT (with will, credentials) and PUBLISH packets are well formed")


def test_publishes_once_per_interval_only_while_healthy():
    b = Broker()
    h = beat(b)
    h.tick(T.NOW[0], healthy=False)
    assert not b.conns, "unhealthy relay: no connection, no heartbeat"
    h.tick(T.NOW[0], healthy=True)
    assert h.sent == 1 and h.connected and len(b.conns) == 1
    for _ in range(5):                             # tick every 0.5 s, as the loop does
        T.advance(500)
        h.tick(T.NOW[0], healthy=True)
    assert h.sent == 1, "not again before the interval is over"
    T.advance(hb.INTERVAL_MS)
    h.tick(T.NOW[0], healthy=True)
    assert h.sent == 2 and len(b.conns) == 1, "second heartbeat on the same connection"
    T.advance(hb.INTERVAL_MS)
    h.tick(T.NOW[0], healthy=False)
    assert h.sent == 2, "a relay that lost a lease stops saying online"
    print("ok  one heartbeat per interval, on one connection, only while healthy")


def test_dead_broker_is_contained_and_retried():
    b = Broker()
    b.down = True
    h = beat(b)
    h.tick(T.NOW[0], healthy=True)                 # must not raise
    assert not h.connected and h.failures == 1 and h.sent == 0
    T.advance(hb.RETRY_MS - 1)
    h.tick(T.NOW[0], healthy=True)
    assert h.failures == 1, "no retry before the back-off is over"
    T.advance(1)
    h.tick(T.NOW[0], healthy=True)
    assert h.failures == 2, "retries after the back-off"
    b.down = False
    T.advance(hb.RETRY_MS)
    h.tick(T.NOW[0], healthy=True)
    assert h.connected and h.sent == 1, "recovers by itself when the broker is back"
    print("ok  a dead broker is a counted failure and a retry, never an exception")


def test_lost_connection_reconnects():
    b = Broker()
    h = beat(b)
    h.tick(T.NOW[0], healthy=True)
    b.conns[0].fail = True                         # NAS rebooted: sends now fail
    T.advance(hb.INTERVAL_MS)
    h.tick(T.NOW[0], healthy=True)
    assert not h.connected and b.conns[0].closed and h.failures == 1
    T.advance(hb.RETRY_MS)
    h.tick(T.NOW[0], healthy=True)
    assert h.connected and len(b.conns) == 2 and h.sent == 2
    print("ok  a connection that breaks is closed and re-opened after the back-off")


def test_disabled_without_config():
    T.NOW[0] = 100000
    h = hb.Heartbeat(cfg=None)
    h.cfg = None
    h.tick(T.NOW[0], healthy=True)
    assert not h.enabled and h.status() == "off"
    assert hb.load_config("/nonexistent/mqtt.json") is None
    print("ok  without /flash/mqtt.json the heartbeat is off and does nothing")


def test_relay_ticks_it_from_the_main_loop():
    r = T.fresh()
    b = Broker()
    r.beat = hb.Heartbeat(CFG, connect=b)
    T.pump(r)
    assert r.beat.sent == 1, "a pass of the relay loop sends the heartbeat"
    T.FW[237].update(bound=False)                  # a VLAN loses its lease
    for v in r.vlans.values():
        v.refresh()
    T.advance(hb.INTERVAL_MS)
    T.pump(r)
    assert r.beat.sent == 1, "with a VLAN unbound the relay is not doing its job: no heartbeat"
    assert "mqtt up sent=1" in r.status_line()
    print("ok  the relay loop drives the heartbeat, and a VLAN without a lease silences it")


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print("ALL %d HEARTBEAT TESTS PASS" % len(tests))
