#!/usr/bin/env python3
"""
Clears the Cortex-M debug state left behind by st-flash / st-util, so that the
board restarts normally after a SOFTWARE reset again.

Why: while a debugger is attached (and for as long as the chip is not power
cycled afterwards) the core can be set to halt at reset and wait for a
debugger. Every `st-flash` or `st-util` session leaves it so. A hard reset
(`st-flash --connect-under-reset reset`, the black RESET button, a power cycle)
still works, but a software reset (`machine.reset()`, the watchdog, a crash)
then leaves the board dead with no output. Without a debugger ever attached the
board recovers from all of them: tested 2026-10-15, `machine.reset()` and a
2 s watchdog both brought the relay back in about 15 s once this had been run.

Run it after you have finished flashing or reading the board:
    ./clear_debug.py
It starts `st-util` in hot-plug mode (no reset), writes DEMCR and DHCSR through
the GDB remote protocol, and detaches; the core keeps running.
"""
import re
import socket
import subprocess
import sys
import time

DEMCR = 0xE000EDFC   # debug exception and monitor control
DHCSR = 0xE000EDF0   # debug halting control and status


def main():
    p = subprocess.Popen(["st-util", "-n", "-p", "4242"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(2)
        s = socket.create_connection(("127.0.0.1", 4242), timeout=5)
        buf = b""

        def pkt(payload):
            nonlocal buf
            s.sendall(("$%s#%02x" % (payload, sum(payload.encode()) & 0xff)).encode())
            while True:
                m = re.search(rb"\$([^#]*)#[0-9a-f]{2}", buf)
                if m:
                    buf = buf[m.end():]
                    s.sendall(b"+")      # acknowledge, or the server keeps resending
                    return m.group(1).decode(errors="replace")
                buf += s.recv(4096)

        def write(addr, value):
            data = value.to_bytes(4, "little").hex()
            if pkt("M %x,4:%s" % (addr, data)) != "OK":
                sys.exit("write to 0x%08x failed" % addr)

        write(DEMCR, 0)                  # no vector catch on reset
        write(DHCSR, 0xA05F0000)         # key in the upper half, C_DEBUGEN = 0
        try:
            s.sendall(b"$D#44")          # detach
        except OSError:
            pass
        time.sleep(1)
        s.close()
    finally:
        p.terminate()
        p.wait(timeout=5)
    print("debug state cleared; the board now restarts after software resets")


if __name__ == "__main__":
    main()
