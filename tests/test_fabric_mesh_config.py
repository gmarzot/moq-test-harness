"""The mesh dimension: the fabric's mesh key, each run's cell and media flag, topology parameters through the
config, and the publisher's group clock for phase-aimed events."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import config  # noqa: E402
from fabric import adapter  # noqa: E402
from fabric.run import Run  # noqa: E402

RELAYS = [dict(name='r1', roles=['relay']), dict(name='r2', roles=['relay']), dict(name='r3', roles=['relay']),
          dict(name='r4', roles=['relay'])]
CLIENT = dict(name='client', roles=['subscriber', 'publisher'])


def deployment(fabric=None, nodes=None):
    fab = {'order': ['r1', 'r2', 'r3', 'r4'], **(fabric or {})}
    return config.Deployment('mesh', dict(provider='docker', host='local', fabric=fab,
                                          nodes=(nodes or RELAYS) + [CLIENT]))


class Mesh(unittest.TestCase):
    def test_default_is_moq_fabric(self):
        spec = deployment().fabric
        self.assertEqual(spec.mesh, 'moq-fabric')
        self.assertEqual(spec.cell(), 'moq-fabric/moqx-peering')

    def test_every_adapter_speaks_moq_fabric_on_its_port(self):
        for name in config.Fabric.ADAPTERS:
            ad = adapter.get(name)
            self.assertEqual((ad.meshes, ad.peer_port), (frozenset({'moq-fabric'}), 33434))
            self.assertIsNone(ad.control_counters({}))

    def test_unknown_mesh_and_unspoken_mesh(self):
        with self.assertRaisesRegex(config.ConfigError, 'mesh must be one of moq-fabric, mosh'):
            deployment({'mesh': 'mesh'})
        with self.assertRaisesRegex(config.ConfigError, 'node r1: a moqx-peering relay does not speak the mosh mesh'):
            deployment({'mesh': 'mosh'})

    def test_mixed_cell(self):
        nodes = [dict(RELAYS[0], adapter='aiomoqt-relay'), *RELAYS[1:3],
                 dict(RELAYS[3], adapter='laps', image='laps:latest')]
        spec = deployment(nodes=nodes).fabric
        self.assertEqual(spec.cell(), 'moq-fabric/mixed:aiomoqt-relay+laps+moqx-peering')
        self.assertEqual(spec.cell(['r2', 'r3']), 'moq-fabric/moqx-peering')


class TopologyParameters(unittest.TestCase):
    def test_random_and_ladder_from_the_fabric(self):
        spec = deployment({'topology': 'random', 'seed': 7, 'degree': 3}).fabric
        self.assertEqual(len(spec.links), 6)
        ladder = deployment({'topology': 'ladder'}).fabric
        self.assertEqual(ladder.links, [('r1', 'r2'), ('r1', 'r3'), ('r2', 'r4'), ('r3', 'r4')])

    def test_bad_parameters_are_config_errors(self):
        with self.assertRaisesRegex(config.ConfigError, 'fabric: '):
            deployment({'topology': 'random', 'degree': 9})
        with self.assertRaisesRegex(config.ConfigError, 'fabric: '):
            deployment({'link_prefix': 20})

    def test_link_prefix_reaches_docker_addressing(self):
        from fabric.docker import DockerFabric
        fab = DockerFabric(deployment({'link_prefix': 28}))
        link = fab.addr['links'][('r1', 'r2')]
        self.assertTrue(link['subnet'].endswith('/28'))

    def test_a_test_seed_picks_the_graph(self):
        with tempfile.TemporaryDirectory() as tmp:
            dep = deployment()
            a = Run(dep, dict(type='fabric', scenario='steady', topology='random', seed=1, seconds=30), 'a', tmp)
            b = Run(dep, dict(type='fabric', scenario='steady', topology='random', seed=1, seconds=30), 'b', tmp)
        self.assertEqual(a.links, b.links)

    def test_suite_takes_seed_and_degree(self):
        suite = config.Suite('s', dict(test=[dict(type='fabric', scenario='steady', topology='random', seed=3,
                                                  degree=3, seconds=10)]))
        self.assertEqual(suite.fabric_tests[0]['seed'], 3)


class Meta(unittest.TestCase):
    def run_meta(self, scenario, dep=None):
        with tempfile.TemporaryDirectory() as tmp:
            run = Run(dep or deployment(), dict(type='fabric', scenario=scenario, topology='ring', seconds=30), 't',
                      tmp)
            fab = run.fab
            fab.up, fab.down, fab.ids, fab.reset, fab.clock = (lambda *a, **k: 1.0,) * 5
            fab.now, fab.image_info = (lambda *a: 100.0), (lambda *a: {})
            fab.exec = lambda *a, **k: type('R', (), {'stdout': ''})()
            run.stream, run.collect = (lambda: []), run.write_meta
            run.execute()
            return json.loads((run.out / 'meta.json').read_text())

    def test_cell_and_media(self):
        meta = self.run_meta('steady')
        self.assertEqual((meta['mesh'], meta['cell'], meta['media_off']),
                         ('moq-fabric', 'moq-fabric/moqx-peering', False))

    def test_no_subscriber_is_media_off(self):
        meta = self.run_meta('mesh-control-cost', config.load_deployment('docker-mesh-example'))
        self.assertTrue(meta['media_off'])
        self.assertEqual(meta['cell'], 'moq-fabric/aiomoqt-relay')

    def test_mesh_examples_load(self):
        for name in ('docker-mesh-example', 'docker-mesh-moqx-example'):
            spec = config.load_deployment(name).fabric
            self.assertEqual(spec.order, [f'm{i}' for i in range(1, 7)])
        for dep in ('docker-mesh-example', 'docker-mesh-moqx-example'):
            for suite in ('example-mesh-core', 'example-mesh-chaos'):
                with tempfile.TemporaryDirectory() as tmp:
                    for i, test in enumerate(config.load_suite(suite).fabric_tests):
                        self.assertTrue(Run(config.load_deployment(dep), test, str(i), tmp).links)


class GroupClock(unittest.TestCase):
    def clock(self, out):
        with tempfile.TemporaryDirectory() as tmp:
            run = Run(deployment(), dict(type='fabric', scenario='steady', seconds=30), 't', tmp)
        seen = []

        def exec_(where, cmd, **k):
            seen.append((where, cmd))
            return type('R', (), {'stdout': out})()
        run.fab.exec = exec_
        return run, seen

    def test_none_before_the_publisher(self):
        run, seen = self.clock('')
        self.assertIsNone(run.group_clock())
        self.assertEqual(seen, [])

    def test_latest_group_start(self):
        run, seen = self.clock('1797700000.250 TRACE: MOQT send: object 12.0 alias=1 1000 bytes\n')
        run.where['pub'] = 'client'
        self.assertEqual(run.group_clock(), (1797700000.25, 1.0))
        self.assertIn('pub.log', seen[0][1])
        self.assertEqual(seen[0][0], 'client')

    def test_no_group_yet(self):
        run, _ = self.clock('')
        run.where['pub'] = 'client'
        self.assertIsNone(run.group_clock())


if __name__ == '__main__':
    unittest.main()
