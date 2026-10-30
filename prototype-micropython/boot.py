"""
Auto-start the combined discovery relay on every boot/reset.

MicroPython runs boot.py automatically before dropping to the REPL.
This brings the interface up and starts the relay loop unattended, so
it self-recovers from a power cycle or physical reset without a human
needing to reconnect a REPL session and type commands manually.

WATCHDOG TIMEOUT (15000ms), re-armed 2026-08-22: previously deferred
(see PROJECT-SUSPENDED.md) pending real timing data for the `heavy`
DHCP renewal path (combined_relay.py's
Orchestrator._run_dhcp_renew_job), rather than reusing the prior,
unvalidated `machine.WDT(timeout=8000)` guess from git history.

That data turned out to be unnecessary: `lan.ifconfig("dhcp")` (the
call the `heavy` path uses) is hard-bounded by MicroPython's own C glue
at exactly 10000ms, confirmed by reading
extmod/network_lwip.c's `mod_network_nic_ifconfig()` -- it polls
`dhcp_supplied_address()` every 100ms and unconditionally raises
OSError past 10000ms, regardless of DHCP lease duration. The OLD 8000ms
guess was actually UNSAFE: it was shorter than this hard 10s ceiling,
so it could have reset the board mid-renewal before the DHCP call ever
got the chance to time out into the `except OSError` fallback that
combined_relay.py already handles.

15000ms gives headroom above that confirmed 10s ceiling for the
surrounding interface bounce (`lan.active(False)`/`lan.active(True)`)
in the heavy path, without needing to trust an unvalidated guess. The
main loop feeds the watchdog once per `select()` iteration
(combined_relay.py, right after select() returns) -- the heavy job's
whole blocking call must fit inside that single feed-to-feed window,
which this timeout is sized for.

UPDATE (DHCP address-conflict detection): with ACD enabled in the
firmware, a DHCP bind takes 6-9 s of probing on top of the exchange,
and a conflicting offer adds a 10 s back-off, so the 10 s ceiling above
no longer fits. combined_relay.py now binds via _dhcp_bind(), which
waits up to 30 s with its own deadline AND feeds the watchdog while it
waits -- the 15000ms timeout therefore only has to cover the gap
between feeds (100 ms polls), not the whole bind.
"""

import network
import time
import machine

lan = network.LAN()
lan.active(True)

# Give the PHY a moment to establish link before anything tries to use
# the interface -- not strictly required (send attempts before link-up
# would just queue/retry), but avoids noisy early failures in the log.
time.sleep(2)

wdt = machine.WDT(timeout=15000)

print("boot.py: interface active, watchdog armed (15000ms), starting combined_relay")

import combined_relay
combined_relay.run(lan=lan, wdt=wdt)

# combined_relay.run() is an infinite loop and should never return
# under normal operation. If it ever does, print clearly rather than
# silently drop to a REPL that nobody's watching.
print("boot.py: combined_relay.run() returned unexpectedly -- relay stopped")
