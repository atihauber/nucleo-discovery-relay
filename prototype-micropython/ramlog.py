"""
RAM log for the relay: a fixed ring buffer of text lines, read over the
network with relay_log.py (the relay serves it on LOG_PORT, see relay.py).

Nothing is written to flash, so a reset (power loss, watchdog, deploy) clears
the log. A log that starts with "boot" and a reset cause right after an
incident is itself the answer to "did the relay restart?".

Why a preallocated bytearray: the heap is small and fragments easily (a 2 KB
receive buffer once failed with 51 KB free), so the buffer is one block taken
at start-up and written in place. Lines are copied in; nothing in the buffer
is ever reallocated.

Each line is "<uptime seconds> <message>". The board has no clock, so the
reader turns uptime into wall-clock time with the uptime the board reports
when it is read.

note() merges repeats: a message logged again within QUIET_S is only counted.
A message that keeps coming is written once per QUIET_S, with the count since
its previous line; one that stops gets a last line with its count when
prune() finds it quiet for QUIET_S. A message whose text changes is written
at once, so a change of outcome (a search answered with 1 reply, then with 0)
always shows; a query line therefore carries its outcome in its text. This is
what makes 4 KB last a few hours: a TV searching every minute for five
types costs about five lines an hour, not three hundred.

The relay comes first. With 16 KB the heap was left too fragmented for the
1 KB block every received datagram needs (2026-12-29: refreshes failed for
hours, the cache expired every 11 minutes). shed() gives the buffer back, and
the relay calls it when receive buffers cannot be allocated.
"""

import time

SIZE = 4096           # bytes of log kept: 16 KB starved the relay on the board (2026-12-29)
MIN_FREE = 24576      # heap left free after allocating the buffer, or it shrinks.
                      # Checked at start-up, before the leases and sockets take
                      # their share: on the board 16 KB passed this check and
                      # left 22 KB once running.
QUIET_S = 3600        # note(): repeats of a message within this are only counted
MAX_KEYS = 32         # note(): messages tracked for merging (long-lived objects: keep few)
MAX_LINE = 240        # longer messages are cut


class RamLog:
    def __init__(self, size=SIZE, quiet_s=QUIET_S, echo=True, min_free=MIN_FREE):
        self.buf = self._alloc(size, min_free)
        self.size = len(self.buf)
        self.total = 0        # bytes ever written; readers address the log by it
        self.echo = echo      # also print to the serial console, as before
        self.quiet_s = quiet_s
        self.seen = {}        # message -> [logged at, repeats since, last seen]
        self.broken = None    # the error that switched the log off, if one did
        self._last = time.ticks_ms()
        self._sec = 0
        self._ms = 0

    @staticmethod
    def _alloc(size, min_free):
        import gc
        while size >= 1024:
            try:
                buf = bytearray(size)
            except MemoryError:
                size //= 2
                continue
            gc.collect()
            free = gc.mem_free() if hasattr(gc, "mem_free") else min_free
            if free >= min_free or size <= 2048:
                return buf
            buf = None
            size //= 2
        return bytearray(0)

    # -- clock ---------------------------------------------------------------

    def uptime(self):
        """Seconds since the log was created. Call it often (the relay does,
        every pass of its loop): ticks_ms wraps, a difference does not."""
        now = time.ticks_ms()
        d = time.ticks_diff(now, self._last)
        if d > 0:
            self._last = now
            self._ms += d
            if self._ms >= 1000:
                self._sec += self._ms // 1000
                self._ms %= 1000
        return self._sec

    # -- writing -------------------------------------------------------------

    # Nothing here may raise into the relay: the relay's own error handler
    # logs, so a log that raised would take the relay down with it. A failure
    # switches the ring off and is reported in `broken` (the state dump).

    def write(self, msg):
        if self.echo:
            print(msg)
        self._store(msg)

    def _store(self, msg):
        if not self.size:
            return
        try:
            self._put(msg)
        except Exception as e:
            self.size = 0
            self.broken = repr(e)
            print("ramlog: switched off -", self.broken)

    def _put(self, msg):
        if len(msg) > MAX_LINE:
            msg = msg[:MAX_LINE]
        line = ("%d %s\n" % (self.uptime(), msg)).encode()
        n = len(line)
        mv = memoryview(line)
        pos = self.total % self.size
        first = min(n, self.size - pos)
        self.buf[pos:pos + first] = mv[:first]
        if first < n:
            self.buf[0:n - first] = mv[first:]
        self.total += n

    def note(self, msg):
        """write(), but repeats within quiet_s are counted, not stored."""
        if self.echo:
            print(msg)
        try:
            self._note(msg)
        except Exception as e:
            self.broken = repr(e)
            self.seen = {}

    def _note(self, msg):
        now = self.uptime()
        e = self.seen.get(msg)
        if e is not None and now - e[0] < self.quiet_s:
            e[1] += 1
            e[2] = now
            return
        if e is not None and e[1]:
            self._store("%s [also %dx since the previous line]" % (msg, e[1]))
        else:
            self._store(msg)
        if e is None and len(self.seen) >= MAX_KEYS:
            self.prune(force=True)
        self.seen[msg] = [now, 0, now]

    def prune(self, force=False):
        """Writes the count of each message that has not come for quiet_s
        and forgets it. force: also the least recently seen half, to make
        room."""
        now = self.uptime()
        items = sorted(self.seen.items(), key=lambda kv: kv[1][2])
        cut = len(items) // 2 if force else 0
        for i, (msg, e) in enumerate(items):
            if i < cut or now - e[2] >= self.quiet_s:
                if e[1]:
                    self._store("%s [repeated %dx, last %d s ago]" % (msg, e[1], now - e[2]))
                del self.seen[msg]

    def shed(self, why):
        """Frees the buffer for the relay's own use; the log stays off.
        `why` should be a constant string (memory is short when this runs)."""
        if self.size:
            self.buf = bytearray(0)
            self.size = 0
            self.seen = {}
            self.broken = why

    # -- reading -------------------------------------------------------------

    def span(self, offset, maxlen):
        """(start, length) of what can be read from byte `offset` on: an
        offset already overwritten starts at the oldest byte kept."""
        oldest = self.total - self.size if self.total > self.size else 0
        start = min(max(offset, oldest), self.total)
        return start, min(maxlen, self.total - start)

    def copy(self, out, at, start, n):
        """Copies n bytes of the log from `start` into bytearray `out` at
        `at` (no allocation)."""
        if n <= 0:
            return
        mv = memoryview(self.buf)
        pos = start % self.size
        first = min(n, self.size - pos)
        out[at:at + first] = mv[pos:pos + first]
        if first < n:
            out[at + first:at + n] = mv[0:n - first]
