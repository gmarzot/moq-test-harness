"""A fabric across regions: its parts, the order they are made and removed in, one host list, and its addresses."""
import contextlib
import copy
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import config  # noqa: E402
import inventory  # noqa: E402
from fabric.run import Run  # noqa: E402
from fabric.vm import VMFabric  # noqa: E402

loader = importlib.machinery.SourceFileLoader('moqbench_regions', str(ROOT / 'bin/moqbench'))
moqbench = importlib.util.module_from_spec(importlib.util.spec_from_loader('moqbench_regions', loader))
loader.exec_module(moqbench)

EXAMPLE = tomllib.loads((ROOT / 'deployments/oci-regions.toml').read_text())
ACCOUNT = dict(compartment_ocid='c', image_ocid='ashburn-image', image_ocid_amd64='ashburn-x86')
REGIONS = ['us-ashburn-1', 'us-chicago-1', 'us-phoenix-1']


def deployment(edit=None, name='fab'):
    data = copy.deepcopy(EXAMPLE)
    if edit:
        edit(data)
    return config.Deployment(name, data, dict(ACCOUNT))


def hosts(region, probes=0):
    """A region's own host list; every region hands out the same private addresses."""
    k = REGIONS.index(region) + 1

    def host(i, role):
        return dict(public=f'203.0.113.{k}{i}', private=f'10.42.1.{i}', name=f'{role}-01', id=f'{region}-{i}')
    relay = host(1, 'relay')
    return dict(deployment=f'fab-{region}', environment=f'fab-{region}', provider='oci', user='ubuntu', ssh_key_file='/k',
                relay=dict(relay, name='relay'), relays=[relay], clients=[], probes=[host(2, 'probe')] * probes,
                schema=3, region=region, arch=None)


def merged(dep):
    nodes = [dict(n, region=n.get('region', dep.region)) for n in dep.nodes]
    return inventory.merge(dep.name, nodes, {r: hosts(r, probes=r == REGIONS[0]) for r in REGIONS})


class Parts(unittest.TestCase):
    def test_four_hosts_in_three_regions(self):
        parts = deployment().parts()
        self.assertEqual(list(parts), REGIONS)
        counts = {r: (t['relay_count'], t['client_count'], t['probe_count']) for r, t in
                  ((r, p.tfvars()) for r, p in parts.items())}
        self.assertEqual(counts, dict(zip(REGIONS, [(1, 0, 1), (1, 0, 0), (1, 0, 0)])))
        self.assertEqual([p.tfvars()['region'] for p in parts.values()], REGIONS)
        self.assertEqual(parts[REGIONS[1]].name, 'fab-us-chicago-1')
        self.assertFalse([k for p in parts.values() for k in p.tfvars() if k.startswith('image_ocid')])
        self.assertIn('deployments/fab.toml', config.render_tfvars(parts[REGIONS[1]]))

    def test_one_region_is_itself(self):
        def same(d):
            for n in d['nodes']:
                n['region'] = 'us-ashburn-1'
        dep = deployment(same)
        self.assertIs(dep.parts()['us-ashburn-1'], dep)
        self.assertEqual(dep.tfvars()['image_ocid'], 'ashburn-x86')

    def test_rejects(self):
        def unnamed(d):
            del d['region'], d['nodes'][0]['region']
        bad = [(lambda d: d.update(provider='aws'), 'only in an oci fabric'), (unnamed, 'a region for every node'),
               (lambda d: d['nodes'][1].update(region='us-ashburn-1'), 'us-ashburn-1 has 2'),
               (lambda d: d['nodes'][3].update(region='eu-frankfurt-1'), 'eu-frankfurt-1 has 0')]
        for edit, msg in bad:
            with self.subTest(msg=msg), self.assertRaisesRegex(config.ConfigError, msg):
                deployment(edit)
        with self.assertRaisesRegex(config.ConfigError, 'over 31 characters'):
            deployment(name='a-rather-long-deployment')


class UpAndDown(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.calls, self.peers, self.fail = Path(tmp.name), [], [], None
        (self.root / '.testbed').mkdir()
        (self.root / 'oci/envs').mkdir(parents=True)
        for target, name, value in ((moqbench, 'ROOT', self.root), (moqbench, 'call', self.call),
                                    (moqbench, 'wait_for_ssh', lambda dep: None),
                                    (moqbench.config, 'write_tfvars', self.write_tfvars)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.dep = deployment()

    def write_tfvars(self, dep):
        self.peers.append((dep.region, dep.tfvars()['fabric_peers']))
        (self.root / 'oci/envs' / f'{dep.name}.local.tfvars').write_text('')

    def call(self, cmd, env=None, dry=False, stdout=None):
        name, verb = cmd[1], cmd[2]
        self.calls.append((name, verb))
        if name == self.fail:
            return 1
        if verb == 'up':
            region = name.removeprefix('fab-')
            (self.root / '.testbed/inventory.json').write_text(json.dumps(hosts(region, probes=region == REGIONS[0])))
        return 0

    def quiet(self, fn, *args):
        self.out = io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.out):
            return fn(*args)

    def test_regions_open_to_each_other_once_all_have_addresses(self):
        self.assertEqual(self.quiet(moqbench.do_up, self.dep, False), 0)
        self.assertEqual([r for r, _ in self.peers], REGIONS * 2)
        self.assertEqual(self.peers[0][1], [])
        last = dict(self.peers[3:])
        self.assertEqual(last[REGIONS[0]], ['203.0.113.21/32', '203.0.113.31/32'])
        self.assertEqual(last[REGIONS[1]], ['203.0.113.11/32', '203.0.113.12/32', '203.0.113.31/32'])
        inv = json.loads((self.root / '.testbed/inventory.json').read_text())
        self.assertEqual((inv['deployment'], [h['region'] for h in inv['relays']], len(inv['probes'])), ('fab', REGIONS, 1))

    def test_a_failed_region_stops_and_is_still_removed(self):
        self.fail = 'fab-us-chicago-1'
        self.assertEqual(self.quiet(moqbench.do_up, self.dep, False), 1)
        self.assertIn('moqbench down fab', self.out.getvalue())
        self.fail, self.calls = None, []
        with mock.patch.object(moqbench, 'oci_instances', lambda dep: []):
            self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 0)
        self.assertEqual(self.calls, [('fab-us-ashburn-1', 'destroy'), ('fab-us-chicago-1', 'destroy')])

    def test_down_asks_every_region_what_is_left(self):
        self.quiet(moqbench.do_up, self.dep, False)
        left = {'fab-us-phoenix-1': [['fab-us-phoenix-1-relay-01', 'RUNNING']]}
        with mock.patch.object(moqbench, 'oci_instances', lambda dep: left.get(dep.name, [])):
            self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 1)
            self.assertIn('us-phoenix-1: LEFT', self.out.getvalue())
            self.assertTrue((self.root / '.testbed/inventory.json').exists())
            left.clear()
            self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 0)
        self.assertFalse((self.root / '.testbed/inventory.json').exists())


class Addresses(unittest.TestCase):
    def setUp(self):
        self.dep = deployment()
        self.fab = VMFabric(self.dep, inventory=merged(self.dep))

    def test_private_within_a_region_public_across(self):
        fab = self.fab
        self.assertEqual(fab.link_address('ashburn', 'phoenix'), '203.0.113.31')
        self.assertEqual(fab.addr['links'][('ashburn', 'chicago')],
                         {'name': 'ashburn-chicago', 'ashburn': '203.0.113.11', 'chicago': '203.0.113.21'})
        self.assertEqual(fab.client_url('ashburn'), 'moqt://10.42.1.1:4433')  # the publisher, in the same region
        self.assertEqual(fab.client_url('phoenix'), 'moqt://203.0.113.31:4433')
        self.assertEqual(fab.client_url('phoenix', 'phoenix'), 'moqt://10.42.1.1:4433')
        self.assertEqual(fab.names_by_address()['203.0.113.21'], 'chicago')
        argv = fab.adapter_for('ashburn').command('ashburn', fab.ctx())
        self.assertIn('203.0.113.21:33434', argv)

    def test_subscribers_run_beside_their_relay(self):
        test = dict(type='fabric', scenario='steady', topology='full', seconds=3)
        with tempfile.TemporaryDirectory() as tmp, mock.patch('fabric.vm.load_inventory', lambda dep: merged(dep)):
            run = Run(self.dep, test, 't', tmp)
            launched = {}
            run.launch = lambda name, argv, where=None, **kw: launched.setdefault(name, (where, argv))
            run.fab.telemetry, run.fab.now, run.wait = (lambda *a, **k: None), (lambda: 1.0), (lambda *a: [])
            run.out.mkdir(parents=True)
            run.stream()
        self.assertEqual({n: w for n, (w, _) in launched.items()},
                         {'pub': None, 'sub-ashburn': 'ashburn', 'sub-chicago': 'chicago', 'sub-phoenix': 'phoenix'})
        self.assertIn('moqt://10.42.1.1:4433', launched['sub-phoenix'][1])


if __name__ == '__main__':
    unittest.main()
