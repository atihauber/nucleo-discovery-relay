# Building the VLAN-patched firmware

## Prerequisites

Already confirmed working in Phase 1 baseline:
- `arm-none-eabi-gcc` toolchain (`gcc-arm-none-eabi` apt package)
- `stlink-tools` (for flashing)
- MicroPython source cloned separately, sibling to this repo:
  ```bash
  cd ~/Git-projects
  git clone https://github.com/micropython/micropython.git
  cd micropython
  git checkout v1.28.0
  git submodule update --init lib/lwip lib/stm32lib
  cd mpy-cross && make && cd ..
  ```

## Applying this patch

1. **lwipopts.h** -- apply the changes in `lwipopts-patch.md` to
   `micropython/ports/stm32/lwip_inc/lwipopts.h`.

2. **vlan_relay.c / vlan_relay.h / micropython.mk** -- these three files
   in this directory (`firmware-patch/`) together form a MicroPython
   "user C module". Copy this whole `firmware-patch/` directory
   somewhere the build can reference via `USER_C_MODULES`, e.g.:
   ```bash
   mkdir -p ~/Git-projects/mp-user-modules/vlan_relay
   cp firmware-patch/vlan_relay.c firmware-patch/vlan_relay.h firmware-patch/micropython.mk \
     ~/Git-projects/mp-user-modules/vlan_relay/
   ```

## Building

```bash
cd ~/Git-projects/micropython/ports/stm32
make BOARD=NUCLEO_F429ZI USER_C_MODULES=~/Git-projects/mp-user-modules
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

- **Header ordering**: `vlan_relay.h` forward-declares lwIP structs
  rather than including full headers, specifically to avoid a
  circular-include problem with `lwipopts.h` being processed early in
  lwIP's bootstrap. This is a reasonable, commonly-used pattern but
  **has not been build-tested yet** -- the first build attempt may
  surface include-order errors that need iterating on. Log the actual
  compiler output here once attempted, don't assume this is correct
  until a clean build is achieved.
- **VLAN_ID() macro**: `vlan_relay.c` uses `VLAN_ID(vlan)` to extract
  the VLAN ID from the `eth_vlan_hdr` struct -- confirm this macro
  exists and behaves as expected (it's used in lwIP's own
  `ethernet.c`, so it should be available, but hasn't been directly
  confirmed against this exact lwIP version yet).

## Flashing the custom build

Same as the baseline (see PHASE1-BASELINE.md), but from the build
output directory:
```bash
st-flash erase
st-flash --format ihex write build-NUCLEO_F429ZI/firmware.hex
```
(Adjust path/filename to match whatever the build actually produces --
check `build-NUCLEO_F429ZI/` after a successful `make`.)
