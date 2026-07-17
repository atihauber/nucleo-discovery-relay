# Phase 1 — Baseline Validation

Confirms stock, unmodified MicroPython works end-to-end on this board
before any VLAN-hook patching begins.

**Date:** 2026-07-15
**Firmware:** MicroPython v1.28.0 (2026-04-06), official NUCLEO_F429ZI build
**Flash method:** `st-flash` via ST-Link (stlink-tools), not DFU/drag-and-drop

## Confirmed working

- [x] `st-flash erase` + `st-flash --format ihex write` — clean flash, verified
- [x] `mpremote connect /dev/ttyACM0` — REPL access
      (note: board needed a physical hard reset after first flash before
      the REPL responded to input — soft reset via Ctrl-D was not
      sufficient, needed the board's own RESET button)
- [x] `network.LAN` class present in stock build — no custom firmware
      needed just for basic Ethernet
- [x] `lan.active(True)` — PHY link up (after confirming an Ethernet
      cable was actually connected — first attempt without a cable
      raised `OSError: [Errno 110] ETIMEDOUT`)
- [x] `lan.ifconfig('dhcp')` — real DHCP lease obtained from the network
      (tested on a normal, non-trunked access port)
- [x] `socket.socket(...).sendto(...)` — UDP send succeeds at the socket
      layer

## Not yet tested

- [ ] Receiving UDP (only send confirmed so far)
- [ ] Whether stock lwIP (no `ETHARP_SUPPORT_VLAN`) drops tagged frames
      silently or errors visibly — next milestone to test, before
      writing any hook code

## Trunk port negative-control test (2026-07-15)

Switch port configured as 802.1Q trunk: Trusted(9) + Kids(237) tagged,
native/untagged network pointed at a dedicated dead-end VLAN (`_unused`,
VLAN 999, no gateway, no DHCP — pure L2, unreachable from anywhere).

Result on **stock, unpatched** MicroPython:
```
>>> lan.ifconfig('dhcp')
OSError: timeout waiting for DHCP to get IP address
```

This is the expected/correct result — confirms:
- Switch-side trunk config is correct (no untagged leak into Trusted or
  Kids; the board genuinely lands on the dead-end native VLAN when
  sending untagged frames, and gets nothing, as designed).
- Stock lwIP cannot parse 802.1Q tags at all (no `ETHARP_SUPPORT_VLAN`),
  so it has no path to a real VLAN through this trunk port as-is.

**Open question, not yet answered:** does this failure mean tagged
frames are being silently dropped *after* reaching the MCU (i.e. lwIP
receives them but can't parse the tag and discards), or dropped earlier
at the HAL/DMA receive stage before ever reaching lwIP's
`ethernet_input()`? This distinction matters for the hook patch — if
frames never even reach lwIP, the hook alone won't be sufficient and
the HAL Ethernet driver itself may need attention too. Next step: get
lower-level visibility (e.g. raw driver/DMA-level frame counters, or a
promiscuous capture on the switch side to confirm frames are actually
being transmitted onto this port at all) before writing the
`LWIP_HOOK_VLAN_CHECK` patch.

## Known quirks encountered

- `NUCLEO_F429ZI-latest.bin` / `.dfu` aliases do not exist on
  micropython.org — must reference the exact dated filename from the
  download page for each release.
- ST-Link raw USB access (`st-info --probe`) requires udev rules from
  `stlink-tools`, separate from the `dialout` group needed for
  `/dev/ttyACM0`. A `udevadm control --reload-rules && udevadm trigger`
  plus a physical USB replug was needed after installing the package.
