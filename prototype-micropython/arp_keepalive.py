"""
ARP keepalive -- periodically re-announces every registered identity,
so each VLAN's gateway/switch ARP and MAC-forwarding tables stay
"warm" for this board's identity on that VLAN, even though only one
identity is ever actually live on the hardware at a given instant.

Why this works: VLANs are separate L3 broadcast domains with separate,
independent ARP tables (and 802.1Q switches key their MAC-forwarding
tables by (VLAN, MAC) together, not MAC alone) -- so registering
MAC_A on VLAN 9 and MAC_B on VLAN 237 never compete for the same slot,
regardless of both arriving on the same physical port. The only thing
that actually needs upkeep is each entry's own timeout, which a
periodic gratuitous ARP resets.

This is Stage 1 of the eventual multi-netif architecture (see
docs/n-identity-generalization.md) -- it makes every registered
identity independently ARP-resolvable/reachable, without yet solving
true simultaneous packet reception across all of them (that's the
harder RX-dispatch problem, still deferred).

Usage: call keepalive_tick(registry) periodically (e.g. once per
iteration of the main select() loop, checking elapsed time) rather
than blocking/sleeping -- must not interfere with the relay's own
responsiveness.
"""

import time
import vlanrelay

# How often each individual identity gets re-announced. Should be
# comfortably shorter than typical ARP-cache/MAC-table timeouts
# (commonly a few minutes on most gear) -- 60 seconds gives large
# margin without spamming the network with unnecessary traffic.
REANNOUNCE_INTERVAL_MS = 60000


class ArpKeepalive:
    def __init__(self, vlan_ids):
        """
        vlan_ids: list of VLAN IDs to keep alive. Each must already be
        registered via vlanrelay.register_identity() before this is
        used.
        """
        self.vlan_ids = list(vlan_ids)
        self._next_index = 0
        self._last_tick = time.ticks_ms()

    def tick(self):
        """
        Call frequently (e.g. once per main loop iteration). Announces
        at most ONE identity per call, round-robin, only when enough
        time has passed since the last announcement -- deliberately
        non-blocking and cheap to call often.
        """
        now = time.ticks_ms()
        if time.ticks_diff(now, self._last_tick) < REANNOUNCE_INTERVAL_MS:
            return

        if not self.vlan_ids:
            return

        vlan_id = self.vlan_ids[self._next_index]
        self._next_index = (self._next_index + 1) % len(self.vlan_ids)

        try:
            vlanrelay.announce(vlan_id)
            print("arp_keepalive: re-announced VLAN", vlan_id)
        except Exception as e:
            # Deliberately broad -- a keepalive failure should never
            # crash the relay itself, just get logged and retried on
            # the next cycle.
            print("arp_keepalive: announce failed for VLAN", vlan_id, e)

        self._last_tick = now
