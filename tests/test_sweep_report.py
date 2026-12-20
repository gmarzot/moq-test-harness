import calendar
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / 'tests/fixtures/sweep'
spec = importlib.util.spec_from_file_location('sweep_report', ROOT / 'bin/sweep-report.py')
sr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sr)


def sample(t, busy, net, proc_ticks=None, comm=None, udp_err=0):
    """One load-monitor.py snapshot after t seconds of constant load.

    busy: per-CPU busy fractions; net: (rx_bytes, rx_pkts, tx_bytes, tx_pkts) per second;
    proc_ticks: relay process ticks per second; comm: (ticks/s, threads, rss_bytes)."""
    cpus = [(round(f * 100 * t), round((1 - f) * 100 * t)) for f in busy]
    line = lambda name, u, i: f'{name} {u} 0 0 {i} 0 0 0 0 0 0'  # noqa: E731
    cpu = '\n'.join([line('cpu', sum(u for u, _ in cpus), sum(i for _, i in cpus))] +
                    [line(f'cpu{k}', u, i) for k, (u, i) in enumerate(cpus)])
    rb, rp, tb, tp = (round(x * t) for x in net)
    netdev = ('Inter-|   Receive |  Transmit\n face |bytes packets\n'
              f'  eth0: {rb} {rp} 0 0 0 0 0 0 {tb} {tp} 0 0 0 0 0 0\n    lo: 9 9 0 0 0 0 0 0 9 9 0 0 0 0 0 0\n')
    snmp = ('Udp: InDatagrams NoPorts InErrors OutDatagrams RcvbufErrors SndbufErrors\n'
            f'Udp: 0 0 0 0 {udp_err * t} 0\n')
    s = dict(t_wall=T0 + t, monotonic=1000.0 + t, errors=[], cpu=cpu, netdev=netdev, snmp=snmp)
    if proc_ticks is not None:
        s['process'] = dict(pid=42, name='moqx', state='S', ticks=proc_ticks * t, start_ticks=7,
                            rss_bytes=3 * 2**30, cpu=0)
    if comm:
        s['comm'] = dict(ticks=comm[0] * t, threads=comm[1](t), rss_bytes=comm[2], count=2)
    return s


T0 = calendar.timegm((2026, 11, 4, 17, 8, 20))


def write_monitor(path, host, pid, samples):
    lines = [dict(type='metadata', hostname=host, clock_ticks=100, pid=pid, comm=[])] + samples + [dict(type='end')]
    path.write_text('\n'.join(json.dumps(x) for x in lines) + '\n')


def relay_series(n):
    return [sample(t, [0.95, 0.5, 0.5, 0.5], (1.25e8, 1e5, 1.25e9, 1e6), proc_ticks=200, udp_err=1)
            for t in range(n)]


def load_series(n, threads):
    return [sample(t, [0.4, 0.6], (1.25e9, 1e6, 1e7, 1e4), comm=(150, threads, 2 * 2**30)) for t in range(n)]


class SweepReport(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_dir(self, name, tool, logs, n, threads=lambda t: 10):
        d = self.tmp / name
        d.mkdir()
        for i, log in enumerate(logs):
            shutil.copy(FIX / log, d / f'sub{i}.log')
            write_monitor(d / f'telemetry-sub{i}.jsonl', f'load-{"ab"[i]}', 0, load_series(n, threads))
        write_monitor(d / 'telemetry-relay.jsonl', 'relay', 42, relay_series(n))
        (d / 'sweep-point.json').write_text(json.dumps(dict(
            run=name, tool=tool, build='pgo', shape='1080p', env=dict(THREADS='60', LATENCY_MS='500'))))
        (d / 'run.txt').write_text('threads=60 relay_cpus=default subscribers_per_host=5000\n')
        return d

    def test_adaptive_rows_parse(self):
        rows = sr.sub_rows(FIX / 'adaptive-sub0.log')
        self.assertEqual(len(rows), 15)
        self.assertEqual(rows[0], {'t': 160, 'subs': 1000, 'target_gbps': 2.0, 'rx_gbps': 2.0, 'mean_ms': 100.0,
                                   'p90_ms': 200.0, 'loss_pct': 0.0, 'action': 'ramp'})

    def test_adaptive_run(self):
        # Sub threads grow by 100/s: 500 subscribers per box per 5 s row over the first row.
        self.run_dir('aio-pgo60-2b-1080', 'aio', ['adaptive-sub0.log', 'adaptive-sub1.log'], 31,
                     threads=lambda t: 10 + 100 * t)
        ds, skipped = sr.report(self.tmp)
        self.assertEqual(skipped, [])
        self.assertEqual(len(ds['latency']), 15)
        self.assertEqual(ds['latency'][0], {
            'run': 'aio-pgo60-2b-1080', 'run_name': 'PGO+LTO, 60 threads, 2 load boxes, 1080p, 500 ms', 't_s': 160,
            'subs': 2000, 'p90_worst_ms': 200.0, 'mean_worst_ms': 100.0, 'target_gbps': 4.0,
            'rx_reported_gbps': 4.2, 'loss_pct': 0.0})
        self.assertEqual(len(ds['sut']), 6)
        s = ds['sut'][0]
        self.assertEqual((s['t_s'], s['subs'], s['moqx_cores'], s['moqx_tx_gbps'], s['moqx_tx_mpps']),
                         (0, 0, 2.0, 10.0, 1.0))
        self.assertEqual((s['relay_rx_kpps'], s['relay_tx_kpps'], s['relay_busiest_cpu_pct'], s['relay_rss_gb']),
                         (100.0, 1000.0, 95.0, 3.0))
        self.assertAlmostEqual(s['relay_busy_pct'], 61.25, delta=0.06)
        self.assertEqual((s['udp_buf_errors'], s['loadbox_busy_max_pct'], s['loadbox_busiest_cpu_pct']), (5, 50.0, 60.0))
        self.assertEqual(len(ds['loadgen']), 10)
        self.assertEqual(ds['loadgen'][0], {
            'run': 'aio-pgo60-2b-1080', 'box': 'load-a', 't_s': 5, 'subs': 500, 'cores': 1.5, 'mcores_per_sub': 3.0,
            'rss_gb': 2.0, 'mb_per_sub': 4.1, 'nic_rx_gbps': 10.0, 'cores_per_gbps': 0.15, 'busy_pct': 50.0,
            'busiest_cpu_pct': 60.0})
        run = ds['runs'][0]
        # Plateau: table rows within 5% of the peak (2500), 180 s to 300 s.
        self.assertEqual((run['subs_plateau'], run['p90_median_ms'], run['limit']), (2438, 360.0, 'relay'))
        self.assertEqual((run['moqx_tx_gbps'], run['moqx_cores'], run['udp_buf_errors'], run['mbps_per_sub']),
                         (10.0, 2.0, 30, 4.3))
        self.assertEqual((run['tool'], run['moqx_threads'], run['load_boxes'], run['threshold_ms']),
                         ('aiomoqt adaptive_bench', 60, 2, 500))

    def test_efficiency_per_core(self):
        d = self.run_dir('aio-pgo60-2b-1080', 'aio', ['adaptive-sub0.log', 'adaptive-sub1.log'], 31,
                         threads=lambda t: 10 + 100 * t)
        (d / 'run.txt').write_text('threads=4 relay_cpus=4-7 subscribers_per_host=5000\n')
        run = sr.report(self.tmp)[0]['runs'][0]
        self.assertEqual({k: run[k] for k in ('relay_cpus', 'subs_per_core', 'mbps_per_core', 'relay_rss_gb',
                                              'relay_mb_per_sub')},
                         {'relay_cpus': 4, 'subs_per_core': 1219, 'mbps_per_core': 5000, 'relay_rss_gb': 3.0,
                          'relay_mb_per_sub': 1.26})

    def hold_run(self, *sustained):
        d = self.run_dir('aio-pgo60-2b-1080', 'aio', ['adaptive-sub0.log', 'adaptive-sub1.log'], 31,
                         threads=lambda t: 10 + 100 * t)
        for i, line in enumerate(sustained):
            with (d / f'sub{i}.log').open('a') as f:
                f.write(f'  Sustained:   {line}\n')
        pt = json.loads((d / 'sweep-point.json').read_text())
        pt['env'].update(HOLD='20', CONFIRM='30')
        (d / 'sweep-point.json').write_text(json.dumps(pt))
        return sr.report(self.tmp)[0]['runs'][0]

    def test_hold_run_sums_the_hosts_that_held(self):
        run = self.hold_run('1200 subs, held 95 s, p90 max 410 ms, 0 objects lost',
                            '1125 subs, held 60 s, p90 max 455 ms, 0 objects lost')
        self.assertEqual({k: run[k] for k in ('hold_s', 'subs_sustained', 'sustained_held_s', 'sustained_p90_max_ms',
                                              'sustained_hosts')},
                         {'hold_s': 20.0, 'subs_sustained': 2325, 'sustained_held_s': 60, 'sustained_p90_max_ms': 455,
                          'sustained_hosts': [1200, 1125]})
        # Relay egress stays at 10 Gbps on 2 cores, so the held window costs that at 2325 subscribers.
        self.assertEqual((run['subs_per_core'], run['mbps_per_core']), (1162, 5000))

    def test_hold_run_counts_only_when_every_host_held(self):
        for lines in (('1200 subs, held 95 s, p90 max 410 ms, 0 objects lost', 'not demonstrated'),
                      ('1200 subs, held 95 s, p90 max 410 ms, 0 objects lost',
                       '1125 subs, held 20 s, p90 max 455 ms, 0 objects lost')):
            run = self.hold_run(*lines)
            self.assertEqual((run['subs_sustained'], run['subs_per_core'], run['p90_median_ms']), (None, None, None))
            shutil.rmtree(self.tmp / 'aio-pgo60-2b-1080')

    def join_run(self, searcher, relay_log=''):
        d = self.run_dir('aio-pgo60-2b-1080', 'aio', ['adaptive-sub0.log', 'adaptive-sub1.log'], 31,
                         threads=lambda t: 10 + 100 * t)
        with (d / 'sub0.log').open('a') as f:
            f.writelines(f'  {line}\n' for line in searcher)
        (d / 'relay.log').write_text(relay_log)
        return sr.report(self.tmp)[0]

    TRIAL = ('Join trial:  B={} {}, {}/{} joined within 1000 ms, SUBSCRIBE_OK p50/p99 3/{} ms, '
             'first object p50/p99 40/{} ms, burst {} ms')

    def test_join_search_rows_and_confirmed_batch(self):
        ds = self.join_run([self.TRIAL.format(5, 'passed', 5, 5, 9, 80, 120), self.TRIAL.format(8, 'passed', 8, 8, 12, 95, 140),
                            self.TRIAL.format(12, 'failed (joins late)', 10, 12, 30, 1400, 1600),
                            self.TRIAL.format(10, 'passed', 10, 10, 15, 300, 380),
                            'Join burst:  10 subscribers at once (confirmed 3x)'])
        run = ds['runs'][0]
        self.assertEqual({k: run[k] for k in ('join_burst', 'join_burst_confirmed', 'join_burst_floor', 'relay_crashed')},
                         {'join_burst': 10, 'join_burst_confirmed': 3, 'join_burst_floor': False, 'relay_crashed': False})
        self.assertEqual([(r['batch'], r['passed'], r['joined'], r['first_p99_ms'], r['burst_ms']) for r in ds['joins']],
                         [(5, True, 5, 80, 120), (8, True, 8, 95, 140), (12, False, 10, 1400, 1600), (10, True, 10, 300, 380)])
        self.assertEqual(ds['joins'][2]['reason'], 'joins late')

    def test_burst_rate_from_the_confirmed_burst(self):
        ds = self.join_run([self.TRIAL.format(12, 'failed (joins late)', 10, 12, 30, 1400, 1600),
                            *(self.TRIAL.format(10, 'passed', 10, 10, 15, 300, ms) for ms in (380, 500, 400)),
                            self.TRIAL.format(8, 'passed', 8, 8, 12, 95, 100),
                            'Join burst:  10 subscribers at once (confirmed 3x)'])
        self.assertEqual(ds['runs'][0]['burst_rate_per_s'], 25)
        self.assertIsNone(ds['runs'][0]['join_rate_per_s'])

    def test_join_burst_at_a_cap_is_a_floor_and_a_crash_is_flagged(self):
        ds = self.join_run([self.TRIAL.format(5, 'passed', 5, 5, 9, 80, 120), 'Join burst:  5 subscribers at once (confirmed 3x) (pool-limited)'],
                           relay_log='*** Signal 11 (SIGSEGV) (0x0) received by PID 1\nSegmentation fault (core dumped)\n')
        run = ds['runs'][0]
        self.assertEqual((run['join_burst'], run['join_burst_floor'], run['relay_crashed']), (5, True, True))

    def test_a_clean_sigterm_is_not_a_crash(self):
        ds = self.join_run([], relay_log='*** Aborted at 1794172406 ***\n*** Signal 15 (SIGTERM) (0x363433) received by PID 1\n')
        self.assertFalse(ds['runs'][0]['relay_crashed'])

    def test_join_burst_not_demonstrated(self):
        ds = self.join_run(['Join burst:  not demonstrated (relay did not recover after B=5)'])
        run = ds['runs'][0]
        self.assertEqual((run['join_burst'], run['join_burst_note'], ds['joins']), (None, 'relay did not recover after B=5', []))
        self.assertIsNone(run['burst_rate_per_s'])

    RATE_TRIAL = ('Join trial:  R={}/s for 30 s {}, {}/{} joined within 1000 ms, {} of {} picked, '
                  'SUBSCRIBE_OK p50/p99 3/9 ms, first object p50/p99 40/{} ms')

    def test_sustained_join_rate_rows_and_confirmed_rate(self):
        ds = self.join_run([self.RATE_TRIAL.format(50, 'passed', 1500, 1500, 1500, 1500, 300),
                            self.RATE_TRIAL.format(75, 'failed (joins late or failed)', 2000, 2250, 2250, 2250, 1400),
                            self.RATE_TRIAL.format(62, 'failed (joiners short)', 1700, 1700, 1700, 1860, 500),
                            *(self.RATE_TRIAL.format(56, 'passed', 1680, 1680, 1680, 1680, 420) for _ in range(3)),
                            'Join rate:   56/s sustained for 30 s over 800 viewers, 5040 new sessions, '
                            'first object p50/p99 40/430 ms (confirmed 3x)'])
        run = ds['runs'][0]
        self.assertEqual({k: run[k] for k in ('join_rate_per_s', 'join_rate_window_s', 'join_rate_audience', 'join_rate_sessions',
                                               'join_rate_first_p99_ms', 'join_rate_confirmed', 'join_rate_floor', 'join_burst')},
                         {'join_rate_per_s': 56, 'join_rate_window_s': 30.0, 'join_rate_audience': 800, 'join_rate_sessions': 5040,
                          'join_rate_first_p99_ms': 430, 'join_rate_confirmed': 3, 'join_rate_floor': False, 'join_burst': None})
        self.assertEqual([(r['rate_per_s'], r['passed'], r['reason'], r['joined'], r['picked'], r['planned'], r['first_p99_ms'])
                          for r in ds['join_rates'][:3]],
                         [(50, True, '', 1500, 1500, 1500, 300), (75, False, 'joins late or failed', 2000, 2250, 2250, 1400),
                          (62, False, 'joiners short', 1700, 1700, 1860, 500)])
        self.assertEqual((len(ds['join_rates']), ds['joins']), (6, []))

    def test_join_rate_at_a_cap_is_a_floor_and_not_demonstrated_keeps_why(self):
        ds = self.join_run(['Join rate:   15/s sustained for 30 s over 40 viewers, 1350 new sessions, '
                            'first object p50/p99 30/60 ms (confirmed 3x) (pool-limited)'])
        run = ds['runs'][0]
        self.assertEqual((run['join_rate_per_s'], run['join_rate_floor']), (15, True))
        shutil.rmtree(self.tmp / 'aio-pgo60-2b-1080')
        ds = self.join_run(['Join rate:   not demonstrated (relay did not recover after R=9/s)'])
        run = ds['runs'][0]
        self.assertEqual((run['join_rate_per_s'], run['join_rate_note']), (None, 'relay did not recover after R=9/s'))

    def test_cpu_count(self):
        self.assertEqual([sr.cpu_count(s) for s in ('4-7', '2-5,8', '0', 'default')], [4, 5, 1, None])

    def test_moqperf_run(self):
        self.run_dir('mp-pgo60-2b-1080', 'mp', ['moqperf-sub0.log', 'moqperf-sub1.log'], 11)
        ds, skipped = sr.report(self.tmp)
        self.assertEqual(skipped, [])
        self.assertEqual(len(ds['sut']), 2)
        a, b = ds['sut']
        self.assertEqual((a['subs'], a['mp_lat_avg_ms'], a['mp_lat_max_ms'], a['mp_rx_gbps'], a['mp_resets']),
                         (4000, 29.1, 520.0, 7.5, 2230))
        self.assertEqual((b['mp_lat_max_ms'], b['mp_resets'], b['mp_failures']), (540.0, 2350, 0))
        self.assertEqual([(x['box'], x['subs']) for x in ds['loadgen']],
                         [('load-a', 2000), ('load-b', 2000)] * 2)
        run = ds['runs'][0]
        self.assertEqual((run['subs_plateau'], run['mp_lat_max_median_ms'], run['resets_total'], run['limit']),
                         (4000, 540.0, 2350, 'relay'))
        self.assertEqual((run['tool'], run['p90_median_ms'], run['loss_pct_max']),
                         ('moqx perf (moqperf_test_client)', None, None))

    def test_identity_change_drops_relay_rows(self):
        d = self.run_dir('aio-pgo60-2b-1080', 'aio', ['adaptive-sub0.log', 'adaptive-sub1.log'], 31,
                         threads=lambda t: 10 + 100 * t)
        rows = [json.loads(x) for x in (d / 'telemetry-relay.jsonl').read_text().splitlines()]
        for r in rows[16:-1]:
            r['process']['start_ticks'] = 8  # relay restarted
        (d / 'telemetry-relay.jsonl').write_text('\n'.join(map(json.dumps, rows)))
        ds, _ = sr.report(self.tmp)
        self.assertEqual([x['t_s'] for x in ds['sut']], [0, 5, 15, 20, 25])

    def test_point_from_name_without_sweep_point(self):
        d = self.run_dir('aio-reg60-2b-720', 'aio', ['adaptive-sub0.log'], 11)
        (d / 'sweep-point.json').unlink()
        (d / 'run.txt').write_text('== adaptive vs moqx/mvfst draft 18  600s  subs=5000 over 1 host(s)  pub on client:2'
                                   '  shape 720p\nthreads=60 relay_cpus=default\n')
        pt = sr.point(d)
        self.assertEqual((pt['tool'], pt['build'], pt['shape'], pt['threads'], pt['load_boxes']),
                         ('aio', 'reg', '720p', 60, 1))

    def test_cli_writes_datasets(self):
        self.run_dir('mp-pgo60-2b-1080', 'mp', ['moqperf-sub0.log', 'moqperf-sub1.log'], 11)
        out = self.tmp / 'out'
        subprocess.run([sys.executable, str(ROOT / 'bin/sweep-report.py'), str(self.tmp), '-o', str(out)],
                       check=True, capture_output=True)
        for k in ('runs', 'latency', 'sut', 'loadgen'):
            self.assertIsInstance(json.loads((out / f'{k}.json').read_text()), list)


if __name__ == '__main__':
    unittest.main()
