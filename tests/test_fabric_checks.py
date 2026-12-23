"""Config validation, peer sessions, announcement delivery, subscribe races, peer verbs, both-way restarts, cross-draft
runs and empty track names: rendering, run steps and verdicts, without Docker or a network."""
import importlib.util
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import config  # noqa: E402
from fabric import aiomoqt_relay, certs, cli, faults, laps, report  # noqa: E402
from fabric import run as runmod  # noqa: E402
from fabric.adapter import Unsupported  # noqa: E402
from fabric.docker import DockerFabric  # noqa: E402
from fabric.moqx_peering import MoqxPeering, identity, peer_rows  # noqa: E402
from fabric.run import Run, load_scenario  # noqa: E402

NEW = ['config-check', 'peer-session', 'announce-delivery', 'subscribe-race', 'peer-verbs', 'relay-restart-both-ways',
       'cross-draft', 'empty-track-name']


def fabric_run(scenario, deployment='docker-fabric-example', **test):
    test = dict(type='fabric', scenario=scenario, topology=test.pop('topology', 'line'), seconds=test.pop('seconds', 60),
                **test)
    return Run(config.load_deployment(deployment), test, 't', tempfile.mkdtemp())


def drive(run, step):
    """Run one mode's step with launches recorded and no waiting: [(name, argv)]."""
    launched = []
    run.launch = lambda name, argv, where=None, limit_s=None, pidfile=None: launched.append((name, argv))
    run.fab.telemetry = lambda *a, **k: None
    run.fab.now = lambda: 100.0
    run.wait = lambda names, limit: []
    with mock.patch.object(runmod.time, 'sleep', lambda s: None), \
            mock.patch.object(runmod.faults, 'Timeline') as timeline:
        timeline.return_value.run.return_value = []
        getattr(run, step)()
    return launched


def arg(argv, flag):
    return argv[argv.index(flag) + 1]


def write_meta(folder, **over):
    meta = dict(label='t', order=['r1', 'r2', 'r3'], links=[['r1', 'r2'], ['r2', 'r3']], namespace='fab-x',
                track='probe', scenario={'publisher': 'ingest'}, test={'scenario': 'x', 'topology': 'line'},
                options={'rate': 10, 'group_size': 10, 'object_size': 100}, dialers={'r1-r2': 'r1', 'r2-r3': 'r2'},
                addressing={'access': {'hosts': {}}, 'links': []})
    meta.update(over)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'meta.json').write_text(json.dumps(meta))
    return meta


def verdicts(folder):
    return {v['check']: v for v in report.analyze(folder)['verdicts']}


class Scenarios(unittest.TestCase):
    def test_load_and_suites(self):
        for name in NEW:
            scen = load_scenario(name)
            faults.validate(scen['event'], ['r1', 'r2', 'r3'], [s['name'] for s in scen['subscriber']])
        fabric = [t['scenario'] for t in config.load_suite('example-fabric').fabric_tests]
        self.assertTrue(set(NEW) <= set(fabric))
        self.assertEqual(fabric.count('cross-draft'), 6)
        mixed = config.load_suite('example-mixed-fabric').fabric_tests
        self.assertTrue(set(NEW) <= {t['scenario'] for t in mixed})
        for suite, dep in (('example-fabric', 'docker-fabric-example'),
                           ('example-mixed-fabric', 'docker-mixed-fabric-example')):
            for test in config.load_suite(suite).fabric_tests:
                with self.subTest(suite=suite, scenario=test['scenario'], suffix=test.get('suffix')):
                    Run(config.load_deployment(dep), test, 't', tempfile.mkdtemp())

    def test_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'x.toml'
            cases = (('mode = "stream"\npub_ns = "namespace"\n', 'pub_ns'),
                     ('mode = "stream"\ntrack = 1\n', 'track'),
                     ('mode = "stream"\nsub_start_s = 5\nsub_stop_s = 3\n', 'after sub_start_s'),
                     ('mode = "stream"\n[[expect_links]]\nfrom_s = 1\nto_s = 2\n', 'give carries as'),
                     ('mode = "stream"\n[[expect_links]]\nfrom_s = 1\nto_s = 2\ncarries = true\nnode = "r1"\n',
                      'unknown'),
                     ('mode = "setup"\nback_publisher = "egress"\n', 'need mode = "stream"'),
                     ('mode = "announce"\nlate_s = 0\n', 'late_s'),
                     ('mode = "stream"\ngap_s = -1\n', 'gap_s'),
                     ('mode = "stream"\nrendezvous_s = 0\n', 'rendezvous_s'),
                     ('mode = "setup"\nrendezvous_s = 10\n', 'need mode = "stream"'))
            for text, msg in cases:
                path.write_text(text)
                with self.subTest(msg=msg), mock.patch.object(config, 'need', lambda kind, names, root=None: path), \
                        self.assertRaisesRegex(config.ConfigError, msg):
                    load_scenario('x')
        with self.assertRaisesRegex(config.ConfigError, 'pub_ns'):
            config.Suite('s', dict(test=[dict(type='fabric', scenario='steady', seconds=10, pub_ns='yes')]))
        with self.assertRaisesRegex(config.ConfigError, 'sub_draft'):
            config.Suite('s', dict(test=[dict(type='fabric', scenario='steady', seconds=10, sub_draft='18')]))
        with self.assertRaisesRegex(config.ConfigError, 'end after'):
            fabric_run('subscribe-race', seconds=20)

    def test_events(self):
        order = ['a', 'b', 'c']
        faults.validate([dict(at_s=1, verb='peer.add', on='a', peer='b', accept=False, host='http://x/y')], order)
        for bad in (dict(at_s=1, verb='peer.add', on='a', peer='b', accept='no'),
                    dict(at_s=1, verb='node.stop', on='a', accept=True),
                    dict(at_s=1, verb='peer.remove', on='a', peer='b', host='h'),
                    dict(at_s=1, verb='peer.add', on='a', peer='b', host='')):
            with self.subTest(ev=bad), self.assertRaises(faults.FaultError):
                faults.validate([bad], order)


class FakeAdmin:
    def __init__(self, get=None, post_status=200):
        self.get, self.post_status, self.calls = get or {}, post_status, []

    def __call__(self, node, method, path, body=None, base=None):
        self.calls.append((node, method, path, body, base))
        if method == 'GET':
            return {'t0': 1.0, 't1': 1.1, 'status': 200, 'body': json.dumps(self.get)}
        return {'t0': 1.0, 't1': 1.1, 'status': self.post_status, 'body': '{"error": "x"}'}


class Adapters(unittest.TestCase):
    def test_moqx_config_cases(self):
        fab = DockerFabric(config.load_deployment('docker-fabric-example'))
        ad = fab.adapter_for('r1')
        cases = {c['case']: (json.loads(c['config']), c['expect'], c['says'])
                 for c in ad.config_cases('r1', fab.ctx(), '/check')}
        self.assertEqual(list(cases)[0], 'stock')
        stock = cases['stock'][0]
        self.assertEqual((stock['peering'], stock['fabric']['tls']['key_file']),
                         ({'method': 'fabric'}, '/check/relay.key'))
        self.assertEqual(stock['listeners']['relay']['tls']['cert_file'], '/check/relay.pem')
        self.assertNotIn('fabric', cases['fabric-method-without-block'][0])
        self.assertEqual(cases['fabric-with-cluster-enabled'][0]['cluster'], {'enabled': True})
        self.assertEqual(cases['cluster-method-with-fabric'][0]['peering'], {'method': 'cluster'})
        self.assertNotIn('peering', cases['default-method-with-fabric'][0])
        self.assertEqual(cases['expired-cert'][0]['fabric']['tls']['cert_file'], '/check/expired.pem')
        self.assertEqual(cases['check-interval-1000'][0]['fabric']['check_interval_ms'], 1000)
        self.assertTrue(cases['url-peer-host'][0]['fabric']['peers'][0]['host'].startswith('http://'))
        dup = cases['duplicate-peer'][0]['fabric']['peers']
        self.assertEqual((len(dup), dup[0] == dup[1]), (2, True))
        self.assertEqual(cases['localhost-own-port'][0]['fabric']['peers'], [{'host': '127.0.0.1', 'port': 33434}])
        self.assertEqual(cases['group-readable-key'][0]['fabric']['tls']['key_file'], '/check/group.key')
        self.assertEqual({c: e for c, (_, e, _) in cases.items() if e != 'fail'},
                         {'stock': 'pass', 'group-readable-key': 'warn'})
        self.assertTrue(all(says for c, (_, e, says) in cases.items() if e == 'fail'))
        self.assertEqual(ad.validate_argv('/check/stock.yaml'),
                         ['/usr/local/bin/moqx', 'validate-config', '--config', '/check/stock.yaml'])
        other = ad.other_method('r1', fab.ctx(), '/check')
        cfg = json.loads(other['config'])
        self.assertNotIn('fabric', cfg)
        self.assertNotIn('peering', cfg)
        self.assertEqual((cfg['admin']['port'], cfg['listeners']['relay']['udp']['socket']['port']), (8001, 4434))
        self.assertEqual(other['argv'], ['/usr/local/bin/moqx', '--config', '/check/cluster.yaml'])
        fab.admin = FakeAdmin(post_status=409)
        verbs = ad.other_method_verbs(fab, 'r1', 'r2', other['base'])
        self.assertEqual([(v['verb'], v['status'], v['expect']) for v in verbs],
                         [('add-peer', 409, 409), ('remove-peer', 409, 409), ('restart-peer', 409, 409)])
        self.assertTrue(all(c[4] == 'http://127.0.0.1:8001' for c in fab.admin.calls))
        for other_ad in (laps.Laps(), aiomoqt_relay.AiomoqtRelay()):
            with self.assertRaises(Unsupported):
                other_ad.config_cases('r1', fab.ctx(), '/check')

    def test_moqx_fabric_api(self):
        dep = config.load_deployment('docker-fabric-example')
        dep.fabric.moqx_api = 'fabric'
        fab = DockerFabric(dep)
        ad = fab.adapter_for('r1')
        cases = {c['case']: (json.loads(c['config']), c['expect'], c['says'])
                 for c in ad.config_cases('r1', fab.ctx(), '/check')}
        self.assertNotIn('peering', cases['stock'][0])
        self.assertEqual(list(cases)[:3], ['stock', 'fabric-with-cluster-enabled', 'check-interval-1000'])
        self.assertEqual(cases['fabric-with-cluster-enabled'][1:], ('fail', 'cluster and fabric are both set'))
        other = ad.other_method('r1', fab.ctx(), '/check')
        self.assertNotIn('fabric', json.loads(other['config']))
        self.assertEqual(other['ready'], '/fabric')
        fab.admin = FakeAdmin(get={'node_id': '1.0:2.0', 'peers': []}, post_status=409)
        ad.other_method_verbs(fab, 'r1', 'r2', other['base'])
        ad.peer_metric(fab, 'r1', 'r2', 7)
        self.assertEqual(ad.node_identity(fab, 'r1')['node_id'], '1.0:2.0')
        self.assertTrue(ad.ready(fab, 'r1'))
        self.assertEqual(ad.peer_state(fab, 'r1'), [])
        self.assertEqual([c[2] for c in fab.admin.calls],
                         ['/fabric/add-peer', '/fabric/remove-peer', '/fabric/restart-peer', '/fabric/set-peer-metric',
                          '/fabric', '/fabric', '/fabric'])

    def test_identity_and_rows(self):
        doc = {'method': 'fabric', 'node_id': '1.0:2.0', 'contact': 'r1', 'node_type': 'edge', 'node_metric': 100,
               'listen_port': 33434, 'peers': [{'host': '10.77.1.12', 'origin': 'dialed', 'status': 'connected',
                                                'identified': True, 'node_id': '9.0:1.0', 'contact': 'r2',
                                                'node_type': 'via', 'srtt_us': 1500}]}
        self.assertEqual(identity(doc)['contact'], 'r1')
        row = peer_rows(doc, {'10.77.1.12': 'r2'})[0]
        self.assertEqual((row['peer'], row['node_id'], row['contact'], row['node_type']), ('r2', '9.0:1.0', 'r2', 'via'))
        fab = DockerFabric(config.load_deployment('docker-fabric-example'))
        fab.admin = FakeAdmin(get=doc)
        self.assertEqual(MoqxPeering().node_identity(fab, 'r1')['node_id'], '1.0:2.0')
        aio = {'node_id': '3:x', 'label': 'via-1', 'metric': 100,
               'peers': [{'host': '10.0.0.1', 'contact': 'laps', 'remote_node_id': '2:laps', 'origin': 'accepted'}]}
        self.assertEqual(aiomoqt_relay.identity(aio), {'node_id': '3:x', 'contact': 'via-1', 'node_metric': 100})
        self.assertEqual(aiomoqt_relay.peer_rows(aio)[0]['node_id'], '2:laps')
        lp = {'relay_id': 'laps', 'node_id': '7.4:5.3', 'results': {'peers': {'peers': [
            {'role': 'dialed', 'status': 'connected', 'host': '10.0.0.2', 'node_id': '2.3:1.5', 'contact': 'via-1',
             'node_type': 'edge', 'metrics': {'srtt_us': 45}}]}}}
        self.assertEqual(laps.identity(lp), {'node_id': '7.4:5.3', 'contact': 'laps'})
        self.assertEqual(laps.peer_rows(lp)[0]['node_id'], '2.3:1.5')

    def test_peer_add_host_override(self):
        fab = DockerFabric(config.load_deployment('docker-fabric-example'))
        fab.admin = FakeAdmin(post_status=400)
        out = faults.apply(fab, dict(verb='peer.add', on='ingest', peer='egress', host='http://192.0.2.10/fabric',
                                     accept=False))
        self.assertEqual(fab.admin.calls[0][3], {'host': 'http://192.0.2.10/fabric', 'port': 33434})
        self.assertEqual((out['status'], out['ok'], out['accept']), (400, False, False))
        faults.apply(fab, dict(verb='peer.add', on='ingest', peer='egress'))
        self.assertEqual(fab.admin.calls[1][3]['host'], fab.link_address('r1', 'r3'))


class Shell:
    """Records host scripts; answers with rc and stdout."""
    local = True

    def __init__(self, rc=0, out=''):
        self.rc, self.out, self.calls, self.pushed = rc, out, [], []

    def sh(self, script, check=True, timeout=None):
        self.calls.append(script)
        return type('R', (), {'stdout': self.out, 'returncode': self.rc})()

    def push(self, local, remote):
        self.pushed.append((local, remote))


class Providers(unittest.TestCase):
    def test_docker_image_run(self):
        fab = DockerFabric(config.load_deployment('docker-fabric-example'))
        fab.host, fab.user = Shell(rc=1, out='fabric is required\n'), '1000:1000'
        r = fab.image_run('r2', 'moqx-peering:latest', '/tmp/check', ['/usr/local/bin/moqx', 'validate-config',
                                                                         '--config', '/check/a.yaml'], '/check')
        self.assertEqual(r, {'rc': 1, 'out': 'fabric is required'})
        cmd = fab.host.calls[0]
        for part in (f'docker run --rm --network container:{fab.holder("r2")} --user 1000:1000',
                     '-v /tmp/check:/check:ro',
                     '--entrypoint /usr/local/bin/moqx moqx-peering:latest validate-config --config /check/a.yaml'):
            self.assertIn(part, cmd)
        fab.host = Shell()
        fab.host.local = False
        fab.stack = 'moqbench-fabric/fab'
        fab.image_run('r2', 'img', '/tmp/check', ['moqx', '--config', '/check/c.yaml'], '/check',
                      name='mb-fab-r2-relay-c')
        self.assertEqual(fab.host.pushed, [('/tmp/check', 'moqbench-fabric/fab/check/r2')])
        self.assertIn('-d --name mb-fab-r2-relay-c', fab.host.calls[-1])
        self.assertIn('-v "$HOME"/moqbench-fabric/fab/check/r2:/check:ro', fab.host.calls[-1])
        fab.image_remove('r2', 'mb-fab-r2-relay-c')
        self.assertIn('docker rm -f mb-fab-r2-relay-c', fab.host.calls[-1])

    def test_vm_image_run(self):
        from fabric.vm import VMFabric
        sys.path.insert(0, str(ROOT / 'tests'))
        from test_fabric_vm import INV, deployment
        fab = VMFabric(deployment(), inventory=INV)
        hosts = {}
        fab.hostfor = lambda t: hosts.setdefault(t, Shell())
        fab.user = '1000:1000'
        fab.image_run('r3', 'img', '/tmp/check', ['moqx', 'validate-config'], '/check')
        cmd = hosts['r3'].calls[-1]
        self.assertIn('sudo docker run --rm --network host --security-opt label=disable --user 1000:1000', cmd)
        self.assertIn('-v "$HOME/moqbench-fabric/fab/check/r3":/check:ro', cmd)
        self.assertEqual(hosts['r3'].pushed, [('/tmp/check', 'moqbench-fabric/fab/check/r3')])


@unittest.skipUnless(shutil.which('openssl'), 'needs openssl')
class Certificates(unittest.TestCase):
    def test_expired_leaf_and_check_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            pem, key = certs.expired_leaf(Path(tmp) / 'certs', 'expired')
            self.assertTrue(pem.is_file())
            self.assertFalse(certs.valid_for(pem, 0))
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)
            run = fabric_run('config-check')
            run.fab.local_dir = Path(tmp)
            run.fab.render()
            folder = run.check_folder('r1', {'stock.yaml': '{}\n'})
            modes = {p.name: p.stat().st_mode & 0o777 for p in folder.iterdir()}
            self.assertEqual(modes, {'relay.pem': 0o644, 'relay.key': 0o600, 'group.key': 0o640, 'expired.pem': 0o644,
                                     'expired.key': 0o600, 'stock.yaml': modes['stock.yaml']})
            self.assertEqual((folder / 'group.key').read_bytes(), (folder / 'relay.key').read_bytes())


class ConfigCheck(unittest.TestCase):
    def test_run_and_verdicts(self):
        run = fabric_run('config-check', deployment='docker-mixed-fabric-example', topology='full')
        run.out.mkdir(parents=True)
        run.check_folder = lambda node, files: Path('/tmp/none')
        fab = run.fab
        fab.now = lambda: 1.0
        outputs = {'stock': (0, 'Config is valid.'), 'group-readable-key': (0, 'fabric.tls.key_file is readable by '
                                                                            'group or others; restrict it'),
                   'expired-cert': (1, 'fabric.tls.cert_file: certificate is expired'),
                   'check-interval-1000': (0, 'Config is valid.')}
        ran = []

        def image_run(node, image, folder, argv, mount, name=None, timeout=120):
            ran.append((node, argv, name))
            if name:
                return {'rc': 0, 'out': 'abc123'}
            case = Path(argv[-1]).stem
            rc, out = outputs.get(case, (1, 'error: something else'))
            return {'rc': rc, 'out': out}
        fab.image_run = image_run
        fab.image_remove = lambda node, name: ''
        fab.admin = FakeAdmin(get={'method': 'cluster'}, post_status=409)
        run.config_check()
        rows = json.loads((run.out / 'config-check.json').read_text())
        self.assertEqual({r['node'] for r in rows if 'case' in r}, {'moqx-a'})
        self.assertEqual([r['node'] for r in rows if r.get('skipped')], ['laps'])
        self.assertEqual(ran[-1][2], f'{fab.relay("moqx-a")}-cluster')
        got = {v['check']: v['status'] for v in report.config_verdicts(rows)}
        self.assertEqual(got['config stock (moqx-a): loads'], 'PASS')
        self.assertEqual(got['config group-readable-key (moqx-a): loads with a warning (readable by group or others)'],
                         'PASS')
        self.assertEqual(got['config expired-cert (moqx-a): refused (certificate is expired)'], 'PASS')
        self.assertEqual(got['config check-interval-1000 (moqx-a): refused (check_interval_ms)'], 'FAIL')
        self.assertEqual(got['config url-peer-host (moqx-a): refused (fabric.peers[0])'], 'FAIL')
        self.assertEqual(got['config add-peer on a cluster node (moqx-a): answers 409'], 'PASS')
        self.assertEqual(got["config /peering on a cluster node (moqx-a): reports {'method': 'cluster'}"], 'PASS')
        self.assertEqual(got['config: laps (laps) validation'], 'SKIP')

    def test_cluster_node_that_never_answers(self):
        run = fabric_run('config-check')
        fab = run.fab
        fab.image_run = lambda *a, **k: {'rc': 125, 'out': 'port is already allocated'}
        fab.image_remove = lambda node, name: 'no such container'
        rows = run.other_method_check('r1', fab.adapter_for('r1'), 'img', '/tmp/none',
                                      fab.adapter_for('r1').other_method('r1', fab.ctx(), '/check'))
        self.assertEqual(len(rows), 1)
        self.assertIn('port is already allocated', rows[0]['out'])
        self.assertEqual(report.config_verdicts(rows)[0]['status'], 'FAIL')


def session_doc(peers, ident=None, **extra):
    return dict(t=1.0, peers=peers, identity=ident, **extra)


class PeerSession(unittest.TestCase):
    def write(self, folder, r2_origin='accepted', laps_identity=True):
        write_meta(folder, scenario={'publisher': 'ingest', 'mode': 'sessions'})
        ident = {n: {'node_id': f'{i}.0:0.{i}', 'contact': n} for i, n in enumerate(('r1', 'r2', 'r3'), 1)}

        def row(peer, origin, **kw):
            return {**dict(peer=peer, origin=origin, status='connected', identified=True, srtt_us=300,
                           node_id=ident[peer]['node_id'], contact=peer), **kw}
        docs = {'r1': session_doc([row('r2', 'dialed')], ident['r1']),
                'r2': session_doc([row('r1', r2_origin), dict(row('r3', 'dialed'), node_id='9.9:9.9')], ident['r2']),
                'r3': session_doc([row('r2', 'accepted', srtt_us=0)], ident['r3'] if laps_identity else None,
                                  identity_skipped='laps: node identity')}
        for n, d in docs.items():
            (folder / f'sessions-{n}.json').write_text(json.dumps(d))

    def test_verdicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write(Path(tmp), laps_identity=False)
            v = {k: x['status'] for k, x in verdicts(Path(tmp)).items()}
        self.assertEqual(v['session r1-r2: both ends connected'], 'PASS')
        self.assertEqual(v['session r1-r2: r1 dialed, r2 accepted'], 'PASS')
        self.assertEqual(v['session r2-r3: r2 dialed, r3 accepted'], 'PASS')
        self.assertEqual(v['session r1-r2: a round trip measured at both ends'], 'PASS')
        self.assertEqual(v['session r2-r3: a round trip measured at both ends'], 'FAIL')
        self.assertEqual(v["session r1-r2: r1 sees r2's node_id and contact as r2 reports them"], 'PASS')
        self.assertEqual(v["session r2-r3: r2 sees r3's node_id and contact as r3 reports them"], 'SKIP')
        self.assertEqual(v["session r2-r3: r3 sees r2's node_id and contact as r2 reports them"], 'PASS')

    def test_a_relay_that_did_not_answer_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write(Path(tmp))
            (Path(tmp) / 'sessions-r2.json').write_text(json.dumps(session_doc(None)))
            v = {k: x['status'] for k, x in verdicts(Path(tmp)).items()}
        self.assertEqual(v['session r1-r2: both ends connected'], 'FAIL')
        self.assertEqual(v["session r1-r2: r1 sees r2's node_id and contact as r2 reports them"], 'FAIL')
        self.assertEqual(v["session r2-r3: r2 sees r3's node_id and contact as r3 reports them"], 'FAIL')

    def test_an_adapter_without_peer_state_skips(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write(Path(tmp))
            doc = session_doc(None, peers_skipped='x: peer state', identity_skipped='x: node identity')
            (Path(tmp) / 'sessions-r2.json').write_text(json.dumps(doc))
            v = {k: x['status'] for k, x in verdicts(Path(tmp)).items()}
        self.assertEqual({v[k] for k in v if k.startswith('session r1-r2')}, {'SKIP'})

    def test_wrong_origin_and_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write(Path(tmp), r2_origin='dialed')
            v = {k: x['status'] for k, x in verdicts(Path(tmp)).items()}
        self.assertEqual(v['session r1-r2: r1 dialed, r2 accepted'], 'FAIL')
        self.assertEqual(v["session r2-r3: r2 sees r3's node_id and contact as r3 reports them"], 'FAIL')

    def test_mode_writes_each_relay(self):
        run = fabric_run('peer-session')
        run.out.mkdir(parents=True)
        fab = run.fab
        fab.now = lambda: 1.0
        fab.admin = FakeAdmin(get={'node_id': '1.0:2.0', 'contact': 'r1', 'peers': []})
        with mock.patch.object(runmod.time, 'sleep', lambda s: None):
            self.assertEqual(run.sessions(), [])
        doc = json.loads((run.out / 'sessions-r2.json').read_text())
        self.assertEqual((doc['peers'], doc['identity']['contact']), ([], 'r1'))
        self.assertEqual(run.client_drafts(), {})


def log(path, lines_):
    Path(path).write_text(''.join(f'{t:.6f} {text}\n' for t, text in lines_))


def ev(event, **kw):
    return json.dumps({'event': event, **kw})


class Announce(unittest.TestCase):
    def test_run_steps(self):
        run = fabric_run('announce-delivery')
        launched = drive(run, 'announce')
        names = [n for n, _ in launched]
        self.assertEqual(names, ['discover-r1', 'discover-r2', 'discover-r3', 'pub-namespace', 'pub-track',
                                 'late-r1', 'late-r2', 'late-r3'])
        d = dict(launched)
        self.assertEqual(d['discover-r2'][:2], ['python3', '/fabric/bin/discover.py'])
        self.assertEqual((arg(d['discover-r2'], '--prefix'), arg(d['late-r3'], '-t')), (run.ns, 5))
        self.assertIn('--pub-ns', d['pub-namespace'])
        self.assertNotIn('--pub-ns', d['pub-track'])
        self.assertEqual(arg(d['pub-track'], '-N'), f'{run.ns}/track')
        self.assertIn('control=debug', d['pub-track'])

    def write(self, folder, late_left=False):
        spec = {'namespace': dict(namespace='fab-x/namespace', track='probe', pub_ns=True),
                'track': dict(namespace='fab-x/track', track='probe', pub_ns=False)}
        write_meta(folder, announce=spec, scenario={'publisher': 'ingest', 'mode': 'announce'})
        log(folder / 'pub-namespace.log', [(10.0, 'x DEBUG: MOQT send: PublishNamespace(request_id=1)'),
                                           (10.2, "  Published 'fab-x/namespace/probe', waiting for subscriber...")])
        log(folder / 'pub-track.log', [(10.5, "  Published 'fab-x/track/probe', waiting for subscriber...")])
        for n, extra in (('r1', [(10.003, ev('namespace', namespace='fab-x/namespace', via='NAMESPACE')),
                                 (10.504, ev('publish', namespace='fab-x/track', track='probe'))]),
                         ('r2', [(10.010, ev('namespace', namespace='fab-x/namespace', via='NAMESPACE'))]),
                         ('r3', [(10.020, ev('namespace', namespace='fab-x/namespace', via='NAMESPACE')),
                                 (10.530, ev('publish', namespace='fab-x/track', track='probe')),
                                 (20.0, ev('namespace-done', namespace='fab-x/namespace', via='NAMESPACE_DONE'))])):
            log(folder / f'discover-{n}.log', [(9.0, ev('ready', draft=18)), *extra, (25.0, ev('end'))])
        log(folder / 'late-r1.log', [(30.0, ev('error', request='SUBSCRIBE_TRACKS', detail='not supported')),
                                     (30.0, ev('ready', draft=18)), (35.0, ev('end'))])
        log(folder / 'late-r2.log', [(30.0, ev('error', request='SUBSCRIBE_NAMESPACE', detail='refused')),
                                     (30.0, ev('ready', draft=18)), (35.0, ev('end'))])
        late = [(30.1, ev('namespace', namespace='fab-x/track', via='NAMESPACE'))] if late_left else []
        log(folder / 'late-r3.log', [(30.0, ev('ready', draft=18)), *late, (35.0, ev('end'))])

    def test_verdicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write(Path(tmp), late_left=True)
            s = report.analyze(Path(tmp))
        v = {x['check']: x for x in s['verdicts']}
        ns, tr = 'told of namespace fab-x/namespace (PUBLISH_NAMESPACE)', 'told of track fab-x/track/probe (PUBLISH)'
        self.assertEqual(v[f'discover-r2: {ns}']['status'], 'PASS')
        self.assertEqual(v[f'discover-r2: {ns}']['after_announce_ms'], 10.0)
        self.assertEqual(v[f'discover-r2: {tr}']['status'], 'FAIL')
        self.assertEqual(v[f'discover-r3: {tr}']['after_announce_ms'], 30.0)
        late = 'nothing announced under fab-x after the publishers ended'
        self.assertEqual(v[f'late-r1: {late}']['status'], 'PASS')
        self.assertEqual(v[f'late-r2: {late}']['status'], 'FAIL')
        self.assertEqual(v[f'late-r3: {late}']['left'], ['fab-x/track'])
        self.assertEqual(s['announce']['clients']['discover-r3']['withdrawn'], ['fab-x/namespace'])
        self.assertIn('discover-r1: ready True', report.text(s))

    def test_discover_helper(self):
        spec = importlib.util.spec_from_file_location('discover', ROOT / 'remote' / 'fabric' / 'discover.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.joined('fab-x', (b'track',)), 'fab-x/track')
        self.assertEqual(mod.joined((b'fab-x', b'a'), None), 'fab-x/a')
        self.assertEqual(mod.joined(b''), '')


def write_stream(folder, subs, rate=10, n=300, pub='pub', ns_track='fab-x', start=100.0):
    """A publisher log at rate objects/s and subscriber logs: {name: (first index, last index)}."""
    log(folder / f'{pub}.log', [(start - 0.5, "  Published 'x', waiting for subscriber...")] +
        [(start + i / rate, f'x TRACE: MOQT send: object {i // 10}.{i % 10} alias=0 100 bytes') for i in range(n)])
    for name, (first, last) in subs.items():
        log(folder / f'{name}.log', [(start - 1, '  Connecting...')] +
            [(start + i / rate + 0.001, f'x TRACE: MOQT stream(3): object {i // 10}.{i % 10} alias=0 113 bytes status=0')
             for i in range(first, last)])


class EndsEarly(unittest.TestCase):
    def test_a_subscriber_that_ends_early_misses_the_rest(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            write_meta(folder)
            write_stream(folder, {'sub-r2': (0, 280), 'sub-r3': (0, 5), 'sub-r1': (0, 5)})
            for name, secs in (('sub-r2', 28), ('sub-r3', 28)):
                text = (folder / f'{name}.log').read_text()
                (folder / f'{name}.log').write_text(f'98.500000   duration:    {secs}s\n' + text)
            s = report.analyze(folder)
            v = verdicts(folder)
        self.assertEqual((s['subscribers']['sub-r2']['tail_missing'], s['subscribers']['sub-r3']['tail_missing']),
                         (0, 256))
        self.assertEqual(v['sub-r2 delivered every object once']['status'], 'PASS')
        self.assertEqual((v['sub-r3 delivered every object once']['status'],
                          v['sub-r3 delivered every object once']['missing']), ('FAIL', 0))
        self.assertIsNone(s['subscribers']['sub-r1']['tail_missing'])
        self.assertEqual(v['sub-r1 delivered every object once']['status'], 'PASS')
        self.assertIn('0+256', report.text(s))

    def test_events_are_judged_until_the_planned_stop(self):
        # Both subscribers are due to stop at 127 s; the publisher sends until 130 s.
        def run(*events):
            with tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                write_meta(folder)
                write_stream(folder, {'sub-r2': (0, 280), 'sub-r3': (0, 280)})
                for name in ('sub-r2', 'sub-r3'):
                    rows = (folder / f'{name}.log').read_text().splitlines()
                    if name == 'sub-r2':
                        rows = [x for x in rows if 'object 20.5 ' not in x]
                    (folder / f'{name}.log').write_text('\n'.join(['98.500000   duration:    28s', *rows]) + '\n')
                rows = [dict(verb='peer.metric', on='r1', peer='r3', metric=5, status=200, t0=t0, t1=t0 + 0.1,
                             expect='hitless', label=label) for t0, label in events]
                (folder / 'faults.jsonl').write_text('\n'.join(json.dumps(e) for e in rows) + '\n')
                return verdicts(folder)
        v = run((110.0, 'mid'), (120.0, 'last'))
        self.assertEqual(v['sub-r3 peer.metric r1-r3 (last): hitless']['status'], 'PASS')
        self.assertEqual((v['sub-r2 peer.metric r1-r3 (last): hitless']['status'],
                          v['sub-r2 peer.metric r1-r3 (last): hitless']['lost']), ('FAIL', 1))
        self.assertEqual(v['sub-r2 peer.metric r1-r3 (mid): hitless']['status'], 'PASS')
        self.assertFalse(any('(late)' in k for k in run((126.5, 'late'))))


class SubscribeRace(unittest.TestCase):
    def test_run_steps(self):
        run = fabric_run('subscribe-race')
        launched = drive(run, 'stream')
        self.assertEqual([n for n, _ in launched], ['sub-r2', 'sub-r3', 'pub'])
        d = dict(launched)
        self.assertEqual((arg(d['sub-r2'], '-t'), arg(d['pub'], '-t')), (30, 61))
        self.assertEqual(arg(d['sub-r2'], '--rendezvous-timeout'), 10)
        run = fabric_run('subscribe-race', pub_ns=True)
        self.assertIn('--pub-ns', dict(drive(run, 'stream'))['pub'])
        for run in (fabric_run('subscribe-race', sub_draft=16), fabric_run('steady')):
            self.assertNotIn('--rendezvous-timeout', run.sub_argv('r2', 10))

    def test_links_stop_carrying(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            write_meta(folder, t_zero=100.0, links=[['r1', 'r2']], order=['r1', 'r2'],
                       scenario={'publisher': 'ingest', 'expect_links': [
                           dict(from_s=2, to_s=8, carries=True, label='on'), dict(from_s=12, to_s=18, carries=False),
                           dict(from_s=40, to_s=50, carries=False)]},
                       addressing={'access': {'hosts': {}}, 'links': [{'pair': ['r1', 'r2'], 'r1': '10.0.1.11',
                                                                         'r2': '10.0.1.12'}]})
            write_stream(folder, {'sub-r2': (0, 100)})
            for node, ip in (('r1', '10.0.1.11'), ('r2', '10.0.1.12')):
                rows = [{'t': 99.0, 'name': 'ifaddr', 'body': {'eth1': ip}}]
                tx = 0
                for k in range(80):
                    t = 100.0 + k * 0.25
                    tx += 1000 if node == 'r1' and t < 110 else 10
                    rows.append({'t': t, 'name': 'netdev', 'dev': {'eth1': [0, 0, tx, 0]}})
                (folder / f'poll-net-{node}.jsonl').write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
            s = report.analyze(folder)
        v = {x['check']: x for x in s['verdicts']}
        self.assertEqual(v['links: a link carries the track, 2-8 s (on)']['carrying'], ['r1>r2'])
        self.assertEqual(v['links: a link carries the track, 2-8 s (on)']['status'], 'PASS')
        self.assertEqual(v['links: no link carries the track, 12-18 s']['status'], 'PASS')
        self.assertEqual(v['links: no link carries the track, 40-50 s']['status'], 'SKIP')
        self.assertEqual(s['subscribers']['sub-r2']['markers']['after_announce_ms'], 501.0)
        self.assertEqual(v['sub-r2 delivered every object once']['status'], 'PASS')


class PeerVerbs(unittest.TestCase):
    def test_status_verdicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            write_meta(folder)
            write_stream(folder, {'sub-r3': (0, 300)})
            events = [dict(verb='peer.remove', on='r1', peer='r3', accept=True, status=200, t0=105.0, t1=105.1),
                      dict(verb='peer.add', on='r1', peer='r2', accept=False, status=409, t0=110.0, t1=110.1,
                           label='a peer already present'),
                      dict(verb='peer.add', on='r1', peer='r3', accept=False, status=200, t0=115.0, t1=115.1,
                           host='http://192.0.2.10/fabric'),
                      dict(verb='peer.restart', on='r1', peer='r3', accept=True, ok=None, skipped='x: peer.restart',
                           t0=120.0, t1=120.0),
                      dict(verb='peer.metric', on='r1', peer='r3', metric=5, status=200, t0=125.0, t1=125.1)]
            (folder / 'faults.jsonl').write_text('\n'.join(json.dumps(e) for e in events) + '\n')
            v = {k: x['status'] for k, x in verdicts(folder).items()}
        self.assertEqual(v['peer.remove r1-r3: accepted'], 'PASS')
        self.assertEqual(v['peer.add r1-r2 (a peer already present): refused'], 'PASS')
        self.assertEqual(v['peer.add r1-r3: refused'], 'FAIL')
        self.assertEqual(v['peer.restart r1-r3: accepted'], 'SKIP')
        self.assertFalse(any(k.startswith('peer.metric') for k in v))


    def test_no_answer_is_not_a_refusal(self):
        for status in (0, None, 500, 503):
            row = report.event_status([dict(verb='peer.add', on='r1', peer='r2', accept=False, status=status)])[0]
            self.assertEqual(row['status'], 'FAIL', status)

    def test_nothing_after_the_event_is_not_hitless(self):
        # The stream ends with the relay at 110 s: nothing sent afterwards, so nothing lost.
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            write_meta(folder)
            write_stream(folder, {'sub-r3': (0, 100)}, n=100)
            events = [dict(verb='peer.add', on='r1', peer='r2', accept=False, status=409, t0=t0, t1=t0 + 0.1,
                           expect=expect, label=label)
                      for t0, expect, label in ((105.0, 'hitless', 'alive'), (112.0, 'hitless', 'dead'),
                                                (124.0, 'group-loss', 'dead'))]
            (folder / 'faults.jsonl').write_text('\n'.join(json.dumps(e) for e in events) + '\n')
            v = {k: x['status'] for k, x in verdicts(folder).items()}
        self.assertEqual(v['sub-r3 peer.add r1-r2 (alive): hitless'], 'PASS')
        self.assertEqual(v['sub-r3 peer.add r1-r2 (dead): hitless'], 'FAIL')
        self.assertEqual(v['sub-r3 peer.add r1-r2 (dead): group-loss'], 'FAIL')

    def test_laps_tells_a_refusal_from_no_answer(self):
        fab = mock.Mock()
        answers = {200: (0, {'results': {'add-peer': {'action': 'added'}}}),
                   400: (1, {'node_id': '1.2:3.4', 'results': {'add-peer': {'error': {'message': 'duplicate peer'}}}})}
        for status, (rc, doc) in answers.items():
            fab.sidecar_exec.return_value = dict(t0=1, t1=2, rc=rc, out=json.dumps(doc))
            self.assertEqual(laps.Laps().call(fab, 'r1', 'add-peer', '10.0.0.2:33434')['status'], status)
        timeout = {'results': {'add-peer': {'error': {'message': 'timed out waiting for the admin response'}}}}
        for rc, out in ((1, ''), (1, '{}'), (124, ''), (1, json.dumps(timeout))):
            fab.sidecar_exec.return_value = dict(t0=1, t1=2, rc=rc, out=out)
            self.assertEqual(laps.Laps().call(fab, 'r1', 'peers')['status'], 0)
        with self.assertRaises(Unsupported):
            laps.Laps().peer_add(fab, 'r1', 'r2', host='http://192.0.2.10/fabric')


class BothWays(unittest.TestCase):
    def test_run_steps(self):
        run = fabric_run('relay-restart-both-ways', seconds=45)
        launched = drive(run, 'stream')
        self.assertEqual([n for n, _ in launched], ['pub', 'pub-back', 'sub-r1', 'back-r1', 'sub-r3', 'back-r3'])
        d = dict(launched)
        self.assertEqual(arg(d['pub-back'], '-N'), f'{run.ns}-back')
        self.assertEqual(d['pub-back'][3], 'moqt://10.77.0.103:4433/moq-relay')
        self.assertEqual(arg(d['back-r1'], '-N'), f'{run.ns}-back')
        with self.assertRaisesRegex(config.ConfigError, "back_publisher is the publisher's relay"):
            run.scen['back_publisher'] = 'ingest'
            with mock.patch.object(runmod, 'load_scenario', return_value=run.scen):
                fabric_run('relay-restart-both-ways')

    def test_recovers_per_direction(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            write_meta(folder, back_publisher='r3', back_namespace='fab-x-back')
            write_stream(folder, {'sub-r1': (0, 300), 'sub-r3': (0, 300)})
            write_stream(folder, {'back-r3': (0, 300), 'back-r1': (0, 300)}, pub='pub-back')
            for name in ('sub-r3', 'back-r1'):
                lines_ = [x for x in (folder / f'{name}.log').read_text().splitlines()
                          if not 100.0 + 5.0 < float(x.split()[0]) < 100.0 + 9.0]
                (folder / f'{name}.log').write_text('\n'.join(lines_) + '\n')
            events = [dict(verb='node.stop', on='r2', t0=105.0, t1=105.1, ok=True, expect='recovers'),
                      dict(verb='node.stop', on='r3', t0=120.0, t1=120.1, ok=True, expect='recovers')]
            (folder / 'faults.jsonl').write_text('\n'.join(json.dumps(e) for e in events) + '\n')
            s = report.analyze(folder)
        back = s['subscribers']['back-r1']
        self.assertEqual((back['publisher'], back['hops_at_start']), ('r3', 2))
        v = {x['check']: x for x in s['verdicts']}
        self.assertEqual(v['sub-r3 node.stop r2: recovers without a reconnect']['status'], 'PASS')
        self.assertEqual(v['back-r1 node.stop r2: recovers without a reconnect']['status'], 'PASS')
        self.assertGreater(v['back-r1 node.stop r2: recovers without a reconnect']['recovery_ms'], 3000)
        self.assertEqual(v['back-r1 node.stop r3: recovers without a reconnect']['reason'],
                         "the publisher's relay restarted: the publisher reconnects")
        self.assertEqual(v['sub-r1 node.stop r3: recovers without a reconnect']['status'], 'PASS')


class CrossDraft(unittest.TestCase):
    def test_drafts_per_role(self):
        run = fabric_run('cross-draft', pub_draft=16, sub_draft=22)
        d = dict(drive(run, 'stream'))
        self.assertEqual((arg(d['pub'], '--draft'), arg(d['sub-r3'], '--draft')), (16, 22))
        self.assertEqual(run.client_drafts(), {'r1': {16, 22}, 'r2': {22}, 'r3': {22}})

    def test_draft_per_relay_a_client_uses(self):
        mixed = dict(deployment='docker-mixed-fabric-example', topology='full')
        fabric_run('cross-draft', pub_draft=16, **mixed)
        with self.assertRaisesRegex(config.ConfigError, r'laps \(laps\) takes MoQT draft 18 only, not 16'):
            fabric_run('cross-draft', sub_draft=16, **mixed)
        with self.assertRaisesRegex(config.ConfigError, 'draft 18 only, not 22'):
            fabric_run('datagram-transit-origin', pub_draft=22, **mixed)
        fabric_run('datagram-through-transit-control', draft=16, **mixed)

    def test_a_refused_draft_skips_the_test(self):
        tests = [dict(type='fabric', scenario='cross-draft', topology='full', seconds=30, sub_draft=16),
                 dict(type='fabric', scenario='steady', topology='full', seconds=30)]
        suite = mock.Mock(fabric_tests=tests)
        ran = []

        class Done(Run):
            def execute(self, keep=False):
                ran.append(self.test['scenario'])
                return Path(self.out)
        a = mock.Mock(deployment='docker-mixed-fabric-example', suite='s', only=None, keep=False)
        with mock.patch.object(cli.config, 'load_suite', return_value=suite), mock.patch.object(cli, 'Run', Done), \
                mock.patch.object(cli.report, 'analyze', return_value={'verdicts': []}), \
                mock.patch.object(cli.report, 'text', return_value=''), \
                mock.patch.object(Path, 'write_text'), mock.patch('builtins.print') as out:
            self.assertEqual(cli.cmd_run(a), 0)
        self.assertEqual(ran, ['steady'])
        printed = [c.args[0] for c in out.call_args_list]
        self.assertTrue(any(p.startswith('SKIP  01-cross-draft-full: test cross-draft: laps (laps) takes MoQT draft 18')
                            for p in printed))


class EmptyTrackName(unittest.TestCase):
    def test_publisher_and_subscribers(self):
        run = fabric_run('empty-track-name')
        self.assertEqual(run.track, '')
        pub = run.pub_argv(60, run.pub_ns(False))
        self.assertEqual((arg(pub, '-T'), '--pub-both' in pub), ('', True))
        self.assertEqual(arg(run.sub_argv('r3', 10), '-T'), '')
        self.assertEqual({n: s['on'] for n, s in run.subs.items()},
                         {'at-ingest': 'r1', 'at-transit': 'r2', 'at-egress': 'r3', 'rejoined': 'r3'})
        starts = {e['sub']: e['at_s'] for e in run.scen['event'] if e['verb'] == 'sub.start'}
        restart = max(e['at_s'] for e in run.scen['event'] if e['verb'] == 'node.start')
        self.assertGreater(starts['rejoined'], restart)


if __name__ == '__main__':
    unittest.main()
