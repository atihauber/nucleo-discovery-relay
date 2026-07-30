"""
Auto-start the combined discovery relay on every boot/reset.

MicroPython runs boot.py automatically before dropping to the REPL.
This brings the interface up and starts the relay loop unattended --
required for the relay to self-recover from a power cycle or reset
without a human physically reconnecting a REPL session.

WATCHDOG NOTE: this enables machine.WDT, a hardware watchdog that
force-resets the MCU if not "fed" periodically. On STM32 this CANNOT
be stopped once started -- only a full reset clears it. This is
intentional for unattended operation (nothing can accidentally disable
the safety net), but means: never run this boot.py path while you
intend to sit at the REPL debugging interactively for a while, since
the board will force-reset out from under you if you stop feeding it.
For interactive testing, import and call combined_relay.run() directly
instead, without going through boot.py/the watchdog at all.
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

# Watchdog: 8 second timeout. combined_relay.py's select() call already
# has a 5 second timeout built in, so under normal operation (traffic
# or not) the loop passes through at least once every 5 seconds,
# comfortably feeding an 8 second watchdog with margin. If the MCU
# truly hangs (or an exception somehow escapes combined_relay's own
# broad catches), nothing feeds this and the board force-resets,
# self-recovering without a human needing to notice or intervene.
wdt = machine.WDT(timeout=8000)

print("boot.py: interface active, watchdog armed, starting combined_relay")

import combined_relay
combined_relay.run(lan=lan, wdt=wdt)

# combined_relay.run() is an infinite loop and should never return
# under normal operation. If it ever does (e.g. an exception escaped
# the loop's own broad catches, which shouldn't happen given how
# run() is written, but just in case), print clearly rather than
# silently drop to a REPL that nobody's watching during an unattended
# week-long run. Note: once run() actually returns, nothing is feeding
# the watchdog anymore either, so the board will force-reset shortly
# after this point regardless -- which is the correct behavior here.
print("boot.py: combined_relay.run() returned unexpectedly -- relay stopped")

