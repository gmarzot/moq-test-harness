#!/usr/bin/env python3
"""Compare every video frame a lane delivers with the frame its source sent.

  frames.py --source DIR --log DIR TSTAP-ARGS...     a receiver tap: tstap.py, checking its first output

On the sender, clock.py feeds Source a copy of the source: each frame gets a number and a hash of its coded
slices, and goes to the receiver over the clock's link, sent three times. There clock.py keeps them in DIR
(--source) by UTC date, as {"wall", "run": the sender's start, "n": the first frame's number, "f": [[PTS, 1 for
a key frame, hash], ...]}.

The tap finds each frame it receives in that list by its PTS. --log DIR/<UTC date>.jsonl gets a row for every
second with frames:

  {"wall": s, "frames": received, "lost": missing, "corrupt": not as sent, "unchecked": not in the list,
   "run": ..., "n": the last frame's number}

A corrupt frame has a missing packet or another hash, or may be decoded from a frame that was lost or corrupt:
that holds until the next key frame that is as sent, and for pictures shown before that one. Equal slices decode
to equal pixels, so nothing is decoded. Lost frames are spread over the time between the frames around them. A
lane's first row starts at its first key frame; a restarted tap goes on from the last row.
"""
import argparse
import collections
import glob
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, '..', 'contrib')]   # deployed beside tslib, or in the repo

BATCH = 30                     # frames in a message
BATCH_S = 0.5
RESEND_S = (0.0, 1.0, 5.0)     # a message goes out at these times after it is full
WAIT_NS = 12 * 10**9           # a frame not listed after this long is unchecked
KEEP = 20_000                  # source frames held
TAIL = 1 << 19                 # bytes of the list read at the start
CLOSE_S = 1.0                  # a closing tap waits this long for the list to name its last frames
POLL_S = 0.25
PTS_HALF = 1 << 32


class Source:
    """The source's frames as messages for the receiver."""

    def __init__(self, run):
        self.run, self.n = run, 0
        self.batch, self.since = [], None
        self.out = []              # (due, message)

    def frame(self, r):
        # A frame the sender's own tap read with a gap says nothing about the source's.
        self.batch.append([r['pts'], r['key'], '' if r['broken'] else r['hash']])

    def due(self, now):
        """The messages to send at now (monotonic s)."""
        if self.batch and self.since is None:
            self.since = now
        while len(self.batch) >= BATCH or (self.batch and now - self.since >= BATCH_S):
            f, self.batch = self.batch[:BATCH], self.batch[BATCH:]
            msg = json.dumps(dict(k='frames', run=self.run, n=self.n, f=f), separators=(',', ':')).encode()
            self.n += len(f)
            self.since = now if self.batch else None
            self.out += [(now + s, msg) for s in RESEND_S]
        ready = [m for t, m in self.out if t <= now]
        self.out = [x for x in self.out if x[0] > now]
        return ready


class SourceLog:
    """The receiver's copy of the list: each message once, and the files of today and yesterday."""

    def __init__(self, log):
        self.log, self.seen = log, collections.deque(maxlen=200)

    def message(self, m, wall):
        key = int(m['run']), int(m['n'])
        rows = [[int(p), int(k), str(h)] for p, k, h in m['f']]
        if key in self.seen:
            return
        self.seen.append(key)
        day = self.log.day
        self.log.write(dict(wall=wall, run=key[0], n=key[1], f=rows))
        if self.log.day != day:
            for path in sorted(glob.glob(os.path.join(self.log.out, '*.jsonl')))[:-2]:
                os.remove(path)


class SourceList:
    """The newest source frames by PTS, read from the files as they grow."""

    def __init__(self, folder):
        self.folder, self.by_pts, self.order = folder, {}, collections.deque()
        files = self.files()[-2:]
        if files and os.path.getsize(files[-1]) > TAIL:
            files = files[-1:]
        self.path = files[0] if files else None
        self.offset = max(0, os.path.getsize(self.path) - TAIL) if files else 0
        self.partial = self.offset > 0

    def files(self):
        return sorted(glob.glob(os.path.join(self.folder, '*.jsonl')))

    def read(self):
        while True:
            later = [f for f in self.files() if self.path is None or f > self.path]
            if self.path is not None and os.path.exists(self.path):
                with open(self.path, 'rb') as f:
                    f.seek(self.offset)
                    data = f.read()
                end = data.rfind(b'\n') + 1
                self.offset += end
                lines = data[:end].splitlines()
                for line in lines[1 if self.partial and lines else 0:]:
                    self.add(json.loads(line))
                self.partial = self.partial and not lines
            if not later:
                return
            self.path, self.offset, self.partial = later[0], 0, False

    def add(self, row):
        for i, (pts, key, digest) in enumerate(row['f']):
            self.by_pts[pts] = row['run'], row['n'] + i, key, digest
            self.order.append((pts, row['run'], row['n'] + i))
        while len(self.order) > KEEP:
            pts, run, n = self.order.popleft()
            if self.by_pts.get(pts, ())[:2] == (run, n):
                del self.by_pts[pts]


def before(a, b):
    """True when PTS a is earlier than b, across a wrap."""
    return 0 < (b - a) % (2 * PTS_HALF) < PTS_HALF


class Check:
    """A lane's frames against the list, as rows for log."""

    def __init__(self, source, log, last=None):
        self.source, self.log = source, log
        self.pending = collections.deque()
        self.rows = {}             # second -> counts not yet written
        self.last = last           # (run, n, time ns) of the last frame found in the list
        self.started = last is not None
        self.damaged = self.started
        self.clean_from = None     # PTS of the key frame that ended the damage

    def take(self, r):
        self.pending.append(r)

    def poll(self, now_ns):
        self.source.read()
        while self.pending:
            r = self.pending[0]
            ref = self.source.by_pts.get(r['pts'])
            if ref is None and now_ns - r['t_last'] < WAIT_NS:
                break
            self.pending.popleft()
            self.frame(r, ref)
            self.write(r['t_last'] // 10**9)

    def count(self, sec, **kv):
        row = self.rows.setdefault(sec, dict(frames=0, lost=0, corrupt=0, unchecked=0))
        for k, v in kv.items():
            row[k] += v

    def frame(self, r, ref):
        t = r['t_last']
        sec = t // 10**9
        if ref is None:
            if self.started:
                self.count(sec, frames=1, unchecked=1)
            return
        run, n, key, digest = ref
        exact = not r['broken'] and r['hash'] == digest
        if not self.started:
            if not (key and exact):
                return
            self.started = True
        if self.last is not None and self.last[0] == run:
            if n <= self.last[1]:
                return             # sent again, as after a new subscription
            if n > self.last[1] + 1:
                self.lost(n - self.last[1] - 1, self.last[2], t)
                self.damaged = True
        self.last = run, n, t
        if not digest:
            self.count(sec, frames=1, unchecked=1)
            return
        if key and exact:
            self.clean_from = r['pts'] if self.damaged else None
            self.damaged = False
        elif not exact:
            self.damaged = True
        shown_before = self.clean_from is not None and before(r['pts'], self.clean_from)
        self.count(sec, frames=1, corrupt=int(self.damaged or shown_before))
        self.rows[sec].update(run=run, n=n)

    def lost(self, k, t0, t1):
        """Count k frames evenly between t0 and t1 (ns)."""
        done, span = 0, max(1, t1 - t0)
        for sec in range(t0 // 10**9, t1 // 10**9 + 1):
            # The i-th of them is due i / (k + 1) of the way.
            upto = min(k, (((sec + 1) * 10**9 - t0) * (k + 1) - 1) // span)
            if upto > done:
                self.count(sec, lost=upto - done)
                done = upto

    def write(self, before_sec):
        for sec in sorted(s for s in self.rows if s < before_sec):
            self.log.write(dict(wall=sec, **self.rows.pop(sec)))

    def close(self):
        end = time.monotonic() + CLOSE_S
        self.poll(time.time_ns())
        while self.pending and time.monotonic() < end:
            time.sleep(0.05)
            self.poll(time.time_ns())
        self.write(1 << 62)


def last_row(folder):
    """(run, n, end of its second in ns) of the newest row in folder that names a source frame, or None."""
    for path in reversed(sorted(glob.glob(os.path.join(folder, '*.jsonl')))):
        with open(path, 'rb') as f:
            f.seek(max(0, os.path.getsize(path) - 4096))
            lines = f.read().splitlines()
        for line in reversed(lines):
            try:
                row = json.loads(line)
                return int(row['run']), int(row['n']), (int(row['wall']) + 1) * 10**9
            except (ValueError, KeyError, TypeError):
                continue
    return None


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--source', required=True, metavar='DIR')
    p.add_argument('--log', required=True, metavar='DIR')
    a, rest = p.parse_known_args(argv)
    from clock import Log
    import tstap
    check = Check(SourceList(a.source), Log(a.log), last_row(a.log))
    checked = []                   # the output that is checked

    class Sink(tstap.Sink):
        def __init__(self, *args, **kw):
            super().__init__(*args, **kw)
            self.polled = 0.0
            if not checked:
                checked.append(self)

        def frame(self, r):
            if checked[0] is self:
                check.take(r)

        def take(self, data, t):
            super().take(data, t)
            if checked[0] is self and t - self.polled >= POLL_S * 1e9:
                self.polled = t
                check.poll(t)

        def close(self):
            super().close()
            if checked[0] is self:
                check.close()

    tstap.Sink = Sink
    return tstap.main([*rest, '--frames', '--hash'])


if __name__ == '__main__':
    sys.exit(main())
