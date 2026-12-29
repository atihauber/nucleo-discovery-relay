"""
boot.py for the multi-netif relay: brings up the Ethernet interface and the
per-VLAN netifs and starts the relay unattended on every boot or reset.

Deploy it AS boot.py:
    board_deploy.py --reset boot_relay.py:boot.py relay.py

WATCHDOG: armed (15000 ms) only if the file /flash/wdt.on exists, e.g.
    board_deploy.py wdt.on          (an empty local file named wdt.on)
Without it the board never resets itself, which is what you want while
developing: an armed watchdog cannot be stopped, and it resets the board
mid-way through any REPL session or file copy. relay.run() feeds the
watchdog on every pass of its loop (every 0.5 s at most) and while it waits
for DHCP, so 15 s is generous.
"""

import os
import time
import network

lan = network.LAN()
# lan.active(True) waits at most 10 s for an Ethernet link and then raises
# ETIMEDOUT (ports/stm32/eth.c, PHY_INIT_TIMEOUT_MS). Uncaught, that left the
# board at a REPL with no relay until someone reset it (seen 2026-12-29, the
# cable out after moving the board): a switch that comes up after the board
# (power cut, switch update) would do the same. So keep trying; the driver
# undoes its own half-done start before it raises.
tries = 0
while True:
    try:
        lan.active(True)
        break
    except OSError as e:
        tries += 1
        print("boot.py: no Ethernet link (%r), attempt %d, retrying in 5 s" % (e, tries))
        time.sleep(5)
# Give the PHY a moment to establish the link before the netifs start DHCP.
time.sleep(2)

import vlanrelay

vlanrelay.init()  # silence the stock netif; one netif per VLAN replaces it

wdt = None
if "wdt.on" in os.listdir():
    import machine
    wdt = machine.WDT(timeout=15000)
    print("boot.py: interface active, watchdog armed (15000ms), starting relay")
else:
    print("boot.py: interface active (no watchdog), starting relay")

import relay

relay.run(wdt=wdt)

# relay.run() never returns. If it somehow does, say so rather than silently
# dropping to a REPL nobody is watching.
print("boot.py: relay.run() returned unexpectedly -- relay stopped")
