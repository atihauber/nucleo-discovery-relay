"""
MQTT heartbeat for the relay: tells Home Assistant (through a broker on the
NAS) that the relay is alive, so a dead relay shows up on the family
dashboard instead of as a TV that quietly stops listing the media servers.

    topic     homeinfra/discovery-relay/status
    payload   b"online"  (retained, republished every INTERVAL_MS)
    will      b"offline" (retained; the broker publishes it when this
                          connection dies without a DISCONNECT: power loss,
                          crash, cable pulled)

Home Assistant also expires the sensor after three missed heartbeats, which
covers the third case, a board that hangs with its TCP connection still up.
Design and the broker side: home-infra docs/50-platform-operations/
service-availability/mqtt-broker.adoc.

What makes the signal truthful: tick() is called from the relay's own main
loop, and says "online" only while the relay is doing its job (the caller
passes `healthy`: every VLAN has a lease). A loop that hangs stops calling
tick(), so the heartbeat stops. A timer running beside the loop would keep
saying "online" for a relay that does nothing.

What keeps it from hurting the relay: every socket call has a short timeout
(CONNECT_TIMEOUT_S, at most about a second of stall per attempt), a failure
only closes the connection and schedules a retry (RETRY_MS), and nothing here
raises into the caller. A dead broker costs the relay one short stall per
retry, never a crash and never a discovery answer.

Credentials are not in the repo. They come from /flash/mqtt.json, written by
deploy.sh from the pass store:
    {"host": "192.0.2.30", "port": 1883, "user": "discovery-relay",
     "password": "..."}
Without the file the heartbeat is off and the relay runs as before.

MQTT 3.1.1, QoS 0, publish-only: the three packet types needed (CONNECT,
PUBLISH, DISCONNECT) are built by hand; the library client has no connect
timeout and carries a subscribe path we do not need.
"""

import json
import socket
import time

CONFIG_FILE = "mqtt.json"
CLIENT_ID = b"discovery-relay"
TOPIC = b"homeinfra/discovery-relay/status"
ONLINE = b"online"
OFFLINE = b"offline"

INTERVAL_MS = 60 * 1000     # heartbeat period
KEEPALIVE_S = 90            # broker fires the will after 1.5x this of silence
CONNECT_TIMEOUT_S = 1       # longest the relay loop can stall on the broker
RETRY_MS = 30 * 1000        # wait after a failed connect or publish


def load_config(path=CONFIG_FILE):
    """The broker settings dict, or None if the file is missing or unusable."""
    try:
        with open(path) as f:
            cfg = json.load(f)
        if cfg.get("host") and cfg.get("user") and cfg.get("password"):
            return cfg
    except (OSError, ValueError):
        pass
    return None


def _str(b):
    """MQTT UTF-8 string: 2-byte big-endian length, then the bytes."""
    return len(b).to_bytes(2, "big") + b


def _remaining(n):
    """MQTT 'remaining length' varint (all our packets are under 128 bytes,
    but the encoding is cheap to do right)."""
    out = bytearray()
    while True:
        byte = n % 128
        n //= 128
        if n:
            byte |= 0x80
        out.append(byte)
        if not n:
            return bytes(out)


def connect_packet(user, password, keepalive=KEEPALIVE_S):
    # flags: username, password, will retain, will QoS 0, will, clean session
    flags = 0x80 | 0x40 | 0x20 | 0x04 | 0x02
    body = (_str(b"MQTT") + b"\x04" + bytes((flags,)) + keepalive.to_bytes(2, "big")
            + _str(CLIENT_ID) + _str(TOPIC) + _str(OFFLINE)
            + _str(user.encode()) + _str(password.encode()))
    return b"\x10" + _remaining(len(body)) + body


def publish_packet(payload=ONLINE):
    body = _str(TOPIC) + payload
    return b"\x31" + _remaining(len(body)) + body   # PUBLISH, QoS 0, retain


class Heartbeat:
    def __init__(self, cfg=None, connect=None):
        self.cfg = load_config() if cfg is None else cfg
        self.connect_fn = connect or self._connect
        self.sock = None
        self.next_try = None      # ticks of the next connect/publish attempt
        self.connected = False
        self.sent = 0
        self.failures = 0

    @property
    def enabled(self):
        return self.cfg is not None

    def _connect(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.settimeout(CONNECT_TIMEOUT_S)
            s.connect(socket.getaddrinfo(self.cfg["host"], self.cfg.get("port", 1883))[0][-1])
            s.send(connect_packet(self.cfg["user"], self.cfg["password"]))
            ack = s.recv(4)                       # CONNACK: 20 02 <flags> <code>
            if len(ack) != 4 or ack[0] != 0x20 or ack[3] != 0:
                raise OSError("connack refused")
            return s
        except Exception:
            s.close()
            raise

    def _drop(self, now):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        self.connected = False
        self.failures += 1
        self.next_try = time.ticks_add(now, RETRY_MS)

    def tick(self, now, healthy):
        """Call from the main loop on every pass. Publishes at most once per
        INTERVAL_MS, and only while `healthy`; never raises."""
        if self.cfg is None or not healthy:
            return
        if self.next_try is not None and time.ticks_diff(now, self.next_try) < 0:
            return
        try:
            if self.sock is None:
                self.sock = self.connect_fn()
                self.connected = True
            self.sock.send(publish_packet())
            self.sent += 1
            self.next_try = time.ticks_add(now, INTERVAL_MS)
        except Exception:
            self._drop(now)

    def status(self):
        if self.cfg is None:
            return "off"
        return "%s sent=%d fail=%d" % ("up" if self.connected else "down",
                                       self.sent, self.failures)
