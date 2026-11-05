# Legacy single-netif relay (superseded 2026-10-15)

The relay as it ran until the multi-netif rewrite: one lwIP netif whose MAC and
IP were swapped per VLAN by an orchestrator (`combined_relay.py`), kept warm by
`arp_keepalive.py`, started by `boot.py` (with the watchdog) or
`boot_recovery.py` (without). Design history: `../../docs/orchestrator-design.md`.
Why it was replaced: `../../docs/multi-netif-architecture.md`.

**These files only run on the old firmware.** The `vlanrelay` Python API they
use (`register_identity`, `set_next_vlan`, `announce`) no longer exists in the
current module. They are kept so the old behaviour can be restored:

- Firmware: build the old module from relay repo commit `4354311` (the module
  is `prototype-micropython/firmware-patch/vlan_relay.c` there) against fork
  commit `247534e3c` (`relay/v1.28.0`, DHCP conflict detection on, none of the
  multi-netif hooks): `git checkout 4354311` and `git -C firmware/micropython
  checkout 247534e3c`, then the old build command with `USER_C_MODULES` pointing
  at a directory that contains that module as `vlan_relay/`. A saved image of
  that build is `relay-acd-singlenetif-2026-10-14.hex` (outside the repo).
- Files to deploy with it: `boot.py`, `combined_relay.py`, `arp_keepalive.py`
  (`python3 ../board_deploy.py --reset boot.py combined_relay.py arp_keepalive.py`).
- `sync_large_file.sh` and `chunked_copy.py` are obsolete transfer helpers
  (`../board_deploy.py` replaced them, see `../build-instructions.md`).

Known flaws of this design, all fixed by the rewrite: one DHCP lease for the
board (the second VLAN's negotiation wiped the first), one reply forwarded per
query, one query in flight at a time, replies not matched to queries.
