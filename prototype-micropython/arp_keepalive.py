"""
ARP keepalive -- periodically enqueues a re-announcement job for every
registered identity, so each VLAN's gateway/switch ARP and
MAC-forwarding tables stay "warm" for this board's identity on that
VLAN, even though only one identity is ever actually live on the
hardware at a given instant.

Why this works: VLANs are separate L3 broadcast domains with separate,
independent ARP tables (and 802.1Q switches key their MAC-forwarding
tables by (VLAN, MAC) together, not MAC alone) -- so registering
MAC_A on VLAN 9 and MAC_B on VLAN 237 never compete for the same slot,
regardless of both arriving on the same physical port. The only thing
that actually needs upkeep is each entry's own timeout, which a
periodic gratuitous ARP resets.

UPDATED 2026-07-18 (see docs/orchestrator-design.md): this used to
call vlanrelay.announce() directly, mutating identity itself. Now it
is a PURE JOB PRODUCER -- it only ever calls orchestrator.enqueue().
The orchestrator (combined_relay.py's Orchestrator class) is the sole
component that ever calls vlanrelay.announce()/set_next_vlan(),
maintaining the single-writer principle.

Usage: call ArpKeepalive(vlan_ids, orchestrator).tick() periodically
(e.g. once per iteration of the main select() loop, checking elapsed
time) rather than blocking/sleeping -- must not interfere with the
relay's own responsiveness.
"""

import time

# How often each individual identity gets re-announced. Should be
# comfortably shorter than typical ARP-cache/MAC-table timeouts
# (commonly a few minutes on most gear) -- 60 seconds gives large
# margin without spamming the network with unnecessary traffic.
REANNOUNCE_INTERVAL_MS = 60000


class ArpKeepalive:
    def __init__(self, vlan_ids, orchestrator):
        """
        vlan_ids: list of VLAN IDs to keep alive. Each must already be
        registered via vlanrelay.register_identity() before this is
        used.
        orchestrator: the Orchestrator instance to enqueue jobs on --
        this class never touches identity itself.
        """
        self.vlan_ids = list(vlan_ids)
        self._next_index = 0
        self._last_tick = time.ticks_ms()
        self.orchestrator = orchestrator

    def tick(self):
        """
        Call frequently (e.g. once per main loop iteration). Enqueues
        at most ONE reannouncement job per call, round-robin, only
        when enough time has passed since the last one -- deliberately
        non-blocking and cheap to call often. Does NOT itself perform
        the announcement -- that happens later, when the orchestrator
        actually drains this job from its queue.
        """
        now = time.ticks_ms()
        if time.ticks_diff(now, self._last_tick) < REANNOUNCE_INTERVAL_MS:
            return

        if not self.vlan_ids:
            return

        vlan_id = self.vlan_ids[self._next_index]
        self._next_index = (self._next_index + 1) % len(self.vlan_ids)

        self.orchestrator.enqueue({"kind": "keepalive", "vlan_id": vlan_id})

        self._last_tick = now
