"""Outside relays: fabric nodes the harness does not run, on Docker and VM fabrics."""
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import config  # noqa: E402
from fabric import faults, report, topology  # noqa: E402
from fabric.adapter import Unsupported  # noqa: E402
from fabric.docker import DockerFabric  # noqa: E402
from fabric.run import Run  # noqa: E402
from fabric.vm import VMFabric  # noqa: E402

loader = importlib.machinery.SourceFileLoader('moqbench_outside', str(ROOT / 'bin/moqbench'))
moqbench = importlib.util.module_from_spec(importlib.util.spec_from_loader('moqbench_outside', loader))
loader.exec_module(moqbench)
loader = importlib.machinery.SourceFileLoader('fabric_view_outside', str(ROOT / 'bin/fabric-view'))
fv = importlib.util.module_from_spec(importlib.util.spec_from_loader('fabric_view_outside', loader))
loader.exec_module(fv)

EXT = '192.0.2.10'
OUTSIDE = dict(name='ext', roles=['relay'], external=EXT, viewer_url='https://relay.example.org/moq-relay')


def docker(outside=None, fabric=None, extra=()):
    nodes = [dict(name='aio', roles=['relay'], adapter='aiomoqt-relay'),
             dict(name='laps', roles=['relay'], adapter='laps', image='laps:t'),
             {**OUTSIDE, **(outside or {})},
             dict(name='client', roles=['subscriber', 'publisher', 'probe']), *extra]
    data = dict(provider='docker', host='local', nodes=nodes,
                fabric={'order': ['aio', 'laps', 'ext'], 'topology': 'full', **(fabric or {})})
    return config.Deployment('out', data)


INV = {'deployment': 'outvm', 'provider': 'oci', 'user': 'ubuntu', 'ssh_key_file': '/k', 'schema': 3,
       'relay': {'public': '203.0.113.1', 'private': '10.42.1.11', 'name': 'relay'},
       'relays': [{'public': f'203.0.113.{i}', 'private': f'10.42.1.1{i}', 'name': f'relay-0{i}'} for i in (1, 2)],
       'clients': [],
       'probes': [{'public': '203.0.113.31', 'private': '10.42.1.31'}]}


def vm_deployment(**fabric):
    nodes = [dict(name=n, instance='VM.Standard.E6.Flex', ocpus=4, roles=['relay']) for n in ('r1', 'r2')]
    nodes += [dict(OUTSIDE), dict(name='ref', instance='VM.Standard.E6.Flex', ocpus=4, roles=['probe', 'subscriber'])]
    return config.Deployment('outvm', dict(provider='oci', region='r', nodes=nodes,
                                           fabric={'order': ['r1', 'ext', 'r2'], 'topology': 'full', **fabric}))


class Recorder:
    local = False

    def __init__(self, log, target):
        self.log, self.target = log, target

    def sh(self, script, check=True, timeout=None):
        self.log.append((self.target, script))
        return type('R', (), {'stdout': '{"t0": 1.0, "t1": 1.2, "rc": 0}', 'returncode': 0})()


def vm():
    fab = VMFabric(vm_deployment(), inventory=INV)
    log, guard = [], fab.hostfor
    fab.hostfor = lambda t: (guard(t), Recorder(log, t))[1] if t in fab.outside else Recorder(log, t)
    fab.user = '1000:1000'
    return fab, log


class Config(unittest.TestCase):
    def test_outside_relay_is_a_fabric_node_only(self):
        dep = docker()
        self.assertEqual([n['name'] for n in dep.nodes], ['aio', 'laps', 'client'])
        self.assertEqual([n['name'] for n in dep.external], ['ext'])
        self.assertEqual(dep.fabric.order, ['aio', 'laps', 'ext'])
        self.assertEqual(dep.fabric.outside, {'ext': EXT})
        self.assertEqual(dep.role_counts()['relay'], 2)
        self.assertEqual(dep.fabric.link_delay('aio', 'ext'), 0)

    def test_the_harness_dials_an_outside_relay(self):
        dep = docker(fabric={'order': ['ext', 'aio', 'laps']})
        f = dep.fabric
        self.assertEqual(topology.dialer('ext', 'aio', f.order, f.dialers), 'aio')
        self.assertEqual(topology.dialer('ext', 'laps', f.order, f.dialers), 'laps')
        self.assertEqual(topology.dialer('aio', 'laps', f.order, f.dialers), 'aio')
        self.assertEqual(topology.dial_lists(f.links, f.order, f.dialers)['ext'], [])

    def test_validation(self):
        cases = [
            (dict(outside={'instance': 'x'}), 'outside relay, which takes no instance'),
            (dict(outside={'roles': ['relay', 'subscriber']}), 'relay role only'),
            (dict(outside={'external': 'relay.example.org:33434'}), 'host name or IPv4 address'),
            (dict(outside={'viewer_url': 'http://relay.example.org'}), 'https:// WebTransport URL'),
            (dict(outside={'client_url': 'udp://relay.example.org'}), 'moqt:// or https://'),
            (dict(extra=[dict(name='load', roles=['subscriber'], client_url='moqt://x')]), 'only to outside relays'),
            (dict(fabric={'dial': [['ext', 'aio']]}), 'accepts peers only'),
            (dict(fabric={'metrics': [['ext', 'aio', 300]]}), 'its costs are set by whoever runs it'),
            (dict(fabric={'link_delays': [['aio', 'ext', 20]]}), 'names an outside relay'),
            (dict(extra=[dict(name='probe', roles=['peer'], dials=['ext'])]), 'dials an outside relay'),
        ]
        for kw, msg in cases:
            with self.subTest(msg=msg), self.assertRaisesRegex(config.ConfigError, msg):
                docker(**kw)
        with self.assertRaisesRegex(config.ConfigError, 'outside relays \\(external\\) need a \\[fabric\\] table'):
            config.Deployment('x', dict(provider='oci', nodes=[
                dict(name='r', instance='i', roles=['relay']), dict(OUTSIDE),
                dict(name='c', instance='i', roles=['subscriber'])]))
        with self.assertRaisesRegex(config.ConfigError, 'not only outside ones'):
            config.Deployment('x', dict(provider='docker', host='local', fabric={}, nodes=[
                dict(OUTSIDE), dict(OUTSIDE, name='ext2'), dict(name='c', roles=['subscriber'])]))

    def test_cloud_hosts_leave_outside_relays_out(self):
        dep = vm_deployment()
        self.assertEqual(dep.tfvars()['relay_count'], 2)
        nodes = [dict(name=n, region=r, instance='VM.Standard.E6.Flex', roles=['relay'])
                 for n, r in (('a', 'us-ashburn-1'), ('c', 'us-chicago-1'))]
        nodes += [dict(OUTSIDE), dict(name='ref', region='us-ashburn-1', instance='VM.Standard.E6.Flex',
                                      roles=['probe', 'subscriber'])]
        dep = config.Deployment('reg', dict(provider='oci', region='us-ashburn-1', nodes=nodes,
                                            fabric={'order': ['a', 'c', 'ext'], 'topology': 'full'}))
        self.assertEqual(sorted(dep.parts()), ['us-ashburn-1', 'us-chicago-1'])
        self.assertEqual([n['name'] for n in dep.parts()['us-chicago-1'].nodes], ['c'])


class Docker(unittest.TestCase):
    def test_addresses_and_urls(self):
        fab = DockerFabric(docker())
        self.assertEqual(fab.managed, ['aio', 'laps'])
        self.assertEqual(fab.link_address('aio', 'ext'), EXT)
        self.assertEqual(fab.names_by_address()[EXT], 'ext')
        self.assertEqual(fab.client_url('ext'), f'moqt://{EXT}:4433/moq-relay')
        other = DockerFabric(docker(outside={'client_url': 'https://relay.example.org/moq'}))
        self.assertEqual(other.client_url('ext'), 'https://relay.example.org/moq')
        self.assertEqual(fab.viewers(), {'ext': 'https://relay.example.org/moq-relay'})

    def test_each_relay_type_dials_the_outside_relay(self):
        fab = DockerFabric(docker())
        ctx = fab.ctx()
        self.assertIn(f'{EXT}:33434', fab.adapter_for('aio').command('aio', ctx))
        self.assertIn(f'{EXT}:33434', fab.adapter_for('laps').command('laps', ctx))
        moqx = DockerFabric(docker(fabric={'adapter': 'moqx-peering', 'order': ['ext', 'aio', 'laps', 'mx']},
                                   extra=[dict(name='mx', roles=['relay'])]))
        cfg = json.loads(moqx.adapter_for('mx').render('mx', moqx.ctx())['config.yaml'])
        self.assertIn({'host': EXT, 'port': 33434}, cfg['fabric']['peers'])

    def test_compose_runs_only_its_own_relays(self):
        fab = DockerFabric(docker())
        doc = fab.compose(1000, 1000)
        self.assertNotIn('ext', doc['services'])
        self.assertNotIn('ext-relay', doc['services'])
        self.assertIn('outside', doc['networks'])
        self.assertNotIn('internal', doc['networks']['outside'])
        self.assertIn('outside', doc['services']['aio']['networks'])
        self.assertIn('outside', doc['services']['client']['networks'])
        self.assertEqual(sorted(n for n in doc['networks'] if n.startswith('l-')), ['l-aio-laps'])
        self.assertNotIn('viewer', doc['networks'])
        line = DockerFabric(docker(fabric={'topology': 'line', 'order': ['ext', 'aio', 'laps']})).compose(1000, 1000)
        self.assertNotIn('outside', line['services']['laps']['networks'])

    def test_verbs_on_an_outside_relay_are_skipped(self):
        fab = DockerFabric(docker())
        for ev in (dict(verb='node.kill', on='ext'), dict(verb='peer.restart', on='ext', peer='aio'),
                   dict(verb='link.impair', on='aio', peer='ext', netem='delay 5ms')):
            with self.subTest(verb=ev['verb']):
                out = faults.apply(fab, ev)
                self.assertIsNone(out['ok'])
                self.assertIn('skipped', out)
        self.assertEqual(fab.observer('ext', 'aio'), ('aio', 'ext'))
        self.assertEqual(fab.observer('aio', 'ext'), ('aio', 'ext'))

    def test_watch_link_has_no_certificate_hash(self):
        fab = DockerFabric(docker())
        links = Run.watch_links(types.SimpleNamespace(fab=fab, video_ns='v', sub_draft=18))
        self.assertIn('url=https%3A%2F%2Frelay.example.org%2Fmoq-relay', links['ext'])
        self.assertNotIn('hash=', links['ext'])


class VM(unittest.TestCase):
    def test_addresses(self):
        fab, _ = vm()
        self.assertEqual(fab.address('ext', 'r1'), EXT)
        self.assertEqual(fab.address('r1', 'ext'), '203.0.113.1')
        self.assertEqual(fab.address('r2', 'r1'), '10.42.1.12')
        self.assertEqual(fab.names_by_address()[EXT], 'ext')
        self.assertEqual(fab.targets(), ['r1', 'r2', 'ref'])
        self.assertEqual(fab.sub_target('ext'), 'ref')
        cfg = json.loads(fab.adapter.render('r2', fab.ctx())['config.yaml'])
        self.assertEqual(cfg['fabric']['peers'], [{'host': EXT, 'port': 33434}])
        self.assertTrue(fab.addr['links'][('r1', 'ext')]['outside'])

    def test_outside_host_refuses_commands(self):
        fab = VMFabric(vm_deployment(), inventory=INV)
        with self.assertRaises(Unsupported):
            fab.hostfor('ext')

    def test_link_faults_toward_an_outside_relay_run_at_the_harness_end(self):
        fab, log = vm()
        out = faults.apply(fab, dict(verb='link.impair', on='r1', peer='ext', netem='delay 5ms'))
        self.assertTrue(out['ok'])
        (t1, s1), (t2, s2) = log
        self.assertEqual((t1, t2), ('r1', 'r1'))
        self.assertIn(f'egress pref 102 protocol ip flower dst_ip {EXT}', s1)
        self.assertIn(f'ingress pref 202 protocol ip flower src_ip {EXT}', s2)

    def test_counters_include_the_outside_relay(self):
        fab, log = vm()
        fab.counters('r1')
        self.assertIn(f'ip daddr {EXT} counter comment "ext"', log[0][1])


class Up(unittest.TestCase):
    def test_outside_relays_join_the_firewall(self):
        dep = vm_deployment()
        seen = []
        with mock.patch.object(moqbench, 'blocked', lambda d: False), \
                mock.patch.object(moqbench, 'up_one', lambda d, dry: seen.append(d.account.get('fabric_peers')) or 0):
            self.assertEqual(moqbench.do_up(dep, True), 0)
        self.assertEqual(seen, [[f'{EXT}/32']])


class View(unittest.TestCase):
    def test_sessions_to_an_outside_relay_are_named_by_address(self):
        names = {'10.77.0.101': 'aio', '10.77.1.12': 'laps', EXT: 'ext'}
        doc = {'peers': [dict(contact='laps', host='10.77.1.12', status='connected'),
                         dict(contact='its-own-id', host=EXT, status='connected')]}
        self.assertEqual([(r['peer'], r['up']) for r in fv.sessions(doc, names)], [('laps', True), ('ext', True)])
        meta = dict(order=['aio', 'laps', 'ext'], outside={'ext': dict(host='relay.example.org', address=EXT)})
        self.assertEqual(fv.view_of(meta, Path('.'))['outside'], {'ext': 'relay.example.org'})


class Summary(unittest.TestCase):
    def test_text_names_outside_relays(self):
        s = dict(label='l', scenario='s', topology='full', links=[], sent=0, subscribers={}, verdicts=[],
                 outside={'ext': 'relay.example.org'})
        self.assertIn('outside relays (state, CPU and memory not read): ext at relay.example.org', report.text(s))


if __name__ == '__main__':
    unittest.main()
