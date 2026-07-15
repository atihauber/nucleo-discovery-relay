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
- [ ] Behavior on an 802.1Q trunk port (tested so far only on a normal
      single-VLAN access port)
- [ ] Whether stock lwIP (no `ETHARP_SUPPORT_VLAN`) drops tagged frames
      silently or errors visibly — next milestone to test, before
      writing any hook code

## Known quirks encountered

- `NUCLEO_F429ZI-latest.bin` / `.dfu` aliases do not exist on
  micropython.org — must reference the exact dated filename from the
  download page for each release.
- ST-Link raw USB access (`st-info --probe`) requires udev rules from
  `stlink-tools`, separate from the `dialout` group needed for
  `/dev/ttyACM0`. A `udevadm control --reload-rules && udevadm trigger`
  plus a physical USB replug was needed after installing the package.
