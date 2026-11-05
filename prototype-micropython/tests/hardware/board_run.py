#!/usr/bin/env python3
"""Run a Python file on the board's raw REPL and stream its output.

    board_run.py FILE [timeout_seconds]

Attaches WITHOUT a soft reset (so boot.py does not re-run and block the port),
which interrupts a running relay and leaves you at the REPL. The process ends
by itself after timeout_seconds (default 120) even if FILE never returns, which
is the case for `relay.run()`. The board keeps running FILE after this process
exits; reset the board to get the normal boot back.

Needs the `mpremote` package. PORT env var overrides /dev/ttyACM0.
"""
import os
import signal
import sys
import time

from mpremote.transport_serial import SerialTransport

PORT = os.environ.get("PORT", "/dev/ttyACM0")
path = sys.argv[1]
timeout = int(sys.argv[2]) if len(sys.argv) > 2 else 120

t = None
for _ in range(8):
    try:
        t = SerialTransport(PORT, baudrate=115200)
        t.enter_raw_repl(soft_reset=False)
        break
    except Exception as e:
        print("connect retry:", str(e)[:60], flush=True)
        if t is not None:
            try:
                t.close()
            except Exception:
                pass
            t = None
        time.sleep(3)
if t is None:
    raise SystemExit("cannot reach the board on " + PORT)

signal.signal(signal.SIGALRM, lambda *a: os._exit(0))
signal.alarm(timeout + 5)
code = open(path).read()


def show(b):
    sys.stdout.write(b.decode(errors="replace"))
    sys.stdout.flush()


try:
    t.exec_raw(code, timeout=timeout, data_consumer=show)
except Exception as e:
    print("\n[board_run] ended:", str(e)[:200])
t.close()
