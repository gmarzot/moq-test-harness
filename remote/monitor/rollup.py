#!/usr/bin/env python3
"""Score a monitor's lanes second by second and write the dashboard's data.

  rollup.py DIR [--loop SECONDS] [--live SECONDS]

DIR/monitor.json (written by `moqbench monitor deploy`) lists the lanes, their display labels and the run
(source, path, builds). Inputs per lane:
  relay, moqt: lanes/<lane>/data/*.jsonl[.gz]  sub_media --analyze rows (-i 1), stamped with 'wall'
  moqt, srt:   lanes/<lane>/tap/<run>/<tap>-sec.csv and -gaps.csv; moqt also playout.jsonl, srt also
               srt-rcv.json (srt-live-transmit -pf:json stats)
DIR/events.tsv holds events, one a line, tab-separated: START END LANES LABEL [planned] (epoch seconds or
ISO 8601 UTC, END - while open; LANES is * or a comma list). A source event's seconds are left out of
availability and counted as source. A planned event's stay in; a window that holds one also gets
without_planned, the same figures with those seconds left out.

A view is one lane at one playout buffer D. A second of a view is errored when it has no data, a
continuity error, a lost object or missing group, an output gap, a late packet or break at D, or no
report while the lane was running. Writes DIR/www/data/{status,minutes,seconds,events}.json; the per-second
strip marks source seconds S, and events.json keeps the newest EVENTS_PER_VIEW errored stretches per view.

With --live, new lines are read every --live seconds and DIR/www/data/live.json holds the last LIVE_S
seconds per lane; the full outputs above are written every --loop seconds.
"""
import argparse
import csv
import collections
import datetime
import glob
import gzip
import json
import math
import os
import pickle
import re
import sys
import time

OBS, NODATA, CC, LOST, LATE, DOWN, SOURCE, GAP = 1, 2, 4, 8, 16, 32, 64, 128
ERR = NODATA | CC | LOST | LATE | DOWN | GAP
CAUSES = (('down', DOWN), ('no data', NODATA), ('continuity', CC), ('lost', LOST), ('gap', GAP), ('late', LATE))
LETTER = {DOWN: 'D', NODATA: 'N', CC: 'C', LOST: 'L', GAP: 'G', LATE: 'T'}
WINDOWS = (('1h', 3600), ('24h', 86400), ('7d', 7 * 86400), ('all', None))
EDGE_S = 5          # seconds at the live edge not yet scored
STALL_S = 10        # a lane silent this long is down (or without data) up to the edge
PROVISIONAL_S = 900  # stall marks this recent are cleared when the second's rows arrive; older ones are final
ROW_GAP_S = 3       # a longer gap between report rows is down time, as is any gap after an exit
STATE_VERSION = 1
LIVE_S = 300        # seconds kept per lane for live.json
LIVE_EDGE_S = 2     # newest seconds left out of live.json while their rows arrive
DAY = 86400
EVENTS_PER_VIEW = 500

ERR_T = bytes(1 if (b & ERR) and (b & (OBS | DOWN)) else 0 for b in range(256))
OBS_T = bytes(1 if b & (OBS | DOWN) else 0 for b in range(256))
BIT_T = {bit: bytes(1 if b & bit and b & (OBS | DOWN) else 0 for b in range(256)) for _, bit in CAUSES}


class Seconds:
    """Status bits of one view per second, kept per UTC day."""

    def __init__(self):
        self.days = {}
        self.first = self.last = None

    def mark(self, sec, bits):
        day, i = divmod(sec, DAY)
        a = self.days.get(day)
        if a is None:
            a = self.days[day] = bytearray(DAY)
        a[i] |= bits
        if bits & OBS:
            self.first = sec if self.first is None else min(self.first, sec)
            self.last = sec if self.last is None else max(self.last, sec)

    def span(self, start, end):
        """The bits of [start, end) as bytes; unobserved seconds are 0."""
        out = bytearray()
        sec = start
        while sec < end:
            day, i = divmod(sec, DAY)
            n = min(DAY - i, end - sec)
            a = self.days.get(day)
            out += a[i:i + n] if a is not None else bytes(n)
            sec += n
        return bytes(out)


def count(seconds, start, end, sources):
    """{observed, errored, source, causes} of [start, end), source windows left out."""
    b = seconds.span(start, end)
    res = dict(observed=sum(b.translate(OBS_T)), errored=sum(b.translate(ERR_T)), source=0,
               causes={name: sum(b.translate(BIT_T[bit])) for name, bit in CAUSES})
    for s0, s1 in sources:
        lo, hi = max(start, s0), min(end, s1)
        if lo >= hi:
            continue
        sb = b[lo - start:hi - start]
        obs = sum(sb.translate(OBS_T))
        res['observed'] -= obs
        res['source'] += obs
        res['errored'] -= sum(sb.translate(ERR_T))
        for name, bit in CAUSES:
            res['causes'][name] -= sum(sb.translate(BIT_T[bit]))
    return res


def availability(c):
    n, e = c['observed'], c['errored']
    c['availability'] = None if not n else 1 - e / n
    c['nines'] = None if not n else (None if not e else round(-math.log10(e / n), 2))
    # With no errored second, the rule of three bounds the rate below 3/n at 95 % confidence.
    c['nines95'] = round(-math.log10(min(1.0, 3 / n)), 2) if n and not e else None
    return c


class Minutes:
    """Per-minute sums of one lane's metrics."""
    FIELDS = ('n', 'bytes', 'cc', 'lost', 'gaps', 'late', 'd99', 'd100', 'e2e_sum', 'e2e_n', 'exits')

    def __init__(self):
        self.rows = {}

    def add(self, sec, **kv):
        r = self.rows.get(sec // 60)
        if r is None:
            r = self.rows[sec // 60] = dict.fromkeys(self.FIELDS, 0)
            r['d99'] = r['d100'] = None
        for k, v in kv.items():
            if v is None:
                continue
            if k in ('d99', 'd100'):
                r[k] = v if r[k] is None else max(r[k], v)
            else:
                r[k] += v


class Ring:
    """The last n seconds of one lane: a dict of fields per second, in slot sec % n."""
    __slots__ = ('n', 'slots', 'last')

    def __init__(self, n=LIVE_S):
        self.n, self.slots, self.last = n, [None] * n, None

    def at(self, sec):
        """The slot of sec, emptied when it holds an older second; None when sec is too old to keep."""
        i = sec % self.n
        s = self.slots[i]
        if s is not None and s['s'] >= sec:
            return s if s['s'] == sec else None
        if self.last is not None and sec <= self.last - self.n:
            return None
        s = self.slots[i] = {'s': sec}
        if self.last is None or sec > self.last:
            self.last = sec
        return s

    def get(self, sec):
        s = self.slots[sec % self.n]
        return s if s is not None and s['s'] == sec else None


def srt_time(s):
    try:
        return datetime.datetime.strptime(s, '%Y-%m-%dT%H:%M:%S.%f%z').timestamp()
    except ValueError:
        return parse_time(s)


def parse_time(s):
    try:
        return float(s)
    except ValueError:
        return datetime.datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()


def lines_from(path, offset):
    """(complete new lines, new offset) of a growing file; a .gz file is read whole once."""
    if path.endswith('.gz'):
        if offset:
            return [], offset
        with gzip.open(path, 'rt') as f:
            return f.read().splitlines(), 1
    with open(path, 'rb') as f:
        f.seek(offset)
        data = f.read()
    end = data.rfind(b'\n') + 1
    return data[:end].decode(errors='replace').splitlines(), offset + end


class Rollup:
    def __init__(self, root):
        self.root = root
        self.spec = json.load(open(os.path.join(root, 'monitor.json')))
        self.views = {}       # view -> Seconds
        self.view_meta = {}   # view -> (lane, kind, D)
        self.minutes = {}     # lane -> Minutes
        self.offsets = {}     # file -> offset
        self.prev = {}        # stream key -> last scored second
        self.base = {}        # playout file -> {D: cumulative late}
        self.exits = {}       # lane -> [(sec, rc)]
        self.stalled = {}     # view -> last second stalls() marked
        self.provisional = {}  # view -> {second}: stall marks that arriving rows clear
        self.live = {}        # lane -> Ring
        self.srt = {}         # lane -> recent srt-live-transmit stats
        self.srt_prev = {}    # stats file -> (sid, time ms) of its last line
        self.ha_relays = {}   # lane -> relay URLs of its last --ha row
        for lane in self.spec['lanes']:
            for d in lane['buffers']:
                v = f"{lane['name']}@{d}"
                self.views[v] = Seconds()
                self.view_meta[v] = (lane['name'], lane['kind'], d)
            self.minutes[lane['name']] = Minutes()
            self.exits[lane['name']] = []
            self.live[lane['name']] = Ring()
            if lane['kind'] == 'srt':
                self.srt[lane['name']] = collections.deque(maxlen=LIVE_S)

    # state
    def state_path(self):
        return os.path.join(self.root, 'state', 'rollup.pickle')

    def load(self):
        try:
            with open(self.state_path(), 'rb') as f:
                st = pickle.load(f)
        except (OSError, EOFError, pickle.PickleError):
            return
        if st.get('version') != STATE_VERSION or st.get('views_keys') != sorted(self.views):
            return
        self.views, self.minutes, self.offsets = st['views'], st['minutes'], st['offsets']
        self.prev, self.base, self.exits = st['prev'], st['base'], st['exits']
        self.stalled = st.get('stalled', {})
        self.provisional = st.get('provisional', {})

    def save(self):
        os.makedirs(os.path.dirname(self.state_path()), exist_ok=True)
        tmp = self.state_path() + '.tmp'
        with open(tmp, 'wb') as f:
            pickle.dump(dict(version=STATE_VERSION, views_keys=sorted(self.views), views=self.views,
                             minutes=self.minutes, offsets=self.offsets, prev=self.prev, base=self.base,
                             exits=self.exits, stalled=self.stalled, provisional=self.provisional), f)
        os.replace(tmp, self.state_path())

    # inputs
    def unstall(self, v, sec):
        """Clear a provisional stall mark on sec, before the rows that cover sec mark it."""
        p = self.provisional.get(v)
        if p and sec in p:
            p.discard(sec)
            self.views[v].days[sec // DAY][sec % DAY] &= ~(DOWN | NODATA) & 0xFF

    def mark_row(self, key, views, sec, bits):
        """Mark sec on views (bits per view), and the seconds since the stream's last row: covered by
        this row when the gap is short and the receiver ran through it, else down."""
        prev = self.prev.get(key)
        if prev is not None and sec <= prev:
            return
        start = sec if prev is None else prev + 1
        if start < sec:
            down = sec - prev > ROW_GAP_S or self.exited(key[1], prev, sec)
            for s in range(start, sec):
                for v in views:
                    self.unstall(v, s)
                    self.views[v].mark(s, DOWN if down else bits[v] | OBS)
        for v in views:
            self.unstall(v, sec)
            self.views[v].mark(sec, bits[v] | OBS)
        self.prev[key] = sec

    def exited(self, lane, start, end):
        """True when the lane's receiver exited in [start, end); start is its last row's second, which the exit
        can share."""
        for sec, _ in reversed(self.exits[lane]):
            if sec < end:
                return sec >= start
        return False

    def analyze_rows(self, lane):
        name, kind = lane['name'], lane['kind']
        views = [f'{name}@{d}' for d in lane['buffers']] if kind == 'relay' else []
        mins, ring = self.minutes[name], self.live[name]
        for path in sorted(glob.glob(os.path.join(self.root, 'lanes', name, 'data', '*.jsonl*'))):
            lines, self.offsets[path] = lines_from(path, self.offsets.get(path, 0))
            for line in lines:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                wall = row.get('wall')
                if wall is None:
                    continue
                sec = int(wall - 0.5)
                if row.get('type') == 'exit':
                    self.exits[name].append((sec, row.get('rc')))
                    mins.add(sec, exits=1)
                    continue
                if row.get('type') != 'interval':
                    continue
                objs = row.get('objects') or {}
                cc = row.get('cc_errors_total') or 0
                lost = (objs.get('lost') or 0) + (objs.get('groups_missing') or 0)
                delay = row.get('delay_ms') or {}
                e2e = row.get('e2e_ms') or {}
                if kind == 'relay':  # a moqt lane's rate and continuity come from its tap
                    mins.add(sec, n=1, bytes=(row.get('ts_packets') or 0) * 188, cc=cc)
                mins.add(sec, lost=lost, d99=delay.get('p99'), d100=delay.get('p100'),
                         e2e_sum=e2e.get('p50') or 0, e2e_n=1 if e2e.get('p50') is not None else 0)
                slot = ring.at(sec)
                if slot is not None:
                    slot.update(d50=delay.get('p50'), d99=delay.get('p99'), e2e=e2e.get('p50'), lost=lost)
                    if kind == 'relay':
                        bufs = row.get('buffers') or {}
                        slot.update(bytes=(row.get('ts_packets') or 0) * 188, cc=cc,
                                    late={d: (bufs.get(str(d)) or {}).get('late') or 0 for d in lane['buffers']})
                    ha = row.get('ha')
                    if ha:
                        relays = ha.get('relays') or []
                        self.ha_relays[name] = [r.get('url') for r in relays]
                        slot.update(ha=next((i for i, r in enumerate(relays) if r.get('role') == 'active'), None),
                                    sw=ha.get('switches') or 0, up=sum(1 for r in relays if r.get('up')))
                if not views:
                    continue
                common = (NODATA if not row.get('ts_packets') else 0) | (CC if cc else 0) | (LOST if lost else 0)
                bufs = row.get('buffers') or {}
                bits = {}
                for d, v in zip(lane['buffers'], views):
                    b = bufs.get(str(d)) or {}
                    bits[v] = common | (LATE if b.get('late') or b.get('breaks') else 0)
                self.mark_row(('analyze', name), views, sec, bits)

    def tap_rows(self, lane):
        name, kind = lane['name'], lane['kind']
        mins, ring = self.minutes[name], self.live[name]
        for run in sorted(glob.glob(os.path.join(self.root, 'lanes', name, 'tap', '*'))):
            if kind == 'srt':
                self.srt_rows(name, os.path.join(run, 'srt-rcv.json'))
            for d in lane['buffers']:
                tap = f'b{d}' if kind == 'moqt' else 'out'
                v = f'{name}@{d}'
                key = ('tap', name, d)
                path = os.path.join(run, f'{tap}-sec.csv')
                if os.path.exists(path):
                    lines, self.offsets[path] = lines_from(path, self.offsets.get(path, 0))
                    for r in csv.reader(lines):
                        if not r or not r[0].isdigit():
                            continue
                        sec, _, nbytes, packets, _, cc = map(int, r[:6])
                        bits = (CC if cc else 0) | (NODATA if not packets else 0)
                        prev = self.prev.get(key)
                        if prev is not None and sec > prev + 1:
                            for s in range(prev + 1, sec):
                                self.unstall(v, s)
                                self.views[v].mark(s, OBS | NODATA)
                        if prev is None or sec > prev:
                            self.unstall(v, sec)
                            self.views[v].mark(sec, OBS | bits)
                            self.prev[key] = sec
                        if d == lane['buffers'][0]:
                            mins.add(sec, n=1, bytes=nbytes, cc=cc)
                            slot = ring.at(sec)
                            if slot is not None:
                                slot.update(bytes=nbytes, cc=cc)
                                slot.setdefault('gaps', 0)
                path = os.path.join(run, f'{tap}-gaps.csv')
                if os.path.exists(path):
                    lines, self.offsets[path] = lines_from(path, self.offsets.get(path, 0))
                    for r in csv.reader(lines):
                        if not r or not r[0].isdigit():
                            continue
                        t0, t1 = int(r[0]) // 10**9, int(r[1]) // 10**9
                        for s in range(t0, t1 + 1):
                            self.views[v].mark(s, OBS | GAP)
                        if d == lane['buffers'][0]:
                            mins.add(t0, gaps=1)
                            slot = ring.at(t0)
                            if slot is not None:
                                slot['gaps'] = slot.get('gaps', 0) + 1
            path = os.path.join(run, 'playout.jsonl')
            if kind == 'moqt' and os.path.exists(path):
                lines, self.offsets[path] = lines_from(path, self.offsets.get(path, 0))
                base = self.base.setdefault(path, {})
                for line in lines:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    sec = int(row['t'] - 0.5)
                    slot = ring.at(sec)
                    if slot is not None:
                        slot['late'] = {d: max(0, ((row.get('outs') or {}).get(str(d)) or {}).get('late', 0)
                                               - base.get(d, 0)) for d in lane['buffers']}
                    for d in lane['buffers']:
                        late = ((row.get('outs') or {}).get(str(d)) or {}).get('late', 0)
                        if late > base.get(d, 0):
                            self.views[f'{name}@{d}'].mark(sec, OBS | LATE)
                            if d == lane['buffers'][0]:
                                mins.add(sec, late=late - base.get(d, 0))
                        base[d] = late

    def srt_rows(self, name, path):
        """srt-live-transmit stats lines: counts per line become rates per second."""
        if not os.path.exists(path):
            return
        offset = self.offsets.get(path, 0)
        if os.path.getsize(path) < offset:   # rewritten by a restarted srt-live-transmit
            offset = 0
        lines, self.offsets[path] = lines_from(path, offset)
        q = self.srt[name]
        for line in lines:
            line = line.strip().rstrip(',')
            if not line.startswith('{'):
                continue
            try:
                row = json.loads(line)
                t = srt_time(row['timepoint'])
            except (ValueError, KeyError, TypeError):
                continue
            recv, link = row.get('recv') or {}, row.get('link') or {}
            sid, ms = row.get('sid'), row.get('time')
            prev = self.srt_prev.get(path)
            self.srt_prev[path] = (sid, ms)
            dt = (ms - prev[1]) / 1000 if prev and prev[0] == sid and ms and prev[1] and ms > prev[1] else 1.0

            def rate(k):
                return round((recv.get(k) or 0) / dt, 2)
            q.append((round(t, 3), link.get('rtt'), recv.get('mbitRate'), rate('packetsLost'),
                      rate('packetsRetransmitted'), rate('packetsDropped'), rate('packetsBelated'),
                      recv.get('msBuf')))

    def stalls(self, now):
        """A view whose newest scored second is old is down (or without data) up to the edge. The marks
        stay provisional for PROVISIONAL_S, so rows that arrive late (the rollup was behind) clear them."""
        edge = int(now) - EDGE_S
        for v, p in self.provisional.items():
            if p and min(p) < edge - PROVISIONAL_S:
                self.provisional[v] = {sec for sec in p if sec >= edge - PROVISIONAL_S}
        for v, s in self.views.items():
            if s.last is None or edge - s.last <= STALL_S:
                continue
            bit = DOWN if self.view_meta[v][1] == 'relay' else OBS | NODATA
            p = self.provisional.setdefault(v, set())
            for sec in range(max(s.last, self.stalled.get(v, 0)) + 1, edge):
                a = s.days.setdefault(sec // DAY, bytearray(DAY))
                if not a[sec % DAY] & (OBS | DOWN) and sec >= edge - PROVISIONAL_S:
                    p.add(sec)
                a[sec % DAY] |= bit
            self.stalled[v] = edge - 1

    def gzip_old(self):
        today = time.strftime('%Y-%m-%d', time.gmtime())
        for path in glob.glob(os.path.join(self.root, 'lanes', '*', 'data', '*.jsonl')):
            if os.path.basename(path)[:10] >= today or self.offsets.get(path) != os.path.getsize(path):
                continue
            with open(path, 'rb') as src, gzip.open(path + '.gz', 'wb') as dst:
                dst.write(src.read())
            os.remove(path)
            self.offsets.pop(path, None)
            self.offsets[path + '.gz'] = 1

    def read_events(self, now):
        """(source, planned, labels) from events.tsv, the first two {lane: [(start, end)]}; an open event (END -)
        runs to now."""
        out, planned = ({lane['name']: [] for lane in self.spec['lanes']} for _ in range(2))
        labels = []
        try:
            lines = open(os.path.join(self.root, 'events.tsv')).read().splitlines()
        except OSError:
            return out, planned, labels
        for line in lines:
            if not line.strip() or line.startswith('#'):
                continue
            parts = line.split('\t') if '\t' in line else line.split(None, 3)
            try:
                s0 = int(parse_time(parts[0]))
                s1 = int(now) if parts[1].strip() == '-' else int(math.ceil(parse_time(parts[1])))
            except (IndexError, ValueError):
                continue
            lanes = list(out) if len(parts) < 3 or parts[2].strip() == '*' else parts[2].split(',')
            is_planned = len(parts) > 4 and parts[4].strip() == 'planned'
            for lane in lanes:
                if lane.strip() in out:
                    (planned if is_planned else out)[lane.strip()].append((s0, s1))
            labels.append(dict(start=s0, end=s1, lanes=[x.strip() for x in lanes],
                               label=parts[3].strip() if len(parts) > 3 else '',
                               **({'planned': True} if is_planned else {})))
        return *({lane: union(ws) for lane, ws in x.items()} for x in (out, planned)), labels

    def step(self, now=None, full=True, live=True):
        """Read new lines; write live.json when live, and score stalls and write the rest when full."""
        for lane in self.spec['lanes']:
            if lane['kind'] in ('relay', 'moqt'):
                self.analyze_rows(lane)
            if lane['kind'] in ('moqt', 'srt'):
                self.tap_rows(lane)
        now = time.time() if now is None else now
        if live:
            self.write_live(now)
        if full:
            self.stalls(now)
            self.write(now)

    # outputs
    def lanes_meta(self):
        return [dict(name=x['name'], kind=x['kind'], label=x.get('label') or x['name'], detail=x.get('detail', ''))
                for x in self.spec['lanes']]

    def live_data(self, now):
        end = int(now) - LIVE_EDGE_S
        ts = list(range(end - LIVE_S + 1, end + 1))
        lanes = []
        for lane, meta in zip(self.spec['lanes'], self.lanes_meta()):
            name, kind = lane['name'], lane['kind']
            ring = self.live[name]
            slots = [ring.get(s) for s in ts]

            def col(k, digits=None):
                return [None if x is None or x.get(k) is None else
                        (x[k] if digits is None else round(x[k], digits)) for x in slots]
            out = dict(name=name, kind=kind, label=meta['label'], detail=meta['detail'], buffers=lane['buffers'],
                       last=ring.last,
                       mbps=[None if x is None or x.get('bytes') is None else round(x['bytes'] * 8e-6, 3)
                             for x in slots],
                       d50=col('d50', 1), d99=col('d99', 1), e2e=col('e2e', 1), lost=col('lost'),
                       cc=col('cc'), gaps=col('gaps'), late={})
            if kind != 'srt':
                for d in lane['buffers']:
                    out['late'][str(d)] = [None if x is None or 'late' not in x else x['late'].get(d)
                                           for x in slots]
            if name in self.ha_relays:
                out['ha'] = dict(relays=self.ha_relays[name], active=col('ha'), switches=col('sw'),
                                 up=col('up'))
            if kind == 'srt':
                rows = [r for r in self.srt[name] if ts[0] - 1 < r[0] <= now]
                out['srt'] = {k: [r[i] for r in rows] for i, k in enumerate(
                    ('t', 'rtt', 'mbps', 'lost', 'retrans', 'dropped', 'belated', 'ms_buf'))}
            lanes.append(out)
        return dict(generated=round(now, 1), monitor=self.spec.get('name'), run=self.spec.get('run') or {}, t=ts,
                    lanes=lanes,
                    buffers=sorted({d for lane in self.spec['lanes'] for d in lane['buffers']}))

    def write_live(self, now):
        out = os.path.join(self.root, 'www', 'data')
        os.makedirs(out, exist_ok=True)
        tmp = os.path.join(out, 'live.json.tmp')
        with open(tmp, 'w') as f:
            json.dump(self.live_data(now), f, separators=(',', ':'))
        os.replace(tmp, os.path.join(out, 'live.json'))

    def write(self, now):
        out = os.path.join(self.root, 'www', 'data')
        os.makedirs(out, exist_ok=True)
        edge = int(now) - EDGE_S
        srcs, planned, labels = self.read_events(now)
        status = dict(generated=round(now, 1), monitor=self.spec.get('name'), run=self.spec.get('run') or {},
                      lanes=self.lanes_meta(), views=[], sources=labels,
                      buffers=sorted({d for lane in self.spec['lanes'] for d in lane['buffers']}))
        seconds, events = {}, []
        for v, s in self.views.items():
            lane, kind, d = self.view_meta[v]
            wins = {}
            if s.first is not None:
                for wname, length in WINDOWS:
                    start = s.first if length is None else max(s.first, edge - length)
                    w = wins[wname] = availability(count(s, start, edge, srcs[lane]))
                    if any(a < edge and z > start for a, z in planned[lane]):
                        c = count(s, start, edge, union(srcs[lane] + planned[lane]))
                        c['planned'] = c.pop('source') - w['source']
                        w['without_planned'] = availability(c)
            status['views'].append(dict(view=v, lane=lane, kind=kind, D=d, first=s.first, last=s.last,
                                        windows=wins))
            strip = [letter(x) for x in s.span(edge - 3600, edge)]
            for a, z in srcs[lane]:
                for i in range(max(a, edge - 3600) - (edge - 3600), min(z, edge) - (edge - 3600)):
                    if strip[i] != '_':
                        strip[i] = 'S'
            seconds[v] = ''.join(strip)
            if s.first is not None:
                start = max(s.first, edge - 7 * DAY)
                span = s.span(start, edge)
                mask = span.translate(ERR_T)
                ev = []
                for m in re.finditer(rb'\x01+', mask):
                    sub = span[m.start():m.end()]
                    t0, t1 = start + m.start(), start + m.end()
                    ev.append(dict(view=v, start=t0, seconds=t1 - t0,
                                   causes=[n for n, bit in CAUSES if any(x & bit for x in sub)],
                                   source=covered(t0, t1, srcs[lane])))
                events += ev[-EVENTS_PER_VIEW:]
        events.sort(key=lambda e: -e['start'])
        minutes = dict(views={}, lanes={})
        t_lo = (edge - 7 * DAY) // 60
        for v, s in self.views.items():
            if s.first is None:
                continue
            start = max(s.first, edge - 7 * DAY) // 60 * 60
            mask = bytearray(s.span(start, edge).translate(ERR_T))
            for a, z in srcs[self.view_meta[v][0]]:
                lo, hi = max(a, start) - start, min(z, edge) - start
                if lo < hi:
                    mask[lo:hi] = bytes(hi - lo)
            minutes['views'][v] = dict(t=list(range(start, start + len(mask), 60)),
                                       es=[sum(mask[i:i + 60]) for i in range(0, len(mask), 60)])
        for lane, m in self.minutes.items():
            rows = sorted((k, r) for k, r in m.rows.items() if k >= t_lo)
            minutes['lanes'][lane] = dict(
                t=[k * 60 for k, _ in rows],
                mbps=[round(r['bytes'] * 8 / max(r['n'], 1) / 1e6, 3) for _, r in rows],
                cc=[r['cc'] for _, r in rows], lost=[r['lost'] for _, r in rows],
                gaps=[r['gaps'] for _, r in rows], late=[r['late'] for _, r in rows],
                d99=[r['d99'] for _, r in rows], d100=[r['d100'] for _, r in rows],
                e2e=[round(r['e2e_sum'] / r['e2e_n'], 1) if r['e2e_n'] else None for _, r in rows],
                exits=[r['exits'] for _, r in rows])
        for name, data in (('status', status), ('seconds', dict(edge=edge, views=seconds)),
                           ('minutes', minutes), ('events', events)):
            tmp = os.path.join(out, f'{name}.json.tmp')
            with open(tmp, 'w') as f:
                json.dump(data, f, separators=(',', ':'))
            os.replace(tmp, os.path.join(out, f'{name}.json'))


def union(windows):
    """Sorted, non-overlapping cover of windows, so overlapping events count once."""
    out = []
    for a, b in sorted(windows):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def covered(t0, t1, windows):
    """True when [t0, t1) lies wholly inside the union of windows."""
    for a, b in sorted(windows):
        if a > t0:
            return False
        t0 = max(t0, b)
        if t0 >= t1:
            return True
    return t0 >= t1


def letter(b):
    if not b & (OBS | DOWN):
        return '_'
    for _, bit in CAUSES:
        if b & bit:
            return LETTER[bit]
    return '.'


def run(r, loop, live, steps=None, clock=time.monotonic, sleep=time.sleep):
    """Step every `live` seconds (every `loop` without live); full outputs every `loop` seconds, rounded
    to a multiple of `live`; state saved every 300 s."""
    tick = live or loop
    every = max(1, round(loop / live)) if live else 1
    saved = nxt = clock()
    i = 0
    while steps is None or i < steps:
        full = i % every == 0
        r.step(full=full, live=bool(live))
        if full:
            r.gzip_old()
            if clock() - saved > 300:
                r.save()
                saved = clock()
        i += 1
        nxt += tick
        sleep(max(0.0, nxt - clock()))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('dir')
    p.add_argument('--loop', type=float, default=0, metavar='SECONDS')
    p.add_argument('--live', type=float, default=5, metavar='SECONDS',
                   help='live.json cadence with --loop; 0 writes no live.json')
    a = p.parse_args(argv)
    r = Rollup(a.dir)
    r.load()
    if not a.loop:
        r.step(live=bool(a.live))
        r.save()
        return 0
    run(r, a.loop, min(a.live, a.loop))


if __name__ == '__main__':
    sys.exit(main())
