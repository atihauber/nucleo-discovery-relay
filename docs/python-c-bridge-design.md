# Python ↔ C Bridge Design

This document explains, from first principles, how Python code in this
project reaches down into C code, and how that C code influences lwIP's
internal VLAN tagging behavior. This is the first place in the project
where Python and C are combined, so it's worth being thorough.

## The problem this solves

Recall the two lwIP hooks from `vlan-hook-design.md`:

- `LWIP_HOOK_VLAN_CHECK` -- fires on **receive**, decides whether to
  accept a tagged frame.
- `LWIP_HOOK_VLAN_SET` -- fires on **transmit**, decides which VLAN ID
  to tag an outgoing frame with.

Both are plain C functions, called by lwIP deep inside its own
transmit/receive machinery -- code we never call directly ourselves.

The **receive** side is easy to reason about in Python: once a UDP
packet has been received via a normal `socket.recvfrom()`, Python
already gets the sender's IP address. Since Trusted (192.0.2.x) and
Kids (198.51.100.x) are different subnets, Python can tell which VLAN
a packet came from just by looking at the source IP -- no extra
plumbing needed.

The **transmit** side is the hard part. When Python calls
`sock.sendto(data, addr)`, that call eventually reaches
`LWIP_HOOK_VLAN_SET` deep inside lwIP's C code -- but by that point,
there is no direct channel for Python to say "tag *this* packet as
VLAN 9" vs "VLAN 237." The hook only receives low-level C data
(source/dest MAC, ethertype) that doesn't carry that intent.

## The solution: a tiny stateful "mailbox" between Python and C

**Update, Phase 1 dual-MAC redesign:** the mailbox described below is
now **sticky** (persists until explicitly changed), not consumed after
a single read as originally designed. See
`docs/dual-mac-redesign.md` for why: lwIP generates plenty of its own
autonomous background traffic (ARP resolution, ARP replies, DHCP
retries) that never goes through a Python `sendto()` call at all, so a
consume-after-read mailbox left that traffic permanently falling back
to "unset" (untagged). A sticky mailbox means "whichever identity
Python last selected" governs everything until changed again,
covering both explicit sends and autonomous background traffic alike.

The approach: before calling `sendto()`, Python calls a new,
Python-callable function that stashes "the VLAN ID for the next
outgoing packet" in a C global variable. `vlan_relay_set` (the
transmit hook) reads that same variable when lwIP calls it moments
later, during the `sendto()` call itself.

Think of it as a single-slot mailbox:

```
Python:  vlanrelay.set_next_vlan(237)   # writes to the mailbox
Python:  sock.sendto(packet, addr)      # this call, internally,
                                         #   eventually triggers lwIP's
                                         #   transmit path, which calls
                                         #   vlan_relay_set(), which
                                         #   reads the mailbox
```

## Why this is safe here (but would NOT be safe everywhere)

This pattern -- a global variable written by one piece of code and
read by another moments later -- is a classic source of race
conditions on most systems, *if* something else could run in between
the write and the read (e.g. another thread, or an interrupt handler
that also touches the same variable).

This board's MicroPython build runs with **`NO_SYS = 1`** (visible in
`lwipopts_common.h`), which means: **no real-time operating system, no
threads, cooperative single-tasking only.** When Python calls
`sock.sendto()`, that call runs synchronously, start to finish, on the
same call stack, with nothing else able to interleave and touch our
mailbox variable in between. The write (`set_next_vlan`) and the read
(inside `vlan_relay_set`, triggered by the very next line) are
guaranteed to happen in that exact order, with nothing in between.

**This assumption would break** if this project ever moved to a
different MicroPython build with real threading (`_thread` module) or
interrupt-driven networking -- worth a loud comment in the code itself
so this isn't silently violated later if the project's execution model
ever changes.

## The MicroPython C module mechanism

To let Python call a C function at all, MicroPython needs a small
amount of "glue" C code -- this is a standard, well-documented
MicroPython feature (a "user C module," similar in spirit to the
`USER_C_MODULES` mechanism already used for `vlan_relay.c`, but this
time the module is intentionally exposed to Python rather than being
internal-only).

Rough shape of what this involves (implementation to follow in
`vlan_relay.c`):

1. A plain C function, e.g. `static int next_vlan_id = -1;` (the
   mailbox itself) plus a setter function.
2. A wrapper function using MicroPython's C API
   (`mp_obj_t`, `MP_DEFINE_CONST_FUN_OBJ_1`, etc.) that converts a
   Python integer argument into a plain C `int` and writes it to the
   mailbox.
3. A module definition (`MP_DEFINE_CONST_DICT`,
   `MP_REGISTER_MODULE`, etc.) that makes this function importable
   from Python as `vlanrelay.set_next_vlan(vlan_id)`.
4. `vlan_relay_set` (the existing lwIP hook, already implemented)
   updated to read this mailbox instead of its current hardcoded
   `VLAN_ID_KIDS` stub value, and reset it to a sentinel ("no VLAN
   selected") after reading -- so a bug that forgets to call
   `set_next_vlan` before `sendto()` fails loudly (e.g. drops the
   packet) rather than silently reusing a stale value from a previous
   send.

## Call flow, end to end

```
1. Python relay logic receives a UDP broadcast via recvfrom()
   -> inspects source IP -> determines it came from Trusted (192.0.2.x)

2. Python decides: "this needs to go out on Kids (237) instead"

3. Python calls: vlanrelay.set_next_vlan(237)
   -> C: next_vlan_id = 237   (the mailbox is now set)

4. Python calls: sock.sendto(packet, ('255.255.255.255', 7359))
   -> this call descends into lwIP's C transmit path
   -> lwIP internally calls vlan_relay_set(netif, p, src, dst, eth_type)
   -> vlan_relay_set reads next_vlan_id (237), returns it
   -> vlan_relay_set resets next_vlan_id to -1 (sentinel, "unset")
   -> lwIP tags the outgoing frame with VLAN 237 and transmits it
```

## Why not simpler alternatives?

- **Peek at the packet's own IP header inside `vlan_relay_set`
  directly**, avoiding the need for a Python-callable function at all:
  rejected for now because it pushes protocol-specific logic (parsing
  IP headers, deciding "which VLAN should this destination reach")
  down into C, which we specifically want to avoid during Phase 1 --
  the whole point of the MicroPython prototype phase is fast iteration
  on relay *logic* in Python, not re-implementing IP parsing in C.
- **A proper queue/multiple in-flight values** instead of a single
  mailbox slot: unnecessary complexity given `NO_SYS=1`'s synchronous,
  single-tasking execution model -- there is never more than one
  in-flight "next send" at a time.
