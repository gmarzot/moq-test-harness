import csv
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


report = module('report', 'bin/fixed-load-report.py')
monitor = module('monitor', 'remote/load-monitor.py')
telemetry = module('telemetry', 'lib/telemetry.py')


def row(t, rx=20, p90=10):
    return dict(t_wall=t, target_subs=10, active_subs=10, target_mbps=20,
                rx_mbps=rx, p90_ms=p90, latency_known=1, loss_pct=0)


class Reporting(unittest.TestCase):
    def verdict(self, mutate=lambda rows: rows, complete=True):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for i in range(3):
                folder = root / f'sub{i}'
                folder.mkdir()
                rows = mutate([row(t) for t in range(0, 61, 5)])
                with (folder / 'loadreport.csv').open('w') as f:
                    w = csv.DictWriter(f, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)
                (root / f'sub{i}.log').write_text('duration cap reached (60s)' if complete else 'crashed')
            result = subprocess.run([sys.executable, str(ROOT / 'bin/fixed-load-report.py'), d,
                                     '--hosts', '3', '--subs', '30', '--duration', '60'], capture_output=True)
            return result.returncode, json.loads((root / 'combined.json').read_text())

    def test_good_run(self):
        self.assertEqual(self.verdict()[0], 0)

    def test_silent_receivers_fail_despite_active_and_zero_loss(self):
        self.assertEqual(self.verdict(lambda rows: [dict(r, rx_mbps=0) for r in rows])[0], 1)

    def test_high_latency_fails_despite_duration_cap(self):
        code, result = self.verdict(lambda rows: [dict(r, p90_ms=100000) for r in rows])
        self.assertEqual(code, 1); self.assertEqual(result['healthy_samples'], 0)

    def test_missing_duration_fails(self):
        self.assertEqual(self.verdict(complete=False)[0], 1)

    def test_sparse_samples_fail(self):
        self.assertEqual(self.verdict(lambda rows: rows[::4])[0], 1)

    def test_whole_timestamp_span_is_bounded(self):
        rows = [[row(10)], [row(8)], [row(12)]]
        self.assertEqual(list(report.combine(rows, 2.5)), [])
        self.assertEqual(list(report.combine(rows, 5))[0]['sample_spread_s'], 4)

    def test_no_sample_reuse(self):
        self.assertEqual(len(list(report.combine([[row(0), row(1)], [row(0)]]))), 1)

    def test_cpu_identity_change_is_not_negative_utilization(self):
        a = monitor.snapshot(0)
        b = dict(a, monotonic=a['monotonic']+1)
        a['process'] = dict(pid=1, start_ticks=1, ticks=500, rss_bytes=1)
        b['process'] = dict(pid=1, start_ticks=2, ticks=10, rss_bytes=1)
        self.assertEqual(telemetry.rates(a, b, 100)['process_cores'], '')
        b['process'] = dict(a['process'], ticks=700)
        self.assertEqual(telemetry.rates(a, b, 100)['process_cores'], 2)

    def test_host_cpu_is_wall_time_less_idle_not_the_ticks(self):
        """Forwarding on two CPUs: idle for 40 and 90 of 100 ticks, with 2 ticks seen busy in all."""
        def stat(t):
            return f'cpu  0 0 {2 * t} {130 * t} 0 0 0 0\ncpu0 0 0 {2 * t} {40 * t} 0 0 0 0\ncpu1 0 0 0 {90 * t} 0 0 0 0\n'
        a = dict(monitor.snapshot(0), monotonic=0.0, cpu=stat(0))
        r = telemetry.rates(a, dict(a, monotonic=1.0, cpu=stat(1)), 100)
        self.assertAlmostEqual(r['host_busy_pct'], 35.0)
        self.assertAlmostEqual(r['hottest_cpu_pct'], 60.0)
        self.assertAlmostEqual(telemetry.busy_seconds(dict(a, monotonic=1.0, cpu=stat(1)), 100) - telemetry.busy_seconds(a, 100), 0.7)

    def test_run_snapshots(self):
        with tempfile.TemporaryDirectory() as d:
            def snap(name, text):
                (Path(d) / name).write_text(text)
                return telemetry.snapshot(Path(d) / name)
            a, b = snap('a', '0 0 0 2 10.00\n0 0\n0 0\n'), snap('b', '1320 1300 50 2 20.00\n420 400\n900 900\n')
            self.assertEqual(telemetry.snapshot_seconds(a, b), 10.0)
            self.assertEqual([round(x, 6) for x in telemetry.snapshot_busy(a, b)], [35.0, 60.0])
            old = snap('c', '0 0 0 2\n0 0\n0 0\n'), snap('d', '2000 1300 50 2\n1000 400\n1000 900\n')
            self.assertEqual([round(x, 6) for x in telemetry.snapshot_busy(*old)], [35.0, 60.0], 'files without an uptime')
            self.assertEqual(telemetry.snapshot_busy(None, b), (None, None))
            self.assertIsNone(telemetry.snapshot(Path(d) / 'missing'))
            self.assertIsNone(snap('empty', ''))

    def test_nic_allowance_counters(self):
        text = """NIC statistics:
     tx_timeout: 0
     bw_in_allowance_exceeded: 3
     pps_allowance_exceeded: 7
     conntrack_allowance_available: 900
     queue_0_tx_cnt: 12
"""
        self.assertEqual(monitor.allowance_counters(text), dict(bw_in_allowance_exceeded=3, pps_allowance_exceeded=7))
        a = dict(monitor.snapshot(0), nic_allowance=dict(pps_allowance_exceeded=7))
        b = dict(a, monotonic=a['monotonic'] + 1, nic_allowance=dict(pps_allowance_exceeded=10))
        self.assertEqual(telemetry.rates(a, b, 100)['nic_allowance_exceeded_delta'], 3)
        self.assertEqual(telemetry.allowance_deltas([a, b]), dict(pps_allowance_exceeded=3))
        self.assertEqual(telemetry.allowance_deltas([dict(t=1)]), {})


if __name__ == '__main__':
    unittest.main()
