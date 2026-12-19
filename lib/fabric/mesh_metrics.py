"""Mesh grading metrics for one fabric run: the summary's mesh block.

Protocol-neutral: built from the clients' traces, link counters and CPU samples that report reads, and from a
relay's control counters when its adapter reads them from its polled peering documents
(adapter.control_counters(doc) -> (messages, bytes), cumulative, or None). Times are host epoch seconds;
a metric whose inputs are missing is None.
"""
from bisect import bisect_right
from collections import deque
import json
from pathlib import Path
import statistics

from fabric import adapter as adapters
from fabric import report
from fabric import topology

WINDOW_S = 10.0
QUIET_S = 2.0
BASELINE_S = 20.0
TRIM_S = 3.0
SMOOTH = 3
DUP_RATIO = 1.6
STORM_BPS = 10000
END_S = 5.0
GROWTH_BINS = 5


def analyze(run_dir, meta, out, rates):
    """The mesh block; out is what report.analyze built so far, rates its link_rates()."""
    run_dir = Path(run_dir)
    order = meta['order']
    links = [tuple(p) for p in meta.get('links', [])]
    opts = meta.get('options') or {}
    payload = (opts.get('object_size') or 1000) * (opts.get('rate') or 30)
    ingest = topology.resolve((meta.get('scenario') or {}).get('publisher', 'ingest'), order)
    refs = references(out)
    objs = latencies(run_dir, refs)
    events = fault_records(run_dir)
    media_off = bool(meta['media_off']) if 'media_off' in meta else not refs and not out.get('populations')
    series = spans_of(rates)
    pkts = spans_of(report.link_rates(run_dir, meta, packets=True)) if rates else {}
    base = baseline(events, media_span(meta, objs, series))
    ctx = dict(payload=payload, ingest=ingest, refs=refs, objs=objs, series=series, pkts=pkts, base=base,
               media_off=media_off, step=spacing(series), interval=1 / (opts.get('rate') or 30),
               ctrl=control(run_dir, meta), cpu=relay_cpu(run_dir, order))
    ctx['until'] = until(series, objs)
    ctx['steady_Bps'] = wire_rate(series, *base) if base else None
    ctx['steady_pps'] = wire_rate(pkts, *base) if base else None
    ctx['noise'] = noise(series, base, ctx['step'])
    carried = {e: mean(tv, *base) for e, tv in series.items()} if base else {}
    return dict(
        mesh=meta.get('mesh', 'moq-fabric'), cell=meta.get('cell') or cell(meta), media_off=media_off,
        latency=latency(objs), per_hop=per_hop(refs, meta, links),
        stretch=stretch(refs, rates, base, links, ingest, 0.5 * payload),
        wire=wire(carried, payload, refs, links, ctx['steady_Bps']),
        steady=dict(wire_Bps=report.r3(ctx['steady_Bps']), wire_pps=report.r3(ctx['steady_pps'])),
        events=[event(i, events, rows, ctx) for i, rows in sorted(per_event(refs, events).items())],
        resources=resources(out.get('cost') or {}, order), window_s=WINDOW_S, quiet_s=QUIET_S)


def cell(meta):
    """'<mesh>/<adapter>', or '<mesh>/mixed:<a>+<b>' when the relays run different adapters."""
    names = sorted(set((meta.get('adapters') or {}).values()) or {meta.get('adapter') or 'unknown'})
    mesh = meta.get('mesh', 'moq-fabric')
    return f'{mesh}/{names[0]}' if len(names) == 1 else f'{mesh}/mixed:{"+".join(names)}'


def references(out):
    """{name: row} of each reference subscriber (one per relay and publisher; not named, not a late joiner)."""
    return {n: r for n, r in (out.get('subscribers') or {}).items()
            if (n.startswith('sub-') and not r.get('named')) or n.startswith('back-')}


def latencies(run_dir, refs):
    """{name: [(send time, latency ms)]} per object, first arrival only, in send order."""
    sent = {'': report.sends(run_dir / 'pub.log')}
    if any(n.startswith('back-') for n in refs):
        sent['back-'] = report.sends(run_dir / 'pub-back.log')
    out = {}
    for name in refs:
        own = sent['back-' if name.startswith('back-') else '']
        seen = {}
        for t, g, o in report.subscriber(run_dir / f'{name}.log')['arrivals']:
            seen.setdefault((g, o), t)
        out[name] = sorted((own[k], (t - own[k]) * 1000) for k, t in seen.items() if k in own)
    return out


def fault_records(run_dir):
    path = run_dir / 'faults.jsonl'
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()] if path.is_file() else []


def latency(objs):
    """Percentiles and max over every object pooled; jitter is the deviation of consecutive differences."""
    vals = [ms for pts in objs.values() for _, ms in pts]
    diffs = [b[1] - a[1] for pts in objs.values() for a, b in zip(pts, pts[1:])]
    out = dict(n=len(vals), **{k: report.r3(report.pct(vals, p)) for k, p in
                                (('p50', 50), ('p90', 90), ('p99', 99), ('p999', 99.9))})
    out['max'] = report.r3(max(vals)) if vals else None
    out['jitter_ms'] = report.r3(statistics.pstdev(diffs)) if len(diffs) >= 2 else None
    return out


def per_hop(refs, meta, links):
    """Least squares of each subscriber's p50 against its hop count; fwd_ms less the mean configured link delay."""
    pts = sorted((r.get('path_hops', r.get('hops_at_start')), r['lat_p50']) for r in refs.values()
                 if r.get('lat_p50') is not None and r.get('path_hops', r.get('hops_at_start')) is not None)
    out = dict(a_ms=None, b_ms=None, r2=None, points=[list(p) for p in pts], fwd_ms=None)
    if len({h for h, _ in pts}) < 2:
        return out
    n = len(pts)
    mx, my = sum(h for h, _ in pts) / n, sum(y for _, y in pts) / n
    b = sum((h - mx) * (y - my) for h, y in pts) / sum((h - mx) ** 2 for h, _ in pts)
    a = my - b * mx
    ss_tot = sum((y - my) ** 2 for _, y in pts)
    ss_res = sum((y - a - b * h) ** 2 for h, y in pts)
    delays = meta.get('link_delays') or {}
    each = [delays.get(f'{x}-{y}', delays.get(f'{y}-{x}', 0)) or 0 for x, y in links]
    out.update(a_ms=report.r3(a), b_ms=report.r3(b), r2=report.r3(1 - ss_res / ss_tot) if ss_tot else None,
               fwd_ms=report.r3(b - (sum(each) / len(each) if each else 0)))
    return out


def stretch(refs, rates, base, links, ingest, floor):
    """Links on each subscriber relay's carrying path from the publisher's relay over its hop count, in the
    baseline window; the shortest path when more than one carries."""
    out = dict(max=None, by_node={})
    if not rates or not base:
        return out
    hops = topology.hops(links, ingest)
    edges = report.carrying(rates, *base, floor)
    for node in sorted({r['node'] for r in refs.values() if r.get('publisher') == ingest and r['node'] != ingest}):
        paths = report.paths_into(node, edges, ingest)
        ok = paths and hops.get(node)
        out['by_node'][node] = report.r3(min(p.count('>') for p in paths) / hops[node]) if ok else None
    found = [v for v in out['by_node'].values() if v is not None]
    out['max'] = max(found) if found else None
    return out


def tree_links(links, root, nodes):
    """Links in the breadth-first shortest-path tree from root that reach every node in nodes."""
    adj = {}
    for a, b in links:
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
    parent, queue = {root: None}, deque([root])
    while queue:
        n = queue.popleft()
        for m in sorted(adj.get(n, ())):
            if m not in parent:
                parent[m] = n
                queue.append(m)
    used = set()
    for n in nodes:
        while n in parent and parent[n] is not None:
            used.add((parent[n], n))
            n = parent[n]
    return len(used)


def wire(carried, payload, refs, links, total):
    """Steady carriage against the payload over each publisher's shortest-path tree to its subscribers' relays."""
    trees = {}
    for r in refs.values():
        trees.setdefault(r.get('publisher'), set()).add(r['node'])
    tree = sum(tree_links(links, p, nodes) for p, nodes in trees.items() if p)
    twice = sorted(f'{a}>{b}' for (a, b), v in carried.items() if v is not None and v > DUP_RATIO * payload)
    return dict(payload_Bps=payload, carried_Bps=report.r3(total), tree_links=tree,
                efficiency=report.r3(total / (payload * tree)) if total is not None and tree and payload else None,
                dup_links=twice)


def resources(cost, order):
    """The largest relay's mean and peak cores and peak memory."""
    rows = [cost[n] for n in order if n in cost]

    def top(key):
        vals = [r[key] for r in rows if r.get(key) is not None]
        return max(vals) if vals else None
    return dict(relay_cores_mean_max=top('cores_mean'), relay_cores_peak_max=top('cores_peak'),
                relay_mem_mib_peak_max=top('mem_peak_mib'))


def spans_of(rates):
    """{key: (starts, ends, values)} from {key: [(t, per second)]}: each sample covers the time since the one
    before it, the first one interval."""
    out = {}
    for key, s in rates.items():
        if not s:
            continue
        ends = [t for t, _ in s]
        first = ends[0] - (ends[1] - ends[0] if len(ends) > 1 else 0.0)
        out[key] = ([first, *ends[:-1]], ends, [v for _, v in s])
    return out


def counter_spans(points):
    """(starts, ends, per second) from [(t, cumulative count or None)]; a count that falls restarts from zero."""
    starts, ends, vals, prev = [], [], [], None
    for t, v in points:
        if v is None:
            prev = None
            continue
        if prev is not None and t > prev[0]:
            starts.append(prev[0])
            ends.append(t)
            vals.append((v - prev[1] if v >= prev[1] else v) / (t - prev[0]))
        prev = (t, v)
    return (starts, ends, vals) if vals else None


def mean(spans, a, b):
    """Time-weighted mean rate over [a, b], from the spans that cover it; None when none do."""
    starts, ends, vals = spans
    total = covered = 0.0
    for i in range(bisect_right(ends, a), len(ends)):
        if starts[i] >= b:
            break
        d = min(ends[i], b) - max(starts[i], a)
        if d > 0:
            total += vals[i] * d
            covered += d
    return total / covered if covered > 0 else None


def wire_rate(series, a, b):
    """Every link's mean rate over [a, b], summed; None without samples."""
    vals = [m for m in (mean(s, a, b) for s in series.values()) if m is not None]
    return sum(vals) if vals else None


def spacing(series):
    gaps = [e - s for starts, ends, _ in series.values() for s, e in zip(starts[1:], ends[1:]) if e > s]
    return statistics.median(gaps) if gaps else None


def bins(series, a, b, step):
    """([(bin end, {edge: mean rate or None})], bin width): [a, b] in bins of about step, after SMOOTH - 1 bins
    before a."""
    n = max(1, round((b - a) / step))
    s = (b - a) / n
    return [(a + (k + 1) * s, {e: mean(v, a + k * s, a + (k + 1) * s) for e, v in series.items()})
            for k in range(-(SMOOTH - 1), n)], s


def carrying_sets(rows, floor):
    """[(bin end, edges whose mean over the last SMOOTH bins is at least floor)]."""
    out = []
    for k, (end, vals) in enumerate(rows):
        recent = [r for _, r in rows[max(0, k - SMOOTH + 1):k + 1]]
        on = set()
        for e in vals:
            got = [r[e] for r in recent if r.get(e) is not None]
            if got and sum(got) / len(got) >= floor:
                on.add(e)
        out.append((end, frozenset(on)))
    return out


def baseline(events, span):
    """[a, b]: the BASELINE_S before the first event (the whole span without events), less its first TRIM_S."""
    if span is None:
        return None
    lo, hi = span
    t0s = [e['t0'] for e in events if e.get('t0') is not None]
    if t0s:
        hi = min(t0s)
        lo = max(lo, hi - BASELINE_S)
    return (lo + TRIM_S, hi) if hi > lo + TRIM_S else None


def media_span(meta, objs, series):
    """When every reference subscriber was receiving; without any, the run's start to end, else the link samples'."""
    got = [pts for pts in objs.values() if pts]
    if got:
        return max(p[0][0] for p in got), min(p[-1][0] for p in got)
    if meta.get('started') is not None and meta.get('ended') is not None:
        return meta['started'], meta['ended']
    ends = [t for _, e, _ in series.values() for t in e]
    return (min(ends), max(ends)) if ends else None


def until(series, objs):
    """The last link sample or, if earlier, the last object any reference subscriber received."""
    last = [max(e[-1] for _, e, _ in series.values())] if series else []
    last += [max(p[-1][0] for p in objs.values() if p)] if any(objs.values()) else []
    return min(last) if last else None


def noise(series, base, step):
    """(mean, standard deviation) of all links' summed rate per bin over the baseline."""
    if not base or not step:
        return None
    totals = [summed(vals) for _, vals in bins(series, *base, step)[0][SMOOTH - 1:]]
    return (statistics.fmean(totals), statistics.pstdev(totals)) if totals else None


def summed(vals):
    return sum(v for v in vals.values() if v is not None)


def per_event(refs, events):
    """{event index: {subscriber: its row}} for every event; a reference subscriber's rows follow the events
    with a host time, in order, up to the last one analyze judged for it."""
    timed = [i for i, ev in enumerate(events) if ev.get('t0') is not None]
    out = {i: {} for i in range(len(events))}
    for name, row in refs.items():
        for i, r in zip(timed, row.get('events') or []):
            if (r['verb'], r.get('label')) == (events[i]['verb'], events[i].get('label')):
                out[i][name] = r
    return out


def event(i, events, rows, ctx):
    """One event's service, path, wire, control and CPU figures over its window."""
    ev = events[i]
    t0 = ev.get('t0')
    out = dict(index=i, verb=ev.get('verb'), label=ev.get('label'), on=ev.get('on'), peer=ev.get('peer'), t0=t0,
               phase=ev.get('aimed_phase', ev.get('phase')))
    keys = ('affected', 'not_recovered', 'T_svc_ms', 'restored', 'not_restored', 'T_restore_ms', 'gap_max_ms',
            'lost_max', 'lost_sum', 'dups_sum', 'T_path_ms',
            'dup_ms', 'dup_bytes', 'wire_bytes', 'wire_pkts', 'T_quiet_ms', 'rate_end_Bps', 'storm', 'ctrl_msgs',
            'ctrl_bytes', 'cpu_s', 'lat_excess_ms_s')
    out.update(dict.fromkeys(keys))
    if t0 is None:
        out.update(affected=[], not_recovered=[], restored=[], not_restored=[])
        return out
    nxt = events[i + 1].get('t0') if i + 1 < len(events) else None
    end = min(t0 + WINDOW_S, nxt or t0 + 30)
    out.update(service(ev, rows, ctx))
    if end <= t0:
        return out
    out['lat_excess_ms_s'] = excess(out['affected'], rows, ctx, t0, end)
    seen = min(end, ctx['until'] or end)
    if ctx['series'] and ctx['step'] and seen > t0:
        if not ctx['media_off']:
            out.update(paths(ctx, t0, seen))
        out.update(wire_event(ctx, t0, seen))
    out.update(control_event(ctx, t0, end))
    out['cpu_s'] = above_base(ctx['cpu'].values(), ctx['base'], t0, end)
    return out


def service(ev, rows, ctx):
    """Continuity over the subscribers delivering just before the event, less those report.recovers_skip leaves
    out (they reconnect)."""
    hit = {n: r for n, r in rows.items() if r.get('delivering')
           and report.recovers_skip(ev, ctx['refs'][n], ctx['ingest']) is None}
    gone = sorted(n for n, r in hit.items() if r.get('recovery_ms') is None)
    out = dict(affected=sorted(hit), not_recovered=gone, **restore(ev, rows, ctx))
    if not hit:
        return out
    gaps = [r['max_gap_ms'] for r in hit.values() if r.get('max_gap_ms') is not None]
    lost = [r.get('lost') or 0 for r in hit.values()]
    out.update(T_svc_ms=None if gone else max(r['recovery_ms'] for r in hit.values()),
               gap_max_ms=max(gaps) if gaps and not gone else None, lost_max=max(lost), lost_sum=sum(lost),
               dups_sum=sum(r.get('dups') or 0 for r in hit.values()))
    return out


def restore(ev, rows, ctx):
    """Subscribers that were not delivering just before the event (cut off by an earlier one): those it brings
    back and the time until the last of them receives again, and those still without media."""
    idle = {n: r for n, r in rows.items() if not r.get('delivering')
            and report.recovers_skip(ev, ctx['refs'][n], ctx['ingest']) is None}
    back = {n: r['recovery_ms'] for n, r in idle.items() if r.get('recovery_ms') is not None}
    return dict(restored=sorted(back), not_restored=sorted(set(idle) - set(back)),
                T_restore_ms=max(back.values()) if back else None)


def excess(names, rows, ctx, t0, end):
    """The worst subscriber's latency above its p50 before the event, integrated over send time (ms x s)."""
    worst = None
    for n in names:
        ref = rows[n].get('lat_p50_before')
        if ref is None:
            continue
        area = sum(max(0.0, ms - ref) for t, ms in ctx['objs'].get(n, ()) if t0 <= t <= end) * ctx['interval']
        worst = area if worst is None else max(worst, area)
    return report.r3(worst)


def paths(ctx, t0, end):
    """T_path from the smoothed carrying-link set (None if it changed within the last QUIET_S); duplicate time
    and extra bytes from each bin's own carrying in-links, since smoothing shifts a link's start and stop."""
    floor = 0.5 * ctx['payload']
    rows, s = bins(ctx['series'], t0, end, ctx['step'])
    win = [(t, c, vals) for (t, vals), (_, c) in zip(rows, carrying_sets(rows, floor)) if t > t0 + s / 2]
    final = win[-1][1]
    differ = [t for t, c, _ in win if c != final]
    settled = not differ or max(differ) <= end - min(QUIET_S, end - t0) + s / 2
    dup_ms = dup_bytes = 0.0
    for _, _, vals in win:
        into = {}
        for (a, b), v in vals.items():
            if v is not None and v >= floor:
                into.setdefault(b, []).append(v)
        extra = [sum(v) - max(v) for v in into.values() if len(v) > 1]
        if extra:
            dup_ms += s * 1000
            dup_bytes += sum(extra) * s
    return dict(T_path_ms=(report.r3((max(differ) - t0) * 1000) if differ else 0.0) if settled else None,
                dup_ms=report.r3(dup_ms), dup_bytes=report.r3(dup_bytes))


def wire_event(ctx, t0, end):
    """Bytes and packets over the window above the steady rate, the wire's quiet time and the storm test."""
    w = end - t0
    win, pk = wire_rate(ctx['series'], t0, end), wire_rate(ctx['pkts'], t0, end)
    base = ctx['steady_Bps']
    out = dict(wire_bytes=report.r3((win - base) * w) if win is not None and base is not None else None,
               wire_pkts=report.r3((pk - ctx['steady_pps']) * w) if pk is not None and ctx['steady_pps'] is not None
               else None)
    if ctx['noise']:
        m, sd = ctx['noise']
        rows, s = bins(ctx['series'], t0, end, ctx['step'])
        loud = [t for t, vals in rows if t > t0 + s / 2 and summed(vals) > m + 3 * sd]
        out['T_quiet_ms'] = report.r3((max(loud) - t0) * 1000) if loud else 0.0
    rate_end = wire_rate(ctx['series'], max(t0, end - END_S), end)
    out['rate_end_Bps'] = report.r3(rate_end)
    if rate_end is not None and base is not None:
        out['storm'] = rate_end > max(2 * base, base + STORM_BPS) or growing(ctx['series'], t0, end, base)
    return out


def growing(series, t0, end, base):
    """Whether the summed rate rose in every whole second of the window (at least GROWTH_BINS) to above base +
    STORM_BPS."""
    n = int(end - t0)
    if n < GROWTH_BINS:
        return False
    vals = [wire_rate(series, t0 + k, t0 + k + 1) or 0.0 for k in range(n)]
    return all(b > a for a, b in zip(vals, vals[1:])) and vals[-1] > base + STORM_BPS


def control(run_dir, meta):
    """{node: (messages spans, bytes spans)} from each relay's polled peering documents, where its adapter reads
    control counters."""
    out = {}
    for n in meta['order']:
        try:
            read = getattr(adapters.get((meta.get('adapters') or {}).get(n, meta.get('adapter'))),
                           'control_counters', None)
        except adapters.Unsupported:
            continue
        if read is None:
            continue
        pts, last = [], None
        for t, body, status in report.polls(run_dir / f'poll-{n}.jsonl').get('peering', []):
            if status != 200:
                last = None
            elif body is not None:
                try:
                    last = read(json.loads(body))
                except ValueError:
                    last = None
            pts.append((t, last))
        got = tuple(counter_spans([(t, c[k] if c else None) for t, c in pts]) for k in (0, 1))
        if any(got):
            out[n] = got
    return out


def control_event(ctx, t0, end):
    return dict(ctrl_msgs=above_base([c[0] for c in ctx['ctrl'].values()], ctx['base'], t0, end),
                ctrl_bytes=above_base([c[1] for c in ctx['ctrl'].values()], ctx['base'], t0, end))


def relay_cpu(run_dir, order):
    """{relay: CPU-seconds spans (cores)} from report.cpu_series."""
    found = report.cpu_series(run_dir)
    out = {}
    for n in order:
        if n in found:
            got = counter_spans([(t, c) for t, c, _ in found[n][1]])
            if got:
                out[n] = got
    return out


def above_base(series, base, t0, end):
    """Sum over series of (mean over [t0, end] - mean over the baseline) x the window; None without both."""
    if not base:
        return None
    vals = []
    for s in series:
        if not s:
            continue
        win, ref = mean(s, t0, end), mean(s, *base)
        if win is not None and ref is not None:
            vals.append((win - ref) * (end - t0))
    return report.r3(sum(vals)) if vals else None
