"""Mesh fault verbs: link.close / link.open, link.flap, node.isolate, partition, profiles and phase aiming."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import config  # noqa: E402
from fabric import faults, topology  # noqa: E402
from fabric.adapter import Unsupported  # noqa: E402
from fabric.docker import DockerFabric  # noqa: E402

RING = ['a', 'b', 'c', 'd']
LADDER = ['a', 'b', 'c', 'd', 'e', 'f']


class Adapter:
    def __init__(self, refuse=False):
        self.calls, self.refuse = [], refuse

    def answer(self, *call):
        if self.refuse:
            raise Unsupported(f'fake: {call[0]}')
        self.calls.append(call)
        return {'t0': 5.0, 't1': 5.2, 'status': 200, 'body': 'ok'}

    def peer_remove(self, fab, node, peer):
        return self.answer('remove', node, peer)

    def peer_add(self, fab, node, peer, metric=None, host=None):
        return self.answer('add', node, peer, metric)


class Fabric:
    """Records link actions; ends at an outside relay are refused as a docker fabric refuses them."""

    def __init__(self, order, shape='ring', dialers=(), metrics=None, outside=(), refuse=False):
        self.order, self.links = order, topology.links(shape, order)
        self.spec = SimpleNamespace(dialers=list(dialers), metrics=metrics or {})
        self.adapter, self.outside, self.actions = Adapter(refuse), set(outside), []

    def adapter_for(self, node):
        return self.adapter

    def link_action(self, verb, sender, peer, spec=None, side='send'):
        if {sender, peer} & self.outside:
            raise Unsupported('outside')
        self.actions.append((verb, sender, peer, spec))
        t = 100 + self.order.index(sender) + self.order.index(peer) / 10
        return {'node': sender, 't0': t, 't1': t + 0.05, 'rc': 0}


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s


class Close(unittest.TestCase):
    def test_the_dialing_end_acts(self):
        fab = Fabric(RING, dialers=[('d', 'a')], metrics={('d', 'a'): 7})
        out = faults.apply(fab, dict(verb='link.close', on='b', peer='ingest'))
        self.assertEqual(fab.adapter.calls, [('remove', 'a', 'b')])
        self.assertEqual((out['on'], out['peer'], out['dialer'], out['ok'], out['t0']), ('b', 'a', 'a', True, 5.0))
        out = faults.apply(fab, dict(verb='link.open', on='a', peer='d'))
        self.assertEqual(fab.adapter.calls[-1], ('add', 'd', 'a', 7))
        self.assertEqual(out['dialer'], 'd')

    def test_unsupported_is_skipped(self):
        out = faults.apply(Fabric(RING, refuse=True), dict(verb='link.open', on='a', peer='b'))
        self.assertIsNone(out['ok'])
        self.assertIn('add', out['skipped'])


class Flap(unittest.TestCase):
    flap = dict(at_s=10, verb='link.flap', on='a', peer='b', down_s=1.5, up_s=2.5, count=3, label='flappy',
                expect='recovers', direction='on')

    def test_expand(self):
        out = faults.expand([dict(at_s=12, verb='node.kill', on='c'), self.flap])
        flaps = [e for e in out if 'flap' in e]
        self.assertEqual([(e['at_s'], e['verb'], e['flap']) for e in flaps],
                         [(10, 'link.down', [1, 3]), (11.5, 'link.clear', [1, 3]), (14, 'link.down', [2, 3]),
                          (15.5, 'link.clear', [2, 3]), (18, 'link.down', [3, 3]), (19.5, 'link.clear', [3, 3])])
        self.assertEqual(flaps[0]['label'], 'flappy (flap 1/3 down)')
        self.assertEqual(flaps[5]['label'], 'flappy (flap 3/3 up)')
        self.assertTrue(all(e['direction'] == 'on' and e['expect'] == 'recovers' and 'count' not in e
                            and 'down_s' not in e for e in flaps))
        self.assertEqual(faults.expand([dict(self.flap, label=None, count=1)])[1]['label'], 'link.flap (flap 1/1 up)')

    def test_timeline_runs_the_expanded_flap(self):
        with tempfile.TemporaryDirectory() as d:
            line = faults.Timeline([dict(at_s=12, verb='node.kill', on='c'), self.flap], f'{d}/faults.jsonl')
        self.assertEqual([(e['at_s'], e['verb']) for e in line.events][:4],
                         [(10, 'link.down'), (11.5, 'link.clear'), (12, 'node.kill'), (14, 'link.down')])
        faults.validate([self.flap], RING)
        with self.assertRaisesRegex(faults.FaultError, 'expand'):
            faults.apply(Fabric(RING), self.flap)


class Cut(unittest.TestCase):
    def ends(self, out):
        return [tuple(e['link']) for e in out['ends']]

    def test_isolate_and_rejoin_on_a_ring(self):
        fab = Fabric(RING)
        out = faults.apply(fab, dict(verb='node.isolate', on='b'))
        self.assertEqual(out['links'], [['a', 'b'], ['b', 'c']])
        self.assertEqual(self.ends(out), [('a', 'b'), ('b', 'a'), ('b', 'c'), ('c', 'b')])
        self.assertEqual({a[0] for a in fab.actions}, {'link.down'})
        self.assertEqual((out['on'], out['ok']), ('b', True))
        self.assertAlmostEqual(out['t0'], 100.1)
        self.assertAlmostEqual(out['t1'], 102.15)
        out = faults.apply(fab, dict(verb='node.rejoin', on='b'))
        self.assertEqual({a[0] for a in fab.actions[4:]}, {'link.clear'})
        self.assertEqual(len(out['ends']), 4)

    def test_partition_and_heal(self):
        fab = Fabric(RING)
        out = faults.apply(fab, dict(verb='partition', side='half'))
        self.assertEqual((out['side'], out['links']), (['a', 'b'], [['a', 'd'], ['b', 'c']]))
        self.assertEqual(self.ends(out), [('a', 'd'), ('d', 'a'), ('b', 'c'), ('c', 'b')])
        faults.apply(fab, dict(verb='heal', side='half'))
        self.assertEqual(sorted(a[:3] for a in fab.actions[4:]), sorted(('link.clear', *e) for e in self.ends(out)))

    def test_ladder(self):
        fab = Fabric(LADDER, 'ladder')
        self.assertEqual(faults.apply(fab, dict(verb='node.isolate', on='b'))['links'],
                         [['a', 'b'], ['b', 'c'], ['b', 'e']])
        self.assertEqual(faults.apply(fab, dict(verb='partition', side='half'))['links'],
                         [['a', 'd'], ['b', 'e'], ['c', 'f']])
        out = faults.apply(fab, dict(verb='partition', side=['e', 'ingest']))
        self.assertEqual(out['side'], ['a', 'e'])
        self.assertEqual(out['links'], [['a', 'b'], ['a', 'd'], ['b', 'e'], ['d', 'e'], ['e', 'f']])
        self.assertEqual(len(out['ends']), 10)

    def test_ends_the_fabric_cannot_impair(self):
        out = faults.apply(Fabric(RING, outside={'d'}), dict(verb='node.isolate', on='a'))
        self.assertFalse(out['ok'])
        self.assertEqual([e.get('skipped') for e in out['ends']], [None, None, 'outside', 'outside'])
        out = faults.apply(Fabric(RING, 'line', outside={'d'}), dict(verb='node.isolate', on='d'))
        self.assertEqual((out['ok'], out['skipped']), (None, 'outside'))
        fab = Fabric(RING, 'line')
        fab.links = [('a', 'b')]
        out = faults.apply(fab, dict(verb='node.isolate', on='c'))
        self.assertEqual((out['ok'], out['skipped']), (None, 'no link of the run joins c to the other relays'))

    def test_docker_commands(self):
        nodes = [dict(name=n, roles=['relay']) for n in ('r1', 'r2', 'r3')]
        nodes.append(dict(name='client', roles=['subscriber']))
        fab = DockerFabric(config.Deployment('fab', dict(provider='docker', host='local', nodes=nodes,
                                                         fabric={'order': ['r1', 'r2', 'r3']})))
        calls = []
        fab.host = SimpleNamespace(local=True, sh=lambda script, check=True, timeout=None: calls.append(script) or
                                   SimpleNamespace(stdout='{"t0": 1.0, "t1": 1.5, "rc": 0}', returncode=0))
        out = faults.apply(fab, dict(verb='node.isolate', on='transit'))
        self.assertTrue(out['ok'])
        self.assertEqual(len(calls), 4)
        self.assertTrue(all('netem loss 100%' in c for c in calls))
        for holder, ip in (('r1', '10.77.1.11'), ('r2', '10.77.1.12'), ('r2', '10.77.3.11'), ('r3', '10.77.3.12')):
            self.assertTrue(any(f'mb-fab-{holder} ' in c and ip in c for c in calls), (holder, ip))
        calls.clear()
        out = faults.apply(fab, dict(verb='link.impair', on='r1', peer='r2', profile='transcontinental',
                                     direction='on'))
        self.assertEqual((out['profile'], out['netem']), ('transcontinental', 'delay 40ms 3ms loss 0.1%'))
        self.assertIn('root netem delay 40ms 3ms loss 0.1% limit', calls[0])


class Profile(unittest.TestCase):
    def test_resolves(self):
        fab = Fabric(RING)
        out = faults.apply(fab, dict(verb='link.impair', on='a', peer='b', profile='longhaul-lossy'))
        self.assertEqual(out['netem'], 'delay 80ms 8ms loss 1%')
        self.assertEqual({a[3] for a in fab.actions}, {'delay 80ms 8ms loss 1%'})
        self.assertLessEqual({'regional-clean', 'transcontinental', 'longhaul-lossy'}, set(faults.PROFILES))
        with self.assertRaisesRegex(faults.FaultError, 'profile must be one of'):
            faults.apply(fab, dict(verb='link.impair', on='a', peer='b', profile='lunar'))


class Phase(unittest.TestCase):
    OFFSET = 5e8
    # Seconds from an event's release to its action's start.
    LAG = 0.2

    def run_timeline(self, events, group_clock, stop_at=None):
        clock, applied = Clock(), []
        stop = (lambda: clock.t >= stop_at) if stop_at else (lambda: False)
        fab = SimpleNamespace(now=lambda: clock.t + self.OFFSET)

        def apply(fab, ev, subs):
            applied.append(clock.t)
            return dict(ev, t0=clock.t + self.OFFSET + self.LAG)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(faults, 'time', clock), \
                mock.patch.object(faults, 'apply', apply):
            done = faults.Timeline(events, f'{d}/faults.jsonl').run(fab, 1000.0, stop=stop, group_clock=group_clock)
        return done, applied

    def test_aimed(self):
        first = self.OFFSET + 1000.3
        done, applied = self.run_timeline([dict(at_s=1, verb='node.kill', on='a', phase=0.25),
                                           dict(at_s=3, verb='node.start', on='a', phase=0.0),
                                           dict(at_s=4, verb='node.kill', on='b')], lambda: (first, 1.0))
        # The first lands LAG late; the second is released LAG early and lands on its phase.
        self.assertAlmostEqual(applied[0], 1001.55, places=6)
        self.assertAlmostEqual(applied[1], 1003.1, places=6)
        self.assertAlmostEqual(applied[2], 1004.0, places=6)
        self.assertEqual([e.get('aimed_phase') for e in done], [0.45, 0.0, None])
        self.assertEqual([e.get('aim_lead_s') for e in done], [0.0, 0.2, None])
        self.assertFalse(any('phase_unaimed' in e for e in done))

    def test_unaimed(self):
        for group_clock in (None, lambda: None):
            done, applied = self.run_timeline([dict(at_s=1, verb='node.kill', on='a', phase=0.5)], group_clock)
            self.assertAlmostEqual(applied[0], 1001.0, places=6)
            self.assertEqual((done[0]['phase_unaimed'], 'aimed_phase' in done[0]), (True, False))

    def test_stop_while_aiming(self):
        done, applied = self.run_timeline([dict(at_s=1, verb='node.kill', on='a', phase=0.9)],
                                          lambda: (self.OFFSET + 1000.0, 1.0), stop_at=1001.5)
        self.assertEqual((done, applied), ([], []))


class Validate(unittest.TestCase):
    def test_accepts(self):
        faults.validate([dict(at_s=1, verb='link.close', on='a', peer='b', phase=0.5),
                         dict(at_s=2, verb='link.open', on='a', peer='b'),
                         dict(at_s=3, verb='node.isolate', on='egress', phase=0),
                         dict(at_s=4, verb='partition', side=['ingest', 'c']),
                         dict(at_s=5, verb='heal', side='half'),
                         dict(at_s=6, verb='link.impair', on='a', peer='b', profile='regional-clean')], RING)

    def test_rejects(self):
        flap = dict(at_s=1, verb='link.flap', on='a', peer='b', down_s=1, up_s=1, count=2)
        bad = [
            (dict(flap, count=0), 'count of at least 1'),
            (dict(flap, count=True), 'count of at least 1'),
            (dict(flap, down_s=0), 'down_s and up_s above 0'),
            ({k: v for k, v in flap.items() if k != 'up_s'}, 'down_s and up_s above 0'),
            (dict(flap, phase=0.5), 'takes no phase'),
            (dict(at_s=1, verb='node.kill', on='a', phase=1), 'phase is a point'),
            (dict(at_s=1, verb='node.kill', on='a', phase=True), 'phase is a point'),
            (dict(at_s=1, verb='link.impair', on='a', peer='b', profile='lunar'), 'profile names'),
            (dict(at_s=1, verb='link.down', on='a', peer='b', profile='regional-clean'), 'profile names'),
            (dict(at_s=1, verb='link.impair', on='a', peer='b', profile='regional-clean', netem='delay 1ms'),
             'not both'),
            (dict(at_s=1, verb='link.impair', on='a', peer='b'), 'or a profile'),
            (dict(at_s=1, verb='partition'), 'side is "half"'),
            (dict(at_s=1, verb='heal', side='a'), 'side is "half"'),
            (dict(at_s=1, verb='partition', side=[]), 'side is "half"'),
            (dict(at_s=1, verb='partition', side=RING), 'other side'),
        ]
        for ev, msg in bad:
            with self.subTest(msg=msg, ev=ev), self.assertRaisesRegex(faults.FaultError, msg):
                faults.validate([ev], RING)
        for ev in (dict(at_s=1, verb='partition', side=['z']), dict(at_s=1, verb='link.close', on='a', peer='z'),
                   dict(at_s=1, verb='node.isolate', on='z')):
            with self.subTest(ev=ev), self.assertRaises(topology.TopologyError):
                faults.validate([ev], RING)


class ReportLines(unittest.TestCase):
    def test_a_partition_is_named_by_its_side(self):
        from fabric import report
        self.assertEqual(report.where(dict(verb='heal', side=['m1', 'm2'])), 'm1+m2 cut off')
        self.assertEqual(report.where(dict(verb='node.isolate', on='m2')), 'm2')


if __name__ == '__main__':
    unittest.main()
