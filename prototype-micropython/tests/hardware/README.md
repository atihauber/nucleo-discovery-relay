# Hardware tests

Tests that need the real board and network. The host-side logic tests are in
`../test_relay.py` and need no hardware (`python3 ../test_relay.py`).

The relay's job is to carry Kids_Media searches to the Trusted network and the
replies back. Without a Kids_Media device you can still exercise all of it from
a PC on the Trusted network by running the relay in a **test mode that routes
Trusted to Trusted** and sending real Jellyfin and SSDP searches from the PC;
replies from the relay's own address are the forwarded ones.

1. Reset the board so it boots normally and wait for `relay: running` on the
   serial port (about 15 s).
2. Put it into test mode (this interrupts the relay; run it in the background,
   it ends by itself after the timeout):
   ```bash
   ~/.venvs/nucleo/bin/python board_run.py loopback_routes.py 600 > board.log &
   ```
3. From the PC (`MY_IP` from `ip -4 -br addr`):
   ```bash
   python3 pc_checks.py MY_IP once          # expect: Jellyfin 1 reply, rootdevice 1 entry, ssdp:all 6 entries, each within a few ms once the cache is warm
   python3 pc_checks.py MY_IP burst 5       # expect: 5 complete (with the cache even more: the NAS is not asked)
   python3 pc_checks.py MY_IP listen 60     # the relay's NOTIFY announcements (restart the relay to provoke them)
   python3 pc_checks.py MY_IP soak 11 240   # a search every 4 min for 40 min: multicast must keep arriving
   ```
4. `board.log` shows each relayed query and how many replies were forwarded.
5. Reset the board to leave test mode.

`soak` is the check that the multicast group membership (IGMP) is kept alive
on the VLAN: if the gateway or switch does snooping and the relay stops
answering its queries, the searches start returning nothing after some minutes.

Gotchas: nothing else may hold the serial port (a `screen` or a logger blocks
`board_run.py`); and never run `pkill -f` with a pattern that also appears in
your own command line.
