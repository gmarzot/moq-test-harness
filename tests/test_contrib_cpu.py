"""Contribution runs: per-container CPU over the measurement window."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
from contrib import cpu, lanes, profiles, report, run, sources, spec, topology  # noqa: E402
from contrib import docker as contrib_docker  # noqa: E402
from types import SimpleNamespace  # noqa: E402

SHA = 'ab' * 32
MSFTS = dict(pub_cc='bbr', relay_cc='bbr2', timing='none')


def make_test(**over):
    data = dict(type='contribution', lanes=['moqt-aiomoqt-msfts'], profiles=['transcontinental'])
    data.update(over)
    return spec.Test(data, 'test', {})


def stat(usage, user, system):
    return f'usage_usec {usage}\nuser_usec {user}\nsystem_usec {system}\nnr_periods 0\n'


class CpuStat(unittest.TestCase):
    def test_sample_script_reads_cgroup_files_and_skips_unreadable(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'docker-aaa.scope').mkdir()
            Path(d, 'docker-aaa.scope', 'cpu.stat').write_text(stat(1500000, 1000000, 500000))
            with mock.patch.object(cpu, 'CGROUP_PATHS', (d + '/docker-{id}.scope/cpu.stat',)):
                script = cpu.sample_cmd({'mbc-r1-relay': 'aaa', 'mbc-r1-gone': 'bbb'})
            out = subprocess.run(['sh', '-c', script], capture_output=True, text=True, env={'PATH': '/usr/bin:/bin'}).stdout
        s = cpu.parse_sample(out)
        self.assertIsInstance(s['t_ns'], int)
        self.assertEqual(s['procs'], {'mbc-r1-relay': dict(usage_usec=1500000, user_usec=1000000, system_usec=500000,
                                                           method='host')})

    def test_ids(self):
        self.assertEqual(cpu.parse_ids('/mbc-r1-relay abc\n/mbc-r1-sub def\n\n'), {'mbc-r1-relay': 'abc', 'mbc-r1-sub': 'def'})
        self.assertIn("docker inspect -f '{{.Name}} {{.Id}}' a b", cpu.ids_cmd(['a', 'b']))

    def test_window_delta_and_cores(self):
        start = dict(t_ns=10_000_000_000, procs={'c-pub': dict(usage_usec=1_000_000, user_usec=800_000, system_usec=200_000, method='host'),
                                                 'c-relay': dict(usage_usec=0, user_usec=0, system_usec=0, method='host'),
                                                 'c-gone': dict(usage_usec=5, user_usec=5, system_usec=0, method='host')})
        end = dict(t_ns=30_000_000_000, procs={'c-pub': dict(usage_usec=9_000_000, user_usec=6_000_000, system_usec=3_000_000, method='host'),
                                               'c-relay': dict(usage_usec=4_000_000, user_usec=3_000_000, system_usec=1_000_000, method='exec'),
                                               'c-v2': dict(usage_usec=2_000_000, user_usec=2_000_000, system_usec=0, method='host'),
                                               'c-v3': dict(usage_usec=6_000_000, user_usec=5_000_000, system_usec=1_000_000, method='host')})
        roles = {'c-pub': ('aiomoqt-pub', 'publisher'), 'c-relay': ('relay', 'relay'), 'c-gone': ('tap-in', 'probes'),
                 'c-v2': ('viewer2', 'viewers'), 'c-v3': ('viewer3', 'viewers'), 'c-none': ('ss-src', 'probes')}
        rec = cpu.window(start, end, roles)
        self.assertEqual(rec['window_s'], 20.0)
        self.assertEqual(rec['methods'], ['exec', 'host'])
        self.assertEqual(rec['procs']['aiomoqt-pub'], dict(role='publisher', method='host', usage_s=8.0, user_s=5.2,
                                                           system_s=2.8, cores=0.4))
        self.assertEqual(rec['procs']['viewer2'], dict(role='viewers', method='host', usage_s=2.0, user_s=2.0,
                                                       system_s=0.0, cores=0.1, late=True))
        self.assertEqual(rec['procs']['tap-in'], dict(role='probes', missing=True))
        self.assertNotIn('ss-src', rec['procs'])
        self.assertEqual(rec['roles'], {'publisher': dict(usage_s=8.0, cores=0.4, n=1), 'relay': dict(usage_s=4.0, cores=0.2, n=1),
                                        'viewers': dict(usage_s=8.0, cores=0.4, n=2)})
        c = cpu.compact(rec)
        self.assertEqual(c, dict(window_s=20.0, cores=dict(publisher=0.4, relay=0.2, viewers=0.4), viewers=dict(n=2, max=0.3)))
        self.assertEqual(cpu.text(c), ', cpu pub/relay/sub 0.4/0.2/-, 2 viewers 0.4 (max 0.3) cores')

    def test_unavailable(self):
        self.assertFalse(cpu.window(dict(t_ns=1, procs={}), dict(t_ns=1, procs={}), {})['available'])
        self.assertFalse(cpu.window(dict(t_ns=1, procs={}), dict(t_ns=2, procs={}), {'c': ('x', 'relay')})['available'])
        self.assertEqual(cpu.compact(cpu.unavailable('no')), dict(available=False, reason='no'))
        self.assertIsNone(cpu.compact(None))
        self.assertEqual(cpu.text(cpu.compact(cpu.unavailable('no'))), '')

    def test_docker_looks_ids_up_once(self):
        dep = SimpleNamespace(host='local', subnet='10.79.0.0/16', name='dep')
        prov = contrib_docker.DockerContrib(dep)
        calls = []

        def sh(script, check=True, timeout=300):
            calls.append(script)
            return SimpleNamespace(stdout='/a idA\n/b idB\n' if 'inspect' in script else 'T 1\n', returncode=0)
        prov.sh = sh
        self.assertEqual(prov.cpu_stat(['a', 'b']), 'T 1\n')
        prov.cpu_stat(['a', 'b'])
        self.assertEqual(sum('inspect' in c for c in calls), 1)
        self.assertIn('docker-idA.scope', calls[1])

    def test_run_line_and_summary(self):
        s = dict(label='r1', lane='moqt-aiomoqt-loc', profile='p', variant={}, verdict='OK', frames={},
                 cpu=dict(window_s=20.0, cores=dict(publisher=0.4, relay=0.2, subscriber=0.3)))
        self.assertIn(', cpu pub/relay/sub 0.4/0.2/0.3 cores  OK', report.line(s))
        s.pop('cpu')
        self.assertNotIn('cpu', report.line(s))
        with tempfile.TemporaryDirectory() as d:
            meta = dict(label='r1', lane='srt', variant={}, profile_id='lan', repeat=0, placement='last-mile',
                        source=dict(tier='mpeg2-20m'), seconds=10, rtt_ms=1, budgets_ms=[200],
                        cpu=dict(available=False, reason='not available on the vm provider'))
            Path(d, 'meta.json').write_text(json.dumps(meta))
            out = report.analyze(d)
        self.assertEqual(out['cpu'], dict(available=False, reason='not available on the vm provider'))


class Clock:
    """time for run.py: sleep advances monotonic."""

    def __init__(self):
        self.t = 100.0

    def monotonic(self):
        return self.t

    def time(self):
        return 1.7e9 + self.t

    def sleep(self, d):
        self.t += d


class FakeEmu:
    anchored = False

    def __getattr__(self, name):
        return lambda *a, **k: {'counters': {}, 'qdisc_stats': [], 'leftovers': []}.get(name)


class FakeProv:
    """Every container uses half a core from the moment it starts."""
    kind = 'docker'

    def __init__(self, clock, cpu=True):
        self.paths, self.clock, self.started, self.work = topology.Paths('10.79.0.0/16'), clock, {}, '/w'
        self.samples, self.polls = [], 0
        if cpu:
            self.cpu_stat = self.read_cpu

    def run_dir(self, label, out):
        return str(out)

    def bin_dir(self):
        return '/bin'

    def emulator(self, mux):
        return FakeEmu()

    def image(self, key):
        return key

    def exec(self, ns, cmd):
        return 0, f'{self.clock.t} {1.7e9 + self.clock.t}\n'

    def start(self, proc, run_dir, bin_dir, cell, sources_dir=None):
        self.started[cell] = (proc, self.clock.t)
        return cell

    def read_cpu(self, names):
        self.samples.append(self.clock.t)
        lines = [f'T {int(self.clock.t * 1e9)}']
        for n in names:
            u = int((self.clock.t - self.started[n][1]) * 0.5e6)
            lines += [f'C {n}', stat(u, u, 0), 'M host']
        return '\n'.join(lines)

    def state(self, name):
        self.polls += name.endswith('-source')
        return {'Running': True, 'ExitCode': 0}

    def logs(self, name):
        return ''

    def stop(self, *a, **k):
        pass

    remove = collect = stop


class Execute(unittest.TestCase):
    def run_cell(self, subscribers, cpu=True):
        clip = sources.FileSource('clip', 'clip.ts', SHA, mux_bps=8_000_000, duration_s=30.0, size=30_000_000)
        test = make_test()
        scen = dict(spec.SCENARIO_DEFAULTS, join_s=10, drain_s=0, name='t')
        clock = Clock()
        prov = FakeProv(clock, cpu)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(run, 'time', clock), \
                mock.patch.object(run.report, 'analyze', return_value={}):
            c = run.Cell(prov, test, scen, lanes.LANES['moqt-aiomoqt-msfts'], profiles.load('transcontinental'),
                         dict(MSFTS), 0, 'r001-x', d, source=clip)
            c.execute()
            meta = json.loads((c.out / 'meta.json').read_text())
        return prov, meta

    def test_cpu_over_the_window(self):
        prov, meta = self.run_cell(1)
        rec = meta['cpu']
        self.assertTrue(rec['available'])
        self.assertAlmostEqual(rec['window_s'], 20.0, delta=0.1)
        self.assertEqual(len(prov.samples), 2)
        for short in ('aiomoqt-pub', 'relay', 'aiomoqt-sub', 'playout', 'source', 'tap-in', 'tap-out'):
            self.assertAlmostEqual(rec['procs'][short]['cores'], 0.5, delta=0.01, msg=short)
        self.assertEqual({k: rec['procs'][k]['role'] for k in ('aiomoqt-pub', 'relay', 'aiomoqt-sub', 'playout', 'source', 'tap-in')},
                         {'aiomoqt-pub': 'publisher', 'relay': 'relay', 'aiomoqt-sub': 'subscriber',
                          'playout': 'subscriber', 'source': 'source', 'tap-in': 'probes'})
        self.assertAlmostEqual(rec['roles']['subscriber']['cores'], 1.0, delta=0.02)

    def test_no_cpu_reader_keeps_the_once_a_second_poll(self):
        prov, meta = self.run_cell(1, cpu=False)
        self.assertEqual(meta['cpu'], cpu.unavailable('not available on the docker provider'))
        self.assertLess(prov.polls, 32)
        prov, _ = self.run_cell(1)
        self.assertLess(prov.polls, 32)

    def test_no_cpu_reader(self):
        prov = SimpleNamespace(kind='vm')
        self.assertEqual(run.Cell.cpu_record(SimpleNamespace(prov=prov), None, None),
                         cpu.unavailable('not available on the vm provider'))
        self.assertIsNone(run.Cell.cpu_sample(SimpleNamespace(prov=prov, names=[])))

if __name__ == '__main__':
    unittest.main()
