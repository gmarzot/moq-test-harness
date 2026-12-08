"""Contribution runs: per-container CPU over the measurement window, and extra viewers on relay lanes."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import config  # noqa: E402
from contrib import cpu, lanes, profiles, report, run, sources, spec, topology  # noqa: E402
from contrib import docker as contrib_docker  # noqa: E402
from test_contrib_taps import write_run  # noqa: E402
from types import SimpleNamespace  # noqa: E402

SHA = 'ab' * 32
MSFTS = dict(pub_cc='bbr', relay_cc='bbr2', timing='none')


def make_test(**over):
    data = dict(type='contribution', lanes=['moqt-aiomoqt-msfts'], profiles=['transcontinental'])
    data.update(over)
    return spec.Test(data, 'test', {})


def ctx(variant=MSFTS, placement='first-mile', relay='moqx', subscribers=1, viewer='moq2ts', viewer_node=''):
    return lanes.Ctx(paths=topology.Paths('10.79.0.0/16'), placement=placement, tier=sources.TIERS['mpeg2-20m'],
                     rtt_ms=80, variant=dict(variant), playout_ms=[300, 200], slot_max_ms=16, relay=relay,
                     subscribers=subscribers, viewer=viewer, viewer_node=viewer_node)


def stat(usage, user, system):
    return f'usage_usec {usage}\nuser_usec {user}\nsystem_usec {system}\nnr_periods 0\n'


class Spec(unittest.TestCase):
    def test_defaults(self):
        t = make_test()
        self.assertEqual((t.subscribers, t.viewer), (1, 'moq2ts'))

    def test_rejects(self):
        for over in (dict(subscribers=0), dict(subscribers=spec.MAX_SUBSCRIBERS + 1), dict(subscribers=True),
                     dict(subscribers='4'), dict(viewer='vlc'), dict(subscribers=3, lanes=['srt', 'rist']),
                     dict(subscribers=3, lanes=['moqt-aiomoqt-msfts'], relay='none', placement='first-mile')):
            with self.subTest(over=over), self.assertRaises(config.ConfigError):
                make_test(**over)
        self.assertEqual(make_test(subscribers=8, viewer='sub_media', lanes=['srt', 'moqt-moq2ts']).subscribers, 8)

    def test_viewers_node(self):
        base = dict(provider='docker', host='local', contribution={})
        dep = spec.Deployment('x', dict(base, nodes=[dict(name='dst', cpus='8-9'), dict(name='viewers', cpus='12-15')]), 'x')
        self.assertEqual(dep.cpus('viewers'), '12-15')
        self.assertEqual(run.viewer_node(SimpleNamespace(dep=dep)), 'viewers')
        self.assertEqual(run.viewer_node(SimpleNamespace(dep=spec.Deployment('y', base, 'y'))), '')
        self.assertEqual(run.viewer_node(SimpleNamespace()), '')
        with self.assertRaises(config.ConfigError):
            spec.Deployment('x', dict(base, nodes=[dict(name='viewers')]), 'x')
        vm = dict(provider='oci', contribution={}, nodes=[dict(name='src', host='a', address='10.0.0.1'),
                                                          dict(name='dst', host='b', address='10.0.0.2'),
                                                          dict(name='viewers', cpus='2-3')])
        with self.assertRaises(config.ConfigError):
            spec.Deployment('v', vm, 'v')


class Viewers(unittest.TestCase):
    def test_one_subscriber_adds_nothing(self):
        for name, lane in lanes.LANES.items():
            for relay in ('moqx', 'none'):
                with self.subTest(lane=name, relay=relay):
                    c = ctx(relay=relay)
                    self.assertEqual(lane.viewer_procs(c), [])
                    self.assertIsNone(lane.viewers(c))

    def test_extra_viewers_leave_the_lane_and_its_taps_alone(self):
        lane = lanes.LANES['moqt-aiomoqt-msfts']
        self.assertEqual(lane.procs(ctx(subscribers=4)), lane.procs(ctx()))
        self.assertEqual(lane.taps(ctx(subscribers=4)), lane.taps(ctx()))

    def test_moq2ts_viewers_first_mile(self):
        lane = lanes.LANES['moqt-aiomoqt-msfts']
        procs = lane.viewer_procs(ctx(subscribers=3))
        self.assertEqual([(p.name, p.ns, p.image, p.stage, p.cpus_node) for p in procs],
                         [('viewer2', 'dst', 'moq2ts', 'subscriber', ''), ('viewer3', 'dst', 'moq2ts', 'subscriber', '')])
        self.assertIn('moq2ts-receiver --url moqt://127.0.0.1:4433/moq-relay --namespace test/msfts --draft 18 --insecure '
                      '--out - --stats-json /out/viewer2.json &', procs[0].cmd)
        for p in procs:
            # Only the measured subscriber feeds the output groups and the playout.
            self.assertNotIn(lanes.OUT, p.cmd)
            self.assertNotIn(str(lanes.LOCAL_TS), p.cmd)
            self.assertNotIn('playout', p.cmd)
        self.assertEqual(lane.viewers(ctx(subscribers=3)),
                         dict(n=2, viewer='moq2ts', asked='moq2ts', why=None, ns='dst', cpus='dst',
                              url='moqt://127.0.0.1:4433/moq-relay'))

    def test_viewers_sit_with_the_relay_and_take_the_viewers_node(self):
        lane = lanes.LANES['moqt-moq2ts']
        procs = lane.viewer_procs(ctx(variant=dict(relay_cc='bbr2'), placement='last-mile', subscribers=2,
                                      viewer_node='viewers'))
        self.assertEqual([(p.ns, p.cpus_node) for p in procs], [('src', 'viewers')])
        self.assertIn('--namespace test/spts', procs[0].cmd)
        dual = lanes.LANES['moqt-aiomoqt-dual'].viewer_procs(ctx(placement='last-mile', subscribers=2))
        self.assertEqual(dual[0].ns, 'dst')

    def test_sub_media_viewers(self):
        procs = lanes.LANES['moqt-aiomoqt-msfts'].viewer_procs(ctx(variant=dict(MSFTS, draft=16), subscribers=2,
                                                                     viewer='sub_media'))
        self.assertEqual((procs[0].image, procs[0].env), ('aiomoqt', dict(AIOPQUIC_GSO='0')))
        self.assertIn('python -m aiomoqt.tools.sub_media moqt://127.0.0.1:4433/moq-relay -k --draft 16 -N test/msfts '
                      '-t 0 --ts-out - &', procs[0].cmd)

    def test_moq2ts_falls_back_to_sub_media(self):
        loc = lanes.LANES['moqt-aiomoqt-loc']
        v = loc.viewers(ctx(variant=dict(pub_cc='bbr', relay_cc='bbr2'), subscribers=2))
        self.assertEqual((v['viewer'], v['why']), ('sub_media', 'moq2ts-receiver reads TS tracks only'))
        p = loc.viewer_procs(ctx(variant=dict(pub_cc='bbr', relay_cc='bbr2'), subscribers=2))[0]
        self.assertIn('-N test/loc -t 0 --analyze -i 5 --report /out/viewer2-analyze-', p.cmd)
        v = lanes.LANES['moqt-aiomoqt-msfts'].viewers(ctx(variant=dict(MSFTS, draft=16), subscribers=2))
        self.assertEqual((v['viewer'], v['why']), ('sub_media', 'the moq2ts viewer runs draft 18'))

    def test_a_viewers_bytes_are_counted_through_restarts_and_the_stop(self):
        """The stop signal reaches every process of the container, the counter included."""
        with tempfile.TemporaryDirectory() as d:
            rx = "sh -c 'head -c 1000 /dev/zero; [ -e D/again ] && exec sleep 30; touch D/again; exit 1'".replace('D', d)
            cmd = lanes.counted(lanes.again(rx, 'viewer2'), 'viewer2').replace('/out/', f'{d}/')
            p = subprocess.Popen(['sh', '-c', f"{cmd} & trap '' TERM INT; wait"], start_new_session=True, stderr=subprocess.PIPE,
                                 text=True)
            time.sleep(2)
            os.killpg(p.pid, signal.SIGTERM)
            err = p.communicate(timeout=10)[1]
            self.assertEqual(report.viewer_received(Path(d), 'viewer2'), 2000)
            Path(d, 'viewer2.log').write_text(err)
            self.assertEqual(report.restarts(Path(d, 'viewer2.log')), 1)

    def test_no_relay_no_viewers(self):
        c = ctx(placement='first-mile', relay='none', subscribers=3)
        self.assertEqual(lanes.LANES['moqt-aiomoqt-msfts'].viewer_procs(c), [])
        self.assertEqual(lanes.LANES['moqt-aiomoqt-msfts'].viewers(c), dict(n=0, why='the lane has no relay'))
        self.assertEqual(lanes.LANES['srt'].viewers(c), dict(n=0, why='the lane has no relay'))

    def test_docker_gives_a_viewer_the_viewers_node_cpus(self):
        dep = SimpleNamespace(host='local', subnet='10.79.0.0/16', name='dep', images=dict(spec.IMAGES),
                              cpus=lambda ns: {'dst': '8-9', 'viewers': '12-15'}.get(ns))
        prov = contrib_docker.DockerContrib(dep)
        calls = []
        prov.sh = lambda script, check=True, timeout=300: calls.append(script)
        prov.user = '1000:1000'
        for p in lanes.LANES['moqt-aiomoqt-msfts'].viewer_procs(ctx(subscribers=2, viewer_node='viewers')):
            prov.start(p, '/run', '/bin', 'r1-' + p.name)
        prov.start(lanes.Proc('x', 'dst', 'tools', 'true'), '/run', '/bin', 'r1-x')
        self.assertIn('--cpuset-cpus 12-15', calls[0])
        self.assertIn('--cpuset-cpus 8-9', calls[1])


    def test_viewers_start_side_by_side_and_a_failed_start_raises(self):
        host = contrib_docker.Host('local')
        with tempfile.TemporaryDirectory() as d:
            t0 = time.monotonic()
            contrib_docker.run_parallel(host.sh, [f"sleep 0.5; echo 'it''s {i}' > {d}/{i}" for i in range(16)])
            self.assertLess(time.monotonic() - t0, 4)
            self.assertEqual(len(list(Path(d).iterdir())), 16)
        with self.assertRaises(contrib_docker.FabricError):
            contrib_docker.run_parallel(host.sh, ['true', 'exit 3', 'true'])
        dep = SimpleNamespace(host='local', subnet='10.79.0.0/16', name='dep', images=dict(spec.IMAGES), cpus=lambda ns: None)
        prov = contrib_docker.DockerContrib(dep)
        prov.user = '1000:1000'
        calls = []
        prov.host = SimpleNamespace(sh=lambda script, **kw: calls.append((script, kw['input'].split('\0'))))
        viewers = lanes.LANES['moqt-aiomoqt-msfts'].viewer_procs(ctx(subscribers=200))
        prov.start_many([(p, f'r1-{p.name}') for p in viewers], '/run', '/bin')
        (script, cmds), = calls
        self.assertEqual(len(cmds), 199)
        self.assertEqual(cmds[0], prov.run_cmd(viewers[0], '/run', '/bin', 'r1-viewer2')[1])


class Delivery(unittest.TestCase):
    """Extra viewers against the stream of a run folder."""

    def analyze(self, received, n=3, late=False, restarts=(), lost=(), drop_count=False):
        with tempfile.TemporaryDirectory() as d:
            folder = write_run(d, [100.0] * 200, lane='moqt-aiomoqt-msfts', taps=('raw', 'po300'), lost=lost)
            meta = json.loads((folder / 'meta.json').read_text())
            meta['viewers'] = dict(n=n, viewer='moq2ts', up_s=12.5, late=late)
            (folder / 'meta.json').write_text(json.dumps(meta))
            whole = (folder / 'in-summary.json').read_text()
            total = json.loads(whole)['bytes']
            for i, share in enumerate(received, 2):
                if share is not None:
                    (folder / f'viewer{i}.bytes').write_text(f'{int(share * total)}\n')
            (folder / 'aiomoqt-sub.log').write_text('[harness] sub_media exited rc=1; reconnecting\n')
            for i, k in enumerate(restarts, 2):
                (folder / f'viewer{i}.log').write_text(f'[harness] viewer{i} exited rc=1; reconnecting\n' * k)
            s = report.analyze(folder)
            return s, report.line(s)

    def test_every_viewer_must_receive_the_stream(self):
        s, text = self.analyze([1, 1, 1], restarts=[0, 2, 1])
        self.assertEqual((s['verdict'], s['viewers']['received'], s['viewers']['short']), ('OK', 3, []))
        self.assertIn(', 3/3 viewers received the stream, 3 viewer restarts', text)
        for received, short in (([1, 0, 1], ['viewer3']), ([1, 1, None], ['viewer4']), ([0.5, 1, 1], ['viewer2']),
                                ([0, 0, 0], ['viewer2', 'viewer3', 'viewer4'])):
            with self.subTest(received=received):
                s, text = self.analyze(received)
                self.assertEqual((s['verdict'], s['viewers']['short']), ('FAIL', short))
                self.assertIn(f', {3 - len(short)}/3 viewers received the stream', text)

    def test_viewer_restarts_are_not_the_measured_receivers(self):
        s, _ = self.analyze([1, 1, 1], restarts=[4, 0, 5])
        self.assertEqual((s['reconnections'], s['viewers']['restarts']), (1, 9))

    def test_viewers_owe_no_more_than_the_relay_got(self):
        s, _ = self.analyze([0.6, 0.6, 0.6], lost=set(range(50, 150)))
        self.assertEqual((s['verdict'], s['viewers']['short']), ('OK', []))

    def test_viewers_up_after_the_window_opened_fail_the_run(self):
        s, text = self.analyze([1, 1, 1], late=True)
        self.assertEqual(s['verdict'], 'FAIL')
        self.assertIn('(viewers up only 12.5 s after the source)', text)

    def test_loc_viewers_count_video_objects(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            (folder / 'viewer2-analyze-1.csv').write_text('kind,t0_s,t1_s,track,objects\ninterval,0,5,video,100\n'
                                                          'interval,0,5,audio,900\ninterval,5,10,video,125\n')
            (folder / 'viewer2-analyze-2.csv').write_text('kind,t0_s,t1_s,track,objects\ninterval,0,5,video,10\n'
                                                          'summary,0,6,video,30\nsummary,0,6,audio,70\n')
            meta = dict(viewers=dict(n=2))
            self.assertEqual(report.viewer_received(folder, 'viewer2'), 255)
            v = report.viewer_stats(folder, meta, 0, 1, dict(frames=300, missing=20))
            self.assertEqual((v['floor'], v['short'], v['least'], v['unit']), (252, ['viewer3'], 0, 'video frames'))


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
        # the host's uptime, not its wall clock
        self.assertAlmostEqual(s['t_ns'] / 1e9, time.clock_gettime(time.CLOCK_BOOTTIME), delta=5)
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

    def test_a_container_that_also_runs_the_playout_says_so(self):
        start = dict(t_ns=0, procs={})
        end = dict(t_ns=10 ** 10, procs={'c-rcv': dict(usage_usec=9_000_000, method='host')})
        rec = cpu.window(start, end, {'c-rcv': ('moq2ts-rcv', 'subscriber')}, {'moq2ts-rcv': 'playout'})
        self.assertEqual(rec['procs']['moq2ts-rcv']['includes'], 'playout')
        self.assertEqual(rec['roles']['subscriber'], dict(usage_s=9.0, cores=0.9, n=1, includes='playout'))
        c = cpu.compact(rec)
        self.assertEqual(c['includes'], dict(subscriber='playout'))
        self.assertEqual(cpu.text(c), ", cpu pub/relay/sub -/-/0.9 (sub includes the harness's playout) cores")
        c = dict(cores=dict(publisher=0.4, relay=0.2, subscriber=0.3, playout=0.6))
        self.assertEqual(cpu.text(c), ', cpu pub/relay/sub 0.4/0.2/0.3, playout 0.6 cores')
        shared = {name: [(p.name, p.includes) for p in lane.procs(ctx(variant=dict(MSFTS))) if p.includes]
                  for name, lane in lanes.LANES.items() if lane.relay}
        self.assertEqual({k for k, v in shared.items() if v}, {'moqt-moq2ts', 'moqt-aiomoqt-moq2ts'})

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

    def __init__(self, clock, cpu=True, viewers_s=0.0):
        self.paths, self.clock, self.started, self.work = topology.Paths('10.79.0.0/16'), clock, {}, '/w'
        self.viewers_s = viewers_s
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

    def container(self, proc, cell):
        return cell

    def start_many(self, procs, run_dir, bin_dir):
        self.clock.t += self.viewers_s
        for p, cell in procs:
            self.started[cell] = (p, self.clock.t)

    def read_cpu(self, names):
        self.samples.append(self.clock.t)
        lines = [f'T {self.clock.t:.2f}']
        for n in names:
            u = int((self.clock.t - self.started[n][1]) * 0.5e6)
            lines += [f'C {n}', stat(u, u, 0), 'M host']
        return '\n'.join(lines)

    def state(self, name):
        self.polls += name.endswith('-source')
        return {'Running': True, 'ExitCode': 0}

    def logs(self, name):
        return ''

    def stop(self, names, **k):
        self.stopped = getattr(self, 'stopped', []) + [names]

    def collect(self, *a):
        pass

    remove = collect


class Execute(unittest.TestCase):
    def run_cell(self, subscribers, cpu=True, viewers_s=0.0):
        clip = sources.FileSource('clip', 'clip.ts', SHA, mux_bps=8_000_000, duration_s=30.0, size=30_000_000)
        test = make_test(subscribers=subscribers)
        scen = dict(spec.SCENARIO_DEFAULTS, join_s=10, drain_s=0, name='t')
        clock = Clock()
        prov = FakeProv(clock, cpu, viewers_s)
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
                          'playout': 'playout', 'source': 'source', 'tap-in': 'probes'})
        self.assertAlmostEqual(rec['roles']['subscriber']['cores'], 0.5, delta=0.02)
        self.assertAlmostEqual(rec['roles']['playout']['cores'], 0.5, delta=0.02)
        self.assertNotIn('viewers', meta)

    def test_extra_viewers_start_after_the_subscriber_and_count_apart(self):
        one, _ = self.run_cell(1)
        prov, meta = self.run_cell(4)
        names = [p.name for p, _ in prov.started.values()]
        self.assertEqual(names, [p.name for p, _ in one.started.values()] + ['viewer2', 'viewer3', 'viewer4'])
        self.assertEqual([n.split('-', 1)[1] for n in prov.stopped[0]][:3], ['viewer2', 'viewer3', 'viewer4'])
        self.assertEqual(prov.stopped[0][-1].split('-', 1)[1], 'relay')
        self.assertEqual(meta['viewers']['n'], 3)
        self.assertEqual(meta['cpu']['roles']['viewers']['n'], 3)
        self.assertAlmostEqual(meta['cpu']['roles']['viewers']['cores'], 1.5, delta=0.03)
        self.assertIn('viewer4', meta['commands'])

    def synthetic(self, subscribers, viewers_s=0.0):
        """(meta, the timeline's actions, when it started, the source's start) on a fixture, 60 s from join_s = 10."""
        clock = Clock()
        prov = FakeProv(clock, viewers_s=viewers_s)
        seen = {}

        class Emu(FakeEmu):
            def run_timeline(self, actions, start, *_):
                seen.update(actions=actions, now=clock.t, start=start)
        prov.emulator = lambda mux: Emu()
        scen = dict(spec.SCENARIO_DEFAULTS, join_s=10, seconds=60, drain_s=0, name='t')
        lengths = []
        with tempfile.TemporaryDirectory() as d, mock.patch.object(run, 'time', clock), \
                mock.patch.object(run, 'ensure_source', lambda p, tier, length: lengths.append(length) or ('/w', 'x.ts')), \
                mock.patch.object(run.report, 'analyze', return_value={}):
            c = run.Cell(prov, make_test(subscribers=subscribers), scen, lanes.LANES['moqt-aiomoqt-msfts'],
                         profiles.load('leo-satellite'), dict(MSFTS), 0, 'r001-x', d)
            c.execute()
            meta = json.loads((c.out / 'meta.json').read_text())
        return meta, seen, lengths[0]

    def test_the_window_and_the_faults_wait_for_the_viewers(self):
        one, plain, length = self.synthetic(1)
        self.assertEqual((one['join_s'], length), (10, 80))
        for viewers_s, join in ((0.0, 10), (30.0, 38)):
            with self.subTest(viewers_s=viewers_s):
                meta, seen, length = self.synthetic(50, viewers_s)
                self.assertEqual(meta['join_s'], join)
                self.assertEqual([(a[0] - join, *a[1:]) for a in seen['actions']], [(a[0] - 10, *a[1:]) for a in plain['actions']])
                self.assertLess(seen['now'], seen['start'] + seen['actions'][0][0])
                self.assertGreaterEqual(join - meta['viewers']['up_s'], run.VIEWER_SETTLE_S)
                self.assertFalse(meta['viewers']['late'])
                self.assertEqual(length, 80 + run.VIEWER_START_S)
                self.assertAlmostEqual(meta['cpu']['window_s'], 60, delta=0.1)
                self.assertFalse(any(p.get('late') for p in meta['cpu']['procs'].values()))
        meta, _, _ = self.synthetic(50, 90.0)
        self.assertTrue(meta['viewers']['late'])

    def test_a_file_sources_window_cannot_wait(self):
        _, meta = self.run_cell(4)
        self.assertEqual((meta['join_s'], meta['viewers']['late']), (10, False))
        _, meta = self.run_cell(4, viewers_s=8.0)
        self.assertEqual((meta['join_s'], meta['viewers']['late']), (10, True))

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
