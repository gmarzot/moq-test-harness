"""Relay cost: process and container sampling, the cost table, and population sizes set by the test."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(ROOT / 'remote' / 'fabric'))
import config  # noqa: E402
from fabric import adapter as adapters  # noqa: E402
from fabric import report  # noqa: E402
from fabric.docker import DockerFabric  # noqa: E402
from test_fabric_checks import drive, fabric_run  # noqa: E402
from test_fabric_vm import fabric as vm_fabric  # noqa: E402

spec = importlib.util.spec_from_file_location('fabric_poll', ROOT / 'remote' / 'fabric' / 'fabric-poll.py')
fabric_poll = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fabric_poll)


class InspectHost:
    """A local host whose docker inspect knows the relay and client containers."""
    local = True

    def __init__(self, ids):
        self.ids, self.calls = ids, []

    def sh(self, script, check=True, timeout=None):
        self.calls.append(script)
        out = ''.join(f'/{c} {i}\n' for c, i in self.ids.items()) if script.startswith('docker inspect') else ''
        return type('R', (), {'stdout': out, 'returncode': 0})()


class Sampling(unittest.TestCase):
    def test_each_adapter_names_its_process(self):
        self.assertEqual({n: adapters.get(n).process for n in ('moqx-peering', 'laps', 'aiomoqt-relay')},
                         {'moqx-peering': 'moqx', 'laps': 'lapsRelay', 'aiomoqt-relay': 'aiomoqt-relay'})

    def test_vm_monitor_sums_the_relay_process(self):
        fab, log = vm_fabric()
        fab.telemetry('t', 60)
        mon = {t: s for t, s in log if 'load-monitor.py' in s}
        self.assertIn('--comm moqx ', mon['r1'])
        self.assertNotIn('--comm', mon['load-1'])

    def test_docker_samples_every_relay_and_client_container_on_the_host(self):
        fab = DockerFabric(config.load_deployment('docker-fabric-example'))
        fab.host = InspectHost({fab.relay('r1'): 'a1', fab.relay('r2'): 'a2', fab.client('client'): 'c1'})
        fab.cgroups('lbl', 70)
        cmd = fab.host.calls[-1]
        self.assertIn('setsid python3 bin/fabric-poll.py --cgroup r1=a1 --cgroup r2=a2 --cgroup client=c1 ', cmd)
        self.assertIn('--interval 1 --duration 70 --out results/lbl/cgroup.jsonl', cmd)

    def test_no_containers_no_sampler(self):
        fab = DockerFabric(config.load_deployment('docker-fabric-example'))
        fab.host = InspectHost({})
        fab.cgroups('lbl', 70)
        self.assertEqual(len(fab.host.calls), 1)

    def test_cgroup_reads_cpu_and_anonymous_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / 'docker' / 'abc'
            d.mkdir(parents=True)
            (d / 'cpu.stat').write_text('usage_usec 2500000\nuser_usec 2000000\n')
            (d / 'memory.stat').write_text('anon 1048576\nfile 4096\nanon_thp 0\n')
            dirs = fabric_poll.CGROUP_DIRS
            fabric_poll.CGROUP_DIRS = (f'{tmp}/system.slice/docker-{{}}.scope', f'{tmp}/docker/{{}}')
            try:
                self.assertEqual(fabric_poll.cgroup('abc'), [2500000, 1048576])
                self.assertIsNone(fabric_poll.cgroup('gone'))
            finally:
                fabric_poll.CGROUP_DIRS = dirs


class Usage(unittest.TestCase):
    def test_mean_peak_and_memory(self):
        series = [(t, 0.5 * t, 100 * 2**20 + t) for t in range(11)]
        self.assertEqual(report.usage(series, 0, 10), dict(cores_mean=0.5, cores_peak=0.5, mem_peak_mib=100.0))

    def test_a_restart_counts_from_zero_and_a_gap_is_not_used(self):
        series = [(0, 10.0, None), (1, 11.0, None), (2, None, None), (3, 0.0, None), (4, 2.0, None), (5, 0.5, None),
                  (6, 1.0, None)]
        u = report.usage(series, 0, 6)
        self.assertEqual(u['cores_mean'], round((1 + 2 + 0.5 + 0.5) / 6, 3))
        self.assertEqual(u['cores_peak'], 2.0)
        self.assertIsNone(u['mem_peak_mib'])

    def test_window_and_too_few_samples(self):
        series = [(t, float(t), None) for t in range(10)]
        self.assertEqual(report.usage(series, 3, 5)['cores_mean'], 1.0)
        self.assertIsNone(report.usage(series, 20, 30))


def monitor(path, host, rows):
    lines = [dict(type='metadata', hostname=host, clock_ticks=100, pid=0, comm=['moqx'])] + rows
    path.write_text(''.join(json.dumps(r) + '\n' for r in lines))


def cpu_line(busy, idle):
    return f'cpu  {busy} 0 0 {idle} 0 0 0 0 0 0\ncpu0 {busy} 0 0 {idle} 0 0 0 0 0 0\n'


class Costs(unittest.TestCase):
    def test_process_host_and_container_over_the_sends(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            monitor(d / 'monitor-r1.jsonl', 'h1', [dict(t_wall=100 + i, monotonic=i, cpu=cpu_line(1000 + 50 * i, 0),
                                                        comm=dict(ticks=25 * i, rss_bytes=(40 + i) * 2**20, threads=4,
                                                                  count=1)) for i in range(6)])
            monitor(d / 'monitor-load-1.jsonl', 'h2', [dict(t_wall=100 + i, monotonic=i, cpu=cpu_line(5 * i, 25 * i),
                                                            comm=dict(ticks=0, rss_bytes=0, threads=0, count=0))
                                                       for i in range(6)])
            (d / 'cgroup.jsonl').write_text(''.join(json.dumps(dict(t=100 + i, name='cgroup', cg={'r2': [
                250000 * i, 2**30]})) + '\n' for i in range(6)))
            cost = report.costs(d, ['r1', 'r2', 'r3'], {(0, i): 100 + i for i in range(6)})
        self.assertEqual(list(cost), ['r1', 'r2', 'load-1'])
        self.assertEqual(cost['r1'], dict(basis='process', cores_mean=0.25, cores_peak=0.25, mem_peak_mib=45.0))
        self.assertEqual(cost['r2'], dict(basis='container', cores_mean=0.25, cores_peak=0.25, mem_peak_mib=1024.0))
        self.assertEqual(cost['load-1'], dict(basis='host', cores_mean=0.75, cores_peak=0.75, mem_peak_mib=None),
                         'one CPU idle a quarter of the time, whatever its ticks show')
        text = report.text(dict(label='t', scenario='s', topology='line', links=[], sent=6, subscribers={},
                                verdicts=[], cost=cost))
        self.assertIn("  CPU cores mean/peak and peak memory over the publisher's sends:", text)
        self.assertIn('    r1          0.25/0.25 cores      45 MiB  (process)', text)
        self.assertIn('    load-1      0.75/0.75 cores       - MiB  (host)', text)

    def test_a_line_cut_short_is_left_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'monitor-r1.jsonl'
            monitor(path, 'h1', [dict(t_wall=100 + i, cpu=cpu_line(1000, 0),
                                      comm=dict(ticks=25 * i, rss_bytes=2**20, threads=4, count=1)) for i in range(6)])
            path.write_text(path.read_text() + '{"t_wall": 106, "cpu": "cp')
            cost = report.costs(Path(tmp), ['r1'], {(0, i): 100 + i for i in range(6)})
        self.assertEqual(cost['r1']['cores_mean'], 0.25)


class Subs(unittest.TestCase):
    def test_the_test_sets_each_population(self):
        run = fabric_run('egress-fanout', subs=1500, seconds=90)
        run.dir = '/fabric/results/t'
        launched = []
        run.launch = lambda name, argv, where=None, limit_s=None, pidfile=None: launched.append((name, argv))
        run.populations(30)
        argv = launched[0][1]
        self.assertEqual(argv[argv.index('--subs') + 1], 1500)

    def test_the_scenario_size_otherwise(self):
        run = fabric_run('egress-fanout', seconds=90)
        launched = drive(run, 'stream')
        argv = next(a for n, a in launched if n.startswith('pop-'))
        self.assertEqual(argv[argv.index('--subs') + 1], 200)

    def test_subs_needs_a_population(self):
        with self.assertRaisesRegex(config.ConfigError, 'subs sets the size of a population'):
            fabric_run('steady', subs=100)

    def test_suite_checks_it(self):
        tests = config.load_suite('example-fanout-step').fabric_tests
        self.assertEqual([(t['scenario'], t['subs'], t['suffix']) for t in tests],
                         [('egress-fanout', n, str(n)) for n in (500, 1000, 2000, 4000)])
        with self.assertRaisesRegex(config.ConfigError, 'subs'):
            config.Suite('x', dict(test=[dict(type='fabric', scenario='egress-fanout', seconds=60, subs=0)]))


if __name__ == '__main__':
    unittest.main()
