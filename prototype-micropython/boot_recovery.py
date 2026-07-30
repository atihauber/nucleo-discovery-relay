"""
TEMPORARY recovery boot.py -- NO watchdog armed.

Use this to break out of a watchdog crash-loop (e.g. the DHCP
bootstrap taking longer than the watchdog timeout before the main
loop's own feeding starts) so you can safely copy corrected files over
without the board resetting mid-transfer.

Once combined_relay.py is confirmed fixed and working, copy the REAL
boot.py (with the watchdog re-armed) back over this file before
leaving the board unattended again -- this recovery version provides
NO self-healing protection at all.
"""

import network
import time

lan = network.LAN()
lan.active(True)
time.sleep(2)

print("boot.py (RECOVERY, no watchdog): interface active, starting combined_relay")

import combined_relay
combined_relay.run(lan=lan, wdt=None)

print("boot.py: combined_relay.run() returned unexpectedly -- relay stopped")
