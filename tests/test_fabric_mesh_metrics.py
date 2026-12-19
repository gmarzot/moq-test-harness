"""Mesh grading metrics: latency, per-hop fit, wire efficiency, event convergence, quiescence, storms and control."""
import json
from pathlib import Path
import statistics
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
from fabric import adapter as adapters  # noqa: E402
from fabric import mesh_metrics  # noqa: E402
from fabric import report  # noqa: E402

T = 100.0
STEP = 0.25
P = 10000  # payload bytes/s: 1000-byte objects at 10/s


def write_run(folder, order=('r1', 'r2', 'r3'), links=(('r1', 'r2'), ('r2', 'r3')), subs=(), seconds=40,
              lat=None, tx=None, events=(), cores=None, polls=None, **meta):
    """A run folder: the publisher's sends from T at 10/s, a reference subscriber on each relay in subs receiving
    object k sent at t after lat(node, k, t) ms (None: lost; a tuple: arrival time), each relay's link counters
    at tx((src, dst), t) bytes/s in 1000-byte packets, faults, container CPU at cores(node, t) and peering polls
    {node: [(t, body)]}."""
    folder.mkdir(parents=True)
    addr = [{'pair': [a, b], a: f'10.77.{k}.11', b: f'10.77.{k}.12'} for k, (a, b) in enumerate(links, 1)]
    (folder / 'meta.json').write_text(json.dumps(dict(dict(
        label='m', order=list(order), links=[list(p) for p in links], namespace='fab-m',
        scenario={'publisher': 'ingest'}, test={'scenario': 'mesh-test', 'topology': 'line'},
        options={'rate': 10, 'group_size': 10, 'object_size': 1000}, addressing={'links': addr},
        adapters={n: 'aiomoqt-relay' for n in order}, adapter='aiomoqt-relay', started=T - 1,
        ended=T + seconds + 1), **meta)))
    sends = [(T + k / 10, k) for k in range(seconds * 10)]
    (folder / 'pub.log').write_text(''.join(f'{t:.6f} x TRACE: MOQT send: object {k // 10}.{k % 10} alias=0 1000 '
                                            'bytes\n' for t, k in sends))
    for node in subs:
        rows = []
        for t, k in sends:
            ms = (lat or (lambda *a: 1.0))(node, k, t)
            if ms is not None:
                at = ms[0] if isinstance(ms, tuple) else t + ms / 1000
                rows.append((at, f'x TRACE: MOQT stream(3): object {k // 10}.{k % 10} alias=0 1013 bytes status=0'))
        head = [(T - 0.5, '  Connecting...'), (T - 0.4, "  Subscribed to 'fab-m/probe', receiving...")]
        (folder / f'sub-{node}.log').write_text(''.join(f'{t:.6f} {x}\n' for t, x in head + sorted(rows)))
    if events:
        (folder / 'faults.jsonl').write_text(''.join(json.dumps(dict(e, t1=e['t0'] + 0.01) if 't0' in e else e) + '\n'
                                                           for e in events))
    if tx:
        for n in order:
            ends = {f'eth{j}': (a['pair'][0] if a['pair'][1] == n else a['pair'][1], a[n])
                    for j, a in enumerate((a for a in addr if n in a['pair']), 1)}
            out = [{'t': T - 1.5, 'name': 'ifaddr', 'body': {d: ip for d, (_, ip) in ends.items()}}]
            cum = dict.fromkeys(ends, 0.0)
            for k in range(int((seconds + 2) / STEP)):
                t = T - 1 + k * STEP
                for d, (peer, _) in ends.items():
                    cum[d] += tx((n, peer), t) * STEP if k else 0.0
                out.append({'t': t, 'name': 'netdev', 'dev': {d: [0, 0, cum[d], cum[d] / 1000] for d in ends}})
            (folder / f'poll-net-{n}.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in out))
    if cores:
        used, rows = dict.fromkeys(order, 0.0), []
        for k in range(seconds + 2):
            t = T - 1 + k
            for n in order:
                used[n] += cores(n, t) if k else 0.0
            rows.append({'t': t, 'cg': {n: [used[n] * 1e6, 64 * 2**20] for n in order}})
        (folder / 'cgroup.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
    for n, rows in (polls or {}).items():
        (folder / f'poll-{n}.jsonl').write_text(''.join(json.dumps({'t': t, 'name': 'peering', 'status': 200,
                                                                    'body': json.dumps(b)}) + '\n' for t, b in rows))


def summary(**kw):
    with tempfile.TemporaryDirectory() as tmp:
        write_run(Path(tmp) / 'run', **kw)
        return report.analyze(Path(tmp) / 'run')


def mesh(**kw):
    return summary(**kw)['mesh']


def steady(edges, rate=P):
    return lambda e, t: rate if e in edges else 0.0


class Latency(unittest.TestCase):
    def test_every_reference_subscriber_pooled(self):
        base = {'r1': 1.0, 'r2': 3.0, 'r3': 5.0}
        s = summary(subs=('r1', 'r2', 'r3'), seconds=20,
                    lat=lambda n, k, t: 50.0 if (n, k) == ('r3', 100) else base[n])
        m = s['mesh']
        self.assertIn('mesh moq-fabric/aiomoqt-relay: latency p50/p99/p99.9/max 3.0/5.0/', report.text(s))
        lat = m['latency']
        self.assertEqual((lat['n'], lat['p50'], lat['p90'], lat['max']), (600, 3.0, 5.0, 50.0))
        vals = sorted([1.0] * 200 + [3.0] * 200 + [5.0] * 199 + [50.0])
        self.assertAlmostEqual(lat['p999'], report.pct(vals, 99.9), places=2)
        self.assertAlmostEqual(lat['jitter_ms'], statistics.pstdev([0.0] * 595 + [45.0, -45.0]), places=2)
        self.assertEqual((m['mesh'], m['cell'], m['media_off']), ('moq-fabric', 'moq-fabric/aiomoqt-relay', False))

    def test_jitter_is_the_spread_of_consecutive_differences(self):
        m = mesh(subs=('r2',), seconds=10, lat=lambda n, k, t: 1.0 + k % 2)
        self.assertAlmostEqual(m['latency']['jitter_ms'], 1.0, places=2)


class PerHop(unittest.TestCase):
    LINE = dict(order=('r1', 'r2', 'r3', 'r4'), links=(('r1', 'r2'), ('r2', 'r3'), ('r3', 'r4')),
                tx=steady({('r1', 'r2'), ('r2', 'r3'), ('r3', 'r4')}),
                link_delays={'r1-r2': 0.5, 'r2-r3': 0.5, 'r3-r4': 0.5})

    def test_three_hop_counts_fit_a_line(self):
        hops = {'r2': 1, 'r3': 2, 'r4': 3}
        m = mesh(subs=('r2', 'r3', 'r4'), lat=lambda n, k, t: 1.0 + 2 * hops[n], **self.LINE)
        self.assertEqual(m['per_hop'], dict(a_ms=1.0, b_ms=2.0, r2=1.0, points=[[1, 3.0], [2, 5.0], [3, 7.0]],
                                            fwd_ms=1.5))
        self.assertEqual(m['stretch'], dict(max=1.0, by_node={'r2': 1.0, 'r3': 1.0, 'r4': 1.0}))
        self.assertEqual((m['wire']['tree_links'], m['wire']['efficiency'], m['wire']['dup_links']), (3, 1.0, []))

    def test_one_hop_count_fits_nothing(self):
        m = mesh(subs=('r2',), **self.LINE)
        self.assertEqual((m['per_hop']['b_ms'], m['per_hop']['r2'], m['per_hop']['fwd_ms']), (None, None, None))
        self.assertEqual(m['per_hop']['points'], [[1, 1.0]])


class Wire(unittest.TestCase):
    def test_a_link_carrying_twice_lowers_efficiency(self):
        m = mesh(subs=('r3',), tx=lambda e, t: {('r1', 'r2'): 1.05 * P, ('r2', 'r3'): 2.1 * P}.get(e, 0.0))
        w = m['wire']
        self.assertEqual((w['payload_Bps'], w['tree_links'], w['dup_links']), (P, 2, ['r2>r3']))
        self.assertAlmostEqual(w['carried_Bps'], 3.15 * P, delta=1)
        self.assertAlmostEqual(w['efficiency'], 1.575, places=3)
        self.assertAlmostEqual(m['steady']['wire_pps'], 3.15 * P / 1000, places=2)

    def test_quiet_time_and_bytes_above_the_baseline(self):
        def tx(e, t):
            k = round((t - T) / STEP)
            return 1000 + 30 * ((k * 7) % 5 - 2) + (5000 if T + 30 < t <= T + 32 else 0)
        m = mesh(links=(('r1', 'r2'),), order=('r1', 'r2'), tx=tx, media_off=True,
                 events=[dict(verb='link.close', on='r1', peer='r2', t0=T + 30, label='burst')])
        ev = m['events'][0]
        self.assertTrue(m['media_off'])
        self.assertAlmostEqual(m['steady']['wire_Bps'], 2000, delta=10)
        self.assertAlmostEqual(ev['wire_bytes'], 20000, delta=200)
        self.assertAlmostEqual(ev['wire_pkts'], 20, delta=0.2)
        self.assertEqual(ev['T_quiet_ms'], 2000.0)
        self.assertFalse(ev['storm'])
        self.assertEqual((ev['T_path_ms'], ev['dup_ms'], ev['affected'], ev['T_svc_ms']), (None, None, [], None))
        self.assertEqual((m['latency']['n'], m['latency']['p50'], m['per_hop']['b_ms']), (0, None, None))


class Storm(unittest.TestCase):
    def test_storm_when_the_rate_stays_high_or_keeps_growing(self):
        def tx(e, t):
            if T + 30 < t <= T + 45:
                return 30000
            if T + 60 < t:
                return 10000 + 800 * (t - T - 60)
            return 10000
        m = mesh(links=(('r1', 'r2'),), order=('r1', 'r2'), seconds=75, tx=tx,
                 events=[dict(verb='link.flap', on='r1', peer='r2', t0=T + t, label=label)
                         for t, label in ((30, 'high'), (45, 'settles'), (60, 'grows'))])
        self.assertTrue(m['media_off'])
        storms = {e['label']: e['storm'] for e in m['events']}
        self.assertEqual(storms, {'high': True, 'settles': False, 'grows': True})
        high = m['events'][0]
        self.assertAlmostEqual(high['rate_end_Bps'], 60000, delta=1)
        self.assertLess(m['events'][2]['rate_end_Bps'], 40000)


class Events(unittest.TestCase):
    def test_service_convergence_recovered_and_not(self):
        def lat(n, k, t):
            if n == 'r3' and T + 20 <= t < T + 21:
                return (T + 21.005,)
            if n == 'r3' and t >= T + 40:
                return None
            return 5.0
        m = mesh(subs=('r2', 'r3'), seconds=60, lat=lat,
                 events=[dict(verb='link.down', on='r2', peer='r3', t0=T + 20.05, label='held'),
                         dict(verb='link.down', on='r2', peer='r3', t0=T + 40.05, label='cut', phase=0.5)])
        held, cut = m['events']
        self.assertEqual((held['index'], held['affected'], held['not_recovered']), (0, ['sub-r2', 'sub-r3'], []))
        self.assertAlmostEqual(held['T_svc_ms'], 955.0, places=1)
        self.assertEqual((held['lost_sum'], held['dups_sum']), (0, 0))
        self.assertAlmostEqual(held['lat_excess_ms_s'], 450.0, places=1)
        self.assertEqual((cut['not_recovered'], cut['T_svc_ms'], cut['phase']), (['sub-r3'], None, 0.5))
        self.assertEqual((cut['lost_max'], cut['lost_sum']), (101, 101))
        self.assertAlmostEqual(held['gap_max_ms'], 1100.0, places=1)
        self.assertIsNone(cut['gap_max_ms'])

    def test_restoration_of_subscribers_cut_off_before(self):
        def lat(n, k, t):
            return None if n == 'r3' and T + 20 <= t < T + 31 else 5.0
        m = mesh(subs=('r2', 'r3'), seconds=60, lat=lat,
                 events=[dict(verb='partition', side=['r3'], t0=T + 20.05),
                         dict(verb='heal', side=['r3'], t0=T + 30.05)])
        cut, heal = m['events']
        self.assertEqual((cut['restored'], cut['T_restore_ms']), ([], None))
        self.assertEqual((heal['affected'], heal['restored'], heal['not_restored']), (['sub-r2'], ['sub-r3'], []))
        self.assertAlmostEqual(heal['T_restore_ms'], 955.0, delta=40)

    def test_subscribers_that_must_reconnect_are_not_counted(self):
        m = mesh(subs=('r2', 'r3'), events=[dict(verb='node.stop', on='r3', t0=T + 20.05)])
        self.assertEqual(m['events'][0]['affected'], ['sub-r2'])

    TRIANGLE = dict(links=(('r1', 'r2'), ('r1', 'r3'), ('r2', 'r3')), subs=('r3',))

    def test_path_settles_after_the_new_path_starts(self):
        def tx(e, t):
            if e == ('r1', 'r3'):
                return P if t <= T + 20 else 0.0
            return P if e in (('r1', 'r2'), ('r2', 'r3')) and t > T + 21 else 0.0
        m = mesh(tx=tx, events=[dict(verb='link.down', on='r1', peer='r3', t0=T + 20)], **self.TRIANGLE)
        ev = m['events'][0]
        self.assertEqual((ev['T_path_ms'], ev['dup_ms'], ev['dup_bytes']), (1250.0, 0.0, 0.0))

    def test_make_before_break_counts_duplicate_time_and_bytes(self):
        def tx(e, t):
            if e == ('r1', 'r3'):
                return P if t <= T + 21 else 0.0
            return P if e in (('r1', 'r2'), ('r2', 'r3')) and t > T + 20 else 0.0
        m = mesh(tx=tx, events=[dict(verb='peer.metric', on='r1', peer='r3', t0=T + 20)], **self.TRIANGLE)
        ev = m['events'][0]
        self.assertEqual((ev['T_path_ms'], ev['dup_ms']), (1250.0, 1000.0))
        self.assertAlmostEqual(ev['dup_bytes'], P, delta=1)

    def test_cpu_above_the_baseline_and_resources(self):
        m = mesh(cores=lambda n, t: 1.5 if n == 'r1' and T + 30 < t <= T + 34 else 0.5,
                 events=[dict(verb='node.freeze', on='r2', t0=T + 30)])
        self.assertAlmostEqual(m['events'][0]['cpu_s'], 4.0, places=2)
        r = m['resources']
        self.assertAlmostEqual(r['relay_cores_peak_max'], 1.5, places=2)
        self.assertEqual(r['relay_mem_mib_peak_max'], 64.0)


class Control(unittest.TestCase):
    EV = [dict(verb='link.close', on='r1', peer='r2', t0=T + 30)]

    def polls(self):
        return {'r1': [(T + k, {'ctrl': [2 * k + (50 if k > 32 else 0), 100 * k]}) for k in range(42)]}

    def test_counters_from_the_adapter_hook(self):
        class Counting(adapters.Adapter):
            def control_counters(self, doc):
                return tuple(doc['ctrl'])
        with mock.patch.object(adapters, 'get', lambda name: Counting()):
            ev = mesh(events=self.EV, polls=self.polls())['events'][0]
        self.assertAlmostEqual(ev['ctrl_msgs'], 50, places=3)
        self.assertAlmostEqual(ev['ctrl_bytes'], 0, places=3)

    def test_no_hook_no_counters(self):
        with mock.patch.object(adapters, 'get', lambda name: adapters.Adapter()):
            ev = mesh(events=self.EV, polls=self.polls())['events'][0]
        self.assertEqual((ev['ctrl_msgs'], ev['ctrl_bytes']), (None, None))


class Packets(unittest.TestCase):
    def test_packet_rates_beside_byte_rates(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = [dict(t_wall=100 + i, nft={'out': {'r2': [1000 * i, 3 * i]}}) for i in range(3)]
            (Path(tmp) / 'monitor-r1.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
            meta = dict(order=['r1', 'r2'], provider='vm')
            self.assertEqual(report.link_rates(tmp, meta)[('r1', 'r2')][-1], (102, 1000.0))
            self.assertEqual(report.link_rates(tmp, meta, packets=True)[('r1', 'r2')][-1], (102, 3.0))


class Missing(unittest.TestCase):
    def test_nothing_recorded_gives_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / 'run'
            write_run(run, events=[dict(verb='link.down', on='r1', peer='r2', t0=T + 5)])
            for f in run.iterdir():
                if f.name not in ('meta.json', 'faults.jsonl'):
                    f.unlink()
            m = report.analyze(run)['mesh']
        self.assertEqual(m['latency'], dict(n=0, p50=None, p90=None, p99=None, p999=None, max=None, jitter_ms=None))
        self.assertEqual(m['steady'], dict(wire_Bps=None, wire_pps=None))
        self.assertEqual((m['wire']['carried_Bps'], m['wire']['efficiency'], m['stretch']['max']), (None, None, None))
        self.assertEqual(set(m['resources'].values()), {None})
        ev = m['events'][0]
        self.assertEqual({k for k, v in ev.items() if v not in (None, [])}, {'index', 'verb', 'on', 'peer', 't0'})
        self.assertEqual((m['window_s'], m['quiet_s']), (10.0, 2.0))

    def test_an_event_without_a_host_time(self):
        m = mesh(subs=('r2',), events=[dict(verb='peer.metric', on='r1', peer='r2', skipped='unsupported')])
        self.assertEqual((m['events'][0]['affected'], m['events'][0]['T_svc_ms']), ([], None))

    def test_cell_of_mixed_adapters(self):
        meta = dict(adapters={'r1': 'moqx-peering', 'r2': 'laps', 'r3': 'laps'}, mesh='mosh')
        self.assertEqual(mesh_metrics.cell(meta), 'mosh/mixed:laps+moqx-peering')
        self.assertEqual(mesh_metrics.cell(dict(adapter='laps')), 'moq-fabric/laps')


if __name__ == '__main__':
    unittest.main()
