# Nucleo Discovery Relay

A cross-VLAN discovery-protocol relay running on a STM32 NUCLEO-F429ZI,
built to let broadcast/multicast discovery protocols (Jellyfin discovery,
later SSDP) cross an otherwise-isolated VLAN boundary without opening
general routing between the two networks.

## Why this exists

Home network is segmented into VLANs (Trusted, Kids, IoT, etc.) with
inter-VLAN traffic denied by default. Discovery protocols like SSDP and
Jellyfin's UDP broadcast discovery rely on broadcast/multicast, which
routers don't forward across subnets by design — so devices on one VLAN
can't discover services (e.g. Jellyfin) running on another, even though
normal routed TCP traffic between them is otherwise permitted by ACL.

This device sits on a single RJ45 port configured as an 802.1Q trunk,
carrying both VLANs tagged. It inspects only the specific discovery
protocols it's scoped to handle, and re-transmits matching packets onto
the other VLAN — nothing else crosses. It is deliberately not a general
bridge or router.

## Scope

- **Jellyfin discovery** (UDP broadcast, port 7359) — implemented first
- **SSDP** (multicast 239.255.255.250:1900) — planned, second pass

## Structure

- `prototype-micropython/` — Phase 1: rapid prototyping on a patched
  MicroPython build, used to validate protocol behavior and VLAN-hook
  design before committing to a full C rewrite.
- `firmware/` — Phase 2: the production firmware, pure C on STM32 HAL /
  LwIP, no MicroPython runtime. This is the actual deliverable.
- `docs/` — protocol notes and design rationale.
- `hardware/` — physical setup, trunk port config, power notes.

## Status

Phase 1 (MicroPython prototype) — in progress.

## Related

Part of a larger home network project. See `docs/network-topology.puml`
for how this device fits into the broader VLAN layout.
