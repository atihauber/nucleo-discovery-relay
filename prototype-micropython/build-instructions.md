# Building and deploying the relay firmware

How to build the multi-netif firmware, flash it, and put the Python files on
the board. Design: `../docs/multi-netif-architecture.md`.

## Where the code lives

- **MicroPython fork:** `https://github.com/atihauber/micropython`, branch
  `relay/v1.28.0` (off the upstream tag `v1.28.0`), pinned by this repo as the
  git submodule `firmware/micropython`. The fork's changes are small and listed
  in the architecture doc ("What was built").
- **User C module:** `../firmware/user-modules/vlan_relay/` (the Python module
  `vlanrelay`). It lives in this repo, so no symlink or out-of-tree copy is
  needed any more.
- **Python:** `relay.py` (the relay), `reply_cache.py` (the reply cache),
  `heartbeat.py` (the MQTT heartbeat), `boot_relay.py` (deployed as `boot.py`), `board_deploy.py` and `deploy.sh` (the
  deploy tools), `tests/` (host-side tests and a hardware kit).
- **Old single-netif code** (`combined_relay.py`, `arp_keepalive.py`, the old
  `boot.py`, ...) needs the old firmware and is kept only for rollback, see
  `legacy-single-netif/README.md`.

## Prerequisites

- `arm-none-eabi-gcc` (`gcc-arm-none-eabi` apt package)
- `stlink-tools` (`st-flash`, `st-info`)
- A Python venv with `mpremote` and `pyserial` (the repo's examples use
  `~/.venvs/nucleo`)
- `mpy-cross` from the fork (`make -C firmware/micropython/mpy-cross`), used by
  `deploy.sh` to precompile the relay
- A recursive-enough clone: `git clone --recurse-submodules <repo>` (or
  `git submodule update --init firmware/micropython` in an existing clone).
  Do not add `--recursive` to the submodule update: that would fetch all of
  MicroPython's nested submodules. The build step below fetches only the ones
  the STM32 port needs.

## Build

```bash
cd firmware/micropython
make -C mpy-cross
make -C ports/stm32 BOARD=NUCLEO_F429ZI submodules
make -C ports/stm32 BOARD=NUCLEO_F429ZI \
    USER_C_MODULES=$PWD/../user-modules -j8
```

`USER_C_MODULES` must name a directory whose subdirectories each contain a
`micropython.mk`, which is why the module sits in `user-modules/vlan_relay/`.
The result is `ports/stm32/build-NUCLEO_F429ZI/firmware.hex`. A clean build has
no warnings.

## Flash

```bash
cd firmware/micropython/ports/stm32
st-flash --connect-under-reset --format ihex write build-NUCLEO_F429ZI/firmware.hex
st-flash --connect-under-reset reset
st-flash --connect-under-reset reset     # a second one: the first often does not take
```

Gotchas, all learned the hard way:

- **Flashing erases the board's Python filesystem.** The erase covers the whole
  address range of the hex file, which includes the filesystem sectors. After
  every flash the board boots to a bare REPL with default `boot.py`/`main.py`;
  redeploy the Python files (next section).
- **Use `--connect-under-reset`.** Once the firmware runs, a plain `st-flash`
  can fail with "Failed to enter SWD mode".
- **Keep a rollback image** before flashing: `st-flash read backup.bin
  0x08000000 0x200000` (about 30 s, halts the board briefly; it includes the
  filesystem, so a later `st-flash write backup.bin 0x08000000` restores
  everything).

## Resets: after flashing, clear the debug state

A debugger session (`st-flash`, `st-util`) leaves the chip set to halt at reset
and wait for a debugger, and only a power cycle undoes that. A hard reset
(`st-flash --connect-under-reset reset`, the black RESET button) still works,
but a **software reset (`machine.reset()`, `board_deploy.py --reset`, the
watchdog, a crash) then leaves the board dead**, with no output at all. It looks
like a firmware hang and is not: tested on 2026-10-15 with the old and the new
firmware alike, with and without the Ethernet started; once the debug state was
cleared, `machine.reset()` and a 2 s watchdog both brought the relay back in
about 15 s.

So after you have finished flashing or reading the board, run once:

```bash
cd prototype-micropython
./clear_debug.py          # starts st-util hot-plug, clears DEMCR/DHCSR, detaches; the core keeps running
```

or power-cycle the board (unplug and replug the USB cable). If the board does not
come back after a `--reset`, this is why.

## Deploy the Python files

First write a site file for your network: copy `site.example.json` somewhere outside the repo and fill in your own values. It describes one network:

- `vlans`: each VLAN the relay joins, with a locally administered MAC of its own (one per VLAN; the switch rejects one MAC on two VLANs);
- `routes`: which client VLAN may discover which server VLANs;
- `ssdp_allow`: the `[host, port]` of the device description URLs a client may see (empty: anything);
- `log_vlans`: the VLANs allowed to read the RAM log, and `log_broadcast` for `relay_log.py` to find the relay;
- `mqtt`: the broker for the heartbeat, and the name of the `pass` entry holding its password (the password itself is never in the file).

`site.json` and `mqtt.json` are in `.gitignore`. Then:

```bash
cd prototype-micropython
./deploy.sh --site ~/my-network/site.json      # or: export RELAY_SITE=~/my-network/site.json
```

`deploy.sh` checks the site file with `site_check.py` first and stops on any mistake (a VLAN missing from `vlans`, a MAC used twice, a hostname without `%d`, ...). There is no default site file on purpose: the example values in the code would make the board run on addresses that don't exist. Then it compiles `relay.py`, `reply_cache.py`, `heartbeat.py` and `ramlog.py` to `.mpy` with the fork's own `mpy-cross` (build it once: `make -C firmware/micropython/mpy-cross`), writes them, `boot.py` and `site.json` with `board_deploy.py`, checks each file's SHA-256 by reading it back, and resets the board so the relay starts. It takes about 25 s. `--no-reset` only deploys.

On the board, `relay.py` loads `/flash/site.json` at start and writes what it loaded into its log (`site: site.json loaded, VLANs ...`). Without the file, or with one it can't use, it keeps the built-in examples and says so in the log (`... running with the built-in EXAMPLE settings`), rather than stopping.

**MQTT heartbeat settings.** `deploy.sh` also writes `/flash/mqtt.json`: broker and user from the site file's `mqtt` section, password from the `pass` entry it names, so the password is never in this repo or in the site file. Without that entry the heartbeat stays as it is on the board. `NO_MQTT=1 ./deploy.sh --site ...` leaves the settings on the board alone. To test against another broker, use a second site file.

Why `.mpy` and not the source: compiling the 30 KB `relay.py` on the board
fragments its small heap. With the source on the board a 2 KB receive buffer
could not be allocated although 51 KB were free ("memory allocation failed,
allocating 2049 bytes", every few seconds). The precompiled modules have no
compile garbage, leave the heap in one piece, and are a quarter of the size to
write to the slow flash. For quick experiments you can still deploy plain
sources: `board_deploy.py --reset boot_relay.py:boot.py relay.py reply_cache.py`
(after `rm:relay.mpy rm:reply_cache.mpy`; the board prefers a `.py` over a
`.mpy`).

Why not `mpremote cp`: writing the internal flash filesystem is slow (about 33 s
for a 30 KB file), mpremote gives up after 10 s, and the aborted writes leave
orphaned FAT clusters that fill the 95 KiB filesystem to 0 KiB free.
`board_deploy.py` stages each file in RAM over the serial line, writes it to
flash in one call with a long timeout, and verifies it. (`sync_large_file.sh` is
obsolete for the same reason.)

**Watchdog:** off by default, so a REPL session or file copy never gets reset
under you. Arm it for unattended operation by deploying an empty file named
`wdt.on`: `board_deploy.py wdt.on`, then reset. An armed watchdog cannot be
stopped; to work on the board again, flash or deploy with the file removed
(`mpremote ... rm :wdt.on` needs a REPL, which the watchdog resets away after
15 s, so reflash instead).

## Getting a prompt while the relay runs

`boot.py` re-runs on every normal `mpremote` connection (it soft-resets), and
then the relay blocks the port. Attach without a soft reset instead:
`mpremote connect /dev/ttyACM0 resume ...`, or use `board_deploy.py`, which does
the same. The first Ctrl-C interrupts the relay and leaves you at the REPL. To
run the relay again from the REPL (netifs already exist):

```python
import relay
relay.run()
```

To test routing on a single network (what the hardware tests did), pass routes:
`relay.run(routes={237: [9], 9: [9]})`. Never leave that on in production.

## Checking it works

- Boot log (serial, `/dev/ttyACM0` at 115200): both VLANs print `bound` within
  about 10 s (ACD adds about 6 s per lease, but the two run in parallel), then
  `relay: running`. Every 60 s a `status:` line shows both VLANs' leases and
  frame counters, the relay's counts, the firmware's drop counters and the free
  heap.
- Both addresses answer ping at the same time (the old single-identity firmware
  could only answer for one).
- From a PC on the Trusted network, `tests/` has no hardware test, but the
  scripts used on 2026-10-15 are described in the architecture doc ("Hardware
  results"): a Jellyfin broadcast and an SSDP `M-SEARCH` sent from the PC with
  the relay temporarily routed Trusted to Trusted.
- Host-side tests: `python3 tests/test_relay.py` and `python3 tests/test_cache.py`
  (no board needed).

## Memory and queue limits worth knowing

All three are set in the fork's `ports/stm32/lwip_inc/lwipopts.h`:

- `MEMP_NUM_UDP_PCB`: lwIP's static pool of UDP sockets. The stock value (4,
  plus 1 for mDNS) made socket creation fail with `ENOMEM`; it is 21 now.
- `LWIP_INCOMING_PACKET_QUEUE_LEN`: datagrams a UDP socket holds before Python
  reads them. The stock value of 4 silently dropped the fifth packet of the
  NAS's reply burst (the media server's reply); it is 16 now.
- `PBUF_POOL_SIZE` (32) and `RX_BUF_NUM` (stock 5, in `eth.c`): receive buffers.
  Searches from more than 5 clients at the same instant overflow the Ethernet
  DMA ring and lose replies; raising `RX_BUF_NUM` costs 1.5 KB of RAM each.
- `ARP_QUEUEING`: on, so a burst of replies to a client whose MAC is still
  being resolved is not reduced to its last packet.
- `LWIP_DHCP_DOES_ACD_CHECK`: DHCP address conflict detection, on.

## Header ordering note

`vlan_relay.h` forward-declares the lwIP types instead of including their
headers, because lwIP pulls it in from `lwipopts.h` very early. Keep it that
way if you add hooks. `micropython.mk` must list `vlan_relay.c` under
`SRC_USERMOD_C`, not `SRC_USERMOD_LIB_C`: only the former is scanned for the
`MP_QSTR_` names, and the module would otherwise compile but never appear in
Python.
