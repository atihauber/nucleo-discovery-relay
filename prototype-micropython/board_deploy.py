#!/usr/bin/env python3
"""
Copies files onto the board's internal-flash filesystem reliably.

Why this exists: `mpremote cp` fails on this board. Writing to the
internal flash FAT filesystem is SLOW (about 37 s for a 29 KB file) because
each 16 KB flash sector must be erased and rewritten, and mpremote gives up
after 10 s while the board is still busy. The aborted writes then leave
orphaned FAT clusters behind and the small filesystem (95 KiB) reports 0
KiB free. sync_large_file.sh does not work either since boot.py now
auto-starts the relay and `mpremote cp` soft-resets into it.

This tool instead (1) attaches without a soft reset, interrupting the
running relay, (2) stages each file in RAM over the serial line in small
base64 chunks (no flash writes during the transfer), (3) writes it to flash
in ONE call with a long timeout, (4) reads it back and compares the SHA-256.

Usage:
    ./board_deploy.py [--reset] LOCAL[:REMOTE_NAME] [LOCAL[:REMOTE_NAME] ...]
    ./board_deploy.py --reset boot.py combined_relay.py arp_keepalive.py
    ./board_deploy.py rm:relay.py rm:reply_cache.py relay.mpy reply_cache.mpy

    rm:NAME    remove NAME from the board first (use it when replacing a .py by
               its precompiled .mpy: the board prefers the .py if both exist)

    --reset    reset the board afterwards so boot.py runs the new files
    PORT env   serial port (default /dev/ttyACM0)

Needs the `mpremote` package (pip install mpremote) in the Python running it.
NOTE: flashing firmware with st-flash ERASES this filesystem (the erase
covers the whole address range of the hex file, including the filesystem
sectors), so redeploy every file after a firmware flash.
"""

import binascii
import hashlib
import os
import sys
import time

from mpremote.transport_serial import SerialTransport

PORT = os.environ.get("PORT", "/dev/ttyACM0")
CHUNK = 600           # bytes of file data per serial transfer
WRITE_TIMEOUT = 300   # seconds allowed for the single flash write


def connect():
    last = None
    for _ in range(6):
        t = None
        try:
            t = SerialTransport(PORT, baudrate=115200)
            t.enter_raw_repl(soft_reset=False)
            return t
        except Exception as e:
            last = e
            if t is not None:
                # Without this the port stays locked and every retry fails
                # with "failed to access", hiding the real error.
                try:
                    t.close()
                except Exception:
                    pass
            time.sleep(3)
    raise SystemExit("cannot reach the board on %s: %s" % (PORT, last))


def run(t, code, timeout=30):
    out, err = t.exec_raw(code, timeout=timeout)
    if err:
        raise RuntimeError(err.decode(errors="replace")[-300:])
    return out.decode(errors="replace").strip()


def deploy(t, local, remote):
    data = open(local, "rb").read()
    want = hashlib.sha256(data).hexdigest()
    dest = "/flash/" + remote
    run(t, "import os, gc, binascii\nbuf = None\ngc.collect()\nbuf = []")
    for i in range(0, len(data), CHUNK):
        b64 = binascii.b2a_base64(data[i:i + CHUNK]).decode().strip()
        run(t, "buf.append(binascii.a2b_base64('%s'))" % b64)
    staged = int(run(t, "print(sum(len(c) for c in buf))"))
    if staged != len(data):
        raise RuntimeError("staging mismatch for %s: %d != %d" % (local, staged, len(data)))
    run(t, "try:\n    os.remove('%s')\nexcept OSError:\n    pass" % dest)
    t0 = time.time()
    run(t, "f = open('%s', 'wb')\nfor c in buf:\n    f.write(c)\nf.close()\nbuf = None\ngc.collect()\nprint('ok')" % dest,
        timeout=WRITE_TIMEOUT)
    back = t.fs_readfile(dest)
    if hashlib.sha256(back).hexdigest() != want:
        raise RuntimeError("read-back hash mismatch for %s" % remote)
    print("  %-22s %6d bytes, written in %3.0fs, hash verified" % (remote, len(data), time.time() - t0), flush=True)


def main(argv):
    reset = "--reset" in argv
    items = [a for a in argv if not a.startswith("--")]
    if not items:
        print(__doc__)
        return 2
    t = connect()
    free = run(t, "import os\ns = os.statvfs('/flash')\nprint(s[0] * s[3] // 1024)")
    print("connected to %s, %s KiB free on /flash" % (PORT, free))
    for item in items:
        if item.startswith("rm:"):
            name = item[3:]
            run(t, "try:\n    os.remove('/flash/%s')\n    print('removed')\nexcept OSError:\n    print('absent')" % name)
            print("  %-22s removed from the board" % name, flush=True)
            continue
        local, _, remote = item.partition(":")
        deploy(t, local, remote or os.path.basename(local))
    print("files now:", run(t, "print(sorted((f, os.stat('/flash/'+f)[6]) for f in os.listdir('/flash')))"))
    if reset:
        t.exec_raw_no_follow("import machine\nmachine.reset()")
        print("reset sent")
    t.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
