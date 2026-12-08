"""Regrade contribution runs from TS captures (capture_ts): pixel-exact pictures on two clocks, the
minimum budget for complete delivery, and the two-way wire ratio. CONTRIB.md, Regrade, has the rules.

- Alignment: each output packet is placed in the source by its bytes and its neighbours, and counts
  when it moves its PID forward; a repeat is a duplicate.
- Scope: from the first random-access picture whose first TS is in the measurement window to the
  window's end; null packets apart.
- Clocks (arrival outputs): a budget counts from a picture's cadence slot (anchor + PTS offset), from
  its first TS's offer time (pes) or from its last TS's (last_ts); its TS that arrived by then + B
  rebuild its PES, and it is exact when the decoded planes hash as the source's do.
- Held outputs (SRT, RIST: after the receive buffer) are graded on their own schedule, as report.py
  grades a playout output: from the last TS's offer time, as last_ts. Their figures on the other two
  clocks are kept as buffer_included.
"""
from array import array
import bisect
import hashlib
import json
import mmap
import os
from pathlib import Path
import statistics
import struct
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'remote' / 'contrib'))
import tslib  # noqa: E402
from contrib import report  # noqa: E402

NS = 1_000_000_000
TS = 188
NULL_PID = tslib.NULL_PID
PTS_WRAP = 1 << 33
RECORD = struct.Struct('<qI')
CODECS = {'mpeg1v': 'mpeg1video', 'mpeg2v': 'mpeg2video', 'h264': 'h264', 'hevc': 'hevc'}
CLOCKS = ('cadence', 'pes', 'last_ts')
CLOCK_NAMES = {'last_ts': 'last TS'}
# Output taps graded first, when captured.
PRIMARY = ('raw', 'out')


def need_av():
    try:
        import av
    except ImportError:
        raise RuntimeError('contrib regrade needs PyAV: pip install av') from None
    try:
        av.logging.set_level(av.logging.PANIC)
    except AttributeError:
        pass
    return av


class Capture:
    """A tap's kept TS: the bytes (mapped), and per packet its offset, receive time and PID. A packet's
    time is that of the datagram or read that completed it."""

    def __init__(self, ts_path, times_path=None, data=None, records=None):
        if data is None:
            self.file = open(ts_path, 'rb')
            size = os.fstat(self.file.fileno()).st_size
            data = mmap.mmap(self.file.fileno(), 0, access=mmap.ACCESS_READ) if size else b''
            records = Path(times_path).read_bytes()
        self.data = data
        self.mv = memoryview(data)
        self.off, self.t, self.pids = array('q'), array('q'), array('H')
        self.sync_losses = 0
        self.first_ns = None
        pos = end = 0
        n_data = len(data)
        for t_ns, n in RECORD.iter_unpack(records):
            if self.first_ns is None:
                self.first_ns = t_ns
            end = min(end + n, n_data)
            while end - pos >= TS:
                if data[pos] != 0x47:
                    nxt = data.find(b'\x47', pos + 1, end)
                    self.sync_losses += 1
                    pos = nxt if nxt >= 0 else end
                    continue
                self.off.append(pos)
                self.t.append(t_ns)
                self.pids.append(((data[pos + 1] & 0x1F) << 8) | data[pos + 2])
                pos += TS

    def packet(self, i):
        o = self.off[i]
        return self.mv[o:o + TS]

    def payload(self, i):
        o = self.off[i]
        d = self.data
        afc = (d[o + 3] >> 4) & 3
        if not afc & 1:
            return b''
        start = o + 4 + (1 + d[o + 4] if afc & 2 else 0)
        return bytes(self.mv[start:o + TS]) if start < o + TS else b''

    @classmethod
    def load(cls, run, name):
        ts, times = run / f'ts-{name}.ts', run / f'ts-{name}.times'
        if not (ts.is_file() and times.is_file()):
            return None
        return cls(ts, times)


def starts_picture(codec, es):
    """True when a PES payload holds the start of a coded picture."""
    if codec == 'h264':
        return any((u[0] & 0x1F) in (1, 2, 5) and len(u) > 1 and u[1] & 0x80 for u in tslib.nal_units(es))
    if codec == 'hevc':
        return any((u[0] >> 1) & 0x3F < 32 and len(u) > 2 and u[2] & 0x80 for u in tslib.nal_units(es))
    return b'\x00\x00\x01\x00' in es


class Source:
    """The source capture's non-null packets in order (seq), video PID and pictures in decode order."""

    def __init__(self, cap):
        self.cap = cap
        dmx = tslib.Demux()
        step = 1316 * 64
        for i in range(0, len(cap.data), step):
            dmx.feed(bytes(cap.mv[i:i + step]), 0)
            if dmx.video_pid is not None:
                break
        self.video_pid, codec = dmx.video_pid, dmx.video_codec
        self.codec = CODECS.get(codec)
        self.ts_codec = codec
        self.streams = set(dmx.streams)
        self.seq = array('l', (i for i, pid in enumerate(cap.pids) if pid != NULL_PID))
        self.vid = array('l', (i for i in self.seq if cap.pids[i] == self.video_pid))
        self.pictures = self.split_pictures()

    def split_pictures(self):
        """[dict(p0, p1, pes, first, last, pts, key)]: p0..p1 are positions in the video PID's packet list, pes the
        span of each PES in them. A PES that starts no picture, without a PTS of its own, continues the one before."""
        cap, vid, d = self.cap, self.vid, self.cap.data
        starts = [p for p, i in enumerate(vid) if d[cap.off[i] + 1] & 0x40]
        out = []
        for k, p0 in enumerate(starts):
            p1 = starts[k + 1] if k + 1 < len(starts) else len(vid)
            pes = b''.join(cap.payload(vid[p]) for p in range(p0, p1))
            pts, body = tslib.pts_of(pes), tslib.pes_payload(pes)
            prev = out[-1] if out else None
            if (pts is None or prev and pts == prev['pts']) and not starts_picture(self.ts_codec, body):
                if prev:
                    prev.update(p1=p1, last=vid[p1 - 1])
                    prev['pes'].append((p0, p1))
                continue
            key, _ = tslib.video_info(self.ts_codec, body, want_hash=False)
            out.append(dict(p0=p0, p1=p1, pes=[(p0, p1)], first=vid[p0], last=vid[p1 - 1], pts=pts, key=bool(key)))
        return out


def align(src, out):
    """(arrival time per source packet, -1 when not delivered; counts of the output's packets).

    An output packet is the source packet that follows the last one placed when its bytes agree and it had been
    sent. Otherwise an elementary stream packet whose bytes the source has once is placed there. Any other (PSI,
    stuffing) never moves the position: it waits for the next packet that does, and takes a place leading up to
    it. A packet behind its PID's cursor is a duplicate if that place has arrived, else out of order."""
    scap, seq = src.cap, src.seq
    arrival = array('q', [-1]) * len(scap.off)
    cursor, unmatched, counts = {}, {}, dict(matched=0, duplicates=0, out_of_order=0)
    index = {}
    at, waiting, nulls = -1, [], 0

    def same(pos, j):
        return scap.packet(seq[pos]) == out.packet(j)

    def build_index():
        """Packet hash -> its position in seq, or the list of them."""
        for pos, i in enumerate(seq):
            h = hash(scap.packet(i))
            got = index.get(h)
            if got is None:
                index[h] = pos
            elif isinstance(got, int):
                index[h] = [got, pos]
            else:
                got.append(pos)

    def miss(j):
        unmatched[out.pids[j]] = unmatched.get(out.pids[j], 0) + 1

    def place(j, pos):
        i, pid = seq[pos], out.pids[j]
        if arrival[i] >= 0:
            counts['duplicates'] += 1
        elif pos < cursor.get(pid, 0):
            counts['out_of_order'] += 1
        else:
            arrival[i] = out.t[j]
            cursor[pid] = pos + 1
            counts['matched'] += 1

    def settle(low, high):
        """Place the waiting packets, which end just before position high, from the last one back; one with no place
        left above low repeats an earlier packet."""
        spots = []
        for j, places in reversed(waiting):
            pos = high - 1
            if pos <= low or not same(pos, j):
                k = bisect.bisect_left(places, high) - 1
                pos = places[k] if k >= 0 else None
            if pos is not None and pos > low:
                high = pos
            spots.append((j, pos))
        for j, pos in reversed(spots):
            if pos is None:
                miss(j)
            else:
                place(j, pos)
        waiting.clear()

    for j in range(len(out.off)):
        if out.pids[j] == NULL_PID:
            nulls += 1
            continue
        if not waiting and at + 1 < len(seq) and scap.t[seq[at + 1]] <= out.t[j] and same(at + 1, j):
            at += 1
            place(j, at)
            continue
        if not index:
            build_index()
        found = index.get(hash(out.packet(j)))
        if found is None or not same(found if isinstance(found, int) else found[0], j):
            miss(j)
        elif isinstance(found, int) and out.pids[j] in src.streams:
            settle(at if at < found else -1, found)
            at = found
            place(j, at)
        else:
            waiting.append((j, [found] if isinstance(found, int) else found))
    for j, _ in waiting:
        miss(j)
    top = dict(sorted(unmatched.items(), key=lambda x: -x[1])[:8])
    stats = dict(output_packets=len(out.off), **counts, unmatched=sum(unmatched.values()),
                 unmatched_by_pid={hex(k): v for k, v in top.items()}, output_nulls=nulls,
                 output_sync_losses=out.sync_losses)
    return arrival, stats


def frame_hash(frame):
    """sha1 of every plane's visible bytes, row by row."""
    h = hashlib.sha1()
    comps = frame.format.components
    for k, plane in enumerate(frame.planes):
        row = plane.width * sum((c.bits + 7) // 8 for c in comps if c.plane == k)
        mv = memoryview(plane)
        if plane.line_size == row:
            h.update(mv[:row * plane.height])
        else:
            ls = plane.line_size
            for r in range(plane.height):
                h.update(mv[r * ls:r * ls + row])
    return h.hexdigest()


def decode(codec, items):
    """{tag: [plane hash, ...]} and the decode error count, for (tag, elementary stream) fed in order to one
    decoder; the tag travels as the packet's timestamp."""
    av = need_av()
    ctx = av.CodecContext.create(codec, 'r')
    ctx.thread_count = 1
    out, errors = {}, 0

    def take(frames):
        for f in frames:
            if f.pts is not None:
                out.setdefault(f.pts, []).append(frame_hash(f))

    for tag, es in items:
        pkt = av.Packet(es)
        pkt.pts = tag
        try:
            take(ctx.decode(pkt))
        except av.error.FFmpegError:
            errors += 1
    try:
        take(ctx.decode(None))
    except av.error.FFmpegError:
        errors += 1
    return out, errors


def ms(ns):
    return None if ns is None else round(ns / 1e6, 3)


def pct(n, total):
    return round(100 * n / total, 3) if total else None


def ts_scope(src, arrival, i0, i1, budgets):
    """TS counts over source packets [i0, i1): non-null in scope, delivered, missing, late at each B."""
    t, pids = src.cap.t, src.cap.pids
    n = nulls = delivered = 0
    first_missing = None
    lags = []
    for i in range(i0, i1):
        if pids[i] == NULL_PID:
            nulls += 1
            continue
        n += 1
        a = arrival[i]
        if a < 0:
            if first_missing is None:
                first_missing = i
            continue
        delivered += 1
        lags.append(a - t[i])
    lags.sort()
    late = {str(b): len(lags) - bisect.bisect_right(lags, b * 1_000_000) for b in budgets}
    return dict(ts=n, delivered=delivered, missing=n - delivered, first_missing=first_missing,
                first_missing_ms=ms(t[first_missing] - t[i0]) if first_missing is not None else None,
                late=late, on_time={b: delivered - v for b, v in late.items()},
                max_lag_ms=ms(lags[-1]) if lags else None, nulls=nulls)


def pts_delta(a, b):
    """b - a in 90 kHz ticks across a wrap."""
    d = (b - a) % PTS_WRAP
    return d - PTS_WRAP if d > PTS_WRAP // 2 else d


def own_limit(src, arrival, w1):
    """(live-edge delay, latest on-time delay) of a held output in ns, as report.py sets them from the PCRs; None
    without any."""
    units, seen = [], set()
    for i in src.seq:
        if src.cap.t[i] >= w1:
            break
        pkt = src.cap.packet(i)
        pcr = tslib.pcr_of(pkt)
        if pcr is not None and (src.cap.pids[i], pcr) not in seen:
            seen.add((src.cap.pids[i], pcr))
            units.append((src.cap.t[i], arrival[i] if arrival[i] >= 0 else None))
    edge = report.live_anchor(units)
    if edge is None:
        return None, None
    return edge[1] - edge[0], edge[1] - edge[0] + int(report.PLAYOUT_SLACK_MS * 1e6)


def grade(src, out, w0, w1, budgets, clocks, start=None, held=False):
    """One output tap against the source: the regrade record. `start` (ns, default w0) is the stream's first
    source datagram, the origin of first_good times; `held` marks an output behind a receive buffer."""
    cap = src.cap
    arrival, alignment = align(src, out)
    i0, i1 = bisect.bisect_left(cap.t, w0), bisect.bisect_left(cap.t, w1)
    res = dict(output='held' if held else 'arrival', alignment=alignment,
               window=dict(start_ns=w0, end_ns=w1, **ts_scope(src, arrival, i0, i1, budgets)),
               video=dict(pid=src.video_pid, codec=src.ts_codec))
    pics = [p for p in src.pictures if p['first'] >= i0]
    first_key = next((p for p in pics if p['key']), None)
    if first_key is None or src.codec is None:
        res['error'] = 'no random-access picture in the window' if src.codec else 'no video stream'
        return res
    a0 = first_key['first']
    acq = ts_scope(src, arrival, a0, i1, budgets)
    acq.update(start_index=a0, start_after_window_ms=ms(cap.t[a0] - w0))
    res['acquired'] = acq
    pics = [dict(p, tag=k) for k, p in enumerate(p for p in pics if p['first'] >= a0 and p['last'] < i1)]
    if not pics:
        res['error'] = 'no whole picture in the acquired scope'
        return res
    vid, t = src.vid, cap.t
    anchor, pts0 = next(((t[p['first']], p['pts']) for p in pics if p['pts'] is not None), (None, None))
    for p in pics:
        arr = [arrival[vid[q]] for q in range(p['p0'], p['p1'])]
        p['arr'] = arr
        p['complete'] = min(arr) >= 0
        p['last_arrival'] = max(arr) if max(arr) >= 0 else None
        offered = t[p['first']]
        p['start'] = dict(cadence=offered if p['pts'] is None else anchor + pts_delta(pts0, p['pts']) * 100_000 // 9,
                          pes=offered, last_ts=t[p['last']])

    def es(p, keep):
        """The picture's elementary stream from its kept packets, or None when its first packet is not kept."""
        if not keep[0]:
            return None
        out = []
        for a, b in p['pes']:
            if keep[a - p['p0']]:
                out.append(tslib.pes_payload(b''.join(cap.payload(vid[q]) for q in range(a, b) if keep[q - p['p0']])))
        return b''.join(out)

    t_dec = time.monotonic()
    ref, ref_err = decode(src.codec, [(p['tag'], es(p, [True] * (p['p1'] - p['p0']))) for p in pics])
    graded = [p for p in pics if len(ref.get(p['tag'], ())) == 1]
    graded_tags = {p['tag'] for p in graded}
    cache, decodes = {}, [1]

    def run(keeps):
        if all(all(keep) for keep in keeps):
            return ref
        key = hashlib.sha1(b''.join(bytes(keep) for keep in keeps)).digest()
        if key not in cache:
            items = [(p['tag'], e) for p, keep in zip(pics, keeps) if (e := es(p, keep)) is not None]
            cache[key] = decode(src.codec, items)[0]
            decodes[0] += 1
        return cache[key]

    def exact(got):
        return {p['tag'] for p in graded if got.get(p['tag']) == ref[p['tag']]}

    origin = w0 if start is None else start

    def first_good(got_exact):
        """The first picture in decode order that is exact: its index in scope, PTS and the arrival of its last
        coded TS after the stream's start."""
        p = next((p for p in graded if p['tag'] in got_exact and p['last_arrival'] is not None), None)
        if p is None:
            return None
        return dict(index=p['tag'], pts=p['pts'], at_ms=ms(p['last_arrival'] - origin))

    def by(deadline):
        """(graded pictures whole, {n, pct} exact, first good) from the TS that arrived by each picture's deadline."""
        keeps = [[0 <= a <= deadline(p) for a in p['arr']] for p in pics]
        got = exact(run(keeps))
        whole = sum(1 for p, keep in zip(pics, keeps) if p['tag'] in graded_tags and all(keep))
        return whole, dict(n=len(got), pct=pct(len(got), len(graded))), first_good(got)

    if held:
        clocks = [c for c in clocks if c != 'last_ts']    # its own schedule counts from there
    full = exact(run([[a >= 0 for a in p['arr']] for p in pics]))
    on_time, exact_at, first_at = {}, {}, {}
    for c in clocks:
        on_time[c], exact_at[c], first_at[c] = {}, {}, {}
        for b in budgets:
            on_time[c][str(b)], exact_at[c][str(b)], first_at[c][str(b)] = by(lambda p: p['start'][c] + b * 1_000_000)

    def need(ps, c):
        return max((p['last_arrival'] - p['start'][c] for p in ps if p['last_arrival'] is not None), default=None)

    complete = {c: (max(acq['max_lag_ms'], ms(need(pics, c))) if acq['missing'] == 0 else None) for c in clocks}
    pictures_min = {c: (ms(need(graded, c)) if graded and len(full) == len(graded) else None) for c in clocks}
    min_budget = dict(complete=complete, pictures=pictures_min)
    if held:
        res['buffer_included'] = dict(on_time=on_time, exact=exact_at, first_good_at=first_at, min_budget_ms=min_budget)
        edge, limit = own_limit(src, arrival, w1)
        res['playout'] = dict(rule=f'by own live edge + {report.PLAYOUT_SLACK_MS} ms', live_edge_ms=ms(edge),
                              limit_ms=ms(limit))
        whole, got, first = by(lambda p: p['start']['last_ts'] + limit if limit is not None else w1)
        on_time, exact_at, first_at, min_budget = {'playout': whole}, {'playout': got}, {'playout': first}, None
    res['pictures'] = dict(in_scope=len(graded), reference_missing=len(pics) - len(graded),
                           no_pts=sum(1 for p in pics if p['pts'] is None),
                           complete=sum(1 for p in graded if p['complete']), exact_all_delivered=len(full),
                           on_time=on_time, exact=exact_at, first_pts=pts0, first_good=first_good(full),
                           first_good_at=first_at)
    res['min_budget_ms'] = min_budget
    res['decode'] = dict(seconds=round(time.monotonic() - t_dec, 2), decodes=decodes[0], reference_errors=ref_err)
    return res


def cell_budgets(meta, extra):
    """The cell's D, D plus the one-way delay (the scoring's absolute deadline, owd + D), and any extra."""
    d = (meta.get('variant') or {}).get('D')
    base = [int(d)] if d is not None else list(meta.get('budgets_ms') or [])
    owd = round(report.owd_ns(dict(meta, rtt_ms=meta.get('rtt_ms') or 0)) / 1e6)
    return sorted(set(base) | {b + owd for b in base if owd} | {int(b) for b in extra or []})


def wire_of(summary):
    w = (summary or {}).get('wire')
    if not w or not w.get('source_bytes'):
        return None
    src, fwd, rev = w['source_bytes'], w['fwd_bytes'], w['rev_bytes']
    return dict(ratio=round((fwd + rev) / src, 4), fwd_ratio=round(fwd / src, 4), rev_ratio=round(rev / src, 4),
                fwd_bytes=fwd, rev_bytes=rev, source_bytes=src,
                covers='WAN bytes each way (nft, before impairment) and source bytes over the window\'s whole seconds')


def late_or_lost_of(summary):
    """The run's late-or-lost % at each D, from raw arrivals when present, as the run line prints it."""
    s = summary or {}
    outs = s.get('outputs') or {}
    sc = outs.get('raw') or next((v for k, v in outs.items() if k != 'raw'), None) or s.get('frames') or {}
    return sc.get('late_or_lost_pct')


def regrade_cell(run, extra_budgets=(), clocks=CLOCKS):
    """regrade.json for one run folder, or None when it has no captures."""
    meta = json.loads((run / 'meta.json').read_text())
    src_cap = Capture.load(run, 'in')
    names = sorted({p.name[3:-3] for p in run.glob('ts-*.ts')} - {'in'},
                   key=lambda n: (PRIMARY.index(n) if n in PRIMARY else len(PRIMARY), n))
    if src_cap is None or not names:
        return None
    summary = json.loads((run / 'summary.json').read_text()) if (run / 'summary.json').is_file() else {}
    insum = json.loads((run / 'in-summary.json').read_text()) if (run / 'in-summary.json').is_file() else {}
    first = insum.get('first_ns') or src_cap.first_ns
    w0, w1 = report.window_ns(meta, first, insum.get('last_ns') or src_cap.t[-1])
    budgets = cell_budgets(meta, extra_budgets)
    src = Source(src_cap)
    outputs = {}
    for name in names:
        out = Capture.load(run, name)
        if out is not None:
            outputs[name] = grade(src, out, w0, w1, budgets, clocks, start=first, held=is_held(name))
    return dict(label=meta.get('label'), lane=meta.get('lane'), variant=meta.get('variant'),
                profile=meta.get('profile_id'), repeat=meta.get('repeat'), budgets_ms=budgets, clocks=list(clocks),
                primary=names[0], outputs=outputs, wire=wire_of(summary), late_or_lost_pct=late_or_lost_of(summary),
                wall_clock=bool(meta.get('wall_clock')))


def is_held(name):
    """An output tap behind a receive buffer (SRT's, RIST's), not on arrival."""
    return name not in report.ARRIVAL_TAPS


def tap_text(rec):
    return rec['primary'] + (' (held)' if is_held(rec['primary']) else '')


def primary(rec):
    return (rec.get('outputs') or {}).get(rec.get('primary')) or {}


def fmt_exact(o, clock):
    ex = ((o.get('pictures') or {}).get('exact') or {}).get(clock) or {}
    n = (o.get('pictures') or {}).get('in_scope')
    return ' '.join(f"{b}: {v['pct']}% ({v['n']}/{n})" for b, v in ex.items()) or '-'


def clock_names(clocks):
    return [CLOCK_NAMES.get(c, c) for c in clocks]


def fmt_own(o):
    """A held output's exact pictures on its own schedule, with the delay it allows."""
    v = ((o.get('pictures') or {}).get('exact') or {}).get('playout')
    if not v:
        return '-'
    return f"{v['pct']}% ({v['n']}/{o['pictures']['in_scope']}) by {(o.get('playout') or {}).get('limit_ms')} ms"


def fmt_min(o, kind, clocks):
    m = ((o.get('min_budget_ms') or {}).get(kind)) or {}
    return '/'.join('null' if m.get(c) is None else str(m[c]) for c in clocks) if m else '-'


def no_pts_text(o):
    n = (o.get('pictures') or {}).get('no_pts')
    return f'{n} pictures without a PTS, their cadence slot taken from their offer time' if n else ''


def line(rec):
    o = primary(rec)
    a = o.get('acquired') or {}
    w = rec.get('wire') or {}
    clocks = rec['clocks']
    text = f"{rec['label']} {tap_text(rec)}: TS missing {a.get('missing')}/{a.get('ts')}, exact "
    if is_held(rec['primary']):
        text += f'on its own schedule {fmt_own(o)}'
    else:
        text += (', '.join(f'{name} {fmt_exact(o, c)}' for c, name in zip(clocks, clock_names(clocks)))
                 + f", min complete {'/'.join(clock_names(clocks))} {fmt_min(o, 'complete', clocks)} ms, pictures "
                   f"{fmt_min(o, 'pictures', clocks)} ms")
    return (text + (f", wire {w['ratio']}x" if w else ', wire -') + first_good_text(o)
            + (f', {no_pts_text(o)}' if no_pts_text(o) else '') + (f" ({o['error']})" if o.get('error') else ''))


def first_good_text(o):
    fg = (o.get('pictures') or {}).get('first_good')
    return f", first good picture #{fg['index']} at {fg['at_ms']} ms" if fg else ''


def spread(values):
    """'median (min-max, n=N)' over the values present, with the nulls counted."""
    vals = [v for v in values if v is not None]
    nulls = len(values) - len(vals)
    tail = f', {nulls} null' if nulls else ''
    if not vals:
        return f'null (n={len(values)})'
    med = round(statistics.median(vals), 3)
    return f'{med} ({min(vals)}–{max(vals)}, n={len(values)}{tail})'


def markdown(records):
    out = ['# Regrade', '',
           'One output per run, acquired scope. Exact: pictures whose decoded planes match the source.', '',
           '- An arrival output (raw: MoQT) is graded at each budget B (ms) on each clock. Min budgets in ms '
           '(cadence/pes/last TS); null when some TS never arrived (complete) or some picture never decodes exact '
           '(pictures).',
           f'- A held output (out: SRT, RIST) has been through its receive buffer and is graded on its own schedule, by '
           f'its live-edge delay + {report.PLAYOUT_SLACK_MS} ms. It has no min budget: the buffer sets its delay.',
           '- Between the two, compare last TS with own schedule: both count from the picture\'s last TS, and are the same '
           'rule when B is the held output\'s delay.',
           '- Wire: (forward + reverse) / source bytes. Late|lost: the run\'s own late-or-lost % at D (secondary).', '',
           '| run | tap | TS missing | exact (cadence) | exact (pes) | exact (last TS) | exact (own schedule) | min complete '
           '| min pictures | wire | late\\|lost |',
           '|---|---|---|---|---|---|---|---|---|---|---|']
    notes = []
    for r in records:
        o = primary(r)
        a = o.get('acquired') or {}
        clocks = r['clocks']
        held = is_held(r['primary'])

        def arrival(text):
            return 'held' if held else text
        out.append(f"| {r['label']} | {tap_text(r)} | {a.get('missing')}/{a.get('ts')} | "
                   f"{''.join(arrival(fmt_exact(o, c)) + ' | ' for c in CLOCKS)}{fmt_own(o) if held else '-'} | "
                   f"{arrival(fmt_min(o, 'complete', clocks))} | {arrival(fmt_min(o, 'pictures', clocks))} | "
                   f"{(r.get('wire') or {}).get('ratio') or '-'} | "
                   f"{' '.join(f'{k}: {v}%' for k, v in (r.get('late_or_lost_pct') or {}).items()) or '-'} |")
        if no_pts_text(o):
            notes.append(f"- {r['label']}: {no_pts_text(o)}.")
    if notes:
        out += ['', *notes]
    groups = {}
    for r in records:
        var = json.dumps(r.get('variant') or {}, sort_keys=True)
        groups.setdefault((r.get('profile') or '', r.get('lane') or '', var), []).append(r)
    out += ['', '## Across repeats', '', 'median (min–max, n = repeats) of each metric.', '',
            '| profile | lane | variant | metric | value |', '|---|---|---|---|---|']
    for (prof, lane, var), rs in sorted(groups.items()):
        metrics = {}
        for r in rs:
            o = primary(r)
            ex = (o.get('pictures') or {}).get('exact') or {}
            if is_held(r['primary']):
                metrics.setdefault('exact % own schedule', []).append((ex.get('playout') or {}).get('pct'))
            for c in () if is_held(r['primary']) else r['clocks']:
                for b, v in (ex.get(c) or {}).items():
                    metrics.setdefault(f'exact % {CLOCK_NAMES.get(c, c)} @{b}', []).append(v['pct'])
                for kind in ('complete', 'pictures'):
                    metrics.setdefault(f'min {kind} ms {CLOCK_NAMES.get(c, c)}', []).append(
                        ((o.get('min_budget_ms') or {}).get(kind) or {}).get(c))
            metrics.setdefault('TS missing', []).append((o.get('acquired') or {}).get('missing'))
            metrics.setdefault('wire ratio', []).append((r.get('wire') or {}).get('ratio'))
        for name, vals in metrics.items():
            out.append(f'| {prof} | {lane} | {var} | {name} | {spread(vals)} |')
    return '\n'.join(out) + '\n'


def main(paths, budgets=(), clocks=CLOCKS, delete_ts=False):
    need_av()
    status = 1
    for arg in paths:
        p = Path(arg)
        runs = [p] if (p / 'meta.json').is_file() else sorted(m.parent for m in p.glob('*/meta.json'))
        records = []
        for run in runs:
            rec = regrade_cell(run, budgets, clocks)
            if rec is None:
                old = run / 'regrade.json'
                if old.is_file():
                    records.append(json.loads(old.read_text()))
                continue
            (run / 'regrade.json').write_text(json.dumps(rec, indent=1) + '\n')
            records.append(rec)
            status = 0
            print(line(rec), flush=True)
            if delete_ts and not any(o.get('error') for o in rec['outputs'].values()):
                for f in run.glob('ts-*.ts'):
                    f.unlink()
        if records:
            (p / 'regrade.md').write_text(markdown(records))
        else:
            print(f'{p}: no run with TS captures (capture_ts = true)', file=sys.stderr)
    return status
