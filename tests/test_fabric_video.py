"""Video tests: relay arguments, viewer ports, pinnable certificates and player links, without Docker."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import config  # noqa: E402
from fabric import certs  # noqa: E402
from fabric.docker import CLIP, DockerFabric  # noqa: E402
from fabric.run import Run, load_scenario  # noqa: E402

EXAMPLE = tomllib.loads((ROOT / 'deployments/docker-video-aio-example.toml').read_text())


def deployment(edit=None):
    data = copy.deepcopy(EXAMPLE)
    if edit:
        edit(data)
    return config.Deployment('v', data)


def der_sha256(pem):
    return hashlib.sha256(subprocess.run(['openssl', 'x509', '-in', str(pem), '-outform', 'der'], check=True,
                                         capture_output=True).stdout).hexdigest()


class Config(unittest.TestCase):
    def test_rejects(self):
        def node(i, **kw):
            return lambda d: d['nodes'][i].update(kw)
        bad = [(node(0, relay_args='--dual'), 'list of strings'),
               (node(0, relay_args=[1]), 'list of strings'),
               (node(0, adapter='moqx-peering', relay_args=['--x']), 'takes no relay_args'),
               (node(3, relay_args=['--dual']), 'apply only to relay nodes'),
               (node(0, viewer_port=4443), 'share viewer_port 4443'),
               (node(0, viewer_port='4441'), 'UDP port number'),
               (lambda d: d.update(provider='static', host=None), 'viewer_port applies only to Docker')]
        for edit, msg in bad:
            with self.subTest(msg=msg), self.assertRaisesRegex(config.ConfigError, msg):
                def apply(d, edit=edit):
                    edit(d)
                    if d['provider'] == 'static':
                        del d['host']
                        for n in d['nodes']:
                            n['address'] = '10.0.0.1'
                deployment(apply)

    def test_clip_path(self):
        self.assertEqual(deployment().fabric.clip, ROOT / '.testbed/clip.mp4')
        absolute = deployment(lambda d: d['fabric'].update(clip='/media/x.mp4')).fabric
        self.assertEqual(absolute.clip, Path('/media/x.mp4'))
        self.assertIsNone(deployment(lambda d: d['fabric'].pop('clip')).fabric.clip)


class Relays(unittest.TestCase):
    def test_relay_args(self):
        fab = DockerFabric(deployment())
        argv = {n: fab.adapter_for(n).command(n, fab.ctx()) for n in fab.order}
        self.assertEqual(argv['egress'][-1], '--dual')
        self.assertNotIn('--quic', argv['egress'])
        self.assertIn('--quic', argv['transit'])
        self.assertNotIn('--dual', argv['transit'])

    def test_viewer_ports(self):
        fab = DockerFabric(deployment())
        stack = fab.compose(1000, 1000)
        self.assertTrue(stack['networks']['access']['internal'])
        self.assertFalse(stack['networks']['viewer'].get('internal'))
        ports = {n: stack['services'][n].get('ports') for n in fab.order}
        self.assertEqual(ports, {'ingest': ['127.0.0.1:4441:4433/udp'], 'transit': None,
                                 'egress': ['127.0.0.1:4443:4433/udp']})
        self.assertNotIn('viewer', stack['services']['transit']['networks'])
        self.assertEqual(fab.viewers()['egress'], 'https://127.0.0.1:4443/')
        plain = DockerFabric(config.load_deployment('docker-via-example')).compose(1000, 1000)
        self.assertNotIn('viewer', plain['networks'])

    def test_moqx_viewer_keeps_its_path(self):
        dep = config.load_deployment('docker-fabric-example')
        data = copy.deepcopy(tomllib.loads((ROOT / 'deployments/docker-fabric-example.toml').read_text()))
        data['nodes'][2]['viewer_port'] = 4443
        fab = DockerFabric(config.Deployment(dep.name, data))
        self.assertEqual(fab.viewers(), {'r3': 'https://127.0.0.1:4443/moq-relay'})


class Certificates(unittest.TestCase):
    def test_leaves_can_be_pinned(self):
        with tempfile.TemporaryDirectory() as tmp:
            pem, _ = certs.ensure_leaf(tmp, 'a', ['10.0.0.1'])
            self.assertFalse(certs.valid_for(pem, 14 * 86400))
            self.assertEqual(certs.fingerprint(pem), der_sha256(pem))
            before = pem.read_bytes()
            self.assertEqual(certs.ensure_leaf(tmp, 'a', ['10.0.0.1'])[0].read_bytes(), before)
            long, _ = certs.ensure_leaf(tmp, 'b', ['10.0.0.2'], days=30)
            self.assertTrue(certs.valid_for(long, 14 * 86400))
            certs.ensure_leaf(tmp, 'b', ['10.0.0.2'])
            self.assertFalse(certs.valid_for(long, 14 * 86400))


class VideoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clip = Path(self.tmp.name) / 'c.mp4'
        self.clip.write_bytes(b'mp4')
        self.test = dict(type='fabric', scenario='video-metric', topology='full', seconds=150)

    def run_for(self, edit=None, **kw):
        def apply(d):
            d['fabric']['clip'] = str(self.clip)
            if edit:
                edit(d)
        run = Run(deployment(apply), dict(self.test, **kw), 't', self.tmp.name)
        run.fab.local_dir = Path(self.tmp.name) / 'fabric'
        return run

    def test_scenario_events_and_suite(self):
        scen = load_scenario('video-metric')
        self.assertTrue(scen['video'])
        self.assertEqual([t['scenario'] for t in config.load_suite('example-video-fabric').fabric_tests],
                         ['video-metric'])
        self.assertEqual({(e['on'], e['peer']) for e in scen['event']}, {('ingest', 'egress')})

    def test_needs_a_clip(self):
        with self.assertRaisesRegex(config.ConfigError, 'name an mp4 as clip'):
            self.run_for(lambda d: d['fabric'].pop('clip'))
        with self.assertRaisesRegex(config.ConfigError, 'no clip at'):
            self.run_for(lambda d: d['fabric'].update(clip='/nonexistent.mp4'))

    def test_publisher_and_links(self):
        run = self.run_for()
        argv = run.video_argv(155)
        self.assertEqual(argv[argv.index('--mp4') + 1], f'/fabric/bin/{CLIP}')
        self.assertIn('--loop', argv)
        self.assertEqual(argv[argv.index('-N') + 1], run.video_ns)
        self.assertTrue(run.video_ns.endswith('-video') and run.video_ns != run.ns)
        stack = run.fab.render()
        self.assertEqual((stack / 'bin' / CLIP).read_bytes(), b'mp4')
        links = run.watch_links()
        self.assertEqual(list(links), ['ingest', 'egress'])
        page, _, query = links['egress'].partition('&')
        self.assertEqual(page, 'http://127.0.0.1:5173/g5-player/?compat=loc-bare')
        q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
        self.assertEqual((q['url'], q['ns'], q['v'], q['catalogBootstrap']),
                         ('https://127.0.0.1:4443/', run.video_ns, '18', 'subscribe'))
        self.assertEqual(q['hash'], der_sha256(run.fab.certificate('egress')))
        bare = self.run_for(lambda d: d['fabric'].pop('player'))
        bare.fab.render()
        self.assertTrue(bare.watch_links()['egress'].startswith('?url='))

    def test_meta_names_the_links(self):
        run = self.run_for()
        fab, seen = run.fab, {}
        fab.up, fab.down, fab.ids, fab.reset, fab.clock = (lambda *a, **k: 1.0,) * 5
        fab.now, fab.image_info = (lambda *a: 100.0), (lambda *a: {})
        fab.exec = lambda *a, **k: type('R', (), {'stdout': ''})()
        fab.render()

        def stream():
            seen.update(json.loads((run.out / 'meta.json').read_text())['video'])
            return []
        run.stream, run.collect = stream, run.write_meta
        run.execute()
        self.assertEqual(seen, dict(namespace=run.video_ns, watch=run.watch_links()))


if __name__ == '__main__':
    unittest.main()
