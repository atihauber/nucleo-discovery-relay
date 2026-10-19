# Building the VLAN-patched firmware

**Version control note:** as of 2026-10-14 the patched MicroPython lives
in a fork on GitHub (`https://github.com/atihauber/micropython`,
branch `relay/v1.28.0`, branched off the upstream tag `v1.28.0`),
pinned by this repo as the git submodule `firmware/micropython`. A
recursive clone of this repo is sufficient to build; there is no
separate clone and no patch step. The earlier approaches (a hand-applied
patch, and the never-run full-tree vendoring) are retired -- the change
itself is described in `firmware-patch/lwipopts-patch.md`.

## Prerequisites

- `arm-none-eabi-gcc` toolchain (`gcc-arm-none-eabi` apt package)
- `stlink-tools` (for flashing)
- The submodule checked out:
  ```bash
  git clone --recurse-submodules https://github.com/atihauber/nucleo-discovery-relay.git
  # or, in an existing clone:
  git submodule update --init firmware/micropython
  ```
  Do not add `--recursive` to the submodule update: that would fetch all
  of MicroPython's nested submodules. The build step below fetches only
  the ones the STM32 port needs.

## The user C module

`vlan_relay.c` / `vlan_relay.h` / `micropython.mk` in `firmware-patch/`
form a MicroPython "user C module". `USER_C_MODULES` must name a
directory that contains the module as a subdirectory, so a one-time
symlink provides that (the zbook needs it too):
```bash
mkdir -p ~/Git-projects/mp-user-modules
ln -s ~/Git-projects/nucleo-discovery-relay/prototype-micropython/firmware-patch \
  ~/Git-projects/mp-user-modules/vlan_relay
```

## Building

```bash
cd ~/Git-projects/nucleo-discovery-relay/firmware/micropython
make -C mpy-cross
make -C ports/stm32 BOARD=NUCLEO_F429ZI submodules
make -C ports/stm32 BOARD=NUCLEO_F429ZI USER_C_MODULES=$HOME/Git-projects/mp-user-modules
```

Note: unlike some third-party STM32 MicroPython porting guides found
during research, the *official* NUCLEO_F429ZI board definition already
includes working Ethernet support (confirmed in Phase 1 baseline --
`network.LAN` worked with zero extra flags on the stock build). The
`MICROPY_HW_ENABLE_ETH_RMII=1` flag mentioned in some third-party
guides was NOT needed for the official build and should not be needed
here either -- only add it if the custom build unexpectedly loses
Ethernet support that the stock build had.

## Expected friction points (not yet resolved, log outcomes here)

- **Header ordering**: RESOLVED -- built cleanly on first attempt, see
  PHASE1-VLAN-HOOK-MILESTONE.md. The forward-declaration approach in
  `vlan_relay.h` worked as hoped.
- **VLAN_ID() macro**: RESOLVED -- confirmed working via the successful
  DHCP-over-tagged-VLAN test in PHASE1-VLAN-HOOK-MILESTONE.md.
- **SRC_USERMOD_C vs SRC_USERMOD_LIB_C**: `vlan_relay.c` now contains
  `MP_REGISTER_MODULE`/`MP_QSTR_` usage (the `vlanrelay` Python module
  binding), which means it MUST be listed under `SRC_USERMOD_C` in
  `micropython.mk`, not `SRC_USERMOD_LIB_C` -- the latter skips qstr
  scanning and the module would silently fail to appear in Python even
  though the C code compiles fine. Already fixed in the current
  `micropython.mk`, documented here in case this file is ever
  refactored and the distinction gets lost again.

## Testing the vlanrelay Python module (after rebuilding)

Once rebuilt and reflashed with the updated `vlan_relay.c`
(mailbox + `vlanrelay.set_next_vlan`), verify from the REPL:

```python
import vlanrelay
vlanrelay.set_next_vlan(9)      # should succeed silently
vlanrelay.set_next_vlan(237)    # should succeed silently
vlanrelay.set_next_vlan(50)     # should raise ValueError (not whitelisted)
```

Then confirm the mailbox actually influences transmit behavior: use
`set_next_vlan(9)` immediately before a `sendto()` and check via the
switch mirror capture (same tcpdump setup as Phase 1 baseline) that
the resulting frame is tagged VLAN 9, not 237 -- this is the real
end-to-end proof that Python now controls per-packet VLAN tagging,
not just a hardcoded default.

## Flashing the custom build

Same as the baseline (see PHASE1-BASELINE.md), but from the build
output directory:
```bash
st-flash erase
st-flash --format ihex write build-NUCLEO_F429ZI/firmware.hex
```
(Adjust path/filename to match whatever the build actually produces --
check `build-NUCLEO_F429ZI/` after a successful `make`.)
