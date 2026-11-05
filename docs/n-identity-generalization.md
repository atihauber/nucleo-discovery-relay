# N-Identity Generalization

> **Historical (paths moved 2026-10-15).** The user C module is now `firmware/user-modules/vlan_relay/` (in this repo, no `mp-user-modules` copy or symlink), and the single-netif relay Python (`combined_relay.py`, `arp_keepalive.py`, `sync_large_file.sh`, ...) is in `prototype-micropython/legacy-single-netif/`. See `prototype-micropython/build-instructions.md` for the current build and deploy steps.

Generalizes the dual-MAC/dual-IP mechanism from `dual-mac-redesign.md`
(exactly 2 hardcoded VLAN identities) to an arbitrary, runtime-
configurable number of identities.

## What generalizes cleanly

The identity-swap mechanism itself (MAC + IP + VLAN tag, atomically,
via the sticky mailbox) has no inherent limit to 2 -- that number was
just what the original problem needed. Swapping from a hardcoded
`if (vlan_id == TRUSTED) ... else ...` to a lookup table is
straightforward:

```c
#define MAX_IDENTITIES 8

typedef struct {
    bool in_use;
    int32_t vlan_id;
    uint8_t mac[6];
    ip4_addr_t ip, mask, gw;
} identity_t;

static identity_t identities[MAX_IDENTITIES];
```

## Runtime registration, not compile-time constants

The original design hardcoded `VLAN_ID_TRUSTED`/`VLAN_ID_KIDS` and
their MAC/IP values directly in `vlan_relay.c` -- meaning adding a
third VLAN meant editing C source and doing a full firmware rebuild.
For something meant to scale to "however many VLANs end up needing
media," that's the wrong tradeoff. Better: a Python-callable
registration function, so new identities can be added from a config
file or script, no rebuild required:

```python
vlanrelay.register_identity(
    vlan_id=54,                              # e.g. Cameras VLAN
    mac=b'\x02\x00\x00\x00\x00\xC1',
    ip=b'\xcb\x00\x71\x96',                   # 203.0.113.150
    netmask=b'\xff\xff\xff\x00',
    gw=b'\xcb\x00\x71\x01',                   # 203.0.113.1
)
```

IP addresses are passed as raw 4-byte values from Python (which
already has `ip_str_to_bytes()` for the multicast-join code) rather
than parsed from strings in C -- avoids writing a string parser in C
for no real benefit.

`set_next_vlan(vlan_id)` and `vlan_relay_check()` both change from
hardcoded `==` comparisons to a table lookup/scan over `identities[]`,
matching only entries with `in_use == true`.

## The open question this does NOT resolve: relay routing policy for N>2

The two-identity relay scripts (`jellyfin_relay.py`, `ssdp_relay.py`,
`combined_relay.py`) all use the same simple rule: "a query arriving
on VLAN A gets relayed to VLAN B" -- trivial with exactly two options,
since "the other one" is unambiguous. With 3+ registered VLANs, "the
other one" no longer means anything, and this needs an actual policy
decision, not just more code:

- **Broadcast-to-all**: a query on any VLAN gets relayed to every
  *other* registered VLAN. Simple, but a security consideration --
  it means every registered VLAN can discover every other one, with
  no way to say "Kids can find Trusted's media server, but Cameras
  should never see anything from Kids."
- **Explicit routing table**: a separate config (not just the
  identity table) saying which VLAN pairs are allowed to relay
  discovery to each other -- e.g. `{KIDS: [TRUSTED], TRUSTED: [KIDS]}`
  even with more identities registered for other reasons. More
  work, but matches the project's existing "narrow allow-list, not a
  general bridge" philosophy from `protocol-notes.md`.

**RESOLVED (2026-07-18):** implemented as an explicit `QUERY_ROUTES`
dict in `combined_relay.py` -- `{237: [9]}`, meaning Kids -> Trusted
only. This was chosen over broadcast-to-all specifically because the
symmetric alternative (any registered VLAN can query any other) was
found to be the ACTUAL current behavior before this fix, and it was a
real, unintended widening of the relay's surface -- a Trusted-VLAN
device could trigger discovery queries into Kids VLAN, which serves no
purpose for this project's actual goal and contradicts the project's
own stated "allow-list, not general forwarding" principle. The
explicit-routing-table option (the second option below) is what was
built, not broadcast-to-all.

## Stage 1 (implemented): ARP/MAC-table keepalive

Before attempting true simultaneous multi-netif reception (the hard,
RX-dispatch-level problem), a much cheaper first stage: since VLANs
are separate L3 domains with independent ARP tables (and 802.1Q
switches key MAC-forwarding tables by `(VLAN, MAC)` together, not MAC
alone), registering `MAC_A` on VLAN 9 and `MAC_B` on VLAN 237 never
compete for the same table slot, regardless of both arriving on one
physical port. The only real requirement is keeping each VLAN's own
ARP/MAC-table entry from expiring.

`arp_keepalive.py` implements this: a lightweight, non-blocking
round-robin that re-announces (gratuitous ARP) each registered
identity roughly every 60 seconds, comfortably inside typical
ARP-cache/MAC-table timeout windows. This does NOT solve simultaneous
packet reception (that's still the deferred RX-dispatch problem) --
it solves a narrower, testable question: **can every registered
identity remain independently, persistently ARP-resolvable at the
same time, even though only one is ever hardware-live at once?**

**Verification plan:** with 2+ identities registered and the
keepalive running, check the Omada client list / ARP tables after a
few keepalive cycles -- each identity's MAC should show as
`CONNECTED` with a recent last-seen time, simultaneously, one entry
per VLAN it's registered on. This is a clean, observable pass/fail
test before investing in the much larger RX-dispatch rewrite.
