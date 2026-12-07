"""Regrade contribution runs from TS captures (capture_ts): pixel-exact pictures on two clocks, the
minimum budget for complete delivery, and the two-way wire ratio. CONTRIB.md, Regrade, has the rules.

- Alignment: each output packet takes the next source packet on its PID, at or after the PID's
  cursor, with identical bytes; a repeat of the last match is a duplicate, anything else unmatched.
- Scope: from the first random-access picture whose first TS is in the measurement window to the
  window's end; null packets apart.
- Clocks: a picture starts at its cadence slot (anchor + PTS offset) or at its first TS's offer time;
  its TS that arrived by start + B rebuild its PES, and it is exact when the decoded planes hash as
  the source's do.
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

NS = 1_000_000_000
TS = 188
NULL_PID = tslib.NULL_PID
PTS_WRAP = 1 << 33
RECORD = struct.Struct('<qI')
CODECS = {'mpeg1v': 'mpeg1video', 'mpeg2v': 'mpeg2video', 'h264': 'h264', 'hevc': 'hevc'}
CLOCKS = ('cadence', 'pes')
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


class Source:
    """The source capture's PIDs, video PID and pictures in decode order."""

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
        self.by_pid = {}
        for i, pid in enumerate(cap.pids):
            if pid != NULL_PID:
                self.by_pid.setdefault(pid, array('l')).append(i)
        self.vid = self.by_pid.get(self.video_pid, array('l'))
        self.pictures = self.split_pictures()

    def split_pictures(self):
        """[dict(p0, p1, first, last, pts, key)]: p0..p1 are positions in the video PID's packet list."""
        cap, vid, d = self.cap, self.vid, self.cap.data
        starts = [p for p, i in enumerate(vid) if d[cap.off[i] + 1] & 0x40]
        out = []
        for k, p0 in enumerate(starts):
            p1 = starts[k + 1] if k + 1 < len(starts) else len(vid)
            pes = b''.join(cap.payload(vid[p]) for p in range(p0, p1))
            pts = tslib.pts_of(pes)
            if pts is None:
                continue
            key, _ = tslib.video_info(self.ts_codec, tslib.pes_payload(pes), want_hash=False)
            out.append(dict(p0=p0, p1=p1, first=vid[p0], last=vid[p1 - 1], pts=pts, key=bool(key)))
        return out


def align(src, out):
    """Arrival time per source packet (-1: not delivered), by per-PID in-order byte match."""
    scap = src.cap
    arrival = array('q', [-1]) * len(scap.off)
    cursor, index = {}, {}
    unmatched, out_nulls, matched, duplicates = {}, 0, 0, 0
    for j in range(len(out.off)):
        pid = out.pids[j]
        if pid == NULL_PID:
            out_nulls += 1
            continue
        lst = src.by_pid.get(pid)
        pkt = out.packet(j)
        c = cursor.get(pid, 0)
        hit = None
        if lst is not None and c and scap.packet(lst[c - 1]) == pkt:
            duplicates += 1
            continue
        if lst is not None and c < len(lst):
            if scap.packet(lst[c]) == pkt:
                hit = c
            else:
                idx = index.get(pid)
                if idx is None:
                    idx = index[pid] = {}
                    for p, i in enumerate(lst):
                        idx.setdefault(hash(scap.packet(i)), []).append(p)
                cands = idx.get(hash(pkt), ())
                for p in cands[bisect.bisect_left(cands, c):]:
                    if scap.packet(lst[p]) == pkt:
                        hit = p
                        break
        if hit is None:
            unmatched[pid] = unmatched.get(pid, 0) + 1
            continue
        arrival[lst[hit]] = out.t[j]
        cursor[pid] = hit + 1
        matched += 1
    top = dict(sorted(unmatched.items(), key=lambda x: -x[1])[:8])
    stats = dict(output_packets=len(out.off), matched=matched, duplicates=duplicates, unmatched=sum(unmatched.values()),
                 unmatched_by_pid={hex(k): v for k, v in top.items()}, output_nulls=out_nulls,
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
    """{PTS mod 2^33: [plane hash, ...]} and the decode error count, for (pts, elementary stream) fed
    in order to one decoder."""
    av = need_av()
    ctx = av.CodecContext.create(codec, 'r')
    ctx.thread_count = 1
    out, errors = {}, 0

    def take(frames):
        for f in frames:
            if f.pts is not None:
                out.setdefault(f.pts % PTS_WRAP, []).append(frame_hash(f))

    for pts, es in items:
        pkt = av.Packet(es)
        pkt.pts = pts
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


def grade(src, out, w0, w1, budgets, clocks, start=None):
    """One output tap against the source: the regrade record. `start` (ns, default w0) is the stream's first
    source datagram, the origin of first_good times."""
    cap = src.cap
    arrival, alignment = align(src, out)
    i0, i1 = bisect.bisect_left(cap.t, w0), bisect.bisect_left(cap.t, w1)
    res = dict(alignment=alignment, window=dict(start_ns=w0, end_ns=w1, **ts_scope(src, arrival, i0, i1, budgets)),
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
    pics = [dict(p) for p in pics if p['first'] >= a0 and p['last'] < i1]
    if not pics:
        res['error'] = 'no whole picture in the acquired scope'
        return res
    vid, t = src.vid, cap.t
    anchor, pts0 = t[pics[0]['first']], pics[0]['pts']
    for p in pics:
        arr = [arrival[vid[q]] for q in range(p['p0'], p['p1'])]
        p['arr'] = arr
        p['complete'] = min(arr) >= 0
        p['last_arrival'] = max(arr) if max(arr) >= 0 else None
        p['start'] = dict(cadence=anchor + pts_delta(pts0, p['pts']) * 100_000 // 9, pes=t[p['first']])

    def es(p, keep):
        """The picture's elementary stream from its kept packets, or None when its first packet is not kept."""
        if not keep[0]:
            return None
        pes = b''.join(cap.payload(vid[q]) for q, k in zip(range(p['p0'], p['p1']), keep) if k)
        return tslib.pes_payload(pes)

    t_dec = time.monotonic()
    ref, ref_err = decode(src.codec, [(p['pts'], es(p, [True] * (p['p1'] - p['p0']))) for p in pics])
    graded = [p for p in pics if len(ref.get(p['pts'], ())) == 1]
    graded_ids = {id(p) for p in graded}
    cache, decodes = {}, [1]

    def run(keeps):
        if all(all(keep) for keep in keeps):
            return ref
        key = hashlib.sha1(b''.join(bytes(keep) for keep in keeps)).digest()
        if key not in cache:
            items = [(p['pts'], e) for p, keep in zip(pics, keeps) if (e := es(p, keep)) is not None]
            cache[key] = decode(src.codec, items)[0]
            decodes[0] += 1
        return cache[key]

    def exact(got):
        return {p['pts'] for p in graded if got.get(p['pts']) == ref[p['pts']]}

    origin = w0 if start is None else start

    def first_good(got_exact):
        """The first picture in decode order that is exact: its index in scope, PTS and the arrival of its last
        coded TS after the stream's start."""
        p = next((p for p in graded if p['pts'] in got_exact and p['last_arrival'] is not None), None)
        if p is None:
            return None
        return dict(index=pics.index(p), pts=p['pts'], at_ms=ms(p['last_arrival'] - origin))

    full = exact(run([[a >= 0 for a in p['arr']] for p in pics]))
    first_at = {}
    on_time, exact_at = {}, {}
    for c in clocks:
        on_time[c], exact_at[c] = {}, {}
        for b in budgets:
            lim = b * 1_000_000
            keeps = [[0 <= a <= p['start'][c] + lim for a in p['arr']] for p in pics]
            on_time[c][str(b)] = sum(1 for p, keep in zip(pics, keeps) if id(p) in graded_ids and all(keep))
            got = exact(run(keeps))
            n = len(got)
            exact_at[c][str(b)] = dict(n=n, pct=pct(n, len(graded)))
            first_at.setdefault(c, {})[str(b)] = first_good(got)

    def need(ps, c):
        return max((p['last_arrival'] - p['start'][c] for p in ps if p['last_arrival'] is not None), default=None)

    complete = {c: (max(acq['max_lag_ms'], ms(need(pics, c))) if acq['missing'] == 0 else None) for c in clocks}
    pictures_min = {c: (ms(need(graded, c)) if graded and len(full) == len(graded) else None) for c in clocks}
    res['pictures'] = dict(in_scope=len(graded), reference_missing=len(pics) - len(graded),
                           complete=sum(1 for p in graded if p['complete']), exact_all_delivered=len(full),
                           on_time=on_time, exact=exact_at, first_pts=pts0, first_good=first_good(full),
                           first_good_at=first_at)
    res['min_budget_ms'] = dict(complete=complete, pictures=pictures_min)
    res['decode'] = dict(seconds=round(time.monotonic() - t_dec, 2), decodes=decodes[0], reference_errors=ref_err)
    return res


def cell_budgets(meta, extra):
    """The cell's D, D plus the one-way delay (the scoring's absolute deadline, owd + D), and any extra."""
    d = (meta.get('variant') or {}).get('D')
    base = [int(d)] if d is not None else list(meta.get('budgets_ms') or [])
    owd = int(round((meta.get('rtt_ms') or 0) / 2))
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
    w0 = first + int(meta['join_s'] * NS)
    w1 = w0 + int(meta['seconds'] * NS)
    budgets = cell_budgets(meta, extra_budgets)
    src = Source(src_cap)
    outputs = {}
    for name in names:
        out = Capture.load(run, name)
        if out is not None:
            outputs[name] = grade(src, out, w0, w1, budgets, clocks, start=first)
    return dict(label=meta.get('label'), lane=meta.get('lane'), variant=meta.get('variant'),
                profile=meta.get('profile_id'), repeat=meta.get('repeat'), budgets_ms=budgets, clocks=list(clocks),
                primary=names[0], outputs=outputs, wire=wire_of(summary), late_or_lost_pct=late_or_lost_of(summary),
                wall_clock=bool(meta.get('wall_clock')))


def primary(rec):
    return (rec.get('outputs') or {}).get(rec.get('primary')) or {}


def fmt_exact(o, clock):
    ex = ((o.get('pictures') or {}).get('exact') or {}).get(clock) or {}
    n = (o.get('pictures') or {}).get('in_scope')
    return ' '.join(f"{b}: {v['pct']}% ({v['n']}/{n})" for b, v in ex.items()) or '-'


def fmt_min(o, kind, clocks):
    m = ((o.get('min_budget_ms') or {}).get(kind)) or {}
    return '/'.join('null' if m.get(c) is None else str(m[c]) for c in clocks) if m else '-'


def line(rec):
    o = primary(rec)
    a = o.get('acquired') or {}
    w = rec.get('wire') or {}
    clocks = rec['clocks']
    return (f"{rec['label']} {rec['primary']}: TS missing {a.get('missing')}/{a.get('ts')}, exact "
            + ', '.join(f'{c} {fmt_exact(o, c)}' for c in clocks)
            + f", min complete {'/'.join(clocks)} {fmt_min(o, 'complete', clocks)} ms, pictures {fmt_min(o, 'pictures', clocks)} ms"
            + (f", wire {w['ratio']}x" if w else ', wire -') + first_good_text(o)
            + (f" ({o['error']})" if o.get('error') else ''))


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
           'Primary output per run (raw for MoQT, out for SRT), acquired scope. Exact: pictures whose decoded '
           'planes match the source, at each budget B (ms) on each clock. Min budgets in ms (cadence/pes); null '
           'when some TS never arrived (complete) or some picture never decodes exact (pictures). Wire: '
           '(forward + reverse) / source bytes. Late|lost: the run\'s own late-or-lost % at D (secondary).', '',
           '| run | tap | TS missing | exact (cadence) | exact (pes) | min complete | min pictures | wire | late\\|lost |',
           '|---|---|---|---|---|---|---|---|---|']
    for r in records:
        o = primary(r)
        a = o.get('acquired') or {}
        clocks = r['clocks']
        out.append(f"| {r['label']} | {r['primary']} | {a.get('missing')}/{a.get('ts')} | "
                   f"{fmt_exact(o, 'cadence') if 'cadence' in clocks else '-'} | {fmt_exact(o, 'pes') if 'pes' in clocks else '-'} | "
                   f"{fmt_min(o, 'complete', clocks)} | {fmt_min(o, 'pictures', clocks)} | "
                   f"{(r.get('wire') or {}).get('ratio') or '-'} | "
                   f"{' '.join(f'{k}: {v}%' for k, v in (r.get('late_or_lost_pct') or {}).items()) or '-'} |")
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
            for c in r['clocks']:
                for b, v in (((o.get('pictures') or {}).get('exact') or {}).get(c) or {}).items():
                    metrics.setdefault(f'exact % {c} @{b}', []).append(v['pct'])
                for kind in ('complete', 'pictures'):
                    metrics.setdefault(f'min {kind} ms {c}', []).append(((o.get('min_budget_ms') or {}).get(kind) or {}).get(c))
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
