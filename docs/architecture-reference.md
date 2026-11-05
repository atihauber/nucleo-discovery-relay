# Architecture Reference

> **LEGACY (2026-10-15).** This describes the single-netif firmware (identity table, mailbox, RX auto-swap, ARP keepalive, DHCP bootstrap with interface bounces). The current design is `multi-netif-architecture.md`. Note that section 4a's RX auto-swap hook was reverted long before this (see `orchestrator-design.md`), and the watchdog in section 9 is 15 s, not 8 s; both statements below are kept as history.

A detailed walkthrough of every component in the discovery relay,
consolidating reasoning scattered across `dual-mac-redesign.md`,
`n-identity-generalization.md`, `python-c-bridge-design.md`, and
inline comments. Read this for "why does this piece exist and why is
it built this way" for any given component; read the other docs for
the specific investigations that led here.

## 1. The identity table (`identities[]` in `vlan_relay.c`)

**What it is:** a fixed-size array (`VLAN_RELAY_MAX_IDENTITIES` slots,
see `config.h`) of `{vlan_id, mac, ip, mask, gw}` records, populated at
runtime via `vlanrelay.register_identity()`.

**Why it exists:** this board has exactly one physical Ethernet
peripheral and one lwIP `netif` -- which has exactly one MAC address
field and one IP address field, singular. To participate correctly on
multiple VLANs, each VLAN needs its own consistent MAC+IP pairing (see
`dual-mac-redesign.md` for why a single MAC claiming multiple VLANs
got silently rejected by the switch). The identity table is where each
VLAN's "who am I on this network" is defined, once, and referenced by
everything else.

**Why runtime-registered, not compile-time constants:** the original
design hardcoded exactly two identities directly in C. Once the goal
became "scale to however many VLANs need media," compile-time constants
meant a firmware rebuild for every new VLAN -- the wrong tradeoff. A
Python-callable registration function means new identities are just
data, addable from a config file with no rebuild.

## 2. The mailbox (`next_vlan_mailbox`)

**What it is:** a single global `int32_t` holding "which VLAN is
currently active," read by the `LWIP_HOOK_VLAN_SET` transmit hook.

**Why it's a simple global, not something more elaborate:** this
board runs `NO_SYS=1` -- single-threaded, cooperative, no preemption.
A write from Python (`set_next_vlan()`) followed by a read from C
(inside the same synchronous call stack, triggered by `sendto()`) can
never be interrupted by anything else touching the same variable. See
`python-c-bridge-design.md` for the full safety argument.

**Why sticky, not consumed-after-read (a design change made mid-project):**
originally, the mailbox reset to "unset" immediately after
`vlan_relay_set()` read it -- correct for a single explicit `sendto()`,
but wrong for anything lwIP does *autonomously* (ARP resolution, ARP
replies, DHCP retries) without going through a Python call first. Those
would always find the mailbox "unset" and fall back to untagged,
landing on the dead-end native VLAN. Making the mailbox persist until
explicitly changed means *all* traffic -- explicit or autonomous --
inherits whichever identity was last selected.

## 3. Receive: `vlan_relay_check()` (the `LWIP_HOOK_VLAN_CHECK` hook)

**What it does:** for every incoming 802.1Q-tagged frame, checks
whether its VLAN ID matches *any* registered identity (via
`find_identity()`) -- not just the currently-active one. Accepts if
so, silently drops otherwise.

**Why "any registered identity," not "only the current one":** the
switch-level MAC filter on this board runs promiscuous
(`ETH_MACPFR_RA`, confirmed by reading the STM32 driver source), so
nothing at the hardware level restricts which tagged frames physically
arrive. This hook is the *only* gate at the link layer, and it's
deliberately permissive across the whole registered set -- this is
what lets, e.g., an ARP request tagged for a non-current VLAN still
reach IP-layer processing instead of being dropped before it has a
chance to.

**Known gap (documented, not yet fixed):** this hook alone doesn't
solve *unicast* reception for a non-current identity -- that's gated
separately, one layer up, by `ip4_input_accept()` checking the netif's
single current IP address. Broadcast (`255.255.255.255`) bypasses that
check unconditionally (confirmed from lwIP source); multicast and
unicast do not. The `LWIP_HOOK_IP4_INPUT` auto-swap-on-arrival design
(now implemented, see section 4a below) closes this gap.

## 4a. `vlan_relay_ip4_input_hook()` -- RX auto-swap

**What it does:** implements `LWIP_HOOK_IP4_INPUT`, firing before
lwIP's own `ip4_input_accept()` check. Peeks at an incoming packet's
destination address; if it matches a registered identity that isn't
currently active, swaps to it (both MAC/IP *and* the mailbox -- see
below) before returning control, so the normal accept-check then
succeeds.

**The bug this design almost had, and the invariant that fixes it:**
every other caller that changes identity (`set_next_vlan()`,
`announce()`) always changes the VLAN-tag mailbox and the MAC/IP
together, atomically -- that pairing is what lets lwIP's autonomous
background traffic (ARP replies, DHCP retries) trust the mailbox as
"the current identity's VLAN tag" without needing to separately check
MAC/IP. An early version of this hook called `apply_identity()`
(changing MAC/IP) without also updating the mailbox -- meaning an
RX-triggered swap could leave the board in an inconsistent state: MAC/IP
correctly reflecting the new identity, but the mailbox still holding a
stale VLAN ID from whatever was last explicitly set. Any autonomous
reply lwIP sent immediately after (e.g. an ARP reply to whoever just
triggered the swap) would then go out VLAN-tagged for the wrong
network while carrying the right network's MAC/IP -- an internally
inconsistent, broken frame. Fixed by having the hook update
`next_vlan_mailbox` in the same place it calls `apply_identity()`,
restoring the same atomic-pairing invariant every other caller
maintains. Found via design review before being observed as a live
bug -- worth remembering that "this hasn't caused a problem yet" and
"this can't cause a problem" are different claims.

## 4. Transmit: `vlan_relay_set()` + `apply_identity()`

**What they do:** `vlan_relay_set()` (the `LWIP_HOOK_VLAN_SET` hook)
reads the mailbox and returns the VLAN ID to tag with, if it's a
registered identity. `apply_identity()` is a separate, small helper
that copies an identity's MAC into `netif_default->hwaddr` and calls
`netif_set_addr()` with its IP/mask/gw -- called from both
`set_next_vlan()` and `announce()`.

**Why split into two functions rather than one:** `vlan_relay_set()`
is *only* callable from within lwIP's own call stack (it's the hook
signature lwIP expects). `apply_identity()` needed to be callable from
multiple places (`set_next_vlan()`, `announce()`, and potentially
future callers) without duplicating the MAC/IP-swap logic each time.

## 5. `vlanrelay.announce()` -- gratuitous ARP

**What it does:** applies an identity, then calls lwIP's
`etharp_gratuitous()` to broadcast an unsolicited "here's my MAC for
this IP" announcement.

**Why it's needed at all:** lwIP's own DHCP/ARP machinery normally
handles this implicitly as a side effect of getting a lease -- but
since this board's identity can be silently swapped out from under a
"stale" registration (e.g., after a long idle period), an explicit
re-announcement is the mechanism that keeps the switch/gateway's own
tables from expiring their entry for an identity that's momentarily
not the active one on the wire.

## 6. ARP keepalive (`arp_keepalive.py`)

**What it does:** a round-robin, non-blocking scheduler that calls
`announce()` for each registered identity roughly every 60 seconds
(see `REANNOUNCE_INTERVAL_MS`).

**Why this works despite only one identity ever being hardware-live at
once:** VLANs are separate L3 broadcast domains with independent ARP
tables, and 802.1Q switches key MAC-forwarding tables by `(VLAN, MAC)`
together, not MAC alone (see `n-identity-generalization.md`'s Stage 1
section). Two identities on two different VLANs never compete for the
same table slot, regardless of both transiting the same physical port
at different instants -- the only thing that needs upkeep is each
entry's own expiry timer, which periodic re-announcement resets.

**Why 60 seconds specifically:** comfortably inside typical
ARP-cache/MAC-table timeout windows (commonly a few minutes on
consumer/prosumer gear) with real margin, without spamming the network
unnecessarily.

## 7. The `PROTOCOLS` allow-list (`combined_relay.py`)

**What it is:** an explicit, centralized table -- currently exactly
two entries (Jellyfin, SSDP) -- defining port, destination, multicast
group (if any), and query/reply payload-matching functions for
everything this relay is willing to forward.

**Why centralized rather than per-protocol handler functions:** the
original design had two separate, hand-duplicated
`handle_jellyfin()`/`handle_ssdp()` functions -- functionally correct,
but nothing about that structure made "only these two things are ever
relayed" an easy claim to verify by inspection. One generic
`handle_protocol()` engine driven by this table means the allow-list
*is* the code, not an emergent property of how two separate functions
happen to be written. Anything not matching an entry's `is_query`/
`is_reply` function is unconditionally dropped -- no fallback path.

## 8. DHCP bootstrap (`_resolve_identity_dhcp()`)

**What it does, per identity:** register a placeholder (0.0.0.0)
address -> bounce the interface (`lan.active(False)` then `True`) ->
apply the identity (MAC + placeholder IP + VLAN tag) -> negotiate real
DHCP -> re-register the same `vlan_id` with the now-known real address.

**Why the placeholder-then-real-registration two-step:** tagging a
packet and swapping the MAC both require the identity to already be
*registered* (gated by `find_identity()`), but DHCP is how the real IP
is obtained in the first place -- a chicken-and-egg problem solved by
registering a throwaway placeholder just to make the identity taggable,
then overwriting it with the real result once DHCP completes.
`register_identity()` updating an existing table entry in place
(rather than erroring on a duplicate `vlan_id`) is what makes this
work with no additional C code.

**Why the interface bounce, specifically, and why *before* the
identity switch:** confirmed via direct testing that a second
sequential DHCP negotiation on the same netif silently returns
`0.0.0.0` (not a lease, not a timeout error) unless the interface is
fully deactivated and reactivated first -- lwIP's DHCP client appears
to retain state across negotiations that a plain MAC/IP swap doesn't
clear. The bounce must precede `set_next_vlan()`, not follow it,
because `lan.active(True)` re-reads the board's hardware-default MAC
into `hwaddr` -- doing the bounce after applying the synthetic
identity would silently undo it.

## 9. The watchdog (`machine.WDT`, armed in `boot.py`)

**What it does:** a hardware timer that force-resets the MCU if not
"fed" within 8 seconds -- self-healing against a genuine hang or an
exception that somehow escapes every other layer's exception handling.

**Why it must be fed during the DHCP bootstrap, not just the main
loop:** discovered directly -- arming the watchdog before a
multi-second, multi-identity DHCP bootstrap (with no feeding until the
main loop starts) caused a real crash-loop, presenting externally as
what looked exactly like random USB instability (a repeating
disconnect/reconnect pattern in `dmesg`). Fixed by threading
`wdt.feed()` calls through the bootstrap phase itself -- once before
each blocking DHCP call (giving it a fresh full timeout budget) and
once after each identity fully resolves.

**Why it can't be stopped once started (a hardware property, not a
design choice):** STM32's underlying IWDG peripheral has no disable
mechanism short of a reset. This is treated as a feature for
unattended deployment (nothing can accidentally turn off the safety
net) but means the watchdog-enabled `boot.py` should never be the
active path during interactive debugging -- see the file's own
docstring for the corresponding workflow split
(`boot.py` for real deployment, direct `combined_relay.run(wdt=None)`
calls for development).

## 10. `config.h`

**What it is:** the single location for every tunable constant --
`VLAN_RELAY_MAX_IDENTITIES`, the mailbox sentinel, MAC/IPv4 byte
lengths, the debug-print toggle.

**Why centralized rather than inline:** keeps `vlan_relay.c`'s actual
logic free of bare magic numbers, and means every tunable value's
*reasoning* (documented as a comment on its `#define`) lives in one
place rather than requiring an archaeology dig through the
implementation to find where a given constant came from.
