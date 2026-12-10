"""A fabric across regions: its parts, the order they are made and removed in, one host list, and its addresses."""
import contextlib
import copy
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import tomllib
import unittest
from unittest import mock
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import config  # noqa: E402
import inventory  # noqa: E402
from fabric import certs  # noqa: E402
from fabric.docker import FabricError  # noqa: E402
from fabric.run import Run, load_scenario  # noqa: E402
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


OCI = """#!/bin/sh
# A stand-in oci: the hosts of the deployment its query names in its --region and compartment, or an expired login.
[ -e "$CLOUD/expired" ] && exit 1
while [ $# -gt 0 ]; do case $1 in --region) region=$2 ;; --query) query=$2 ;; --compartment-id) comp=$2 ;; esac; shift; done
[ "$comp" = c ] || region=$region@$comp
name=${query#*"=='"}; name=${name%%"'"*}
[ -e "$CLOUD/$region/$name" ] && echo "[[\\"$name-relay-01\\", \\"RUNNING\\"]]" || echo "[]"
"""


class UpAndDown(unittest.TestCase):
    """The cloud is a folder: CLOUD/<region>/<name> exists while that deployment has hosts there, and <region>@<compartment>
    outside compartment c. As with the real provider, destroying hosts that its account cannot see succeeds."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cloud, self.calls, self.peers, self.broken = Path(tmp.name) / 'cloud', [], [], None
        (self.cloud / 'bin').mkdir(parents=True)
        (self.cloud / 'bin/oci').write_text(OCI)
        (self.cloud / 'bin/oci').chmod(0o755)
        self.root = self.worktree(Path(tmp.name) / 'one')
        self.real_write = config.write_tfvars
        env = dict(os.environ, CLOUD=str(self.cloud), PATH=f'{self.cloud}/bin:{os.environ["PATH"]}')
        for patch in (mock.patch.object(moqbench, 'ROOT', self.root), mock.patch.object(moqbench, 'call', self.call),
                      mock.patch.object(moqbench, 'wait_for_ssh', lambda dep: None),
                      mock.patch.object(moqbench.config, 'write_tfvars', self.write_tfvars), mock.patch.dict(os.environ, env)):
            patch.start()
            self.addCleanup(patch.stop)
        self.dep = deployment()

    @staticmethod
    def worktree(root):
        (root / '.testbed/deployments').mkdir(parents=True)
        (root / 'oci/envs').mkdir(parents=True)
        return root

    def write_tfvars(self, dep):
        self.peers.append((dep.region, dep.tfvars().get('fabric_peers')))
        return self.real_write(dep, self.root)

    def call(self, cmd, env=None, dry=False, stdout=None):
        name, verb = cmd[1], cmd[2]
        self.calls.append((name, verb))
        if dry:
            return 0
        settings = (self.root / 'oci/envs' / f'{name}.local.tfvars').read_text()
        region, comp = (json.loads(settings.partition(f'\n{k} = ')[2].partition('\n')[0]) for k in ('region', 'compartment_ocid'))
        hosted, record = self.cloud / (region if comp == 'c' else f'{region}@{comp}') / name, self.root / '.testbed/deployments' / name
        state = self.root / 'oci/terraform.tfstate.d' / name / 'terraform.tfstate'
        if verb == 'up':
            hosted.parent.mkdir(exist_ok=True)
            hosted.touch()
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text('{"resources": [{}]}')
            if name != self.broken:
                record.write_text(f'oci {name}\n')
            known = region if region in REGIONS else REGIONS[2]
            (self.root / '.testbed/inventory.json').write_text(json.dumps(hosts(known, probes=region == REGIONS[0])))
        elif name != self.broken:
            for path in (hosted, record, state):
                path.unlink(missing_ok=True)
        return int(name == self.broken)

    def running(self):
        return sorted(f'{p.parent.name}/{p.name}' for p in self.cloud.glob('*/fab*'))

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
        self.broken = 'fab-us-chicago-1'
        self.assertEqual(self.quiet(moqbench.do_up, self.dep, False), 1)
        self.assertIn('moqbench down fab', self.out.getvalue())
        self.assertEqual(len(self.running()), 2)
        self.broken, self.calls = None, []
        self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 0)
        self.assertEqual(self.calls, [('fab-us-ashburn-1', 'destroy'), ('fab-us-chicago-1', 'destroy')])
        self.assertEqual(self.running(), [])

    def test_down_asks_every_region_what_is_left(self):
        self.quiet(moqbench.do_up, self.dep, False)
        self.broken = 'fab-us-phoenix-1'
        self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 1)
        self.assertIn('us-phoenix-1: LEFT', self.out.getvalue())
        self.assertTrue((self.root / '.testbed/inventory.json').exists())
        self.broken = None
        self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 0)
        self.assertEqual(self.running(), [])
        self.assertFalse((self.root / '.testbed/inventory.json').exists())

    def test_down_removes_a_region_the_file_no_longer_names(self):
        self.quiet(moqbench.do_up, self.dep, False)
        edited = deployment(lambda d: d['nodes'][2].update(region='uk-london-1'))
        self.assertEqual(self.quiet(moqbench.do_down, edited, False), 0)
        self.assertEqual(self.running(), [])
        self.assertIn('us-phoenix-1: nothing left', self.out.getvalue())

    def test_down_removes_one_region_after_the_file_names_three(self):
        def one(d):
            for n in d['nodes']:
                n['region'] = 'us-ashburn-1'
        self.quiet(moqbench.do_up, deployment(one), False)
        self.assertEqual(self.running(), ['us-ashburn-1/fab'])
        self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 0)
        self.assertEqual(self.running(), [])

    def test_up_waits_for_the_old_regions_to_be_removed(self):
        self.quiet(moqbench.do_up, self.dep, False)
        edited, before = deployment(lambda d: d['nodes'][2].update(region='uk-london-1')), self.running()
        self.assertEqual(self.quiet(moqbench.do_up, edited, False), 1)
        self.assertIn('us-phoenix-1 from an earlier up: run ./bin/moqbench down fab first', self.out.getvalue())
        self.assertEqual(self.running(), before)
        self.assertEqual(self.quiet(moqbench.do_down, edited, False), 0)
        self.assertEqual(self.quiet(moqbench.do_up, edited, False), 0)
        self.assertIn('uk-london-1/fab-uk-london-1', self.running())

    def test_hosts_removed_by_hand_do_not_block_up(self):
        self.quiet(moqbench.do_up, self.dep, False)
        for host in self.cloud.glob('*/fab*'):
            host.unlink()
        edited = deployment(lambda d: d['nodes'][2].update(region='uk-london-1'))
        self.assertEqual(self.quiet(moqbench.do_up, edited, False), 1)
        self.assertEqual(self.quiet(moqbench.do_down, edited, False), 0)
        self.assertEqual(self.quiet(moqbench.do_up, edited, False), 0)

    def test_a_region_that_cannot_be_asked_names_its_record(self):
        self.quiet(moqbench.do_up, self.dep, False)
        (self.cloud / 'expired').touch()
        edited = deployment(lambda d: d['nodes'][2].update(region='uk-london-1'))
        self.quiet(moqbench.do_down, edited, False)
        record = 'oci/envs/fab-us-phoenix-1.local.tfvars'
        self.assertIn(f'fab-us-phoenix-1 is gone, delete {record}', self.out.getvalue())
        (self.root / record).unlink()
        self.assertEqual(self.quiet(moqbench.do_up, edited, False), 0)

    def lose(self, name):
        (self.root / 'oci/envs' / f'{name}.local.tfvars').unlink()

    def test_a_lost_region_fails_up_and_down_until_its_record_is_gone(self):
        edited = deployment(lambda d: d['nodes'][2].update(region='uk-london-1'))
        for failed in (None, 'fab-us-phoenix-1'):  # phoenix created whole, or only in part
            with self.subTest(failed=failed):
                self.broken = failed
                self.quiet(moqbench.do_up, self.dep, False)
                self.broken = None
                self.lose('fab-us-phoenix-1')
                for verb in (moqbench.do_up, moqbench.do_down):
                    self.assertEqual(self.quiet(verb, edited, False), 1)
                    self.assertIn('fab-us-phoenix-1 was created here in us-phoenix-1', self.out.getvalue())
                self.assertEqual(self.running(), ['us-phoenix-1/fab-us-phoenix-1'])
                (self.cloud / 'us-phoenix-1/fab-us-phoenix-1').unlink()
                record = self.out.getvalue().partition('then delete ')[2].split()[0]
                self.assertEqual(record.startswith('oci/terraform.tfstate.d'), bool(failed))
                shutil.rmtree(self.root / record) if failed else (self.root / record).unlink()
                shutil.rmtree(self.root / 'oci/terraform.tfstate.d')
                self.assertEqual(self.quiet(moqbench.do_up, edited, False), 0)
                self.assertEqual(self.quiet(moqbench.do_down, edited, False), 0)

    def test_a_lost_single_region_is_not_forgotten(self):
        def one(d):
            for n in d['nodes']:
                n['region'] = 'us-ashburn-1'
        self.quiet(moqbench.do_up, deployment(one), False)
        self.lose('fab')
        for verb in (moqbench.do_up, moqbench.do_down):
            for dep in (self.dep, deployment(one)):
                self.assertEqual(self.quiet(verb, dep, False), 1)
                self.assertIn('fab was created here', self.out.getvalue())
        self.assertEqual(self.running(), ['us-ashburn-1/fab'])

    def in_compartment(self, name, edit=None):
        dep = deployment(edit)
        dep.account['compartment_ocid'] = name
        return dep

    def test_a_region_still_named_is_lost_too(self):
        self.quiet(moqbench.do_up, self.dep, False)
        self.lose('fab-us-phoenix-1')
        for dep in (self.dep, self.in_compartment('other')):  # the account settings may have changed since up
            for verb in (moqbench.do_up, moqbench.do_down):
                self.assertEqual(self.quiet(verb, dep, False), 1)
                self.assertIn('Put oci/envs/fab-us-phoenix-1.local.tfvars back', self.out.getvalue())
                self.assertNotIn('us-phoenix-1: nothing left', self.out.getvalue())
                self.assertIn('us-phoenix-1/fab-us-phoenix-1', self.running())
                self.assertTrue((self.root / '.testbed/deployments/fab-us-phoenix-1').exists())

    def test_another_compartment_needs_a_down_first(self):
        self.quiet(moqbench.do_up, self.dep, False)
        before, other = self.running(), self.in_compartment('other')
        self.assertEqual(self.quiet(moqbench.do_up, other, False), 1)
        self.assertIn('created in another compartment than the account settings name now: run ./bin/moqbench down fab first',
                      self.out.getvalue())
        self.assertEqual(self.running(), before)
        self.assertEqual(self.quiet(moqbench.do_down, other, False), 0)  # by the settings it was created with
        self.assertEqual(self.running(), [])
        self.assertEqual(self.quiet(moqbench.do_up, other, False), 0)
        self.assertEqual(len(self.running()), 3)

    def test_another_deployments_hosts_are_left_alone(self):
        def one(d):
            for n in d['nodes']:
                n['region'] = 'us-ashburn-1'
        own = deployment(one, name='fab-us-ashburn-1')
        self.quiet(moqbench.do_up, own, False)
        settings = self.root / 'oci/envs/fab-us-ashburn-1.local.tfvars'
        before = settings.read_text()
        for verb in (moqbench.do_up, moqbench.do_down):
            self.assertEqual(self.quiet(verb, self.dep, False), 1)
            self.assertIn('fab-us-ashburn-1 belongs to deployments/fab-us-ashburn-1.toml', self.out.getvalue())
        self.assertEqual((self.running(), settings.read_text()), (['us-ashburn-1/fab-us-ashburn-1'], before))
        with self.assertRaisesRegex(config.ConfigError, 'belongs to deployments/fab-us-ashburn-1.toml'):
            self.real_write(self.dep.parts()['us-ashburn-1'], self.root)
        self.assertEqual(self.quiet(moqbench.do_down, own, False), 0)

    def test_hosts_made_with_testbed_sh_are_left_alone(self):
        name = 'fab-us-phoenix-1'
        state = self.root / 'oci/terraform.tfstate.d' / name / 'terraform.tfstate'
        state.parent.mkdir(parents=True)
        state.write_text('{"resources": [{}]}')  # from another environment, failed before its record was written
        self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 1)
        self.assertEqual(self.calls, [])
        (self.root / '.testbed/deployments' / name).write_text('oci my-tenancy\n')
        self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 1)
        self.assertIn(f'made with bin/testbed.sh: remove it with ./bin/testbed.sh {name} destroy', self.out.getvalue())
        self.assertEqual(self.calls, [])

    def test_hosts_made_with_testbed_sh_under_a_name_once_ours(self):
        self.quiet(moqbench.do_up, self.dep, False)
        name = 'fab-us-phoenix-1'
        (self.root / '.testbed/deployments' / name).write_text('oci my-tenancy\n')
        self.calls.clear()
        self.assertEqual(self.quiet(moqbench.do_up, self.dep, False), 1)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 1)
        self.assertIn(f'made with bin/testbed.sh: remove it with ./bin/testbed.sh {name} destroy', self.out.getvalue())
        self.assertNotIn((name, 'destroy'), self.calls)
        self.assertEqual(self.running(), [f'us-phoenix-1/{name}'])

    def test_an_environment_of_its_own_name(self):
        (self.root / '.testbed/deployments/fab').write_text('oci fab\n')
        (self.root / 'oci/envs/fab.local.tfvars').write_text('region = "us-ashburn-1"\n')
        self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 1)
        self.assertEqual(self.out.getvalue().count('fab was made with bin/testbed.sh: remove it with ./bin/testbed.sh fab destroy'), 1)
        self.assertNotIn('nothing here was created', self.out.getvalue())

    def test_a_damaged_state(self):
        for name, stops in (('other', False), ('fab-us-phoenix-1', True)):
            state = self.root / 'oci/terraform.tfstate.d' / name / 'terraform.tfstate'
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text('{"resources": [')
            for verb in (moqbench.do_up, moqbench.do_down):
                if stops:
                    with self.assertRaisesRegex(config.ConfigError, f'{name}/terraform.tfstate: cannot read'):
                        self.quiet(verb, self.dep, False)
                else:
                    self.assertEqual(self.quiet(verb, self.dep, False), 0)

    def test_a_failed_destroy_never_suggests_deleting_its_settings(self):
        self.quiet(moqbench.do_up, self.dep, False)
        self.broken = 'fab-us-phoenix-1'
        (self.cloud / 'expired').touch()
        self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 1)
        self.assertNotIn('delete oci/envs/fab-us-phoenix-1', self.out.getvalue())
        self.assertIn('delete oci/envs/fab-us-chicago-1', self.out.getvalue())

    def test_settings_edited_by_hand(self):
        self.quiet(moqbench.do_up, self.dep, False)
        path = self.root / 'oci/envs/fab-us-phoenix-1.local.tfvars'
        path.write_text(path.read_text() + '\n\n')
        self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 0)
        self.quiet(moqbench.do_up, self.dep, False)
        path.write_text(path.read_text() + 'x = y\n')
        with self.assertRaisesRegex(config.ConfigError, 'fab-us-phoenix-1.local.tfvars: not as moqbench wrote it'):
            self.quiet(moqbench.do_down, self.dep, False)

    def test_down_fails_where_nothing_was_created(self):
        self.quiet(moqbench.do_up, self.dep, False)
        before, elsewhere = self.running(), self.worktree(self.root.parent / 'two')
        with mock.patch.object(moqbench, 'ROOT', elsewhere):
            self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 1)
            self.assertIn('run down where up ran', self.out.getvalue())
        self.assertEqual(self.running(), before)

    def test_down_fails_when_it_cannot_check(self):
        self.quiet(moqbench.do_up, self.dep, False)
        (self.cloud / 'expired').touch()
        self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 1)
        self.assertIn('us-phoenix-1: could not check', self.out.getvalue())
        (self.cloud / 'expired').unlink()
        self.assertEqual(self.quiet(moqbench.do_down, self.dep, False), 0)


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


class Video(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clip = Path(self.tmp.name) / 'c.mp4'
        self.clip.write_bytes(b'mp4')

    def run_for(self, edit=None):
        def apply(d):
            d['fabric']['clip'] = str(self.clip)
            if edit:
                edit(d)
        test = config.load_suite('example-regions-video').fabric_tests[0]
        with mock.patch('fabric.vm.load_inventory', lambda dep: merged(dep)):
            run = Run(deployment(apply), test, 't', self.tmp.name)
        run.fab.local_dir = Path(self.tmp.name) / 'fabric'
        return run

    def test_links_open_the_public_addresses(self):
        run = self.run_for()
        run.fab.render()
        links = run.watch_links()
        self.assertEqual(list(links), ['ashburn', 'phoenix'])
        q = {k: v[0] for k, v in urllib.parse.parse_qs(links['phoenix'].partition('&')[2]).items()}
        self.assertEqual((q['url'], q['ns']), ('https://203.0.113.31:4433/', run.video_ns))
        self.assertEqual(q['hash'], certs.fingerprint(run.fab.certificate('phoenix')))
        argv = {n: run.fab.adapter_for(n).command(n, run.fab.ctx()) for n in run.fab.order}
        self.assertEqual([n for n, a in argv.items() if '--dual' in a], ['ashburn', 'phoenix'])

    def test_only_the_publisher_gets_the_clip(self):
        fab = self.run_for().fab
        got = {}

        class Host:
            def __init__(self, token):
                self.token = token

            def sh(self, *args, **kw):
                return mock.Mock(returncode=0, stdout='1000\n1000\n')

            def push(self, folder, remote):
                got[self.token] = (Path(folder) / 'bin/clip.mp4').is_file()
        fab.hostfor = Host
        fab.wait_ready = fab.wait_links = lambda *a: 1.0
        with mock.patch('fabric.vm.runtime_metrics'), mock.patch('fabric.vm.apply_link_delays'):
            fab.up()
        self.assertEqual(got, dict(ashburn=False, chicago=False, phoenix=False, ref=True))

    def test_viewer_port_is_the_relays_own(self):
        with self.assertRaisesRegex(FabricError, "own client port, 4433"):
            self.run_for(lambda d: d['nodes'][2].update(viewer_port=4443))

    def test_ten_minutes_of_path_changes(self):
        events = load_scenario('video-demo')['event']
        self.assertEqual([e['at_s'] for e in events], list(range(60, 600, 60)))
        self.assertEqual([e['metric'] for e in events], [100, 300] * 4 + [100])


class Mixed(unittest.TestCase):
    """deployments/oci-mixed-regions.toml: aiomoqt-relay, LAPS and moqx, one per region."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clip = Path(self.tmp.name) / 'c.mp4'
        self.clip.write_bytes(b'mp4')
        data = tomllib.loads((ROOT / 'deployments/oci-mixed-regions.toml').read_text())
        data['fabric']['clip'] = str(self.clip)
        self.dep = config.Deployment('mix', data, dict(ACCOUNT))

    def test_one_implementation_per_region(self):
        f = self.dep.fabric
        self.assertEqual([f.node_adapter(n) for n in f.order], ['aiomoqt-relay', 'laps', 'moqx-peering'])
        self.assertEqual([f.node_image(n) for n in f.order], [f.peer_image, 'laps:latest', 'moqx-peering:latest'])
        self.assertEqual(f.runtime_metrics(), {('ashburn', 'phoenix'): 300})
        self.assertEqual(list(self.dep.parts()), REGIONS)

    def test_viewers_on_ashburn_and_phoenix(self):
        test = config.load_suite('example-mixed-video').fabric_tests[0]
        with mock.patch('fabric.vm.load_inventory', lambda dep: merged(dep)):
            run = Run(self.dep, test, 't', self.tmp.name)
        run.fab.local_dir = Path(self.tmp.name) / 'fabric'
        run.fab.render()
        urls = {n: urllib.parse.parse_qs(link.partition('?')[2])['url'][0] for n, link in run.watch_links().items()}
        self.assertEqual(urls, {'ashburn': 'https://203.0.113.11:4433/', 'phoenix': 'https://203.0.113.31:4433/moq-relay'})
        self.assertEqual((run.scen['video'], run.sub_draft), (True, 18))


if __name__ == '__main__':
    unittest.main()
