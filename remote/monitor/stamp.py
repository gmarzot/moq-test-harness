#!/usr/bin/env python3
"""Stamp each JSON line with its arrival wall clock and append it to DIR/YYYY-MM-DD.jsonl (UTC),
starting a new file at midnight. Non-JSON lines and cumulative 'summary' rows are dropped.

  ... | stamp.py DIR
  stamp.py DIR [--watchdog S] -- CMD ...

The second form runs CMD and stamps its stdout, then writes an exit row with CMD's status. With
--watchdog it stops CMD after S seconds without an interval row whose TS packets are not all late at
the largest buffer, as a player re-syncs; the exit row then names the reason.
"""
import argparse
import json
import os
import select
import subprocess
import sys
import time


class Log:
    def __init__(self, out):
        os.makedirs(out, exist_ok=True)
        self.out, self.day, self.f = out, None, None

    def line(self, line):
        """Write the row a line holds and return it, or None."""
        if not line.startswith('{'):
            return None
        try:
            row = json.loads(line)
        except ValueError:
            return None
        if not isinstance(row, dict) or row.get('type') == 'summary':
            return None
        self.write(row)
        return row

    def write(self, row):
        now = time.time()
        row['wall'] = round(now, 3)
        today = time.strftime('%Y-%m-%d', time.gmtime(now))
        if today != self.day:
            if self.f:
                self.f.close()
            self.day, self.f = today, open(os.path.join(self.out, f'{today}.jsonl'), 'a', buffering=1)
        self.f.write(json.dumps(row, separators=(',', ':')) + '\n')


def fault(row):
    """None for an interval row with TS packets not all late at the largest buffer, else the reason."""
    n = row.get('ts_packets') or 0
    if not n:
        return 'no media'
    b = row.get('buffers') or {}
    if b and (b[max(b, key=int)].get('late') or 0) >= n:
        return 'late'
    return None


def run(log, cmd, watchdog):
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    fd, buf = proc.stdout.fileno(), b''
    ok_at, why, last = time.monotonic(), None, 'no media'
    while True:
        if select.select([fd], [], [], 1.0)[0]:
            data = os.read(fd, 1 << 16)
            if not data:
                break
            *lines, buf = (buf + data).split(b'\n')
            for raw in lines:
                row = log.line(raw.decode(errors='replace'))
                if row is not None and row.get('type') == 'interval':
                    last = fault(row)
                    if last is None:
                        ok_at = time.monotonic()
        if watchdog and time.monotonic() - ok_at > watchdog:
            why = last or 'no media'
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
            break
    row = dict(type='exit', rc=proc.wait())
    if why:
        row['watchdog'] = why
    log.write(row)
    return 0


def main(argv):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('dir')
    p.add_argument('--watchdog', type=float, default=0.0, metavar='S')
    args = argv[1:]
    cut = args.index('--') if '--' in args else len(args)
    a = p.parse_args(args[:cut])
    cmd = args[cut + 1:]
    log = Log(a.dir)
    if cmd:
        return run(log, cmd, a.watchdog)
    for line in sys.stdin:
        log.line(line)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
