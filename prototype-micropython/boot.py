"""
Auto-start the combined discovery relay on every boot/reset.
NO WATCHDOG -- deliberately deferred, see PROJECT-SUSPENDED.md.

MicroPython runs boot.py automatically before dropping to the REPL.
This brings the interface up and starts the relay loop unattended, so
it self-recovers from a power cycle or physical reset without a human
needing to reconnect a REPL session and type commands manually.

WHY NO WATCHDOG (see PROJECT-SUSPENDED.md for the full reasoning): a
watchdog that silently resets the board hides the evidence needed to
debug real issues -- exactly the problem that made the original
bootstrap-starves-the-watchdog crash-loop bug so confusing to diagnose
earlier in this project. The `heavy` DHCP renewal path
(combined_relay.py's Orchestrator._run_dhcp_renew_job) can legitimately
block for longer than was safe to guess a watchdog timeout for without
real deployment data. Re-add the watchdog deliberately, with a timeout
chosen from ACTUAL observed DHCP renewal timing during this deployment
period, not from worst-case theoretical numbers -- see
docs/orchestrator-design.md's DHCP timing discussion for context.

For a watchdog-enabled version, see the project's git history (the
prior `boot.py` that armed `machine.WDT(timeout=8000)`) -- do not just
restore it as-is without first working out the `heavy`-path timing
question properly.
"""

import network
import time

lan = network.LAN()
lan.active(True)

# Give the PHY a moment to establish link before anything tries to use
# the interface -- not strictly required (send attempts before link-up
# would just queue/retry), but avoids noisy early failures in the log.
time.sleep(2)

print("boot.py: interface active (no watchdog), starting combined_relay")

import combined_relay
combined_relay.run(lan=lan, wdt=None)

# combined_relay.run() is an infinite loop and should never return
# under normal operation. If it ever does, print clearly rather than
# silently drop to a REPL that nobody's watching.
print("boot.py: combined_relay.run() returned unexpectedly -- relay stopped")
