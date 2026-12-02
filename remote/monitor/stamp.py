#!/usr/bin/env python3
"""Stamp each JSON line on stdin with its arrival wall clock and append it to DIR/YYYY-MM-DD.jsonl (UTC),
starting a new file at midnight. Non-JSON lines and cumulative 'summary' rows are dropped.

  ... | stamp.py DIR
"""
import json
import os
import sys
import time


def main(argv):
    out = argv[1]
    os.makedirs(out, exist_ok=True)
    day, f = None, None
    for line in sys.stdin:
        if not line.startswith('{'):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get('type') == 'summary':
            continue
        now = time.time()
        row['wall'] = round(now, 3)
        today = time.strftime('%Y-%m-%d', time.gmtime(now))
        if today != day:
            if f:
                f.close()
            day, f = today, open(os.path.join(out, f'{today}.jsonl'), 'a', buffering=1)
        f.write(json.dumps(row, separators=(',', ':')) + '\n')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
