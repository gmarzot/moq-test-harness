"""Fabric run analysis: per-subscriber delivery and latency, fault windows, namespace propagation, setup times.

Times are host epoch seconds: the publisher's and subscribers' lines carry the
time tsline read them, faults carry the host times bracketing each action, and
pollers stamp each sample. One host, one clock.
"""
import csv
import json
from pathlib import Path
import re
import statistics
import sys

from fabric import adapter as adapters
from fabric import mesh_metrics
from fabric import topology
from fabric.moqx_peering import namespaces_in
import telemetry

SEND = re.compile(r'TRACE: MOQT send: object (\d+)\.(\d+) alias=\d+ (\d+) bytes')
RECV = re.compile(r'TRACE: MOQT stream\(\d+\): object (\d+)\.(\d+) alias=\d+ \d+ bytes status=(\S+)')
DGRAM = re.compile(r'TRACE: MOQT event: (?:d\d+ )?ObjectDatagram: (\d+)\.(\d+) size: \d+ bytes(?: status: (\S+))?')
NORMAL = {None, '0', 'None', 'NORMAL', 'ObjectStatus.NORMAL'}
SIZED = re.compile(r'TRACE: MOQT stream\(\d+\): object \d+\.\d+ alias=\d+ (\d+) bytes status=(\S+)')
SUMMARY = {
    'objects': re.compile(r'^\s+Objects:\s+([\d,]+)'),
    'lat_p50': re.compile(r'p50=([\d.]+)'), 'lat_p95': re.compile(r'p95=([\d.]+)'),
    'lat_p99': re.compile(r'p99=([\d.]+) ms'), 'jitter_ms': re.compile(r'^\s+Jitter:\s+([\d.]+) ms'),
    'lost': re.compile(r'^\s+Lost:\s+(\d+)'), 'ooo': re.compile(r'^\s+Out-of-order:\s+(\d+)'),
}
INTERVAL = re.compile(r'^\s+(\d+)-(\d+)s\s.*?\s([\d.]+)(us|ms|s) p99:([\d.]+)(us|ms|s)')
UNIT = {'us': 1e-3, 'ms': 1.0, 's': 1e3}
ANNOUNCE_SENT = re.compile(r'MOQT send: Publish(?:Namespace)?\(')
PLANNED = re.compile(r'^\s+duration:\s+(\d+)s')
FETCH_REFUSED = re.compile(r'catalog joining FETCH refused \((.*?)\); keeping')
CONNECTED = ('connected', 'kConnected')


def lines(path):
    """[(epoch, text)] from a tsline-prefixed log."""
    out = []
    for raw in Path(path).read_text(errors='replace').splitlines():
        head, _, text = raw.partition(' ')
        try:
            out.append((float(head), text))
        except ValueError:
            continue
    return out


def pct(values, p):
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * p / 100
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def r3(x):
    return None if x is None else round(x, 3)


def sends(path):
    out = {}
    if not Path(path).is_file():
        return out
    for t, text in lines(path):
        m = SEND.search(text)
        if m:
            out.setdefault((int(m[1]), int(m[2])), t)
    return out


def announced_at(path):
    """When a pub_bench log shows its announcement: its PUBLISH or PUBLISH_NAMESPACE written, else its
    'Published' line; None without either."""
    if not Path(path).is_file():
        return None
    printed = None
    for t, text in lines(path):
        if ANNOUNCE_SENT.search(text):
            return t
        if printed is None and "Published '" in text:
            printed = t
    return printed


def discovered(path):
    """[(t, event)] from a discover.py log."""
    out = []
    for t, text in lines(path):
        text = text.strip()
        if text.startswith('{"event"'):
            try:
                out.append((t, json.loads(text)))
            except ValueError:
                continue
    return out


def subscriber(path):
    """Arrivals, markers, planned duration and the tool's own summary from one sub_bench log."""
    arrivals, markers, summary, intervals, planned = [], {}, {}, [], None
    for t, text in lines(path):
        m = RECV.search(text) or DGRAM.search(text)
        if m:
            if m[3] in NORMAL:
                arrivals.append((t, int(m[1]), int(m[2])))
            continue
        if 'Connecting...' in text:
            markers.setdefault('connecting', t)
        elif 'Subscribed to' in text:
            markers.setdefault('subscribed', t)
        elif 'error' in text.lower() and 'TRACE' not in text and 'DEBUG' not in text:
            markers.setdefault('error', text.strip())
        im = INTERVAL.match(text)
        if im:
            intervals.append(dict(t=t, avg_ms=float(im[3]) * UNIT[im[4]], p99_ms=float(im[5]) * UNIT[im[6]]))
        pm = PLANNED.match(text)
        if pm and planned is None:
            planned = float(pm[1])
        for key, rx in SUMMARY.items():
            sm = rx.search(text)
            if sm and key not in summary:
                summary[key] = float(sm[1].replace(',', ''))
    return dict(arrivals=arrivals, markers=markers, summary=summary, intervals=intervals, planned_s=planned)


def delivery(sub, sent, t_from=None, t_to=None):
    """Objects, duplicates, missing and per-object latency (ms) for arrivals in [t_from, t_to]."""
    arr = [a for a in sub['arrivals'] if (t_from is None or a[0] >= t_from) and (t_to is None or a[0] <= t_to)]
    seen, dups, lat = {}, 0, []
    for t, g, o in arr:
        if (g, o) in seen:
            dups += 1
            continue
        seen[(g, o)] = t
        if (g, o) in sent:
            lat.append((t - sent[(g, o)]) * 1000)
    out = dict(objects=len(arr), unique=len(seen), dups=dups)
    if seen:
        first, last = min(seen), max(seen)
        expected = [k for k, ts in sent.items() if first <= k <= last
                    and (t_from is None or ts >= t_from - 1) and (t_to is None or ts <= t_to)]
        lost = sorted(k for k in expected if k not in seen)
        out.update(first=list(first), last=list(last), missing=len(lost), missing_ids=[f'{g}.{o}' for g, o in lost[:20]])
    else:
        out.update(first=None, last=None, missing=None, missing_ids=[])
    out.update(lat_p50=r3(pct(lat, 50)), lat_p90=r3(pct(lat, 90)), lat_p99=r3(pct(lat, 99)),
               lat_mean=r3(statistics.fmean(lat)) if lat else None)
    return out


def cut_short(sub, sent, end):
    """Objects sent after the subscriber's last one and over a second before end, when it was due to stop."""
    if not sub['arrivals'] or end is None:
        return None
    last = max((g, o) for _, g, o in sub['arrivals'])
    return sum(1 for k, ts in sent.items() if k > last and ts <= end - 1)


def phase(sent, t, group_size):
    """Where in its group the publisher was at time t: 'object k of n (group g)', by the last object sent."""
    before = [(ts, k) for k, ts in sent.items() if ts <= t]
    if not before:
        return None
    _, (g, o) = max(before)
    return f'object {o + 1} of {group_size} (group {g})'


def gaps(sub, t0, t1, limit_s=60):
    """Largest inter-arrival gap (ms) and when it ended, over arrivals in [t0, t1], including a gap that
    starts in the window and ends at the first arrival after it."""
    ts = sorted(a[0] for a in sub['arrivals'] if t0 - 1 <= a[0] <= t1)
    later = [a[0] for a in sub['arrivals'] if t1 < a[0] <= t1 + limit_s]
    if ts and later:
        ts.append(min(later))
    best = (0.0, None)
    for a, b in zip(ts, ts[1:]):
        if b >= t0 and (b - a) * 1000 > best[0]:
            best = ((b - a) * 1000, b)
    return best


def outage(sub, t0, limit_s=60):
    """(last arrival at or before t0, first arrival after t0 within limit_s); either may be None."""
    before = [a[0] for a in sub['arrivals'] if a[0] <= t0]
    after = [a[0] for a in sub['arrivals'] if t0 < a[0] <= t0 + limit_s]
    return (before[-1] if before else None), (after[0] if after else None)


def lost_between(sub, sent, ta, tb):
    """IDs the publisher sent in [ta, tb] that the subscriber never received."""
    got = {(g, o) for _, g, o in sub['arrivals']}
    return sorted(k for k, ts in sent.items() if ta <= ts <= tb and k not in got)


def polls(path):
    """{name: [(t, body-or-None)]}: a sample's body when it changed, else None (unchanged)."""
    out = {}
    if not Path(path).is_file():
        return out
    for raw in Path(path).read_text().splitlines():
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        out.setdefault(row['name'], []).append((row['t'], row.get('body'), row.get('status')))
    return out


def unmeasured(meta):
    """Links whose traffic the harness does not count: on Docker those to an outside relay (they have no interface
    of their own), on VMs those between two outside relays."""
    outside = set(meta.get('outside') or {})
    links = {frozenset(p) for p in meta.get('links', [])}
    if meta.get('provider') == 'vm':
        return {p for p in links if p <= outside}
    return {p for p in links if p & outside}


def nft_rates(run_dir, meta, packets=False):
    """{(src, dst): [(t, bytes/s)]} from each relay's per-peer nft counters (VM fabrics): what it sent, and what an
    outside relay sent it; packets/s with packets."""
    out, outside = {}, set(meta.get('outside') or {})
    col = 1 if packets else 0
    for n in meta['order']:
        path = Path(run_dir) / f'monitor-{n}.jsonl'
        if not path.is_file():
            continue
        prev = None
        for raw in path.read_text().splitlines():
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            nft = row.get('nft') or {}
            if nft.get('out') is None:
                continue
            now = {(n, peer): v for peer, v in nft['out'].items()}
            now.update({(peer, n): v for peer, v in (nft.get('in') or {}).items() if peer in outside})
            if prev:
                dt = row['t_wall'] - prev[0]
                for edge, v in now.items():
                    if edge in prev[1] and dt > 0:
                        out.setdefault(edge, []).append((row['t_wall'], (v[col] - prev[1][edge][col]) / dt))
            prev = (row['t_wall'], now)
    return out


def link_rates(run_dir, meta, packets=False):
    """{(src, dst): [(t, bytes/s)]}: what each relay sent to each peer, from nft counters on VMs or
    each link interface's counters on Docker; packets/s with packets."""
    if meta.get('provider') == 'vm':
        return nft_rates(run_dir, meta, packets)
    col = 3 if packets else 2
    out = {}
    for n in meta['order']:
        path = Path(run_dir) / f'poll-net-{n}.jsonl'
        if not path.is_file():
            continue
        rows = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
        ifaddr = next((r['body'] for r in rows if r['name'] == 'ifaddr'), {})
        by_ip = {ip: dev for dev, ip in ifaddr.items()}
        ifaces = {}
        for link in meta['addressing']['links']:
            if n in link['pair'] and link[n] in by_ip:
                ifaces[by_ip[link[n]]] = next(m for m in link['pair'] if m != n)
        prev = None
        for r in (r for r in rows if r['name'] == 'netdev'):
            if prev:
                dt = r['t'] - prev['t']
                for dev, peer in ifaces.items():
                    if dev in r['dev'] and dev in prev['dev'] and dt > 0:
                        rate = (r['dev'][dev][col] - prev['dev'][dev][col]) / dt
                        out.setdefault((n, peer), []).append((r['t'], rate))
            prev = r
    return out


def carrying(rates, t0, t1, floor):
    """Directed links whose mean send rate over [t0, t1] is at least floor bytes/s."""
    out = set()
    for edge, series in rates.items():
        vals = [v for t, v in series if t0 <= t <= t1]
        if vals and sum(vals) / len(vals) >= floor:
            out.add(edge)
    return out


def paths_into(node, edges, ingest, limit=8):
    """Every path from ingest to node over the carrying directed links, as 'a>b>c'."""
    found = []

    def walk(path):
        if path[0] == ingest:
            found.append('>'.join(path))
            return
        if len(path) > limit:
            return
        for src, dst in sorted(edges):
            if dst == path[0] and src not in path:
                walk([src, *path])
    walk([node])
    return found


def clock(run_dir):
    """{host: {tag: (offset_us, rms_us)}} from chronyc tracking snapshots, and the worst-case budget."""
    hosts = {}
    for f in Path(run_dir).glob('clock-*-*.txt'):
        host, tag = f.stem[len('clock-'):].rsplit('-', 1)
        text = f.read_text()
        m = re.search(r'System time\s*:\s*([\d.]+) seconds (fast|slow)', text)
        rms = re.search(r'RMS offset\s*:\s*([\d.]+) seconds', text)
        if m:
            off = float(m[1]) * 1e6 * (1 if m[2] == 'fast' else -1)
            hosts.setdefault(host, {})[tag] = (r3(off), r3(float(rms[1]) * 1e6) if rms else None)
    if not hosts:
        return None
    worst = max(abs(v[0]) for tags in hosts.values() for v in tags.values())
    return {'hosts': hosts, 'budget_us': r3(2 * worst)}


def population(run_dir, name, opts, slo_ms):
    """One load_sim population: its steady window against the gate, and the tool's verdict."""
    rows = []
    path = Path(run_dir) / f'{name}.csv'
    if path.is_file():
        with open(path) as f:
            rows = [r for r in csv.DictReader(f) if r.get('live')]
    rc_path = Path(run_dir) / f'{name}.rc'
    rc = int(rc_path.read_text().strip() or 1) if rc_path.is_file() else None
    per_sub = (opts.get('object_size') or 1000) * 8 * (opts.get('rate') or 30) / 1e6
    start = next((i for i, r in enumerate(rows) if int(r['live']) >= int(r['target'])), None)
    steady = rows[start:-3] if start is not None else []
    good = [r for r in steady if int(r['live']) >= int(r['target'])
            and float(r['rx_mbps']) >= 0.9 * int(r['target']) * per_sub and float(r['p90_ms'] or 0) <= slo_ms]
    target = int(rows[0]['target']) if rows else None
    return dict(target=target, rows=len(rows), steady=len(steady), good=len(good), rc=rc,
                p90_max_ms=r3(max((float(r['p90_ms'] or 0) for r in steady), default=None) if steady else None),
                rx_mbps_min=r3(min((float(r['rx_mbps']) for r in steady), default=None) if steady else None),
                ok=bool(steady) and len(good) >= 0.95 * len(steady) and rc == 0)


def usage(series, t0, t1):
    """{cores_mean, cores_peak, mem_peak_mib} from [(t, CPU seconds or None, memory bytes or None)] within t0-t1,
    or None. A counter that falls (a restart) counts again from zero; the peak is over spans of a second or more."""
    pts = [p for p in series if t0 <= p[0] <= t1 and p[1] is not None]
    if len(pts) < 2 or pts[-1][0] <= pts[0][0]:
        return None
    used = span_used = 0.0
    peak, prev, span_t = 0.0, None, None
    for t, c, _ in (p for p in series if t0 <= p[0] <= t1):
        if c is None:
            prev = None
            continue
        if prev is None:
            span_t, span_used = t, 0.0
        else:
            inc = c - prev if c >= prev else c
            used += inc
            span_used += inc
            if t - span_t >= 1:
                peak = max(peak, span_used / (t - span_t))
                span_t, span_used = t, 0.0
        prev = c
    mem = [m for _, _, m in pts if m is not None]
    return dict(cores_mean=r3(used / (pts[-1][0] - pts[0][0])), cores_peak=r3(peak),
                mem_peak_mib=round(max(mem) / 2**20, 1) if mem else None)


def cpu_series(run_dir):
    """{name: (basis, series)} for usage(): each relay process (or whole host) on VMs, each container on Docker."""
    out = {}
    for path in sorted(Path(run_dir).glob('monitor-*.jsonl')):
        rows = []
        for raw in path.read_text().splitlines():
            try:
                rows.append(json.loads(raw))
            except ValueError:
                continue
        hz = next((r['clock_ticks'] for r in rows if r.get('type') == 'metadata'), 100)
        rows = [r for r in rows if 'cpu' in r and 't_wall' in r]
        if any((r.get('comm') or {}).get('count') for r in rows):
            series = []
            for r in rows:
                c = r.get('comm') or {}
                running = c.get('count')
                series.append((r['t_wall'], c['ticks'] / hz if running else None, c['rss_bytes'] if running else None))
            out[path.stem[len('monitor-'):]] = ('process', series)
        elif rows:
            series = []
            for r in rows:
                total, idle = telemetry.cpu(r['cpu'])['cpu']
                series.append((r['t_wall'], (total - idle) / hz, None))
            out[path.stem[len('monitor-'):]] = ('host', series)
    path = Path(run_dir) / 'cgroup.jsonl'
    if path.is_file():
        for raw in path.read_text().splitlines():
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            for n, v in row.get('cg', {}).items():
                point = (row['t'], v[0] / 1e6, v[1]) if v else (row['t'], None, None)
                out.setdefault(n, ('container', []))[1].append(point)
    return out


def costs(run_dir, order, sent):
    """{name: {basis, cores_mean, cores_peak, mem_peak_mib}} over the publisher's sends: relays first."""
    times = sorted(sent.values())
    t0, t1 = (times[0], times[-1]) if times else (float('-inf'), float('inf'))
    found = cpu_series(run_dir)
    out = {}
    for n in [n for n in order if n in found] + sorted(set(found) - set(order)):
        u = usage(found[n][1], t0, t1)
        if u:
            out[n] = dict(basis=found[n][0], **u)
    return out


def media(run_dir, name):
    """One sub_media --analyze late joiner: time to catalog and to each track's first frame, a refused catalog
    joining FETCH, and its summary."""
    lines_ = lines(Path(run_dir) / f'{name}.log')
    out = dict(catalog_ms=None, first_frame_ms={}, fail=[], tracks={}, fetch_refused=None)
    if not lines_:
        return out
    t0 = lines_[0][0]
    for t, text in lines_:
        if out['catalog_ms'] is None and text.strip().startswith('catalog:'):
            out['catalog_ms'] = r3((t - t0) * 1000)
        m = re.match(r'\s+\[([^\]]+)\] g(\d+)\.o(\d+) ', text)
        if m and m[1] not in out['first_frame_ms']:
            out['first_frame_ms'][m[1]] = (r3((t - t0) * 1000), f'{m[2]}.{m[3]}')
        refused = FETCH_REFUSED.search(text)
        if refused:
            out['fetch_refused'] = refused[1]
        elif 'FAIL' in text or 'error:' in text:
            out['fail'].append(text.strip()[:160])
    path = Path(run_dir) / f'{name}.csv'
    if path.is_file():
        with open(path) as f:
            for r in csv.DictReader(f):
                if r.get('kind') == 'summary':
                    out['tracks'][r['track']] = {k: r.get(k) for k in (
                        'objects', 'lost', 'dups', 'lat_p50_ms', 'lat_p95_ms', 'groups', 'partial_groups')}
    return out


def fetched(run_dir, name):
    """A joining FETCH's outcome from its log: ok (FETCH_OK), error (a refusal), or none."""
    out = dict(outcome='none', response=None, stream=False)
    sent = False
    for _, text in lines(Path(run_dir) / f'{name}.log'):
        if 'MOQT send: Fetch(' in text or 'MOQT send: Fetch ' in text:
            sent = True
        elif sent and 'FetchOk' in text and out['outcome'] == 'none':
            out.update(outcome='ok', response=text.strip()[-160:])
        elif sent and ('FetchError' in text or 'RequestError' in text) and out['outcome'] == 'none':
            out.update(outcome='error', response=text.strip()[-160:])
        if 'FetchHeader' in text:
            out['stream'] = True
    out['sent'] = sent
    return out


def tuples(run_dir, spec):
    """Each tuples-mode subscriber: objects received, and how many sized like the other publisher's."""
    out = {}
    for log in sorted(Path(run_dir).glob('tuple-*.log')):
        _, key, node = log.stem.split('-', 2)
        own = foreign = 0
        for _, text in lines(log):
            m = SIZED.search(text)
            if not m or m[2] not in NORMAL:
                continue
            size = int(m[1])
            nearest = min(spec, key=lambda k: abs(size - spec[k]['object_size']))
            own, foreign = (own + 1, foreign) if nearest == key else (own, foreign + 1)
        out[log.stem] = dict(node=node, namespace=spec[key]['namespace'], objects=own + foreign, own=own,
                             foreign=foreign)
    return out


def peer_node(path, relays):
    """What a peer node learned: nodes, hash checks, and whether it stayed a leaf. A moq-fabric-bench
    report ({"role", "pub", "sub"}) gives that per end, plus what it published and received."""
    try:
        doc = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        return {'error': str(exc)}
    if 'role' in doc:
        out = {'role': doc['role'], 'ends': {}}
        for end in ('pub', 'sub'):
            if isinstance(doc.get(end), dict):
                part = fabric_view(doc[end], relays)
                part['published'] = [dict(track='/'.join([*t.get('ns', []), t.get('name', '')]), objects=t.get('objects'))
                                     for t in doc[end].get('published', [])]
                part['tracks'] = [received(t) for t in doc[end].get('tracks', [])]
                out['ends'][end] = part
        return out
    return fabric_view(doc, relays)


def received(t):
    """One track a moq-fabric-bench subscriber received."""
    lat = t.get('latency_ms') or {}
    head = t.get('header_to_first_object_ms') or {}
    return dict(track='/'.join([*t.get('ns', []), t.get('name', '')]), objects=t.get('objects'), lost=t.get('lost'),
                dups=t.get('dups'), payload_bad=t.get('payload_bad'), datagrams=t.get('datagrams'),
                latency_ms={k: lat.get(k) for k in ('n', 'p50', 'p90', 'p99')},
                header_to_first_object_ms={k: head.get(k) for k in ('p50', 'p99')})


def fabric_view(doc, relays):
    """Nodes learned, hash checks and the leaf rule from one peering node's report."""
    own = (doc.get('node') or {}).get('id')
    learned = sorted({n.get('contact') or n.get('node') for n in doc.get('nodes', [])})
    sessions = doc.get('sessions', [])
    adv = sum((s.get('tx_msgs') or {}).get('NODE_INFO_ADV', 0) for s in sessions)
    via_us = [n.get('contact') for n in doc.get('nodes', []) if any(p.get('node') == own for p in n.get('path', []))]
    out = dict(node=(doc.get('node') or {}).get('contact'), learned=learned,
               missing=sorted(set(relays) - set(learned)),
               sessions_up=(doc.get('counters') or {}).get('sessions_up'),
               dial_failures=(doc.get('counters') or {}).get('dial_failures'))
    for kind in ('announces', 'subscribes'):
        rows = doc.get(kind, [])
        out[f'{kind}_hash_ok'] = [sum(1 for r in rows if r.get('hash_ok')), len(rows)]
    out['leaf'] = dict(node_info_sent=adv, paths_through_us=via_us, held=adv == 0 and not via_us)
    return out


def analyze(run_dir):
    run_dir = Path(run_dir)
    meta = json.loads((run_dir / 'meta.json').read_text())
    order = meta['order']
    links = [tuple(p) for p in meta['links']]
    ingest = topology.resolve(meta['scenario'].get('publisher', 'ingest'), order)
    hop = topology.hops(links, ingest)
    opts = meta.get('options') or {}
    floor = 0.5 * (opts.get('object_size') or 1000) * (opts.get('rate') or 30)
    rates = link_rates(run_dir, meta)
    sent = sends(run_dir / 'pub.log')
    back = meta.get('back_publisher')
    # Each publisher's sends, announcement and hops, by the subscriber log prefix that receives its track.
    tracks = {'': dict(publisher=ingest, sent=sent, announced=announced_at(run_dir / 'pub.log'), hops=hop)}
    if back:
        tracks['back-'] = dict(publisher=back, sent=sends(run_dir / 'pub-back.log'),
                               announced=announced_at(run_dir / 'pub-back.log'), hops=topology.hops(links, back))
    out = dict(label=meta['label'], scenario=meta['test']['scenario'], topology=meta['test'].get('topology'),
               links=['-'.join(p) for p in links], relay_image=(meta.get('relay_image') or {}).get('tags'),
               relay_labels=(meta.get('relay_image') or {}).get('labels'), sent=len(sent),
               unfinished=meta.get('unfinished'), leftover_impairments=meta.get('leftover_impairments'),
               options=meta.get('options'), draft=meta.get('draft'), pub_draft=meta.get('pub_draft'),
               sub_draft=meta.get('sub_draft'), link_delays=meta.get('link_delays'))
    if meta.get('outside'):
        out['outside'] = {n: o['host'] for n, o in meta['outside'].items()}
    if back:
        out['sent_back'] = len(tracks['back-']['sent'])
    events = []
    fpath = run_dir / 'faults.jsonl'
    if fpath.is_file():
        events = [json.loads(x) for x in fpath.read_text().splitlines() if x.strip()]
    named = meta.get('named_subscribers') or {}
    life = lifetimes(events)
    subs = {}
    for log in sorted(run_dir.glob('*.log')):
        name = log.stem
        if not name.startswith(('sub-', 'cold-', 'warm-', 'back-')):
            continue
        own = named.get(name[len('sub-'):]) if name.startswith('sub-') else None
        node = own['on'] if own else name.split('-', 1)[1]
        track = tracks['back-' if name.startswith('back-') else '']
        own_sent = track['sent']
        pub_end = max(own_sent.values(), default=0)
        s = subscriber(log)
        row = dict(node=node, publisher=track['publisher'], hops_at_start=track['hops'].get(node), tool=s['summary'],
                   markers={}, **delivery(s, own_sent))
        if own:
            row.update(named=True, expect=own.get('expect', 'complete'), life=life.get(name[len('sub-'):]))
        mk = s['markers']
        due = [t for t in ((row.get('life') or [None, None])[1],
                           mk['connecting'] + s['planned_s'] if 'connecting' in mk and s['planned_s'] else None) if t]
        row['tail_missing'] = cut_short(s, own_sent, min(due)) if due else None
        # Events are judged up to 1 s before the subscriber is due to stop, as in cut_short.
        judged_until = min(due) - 1 if due else float('inf')
        if 'connecting' in mk:
            if 'subscribed' in mk:
                row['markers']['subscribed_ms'] = r3((mk['subscribed'] - mk['connecting']) * 1000)
            if s['arrivals']:
                row['markers']['first_object_ms'] = r3((s['arrivals'][0][0] - mk['connecting']) * 1000)
        if track['announced'] and s['arrivals'] and mk.get('connecting', track['announced']) < track['announced']:
            # A subscriber already waiting when the publisher announced.
            row['markers']['after_announce_ms'] = r3((s['arrivals'][0][0] - track['announced']) * 1000)
        if 'error' in mk:
            row['markers']['error'] = mk['error']
        if events and s['arrivals']:
            row['events'] = []
            for i, ev in enumerate(events):
                t0 = ev.get('t0')
                if t0 is None or (own and not running(row.get('life'), t0)) or t0 >= judged_until:
                    continue
                t_next = events[i + 1]['t0'] if i + 1 < len(events) and events[i + 1].get('t0') else t0 + 30
                win_end = min(t0 + 10, t_next, judged_until)
                gap_ms, gap_end = gaps(s, t0, win_end)
                nominal = 1000 / (meta['options'].get('rate') or 30)
                last_before, first_after = outage(s, t0)
                out_ms = (first_after - last_before) * 1000 if last_before and first_after else 0.0
                if first_after is None:
                    recovery = None
                elif out_ms >= gap_ms and out_ms > 3 * nominal:
                    recovery = r3((first_after - t0) * 1000)
                elif gap_ms > 3 * nominal:
                    recovery = r3((gap_end - t0) * 1000)
                else:
                    recovery = 0.0
                last = s['arrivals'][-1][0]
                alive = running(row.get('life'), win_end) if own else win_end < pub_end - 5
                if alive and any(last + 1 < ts <= win_end for ts in own_sent.values()):
                    recovery = None
                lost = lost_between(s, own_sent, t0 - 0.5, max(win_end, first_after or win_end))
                inwin = delivery(s, own_sent, t0 - 0.5, max(win_end, first_after or win_end))
                before = delivery(s, own_sent, t0 - 5, t0)
                after = delivery(s, own_sent, min(t0 + 2, win_end), win_end)
                row['events'].append(dict(
                    verb=ev['verb'], on=ev.get('on'), peer=ev.get('peer'), metric=ev.get('metric'), sub=ev.get('sub'),
                    side=ev.get('side'),
                    ok=ev.get('ok'), status=ev.get('status'), expect=ev.get('expect'), label=ev.get('label'),
                    subs=ev.get('subs'), gap_bound_ms=ev.get('max_gap_ms', 2 * nominal),
                    phase=phase(own_sent, t0, (meta.get('options') or {}).get('group_size') or 30),
                    max_gap_ms=None if recovery is None else r3(max(gap_ms, out_ms)), recovery_ms=recovery,
                    lost=len(lost), lost_ids=[f'{g}.{o}' for g, o in lost[:20]], dups=inwin['dups'],
                    delivering=any(t0 - 2 <= a[0] <= t0 for a in s['arrivals']),
                    lat_p50_before=before['lat_p50'], lat_p50_after=after['lat_p50']))
        subs[name] = row
    out['subscribers'] = subs
    if events:
        evrows = []
        for ev in events:
            t0 = ev.get('t0')
            row = {k: ev.get(k) for k in ('verb', 'on', 'peer', 'sub', 'metric', 'ok', 'status', 'expect', 'skipped',
                                          'label', 'accept', 'host', 'side')}
            if t0:
                row['phase'] = phase(sent, t0, (meta.get('options') or {}).get('group_size') or 30)
            if t0:
                row['action_ms'] = r3((ev['t1'] - t0) * 1000)
                if rates:
                    for label, (a, b) in (('path_before', (t0 - 1.5, t0 - 0.25)), ('path_after', (t0 + 2, t0 + 4))):
                        edges = carrying(rates, a, b, floor)
                        row[label] = {n: paths_into(n, edges, ingest) for n in order if n != ingest}
            evrows.append(row)
        out['events'] = evrows
    if rates:
        t_start, t_end = meta.get('started', 0) + 3, meta.get('ended', 1e12) - 3
        out['link_kBps'] = {f'{a}>{b}': r3(sum(v for t, v in s_ if t_start <= t <= t_end) /
                                          max(1, sum(1 for t, _ in s_ if t_start <= t <= t_end)) / 1000)
                            for (a, b), s_ in sorted(rates.items())}
        if not events:
            edges = carrying(rates, t_start, t_end, floor)
            out['paths'] = {n: paths_into(n, edges, ingest) for n in order if n != ingest}
            for row in subs.values():
                found = out['paths'].get(row['node'])
                if found and len(found) == 1:
                    row['path_hops'] = found[0].count('>')
    prop = {}
    for n in order:
        samples = polls(run_dir / f'poll-state-{n}.jsonl').get('state', [])
        for ts, body, _ in samples:
            if body:
                try:
                    found = namespaces_in(json.loads(body))
                except ValueError:
                    continue
                if any(ns == meta['namespace'] or ns.startswith(meta['namespace'] + '/') for ns in found):
                    prop[n] = ts
                    break
    sampled = {}
    for f in sorted(run_dir.glob('ns-sample-*.json')):
        doc = json.loads(f.read_text())
        found = any(ns == meta['namespace'] or ns.startswith(meta['namespace'] + '/') for ns in doc['namespaces'])
        sampled[f.stem[len('ns-sample-'):]] = (doc['t'], found)
    if prop or sampled:
        base = prop.get(ingest)
        out['namespace_seen'] = {n: r3((t - base) * 1000) if base else None for n, t in prop.items()}
        out['namespace_sampled'] = {n: {'seen': found, 'at_ms': r3((t - base) * 1000) if base else None}
                                    for n, (t, found) in sampled.items()}
        out['namespace_missing'] = ([n for n in meta.get('namespace_nodes', order) if n not in prop]
                                    + [n for n, (_, found) in sampled.items() if not found])
    slo = meta['test'].get('slo_ms', 500)
    pops = {}
    for f in sorted(run_dir.glob('pop-*.rc')) or sorted(run_dir.glob('pop-*.csv')):
        pops[f.stem] = population(run_dir, f.stem, meta.get('options') or {}, slo)
    if pops:
        out['populations'] = pops
    cost = costs(run_dir, order, sent)
    if cost:
        out['cost'] = cost
    medias = {f.stem: media(run_dir, f.stem) for f in sorted(run_dir.glob('media-*.log'))}
    if medias:
        out['media'] = medias
    fetches = {f.stem: fetched(run_dir, f.stem) for f in sorted(run_dir.glob('fetch-*.log'))}
    if fetches:
        out['fetch'] = fetches
    if meta.get('tuples'):
        out['tuples'] = tuples(run_dir, meta['tuples'])
    peers = {f.stem: peer_node(f, order) for f in sorted(run_dir.glob('peer-*.json'))}
    if peers:
        out['peer_nodes'] = peers
    if meta.get('expect_path'):
        out['path_checks'] = path_checks(run_dir, meta, rates, floor)
    if (meta.get('scenario') or {}).get('expect_links'):
        out['link_checks'] = link_checks(meta, rates, floor)
    for key, fn in (('sessions', peer_sessions), ('announce', announcements), ('config', config_rows)):
        found = fn(run_dir, meta)
        if found is not None:
            out[key] = found
    out['clock'] = clock(run_dir)
    out['verdicts'] = verdicts(out, meta)
    out['mesh'] = mesh_metrics.analyze(run_dir, meta, out, rates)
    return out


def lifetimes(events):
    """{named subscriber: [start, end or None]} on the host clock, from its sub.* events."""
    out = {}
    for ev in events:
        if ev.get('verb') == 'sub.start' and ev.get('t0') is not None:
            out[ev['sub']] = [ev['t0'], None]
        elif ev.get('verb') in ('sub.stop', 'sub.kill') and ev.get('sub') in out:
            out[ev['sub']][1] = ev.get('t0')
    return out


def running(life, t):
    """Whether a named subscriber ran across t: its own start and end are not events it sees."""
    return bool(life) and life[0] < t and (life[1] is None or t < life[1])


def where(ev):
    """An event's target for a check or a report line: a subscriber, a node, or a node pair."""
    if ev.get('sub'):
        return f'{ev["sub"]} on {ev.get("on")}'
    if ev.get('side'):
        return f'{"+".join(ev["side"])} cut off'
    return ev.get('on') if ev.get('peer') is None else f'{ev["on"]}-{ev["peer"]}'


def state_samples(run_dir, meta, node):
    """[(t, sample)] from a relay's peering poll, read by its adapter for the run's track; sample is
    None while its control API did not answer."""
    adapter = adapters.get((meta.get('adapters') or {}).get(node, meta.get('adapter')))
    out, last = [], None
    for t, body, status in polls(Path(run_dir) / f'poll-{node}.jsonl').get('peering', []):
        if status != 200:
            last = None
        elif body is not None:
            try:
                last = adapter.sample(json.loads(body), meta['namespace'], meta.get('track', 'probe'))
            except ValueError:
                last = None
        out.append((t, last))
    return out


def carried(samples, rates, node, t0, t1, floor, blind=()):
    """(carries, source, measure) for [t0, t1]: bytes the relay sent to peers, else data streams open on its
    peer sessions, else its links' send rates; (None, None, None) when nothing tells, as when its links carry
    nothing and one of them (blind) is not measured."""
    win = [s for t, s in samples if t0 <= t <= t1 and s]
    tx = [(t, s['tx_bytes']) for t, s in samples if t0 <= t <= t1 and s and s.get('tx_bytes') is not None]
    if len(tx) >= 2 and tx[-1][0] > tx[0][0]:
        rate = sum(max(0, b - a) for (_, a), (_, b) in zip(tx, tx[1:])) / (tx[-1][0] - tx[0][0])
        return rate >= floor, 'tx_bytes', r3(rate)
    streams = [s['streams'] for s in win if s.get('streams') is not None]
    if streams:
        busy = sum(1 for v in streams if v > 0)
        return 2 * busy >= len(streams), 'streams', f'{busy}/{len(streams)} samples with open streams'
    series = {edge: v for edge, v in rates.items() if edge[0] == node}
    if any(t0 <= t <= t1 for v in series.values() for t, _ in v):
        out = sorted(b for a, b in carrying(series, t0, t1, floor))
        if not out and any(node in p for p in blind):
            return None, None, None
        return bool(out), 'links', out
    return None, None, None


def path_checks(run_dir, meta, rates, floor):
    """Each expect_path window against the relay's state samples (or link rates when its state cannot tell)."""
    rows, cache = [], {}
    base = meta.get('t_zero')
    for exp in meta['expect_path']:
        node = exp['node']
        if node not in cache:
            cache[node] = state_samples(run_dir, meta, node)
        samples = cache[node]
        span = f'{exp["from_s"]:g}-{exp["to_s"]:g} s' + (f' ({exp["label"]})' if exp.get('label') else '')
        t0, t1 = (base + exp['from_s'], base + exp['to_s']) if base else (None, None)
        for key in ('carries', 'subscribed', 'own_subscribe'):
            if key not in exp:
                continue
            want = exp[key]
            what = {'carries': ('carries the track', 'carries no track'),
                    'subscribed': ('holds a fabric subscribe for the track', 'holds no fabric subscribe for the track'),
                    'own_subscribe': ('holds its own fabric subscribe', 'holds no fabric subscribe of its own')}[key]
            row = dict(check=f'path: {node} {what[0 if want else 1]}, {span}', node=node, state=key, want=want)
            if base is None:
                rows.append(dict(row, status='SKIP', reason='no run start time'))
                continue
            if key == 'carries':
                got, source, measure = carried(samples, rates, node, t0, t1, floor, unmeasured(meta))
            else:
                vals = [s[key] for t, s in samples if t0 <= t <= t1 and s and s.get(key) is not None]
                got = None if not vals else (all(vals) if want else any(vals))
                source, measure = ('state', f'{sum(map(bool, vals))}/{len(vals)} samples true') if vals else (None, None)
            if got is None:
                rows.append(dict(row, status='SKIP', reason=f'no {key} samples from {node} in the window'))
                continue
            rows.append(dict(row, status='PASS' if got == want else 'FAIL', source=source, measured=measure))
    return rows


def link_checks(meta, rates, floor):
    """Each expect_links window: whether any directed link carries the track, from the link counters."""
    rows, blind = [], unmeasured(meta)
    base = meta.get('t_zero')
    for exp in meta['scenario']['expect_links']:
        span = f'{exp["from_s"]:g}-{exp["to_s"]:g} s' + (f' ({exp["label"]})' if exp.get('label') else '')
        want = exp['carries']
        row = dict(check=f'links: {"a link carries" if want else "no link carries"} the track, {span}', want=want)
        if base is None:
            rows.append(dict(row, status='SKIP', reason='no run start time'))
            continue
        t0, t1 = base + exp['from_s'], base + exp['to_s']
        if not any(t0 <= t <= t1 for series in rates.values() for t, _ in series):
            rows.append(dict(row, status='SKIP', reason='no link counters in the window'))
            continue
        got = sorted('>'.join(edge) for edge in carrying(rates, t0, t1, floor))
        if not got and blind:
            rows.append(dict(row, status='SKIP', reason='links to outside relays not measured'))
            continue
        rows.append(dict(row, status='PASS' if bool(got) == want else 'FAIL', carrying=got))
    return rows


def peer_sessions(run_dir, meta):
    """Each link's two ends from sessions-<node>.json: each end's row for the other, and every node's identity."""
    docs = {n: json.loads((Path(run_dir) / f'sessions-{n}.json').read_text()) for n in meta['order']
            if (Path(run_dir) / f'sessions-{n}.json').is_file()}
    if not docs:
        return None
    links = []
    for a, b in meta['links']:
        ends = {}
        for x, y in ((a, b), (b, a)):
            doc = docs.get(x) or {}
            rows = doc.get('peers')
            row = None
            if rows is not None:
                mine = sorted((r for r in rows if r.get('peer') == y), key=lambda r: r.get('status') not in CONNECTED)
                row = mine[0] if mine else {}
            ends[x] = dict(peer=y, row=row, skipped='peers_skipped' in doc,
                           reason=doc.get('peers_skipped') or doc.get('peers_error') or 'no peer state')
        links.append(dict(link=f'{a}-{b}', dialer=(meta.get('dialers') or {}).get(f'{a}-{b}', a), ends=ends))
    identity = {n: dict(identity=d.get('identity'), skipped='identity_skipped' in d,
                        reason=d.get('identity_skipped') or d.get('identity_error'))
                for n, d in docs.items()}
    out = dict(links=links, identity=identity)
    if meta.get('outside'):
        out['outside'] = sorted(meta['outside'])
    return out


def announcements(run_dir, meta):
    """What each discovery client was told: per announce publisher, whether and how long after its
    announcement; for a late client, anything still announced under the run's namespace."""
    spec = meta.get('announce')
    if not spec:
        return None
    run_dir = Path(run_dir)
    at = {key: announced_at(run_dir / f'pub-{key}.log') for key in spec}
    clients = {}
    for log in sorted(run_dir.glob('discover-*.log')) + sorted(run_dir.glob('late-*.log')):
        kind, node = log.stem.split('-', 1)
        ready, errors, refused, names, tracks, withdrawn = None, [], [], {}, {}, {}
        for t, ev in discovered(log):
            kind_ = ev.get('event')
            if kind_ == 'ready' and ready is None:
                ready = t
            elif kind_ == 'error':
                refused.append(ev.get('request'))
                errors.append(f'{ev.get("request")}: {ev.get("detail")}'[:200])
            elif kind_ == 'namespace':
                names.setdefault(ev['namespace'], []).append(t)
            elif kind_ == 'publish':
                tracks.setdefault(f'{ev["namespace"]}/{ev["track"]}', []).append(t)
            elif kind_ == 'namespace-done':
                withdrawn.setdefault(ev['namespace'], []).append(t)
        row = dict(node=node, kind=kind, ready=ready is not None, refused=refused, errors=errors,
                   namespaces={k: len(v) for k, v in names.items()}, tracks={k: len(v) for k, v in tracks.items()},
                   withdrawn=sorted(withdrawn))
        if kind == 'discover':
            row['found'] = {}
            for key, a in spec.items():
                seen = names.get(a['namespace']) if a['pub_ns'] else tracks.get(f'{a["namespace"]}/{a["track"]}')
                row['found'][key] = dict(seen=bool(seen), after_announce_ms=r3((min(seen) - at[key]) * 1000)
                                         if seen and at[key] else None)
        else:
            ns = meta['namespace']
            row['left'] = sorted(k for k in [*names, *tracks] if k == ns or k.startswith(ns + '/'))
        clients[log.stem] = row
    return dict(announced={k: at[k] is not None for k in spec}, clients=clients)


def config_rows(run_dir, meta):
    """config-check.json: each validation case's rc and output, each refusal's status, or why a node was skipped."""
    path = Path(run_dir) / 'config-check.json'
    return json.loads(path.read_text()) if path.is_file() else None


def recovers_skip(ev, sub, ingest):
    """Why a recovers verdict does not apply to this subscriber at this node event, or None."""
    if not ev['verb'].startswith('node.'):
        return None
    if ev.get('on') == sub.get('publisher', ingest):
        return "the publisher's relay restarted: the publisher reconnects"
    if ev.get('on') == sub['node']:
        return 'its own relay restarted: the subscriber reconnects'
    return None


def expect(ok, expected):
    """PASS or FAIL against an expected pass; XFAIL or XPASS against an expected failure."""
    if expected == 'fail':
        return 'XPASS' if ok else 'XFAIL'
    return 'PASS' if ok else 'FAIL'


def verdicts(out, meta):
    opts = meta.get('options') or {}
    group = opts.get('group_size') or 30
    scen = meta.get('scenario') or {}
    order = meta['order']
    ingest = topology.resolve(scen.get('publisher', 'ingest'), order)
    res = []
    remote = scen.get('expect_remote')
    if remote and (meta.get('adapters') or {}).get(ingest, meta.get('adapter')) != remote.get('publisher_adapter'):
        remote = None
    for name, s in out['subscribers'].items():
        if s.get('named'):
            if s.get('expect') == 'complete':
                ok = s['unique'] > 0 and s['dups'] == 0 and (s['missing'] or 0) == 0 and not s.get('tail_missing')
                res.append(dict(check=f'{name} complete from its first object', status='PASS' if ok else 'FAIL',
                                objects=s['unique'], missing=s['missing'], dups=s['dups'],
                                tail_missing=s.get('tail_missing')))
        elif not s.get('events'):
            ok = s['unique'] > 0 and s['dups'] == 0 and (s['missing'] or 0) == 0 and not s.get('tail_missing')
            row = dict(check=f'{name} delivered every object once', status='PASS' if ok else 'FAIL',
                       objects=s['unique'], missing=s['missing'], dups=s['dups'], tail_missing=s.get('tail_missing'))
            if remote and s['node'] != ingest:
                row.update(status=expect(ok, 'fail'), defect=remote['defect'])
            res.append(row)
        for ev in s.get('events', []):
            exp = ev.get('expect')
            if ev.get('subs') is not None and name[len('sub-'):] not in ev['subs']:
                continue
            gap = ev['max_gap_ms']
            # No gap: nothing arrived after the event.
            if exp == 'hitless':
                ok = gap is not None and (ev['lost'] or 0) == 0 and ev['dups'] == 0
            elif exp == 'group-loss':
                ok = gap is not None and (ev['lost'] or 0) <= group and ev['dups'] == 0
            elif exp == 'no-gap':
                ok = (ev['lost'] or 0) == 0 and ev['dups'] == 0 and gap is not None and gap <= ev['gap_bound_ms']
            elif exp == 'bounded-gap':
                ok = gap is not None and gap <= ev['gap_bound_ms']
            elif exp == 'recovers':
                ok = ev['recovery_ms'] is not None
            else:
                continue
            at = where(ev) + (f' ({ev["label"]})' if ev.get('label') else '')
            if exp == 'recovers':
                skip = recovers_skip(ev, s, ingest)
                if skip is None and not ev.get('delivering'):
                    continue
                res.append(dict(check=f'{name} {ev["verb"]} {at}: recovers without a reconnect',
                                status='SKIP' if skip else ('PASS' if ok else 'FAIL'), reason=skip, lost=ev['lost'],
                                max_gap_ms=gap, recovery_ms=ev['recovery_ms']))
                continue
            row = dict(check=f'{name} {ev["verb"]} {at}: {exp}', status='PASS' if ok else 'FAIL',
                       lost=ev['lost'], dups=ev['dups'], max_gap_ms=gap)
            if exp in ('no-gap', 'bounded-gap'):
                row['gap_bound_ms'] = ev['gap_bound_ms']
            res.append(row)
    for name, pop in (out.get('populations') or {}).items():
        res.append(dict(check=f'{name}: {pop["target"]} subscribers held the gate', status=expect(pop['ok'], None),
                        good=pop['good'], steady=pop['steady'], p90_max_ms=pop['p90_max_ms'], rc=pop['rc']))
    if out.get('populations') and out.get('link_kBps'):
        payload = (opts.get('object_size') or 1000) * (opts.get('rate') or 30) / 1000
        carrying = {k: v for k, v in out['link_kBps'].items() if v >= 0.5 * payload}
        ok = bool(carrying) and all(v <= 1.6 * payload for v in carrying.values())
        row = dict(check='each link carrying the track carries it once', status=expect(ok, None),
                   payload_kBps=r3(payload), carrying=carrying)
        # A measured link carrying it twice still fails.
        if unmeasured(meta) and (ok or not carrying):
            row.update(status='SKIP', reason='links to outside relays not measured')
        res.append(row)
    for name, m in (out.get('media') or {}).items():
        ok = (m['catalog_ms'] is not None and bool(m['tracks']) and not m['fail']
              and all(int(t['objects'] or 0) > 0 and int(t['dups'] or 0) == 0 for t in m['tracks'].values()))
        res.append(dict(check=f'{name}: catalog and every track after a late join', status=expect(ok, None),
                        catalog_ms=m['catalog_ms']))
        if m.get('fetch_refused'):
            across = name.split('-', 1)[1] != ingest
            place = 'across peering' if across else 'on the publisher relay'
            res.append(dict(check=f'{name}: catalog joining FETCH {place}', response=m['fetch_refused'],
                            status=expect(False, scen.get('expect_across', 'pass') if across else None)))
    for name, f in (out.get('fetch') or {}).items():
        node = name.split('-', 1)[1]
        across = node != ingest
        exp = scen.get('expect_across', 'pass') if across else None
        res.append(dict(check=f'{name}: joining FETCH {"across peering" if across else "on the publisher relay"}',
                        status=expect(f['outcome'] == 'ok', exp), outcome=f['outcome'], response=f['response']))
    for name, t in (out.get('tuples') or {}).items():
        res.append(dict(check=f'{name}: {t["namespace"]} received only its own track',
                        status=expect(t['own'] > 0 and t['foreign'] == 0, None), objects=t['objects'],
                        foreign=t['foreign']))
    for name, pn in (out.get('peer_nodes') or {}).items():
        ends = pn.get('ends', {name: pn}) if 'error' not in pn else {}
        ok = 'error' not in pn and bool(ends) and all(
            not e['missing'] and e['leaf']['held']
            and all(h[0] == h[1] for h in (e['announces_hash_ok'], e['subscribes_hash_ok'])) for e in ends.values())
        res.append(dict(check=f'{name}: learned every relay, every hash checked, stayed a leaf',
                        status=expect(ok, None), error=pn.get('error')))
        dials = (meta.get('peer_dials') or {}).get(name[len('peer-'):], [])
        for end, e in ends.items():
            for t in e.get('tracks', []):
                good = (t['objects'] or 0) > 0 and not t['lost'] and not t['dups'] and not t['payload_bad']
                row = dict(check=f'{name} {end}: {t["track"]} received every object once over peering',
                           status=expect(good, None), objects=t['objects'], lost=t['lost'], dups=t['dups'])
                if remote and dials and ingest not in dials:
                    row.update(status=expect(good, 'fail'), defect=remote['defect'])
                res.append(row)
    if 'namespace_missing' in out:
        res.append(dict(check='namespace reached every relay',
                        status='FAIL' if out['namespace_missing'] else 'PASS', missing=out['namespace_missing']))
    res += out.get('path_checks', [])
    res += out.get('link_checks', [])
    res += event_status(out.get('events', []), meta)
    if out.get('sessions'):
        res += session_verdicts(out['sessions'])
    if out.get('announce'):
        res += announce_verdicts(out['announce'], meta)
    if out.get('config') is not None:
        res += config_verdicts(out['config'])
    return res


def at_outside(ev, meta):
    """An event the harness skipped because it would act at an outside relay; on and peer may name a role."""
    if not ev.get('skipped') or not meta.get('outside'):
        return False
    nodes = set()
    for name in filter(None, (ev.get('on'), ev.get('peer'))):
        try:
            nodes.add(topology.resolve(name, meta.get('order', [])))
        except topology.TopologyError:
            nodes.add(name)
    return bool(nodes & set(meta['outside']))


def event_status(events, meta=None):
    """A peer.* event that sets accept: accepted (2xx) or refused (4xx), as expected. No answer (0) and 5xx are
    neither. An event skipped at an outside relay is a SKIP of its own."""
    res = []
    for ev in events:
        if ev.get('accept') is None and at_outside(ev, meta or {}):
            at = where(ev) + (f' ({ev["label"]})' if ev.get('label') else '')
            res.append(dict(check=f'{ev["verb"]} {at}: applied', status='SKIP', reason=ev['skipped']))
            continue
        if ev.get('accept') is None or not ev['verb'].startswith('peer.'):
            continue
        at = where(ev) + (f' ({ev["label"]})' if ev.get('label') else '')
        row = dict(check=f'{ev["verb"]} {at}: {"accepted" if ev["accept"] else "refused"}', status_code=ev.get('status'))
        if ev.get('skipped'):
            res.append(dict(row, status='SKIP', reason=ev['skipped']))
            continue
        res.append(dict(row, status='PASS' if (ev.get('status') or 0) // 100 == (2 if ev['accept'] else 4) else 'FAIL'))
    return res


def session_verdicts(sessions):
    """Per link: both ends connected, the harness's dialer dialed and the other end accepted, a round trip
    measured and the peer identified at both ends; per end, the peer's node id and contact as the peer
    reports its own. SKIP only where the adapter cannot tell; a relay that did not answer is a FAIL."""
    res = []
    idents = sessions['identity']
    outside = set(sessions.get('outside') or [])
    for link in sessions['links']:
        name, ends = link['link'], link['ends']
        if outside & set(ends):
            res += own_end_verdicts(name, ends, outside)
            continue
        rows = {x: e['row'] for x, e in ends.items()}
        blind = [f'{x}: {e["reason"]}' for x, e in ends.items() if e['row'] is None]
        unread = 'SKIP' if all(e['skipped'] for e in ends.values() if e['row'] is None) else 'FAIL'

        def end_check(check, ok, **fields):
            if blind:
                res.append(dict(check=f'session {name}: {check}', status=unread, reason='; '.join(blind)))
            else:
                res.append(dict(check=f'session {name}: {check}', status='PASS' if ok else 'FAIL', **fields))
        end_check('both ends connected', all(r.get('status') in CONNECTED for r in rows.values() if r is not None),
                  status_seen={x: (r or {}).get('status') for x, r in rows.items()})
        want = {x: 'dialed' if x == link['dialer'] else 'accepted' for x in ends}
        end_check(f'{link["dialer"]} dialed, {next(x for x in ends if x != link["dialer"])} accepted',
                  all((r or {}).get('origin') == want[x] for x, r in rows.items()),
                  origin={x: (r or {}).get('origin') for x, r in rows.items()})
        end_check('a round trip measured at both ends', all(srtt(r) > 0 for r in rows.values()),
                  srtt_us={x: (r or {}).get('srtt_us') for x, r in rows.items()})
        end_check('the peer identified at both ends', all((r or {}).get('identified') is True for r in rows.values()),
                  identified={x: (r or {}).get('identified') for x, r in rows.items()})
        for x, e in ends.items():
            y, row = e['peer'], e['row']
            own = (idents.get(y) or {}).get('identity')
            check = f'session {name}: {x} sees {y}\'s node_id and contact as {y} reports them'
            if row is None or own is None:
                missing = e if row is None else idents.get(y) or {}
                res.append(dict(check=check, status='SKIP' if missing.get('skipped') else 'FAIL',
                                reason=missing.get('reason') or f'no identity from {y}'))
            elif row.get('node_id') is None and row.get('contact') is None:
                res.append(dict(check=check, status='SKIP', reason=f'{x} reports no node_id or contact for its peers'))
            else:
                seen = {k: row.get(k) for k in ('node_id', 'contact')}
                told = {k: own.get(k) for k in ('node_id', 'contact')}
                res.append(dict(check=check, status='PASS' if seen == told else 'FAIL', seen=seen, reported=told))
    return res


def own_end_verdicts(name, ends, outside):
    """A link to an outside relay, judged at the harness's end only: the outside end is not read."""
    own = [x for x in ends if x not in outside]
    if not own:
        return [dict(check=f'session {name}', status='SKIP', reason='a link between two outside relays')]
    x = own[0]
    e, y = ends[x], ends[x]['peer']
    row = e['row']
    checks = ((f'{x} connected', lambda r: r.get('status') in CONNECTED),
              (f'{x} dialed', lambda r: r.get('origin') == 'dialed'),
              (f'a round trip measured at {x}', lambda r: srtt(r) > 0),
              (f'{x} identified the peer', lambda r: r.get('identified') is True))
    res = []
    for check, ok in checks:
        if row is None:
            res.append(dict(check=f'session {name}: {check}', status='SKIP' if e['skipped'] else 'FAIL',
                            reason=e['reason']))
        else:
            res.append(dict(check=f'session {name}: {check}', status='PASS' if ok(row) else 'FAIL',
                            seen={k: row.get(k) for k in ('status', 'origin', 'srtt_us', 'identified')}))
    res.append(dict(check=f'session {name}: {x} sees {y}\'s node_id and contact as {y} reports them', status='SKIP',
                    reason=f'{y} is an outside relay, whose own identity is not read'))
    return res


def srtt(row):
    try:
        return float((row or {}).get('srtt_us'))
    except (TypeError, ValueError):
        return 0.0


def announce_verdicts(ann, meta):
    """Each discovery client told of each announce publisher's name; each late client told of nothing under the
    run's namespace."""
    res = []
    spec = meta['announce']
    for name, c in ann['clients'].items():
        if c['kind'] == 'discover':
            for key, a in spec.items():
                what = (f'namespace {a["namespace"]} (PUBLISH_NAMESPACE)' if a['pub_ns']
                        else f'track {a["namespace"]}/{a["track"]} (PUBLISH)')
                found = c['found'][key]
                res.append(dict(check=f'{name}: told of {what}', status='PASS' if found['seen'] else 'FAIL',
                                after_announce_ms=found['after_announce_ms'], errors=c['errors'] or None))
            continue
        check = f'{name}: nothing announced under {meta["namespace"]} after the publishers ended'
        if not c['ready'] or 'SUBSCRIBE_NAMESPACE' in c['refused']:
            res.append(dict(check=check, status='FAIL', reason='the discovery client did not subscribe to namespaces',
                            errors=c['errors'] or None))
        else:
            res.append(dict(check=check, status='FAIL' if c['left'] else 'PASS', left=c['left']))
    return res


def config_verdicts(rows):
    """One verdict per config case and per refused verb; SKIP for a relay with no config validation."""
    res = []
    for r in rows:
        if r.get('skipped'):
            res.append(dict(check=f'config: {r["node"]} ({r["adapter"]}) validation', status='SKIP',
                            reason=r['skipped']))
            continue
        head = f'config {r["case"]} ({r["node"]})'
        if r.get('error'):
            res.append(dict(check=head, status='FAIL', reason=r['error'], out=r.get('out')))
        elif 'expect_body' in r:
            res.append(dict(check=f'{head}: reports {r["expect_body"]}',
                            status='PASS' if r['body'] == r['expect_body'] else 'FAIL', body=r['body']))
        elif 'expect_status' in r:
            res.append(dict(check=f'{head}: answers {r["expect_status"]}',
                            status='PASS' if r['status'] == r['expect_status'] else 'FAIL', status_code=r['status'],
                            out=r.get('out')))
        else:
            says = r.get('says')
            said = says is None or says in (r.get('out') or '')
            ok = (r['rc'] != 0 if r['expect'] == 'fail' else r['rc'] == 0) and said
            what = {'pass': 'loads', 'warn': 'loads with a warning', 'fail': 'refused'}[r['expect']]
            res.append(dict(check=f'{head}: {what}' + (f' ({says})' if says else ''), status='PASS' if ok else 'FAIL',
                            rc=r['rc'], out=(r.get('out') or '')[-600:]))
    return res


def text(summary):
    """A plain-text table of one run's summary."""
    s = summary
    lines_ = [f'{s["label"]}: {s["scenario"]} on {s["topology"]} ({", ".join(s["links"])}), {s["sent"]} objects sent']
    if s.get('outside'):
        lines_.append('  outside relays (state, CPU and memory not read): '
                      + ', '.join(f'{n} at {h}' for n, h in s['outside'].items()))
    if s.get('pub_draft') is not None and (s['pub_draft'], s['sub_draft']) != (s['draft'], s['draft']):
        lines_.append(f'  MoQT draft: publishers {s["pub_draft"]}, subscribers {s["sub_draft"]}')
    lines_.append(f'  {"subscriber":<12}{"hops":>5}{"objs":>7}{"miss":>6}{"dups":>6}  '
                  f'{"trace p50/p90/p99 ms":<24}{"tool p50/p95/p99 ms":<22}{"jitter":>7}  setup ms (sub/first)')
    for name, r in s['subscribers'].items():
        t = r['tool']
        tl = '/'.join('-' if r[k] is None else f'{r[k]:.3f}' for k in ('lat_p50', 'lat_p90', 'lat_p99'))
        tool = '/'.join('-' if t.get(k) is None else f'{t[k]:.1f}' for k in ('lat_p50', 'lat_p95', 'lat_p99'))
        mk = r['markers']
        setup = f'{mk.get("subscribed_ms", "-")}/{mk.get("first_object_ms", "-")}'
        if 'after_announce_ms' in mk:
            setup += f' ({mk["after_announce_ms"]} after the announcement)'
        hops = r.get('path_hops', r['hops_at_start'])
        miss = f'{r["missing"]}+{r["tail_missing"]}' if r.get('tail_missing') else str(r['missing'])
        lines_.append(f'  {name:<12}{str(hops):>5}{r["unique"]:>7}{miss:>6}{r["dups"]:>6}  '
                      f'{tl:<24}{tool:<22}{t.get("jitter_ms", "-")!s:>7}  {setup}')
        for ev in r.get('events', []):
            lost = f' {ev["lost_ids"]}' if ev.get('lost_ids') else ''
            if ev.get('label'):
                lines_.append(f'      [{ev["label"]}; at {ev.get("phase")}]')
            lines_.append(f'      {ev["verb"]:<12} {where(ev)}: gap {ev["max_gap_ms"]} ms, lost {ev["lost"]}{lost}, '
                          f'dups {ev["dups"]}, recovery {ev["recovery_ms"]} ms, p50 {ev["lat_p50_before"]} -> '
                          f'{ev["lat_p50_after"]} ms')
    for ev in s.get('events', []):
        at = where(ev)
        if ev.get('label'):
            at += f' [{ev["label"]}; at {ev.get("phase")}]'
        lines_.append(f'  event {ev["verb"]} {at} metric={ev.get("metric")} ok={ev["ok"]} '
                      f'status={ev["status"]} took {ev.get("action_ms")} ms; paths {ev.get("path_before")} -> '
                      f'{ev.get("path_after")}')
    if s.get('link_kBps'):
        lines_.append(f'  link send kB/s: {s["link_kBps"]}')
    if s.get('mesh'):
        m, lat = s['mesh'], s['mesh']['latency']
        lines_.append(f'  mesh {m["cell"]}: latency p50/p99/p99.9/max {lat["p50"]}/{lat["p99"]}/{lat["p999"]}/'
                      f'{lat["max"]} ms, {m["per_hop"]["b_ms"]} ms per hop, wire efficiency {m["wire"]["efficiency"]}, '
                      f'carried twice on {m["wire"]["dup_links"]}')
    if s.get('paths'):
        lines_.append(f'  paths carrying the track: {s["paths"]}')
    for name, p in (s.get('populations') or {}).items():
        lines_.append(f'  {name}: target {p["target"]}, {p["good"]}/{p["steady"]} steady samples at the gate, '
                      f'p90 max {p["p90_max_ms"]} ms, rx min {p["rx_mbps_min"]} Mbps, exit {p["rc"]}')
    if s.get('cost'):
        lines_.append("  CPU cores mean/peak and peak memory over the publisher's sends:")
        for name, c in s['cost'].items():
            mem = '-' if c['mem_peak_mib'] is None else f'{c["mem_peak_mib"]:.0f}'
            lines_.append(f'    {name:<12}{c["cores_mean"]:.2f}/{c["cores_peak"]:.2f} cores {mem:>7} MiB  '
                          f'({c["basis"]})')
    for name, m in (s.get('media') or {}).items():
        refused = f'; catalog joining FETCH refused ({m["fetch_refused"]})' if m.get('fetch_refused') else ''
        lines_.append(f'  {name}: catalog {m["catalog_ms"]} ms, first frames {m["first_frame_ms"]}, tracks {m["tracks"]}'
                      f'{refused}')
    for name, t in (s.get('tuples') or {}).items():
        lines_.append(f'  {name}: {t["namespace"]} on {t["node"]}: {t["objects"]} objects, {t["foreign"]} of the '
                      'other track')
    for name, f in (s.get('fetch') or {}).items():
        lines_.append(f'  {name}: {f["outcome"]}{" (fetch stream seen)" if f["stream"] else ""} {f["response"] or ""}')
    for name, pn in (s.get('peer_nodes') or {}).items():
        if 'error' in pn:
            lines_.append(f'  {name}: no report ({pn["error"]})')
            continue
        for end, e in pn.get('ends', {'': pn}).items():
            label = f'{name} {end}'.strip()
            lines_.append(f'  {label}: learned {e["learned"]}, announces hash_ok {e["announces_hash_ok"][0]}/'
                          f'{e["announces_hash_ok"][1]}, subscribes {e["subscribes_hash_ok"][0]}/'
                          f'{e["subscribes_hash_ok"][1]}, NODE_INFO sent {e["leaf"]["node_info_sent"]}, '
                          f'paths through it {e["leaf"]["paths_through_us"]}, sessions up {e["sessions_up"]}')
            for t in e.get('tracks', []):
                lat = t['latency_ms']
                lines_.append(f'    {t["track"]}: {t["objects"]} objects, lost {t["lost"]}, dups {t["dups"]}, '
                              f'payload_bad {t["payload_bad"]}, latency p50/p90/p99 {lat["p50"]}/{lat["p90"]}/'
                              f'{lat["p99"]} ms, header to first object p50 {t["header_to_first_object_ms"]["p50"]} ms')
            for t in e.get('published', []):
                lines_.append(f'    published {t["track"]}: {t["objects"]} objects')
    for name, c in ((s.get('announce') or {}).get('clients') or {}).items():
        found = ', '.join(f'{k} {v["after_announce_ms"]} ms after its announcement' if v['seen'] else f'{k} not seen'
                          for k, v in (c.get('found') or {}).items())
        lines_.append(f'  {name}: ready {c["ready"]}, namespaces {c["namespaces"]}, tracks {c["tracks"]}, '
                      f'withdrawn {c["withdrawn"]}' + (f'; {found}' if found else ''))
    for r in s.get('config') or []:
        if 'rc' in r:
            tail = (r.get('out') or '').strip().splitlines()[-1:] or ['']
            lines_.append(f'  config {r["case"]} ({r["node"]}): exit {r["rc"]}: {tail[0][:140]}')
        elif 'status' in r:
            lines_.append(f'  config {r["case"]} ({r["node"]}): status {r["status"]}')
    if s.get('clock'):
        lines_.append(f'  clock budget {s["clock"]["budget_us"]} us: {s["clock"]["hosts"]}')
    if 'namespace_seen' in s:
        lines_.append(f'  namespace seen (ms after ingest): {s["namespace_seen"]}; sampled once: '
                      f'{s.get("namespace_sampled")}; missing {s["namespace_missing"]}')
    for v in s['verdicts']:
        lines_.append(f'  {v["status"]:<6}{v["check"]}' + (f' (known: {v["defect"]})' if v.get('defect') else ''))
    return '\n'.join(lines_)


def main(paths):
    """Analyze each run folder (or every run under a folder); 1 when any verdict failed."""
    status = 0
    for arg in paths:
        arg = Path(arg)
        runs = [arg] if (arg / 'meta.json').is_file() else sorted(m.parent for m in arg.glob('*/meta.json'))
        for run in runs:
            if json.loads((run / 'meta.json').read_text()).get('partial'):
                print(f'{run}: still running or cut short (partial meta.json); skipped', file=sys.stderr)
                continue
            summary = analyze(run)
            (run / 'summary.json').write_text(json.dumps(summary, indent=1) + '\n')
            print(text(summary))
            print()
            if any(v['status'] in ('FAIL', 'XPASS') for v in summary['verdicts']):
                status = 1
    return status
