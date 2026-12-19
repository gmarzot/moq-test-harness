"""Each track's path: the relays' event logs and readouts, the rows the view makes of them, and the page's walk."""
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(ROOT / 'remote' / 'fabric'))
import config  # noqa: E402
from fabric.docker import DockerFabric  # noqa: E402
from fabric.run import load_scenario  # noqa: E402


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


poll = load('fabric_poll_paths', 'remote/fabric/fabric-poll.py')
fv = load('fabric_view_paths', 'bin/fabric-view')
REF, VIDEO = '0x01', '0x02'


class Relay:
    """Serves an event log in pages of two, as GET /moq-fabric/events?since=N does."""

    def __init__(self):
        self.restart(1)

    def restart(self, start):
        self.start, self.events, self.status = start, [], 200

    def add(self, n):
        for _ in range(n):
            self.events.append({'event_seq': len(self.events) + 1, 'kind': 'node'})

    def fetch(self, url):
        if self.status != 200:
            return self.status, ''
        since = int(url.split('since=')[1])
        page = [e for e in self.events if e['event_seq'] > since][:2]
        return 200, json.dumps({'start_unix_ns': self.start, 'next': page[-1]['event_seq'] if page else since,
                                'latest': len(self.events), 'dropped': 0, 'events': page})


class EventLog(unittest.TestCase):
    def setUp(self):
        self.relay = Relay()
        patch = mock.patch.object(poll, 'fetch', self.relay.fetch)
        patch.start()
        self.addCleanup(patch.stop)
        self.log = poll.EventLog('http://x/moq-fabric/events')

    def read(self):
        return [(r['start'], r['event']['event_seq']) for r in self.log.read()]

    def test_every_page_once(self):
        self.relay.add(5)
        self.assertEqual(self.read(), [(1, n) for n in range(1, 6)])
        self.assertEqual(self.read(), [])
        self.relay.add(1)
        self.assertEqual(self.read(), [(1, 6)])

    def test_a_restarted_relay_is_read_from_its_first_event(self):
        self.relay.add(3)
        self.read()
        self.relay.status = 0
        self.assertEqual(self.read(), [])
        self.relay.restart(2)
        self.relay.add(5)  # already past the last event read before the restart
        self.assertEqual(self.read(), [(2, n) for n in range(1, 6)])

    def test_a_relay_without_a_log_is_left_alone(self):
        self.relay.status = 404
        self.assertEqual(self.read(), [])
        self.relay.restart(1)
        self.relay.add(1)
        self.assertEqual(self.read(), [])


class Collection(unittest.TestCase):
    def commands(self, **kw):
        fab = DockerFabric(config.load_deployment('docker-video-aio-example'))
        out = []
        fab.cgroups, fab.user = (lambda *a: None), '1:1'
        fab.exec = lambda where, cmd, **k: out.append(cmd)
        fab.telemetry('t', 60, **kw)
        return [c for c in out if '--events' in c]

    def test_event_logs_are_opt_in(self):
        self.assertEqual(self.commands(), [])
        cmds = self.commands(events_s=0.5)
        self.assertEqual(len(cmds), 3)
        self.assertIn('/moq-fabric/events --interval 0.5 --duration 60 --out /fabric/results/t/poll-events-ingest.jsonl',
                      cmds[0])

    def test_only_the_video_scenario_asks(self):
        asks = sorted(p.stem for p in (ROOT / 'scenarios/fabric').glob('*.toml') if load_scenario(p.stem).get('relay_events'))
        self.assertEqual([a for a in asks if not a.startswith('mesh-')], ['video-demo', 'video-metric'])


def track(h, fabric='subscribed', feed=None, n=0, viewers=1):
    ns, name = ('t-video', 'video') if h == VIDEO else ('t', 'probe')
    return dict(fullname_hash=h, namespace=ns, name=name, fabric=fabric, feed_session=feed, objects_in=n,
                local_viewers=viewers)


def through(h, session, sns, n):
    return dict(fullname_hash=h, ingress_session=session, sns_id=sns, bytes=n, egress=[])


def doc(tracks=(), transit=()):
    peers = [dict(session=1, contact='a', status='connected'), dict(session=2, contact='b', status='connected'),
             dict(session=None, contact=None, host='10.9.9.9', status='connecting')]
    return dict(start_unix_ns=1, peers=peers, tracks=list(tracks), transit=list(transit))


class Rows(unittest.TestCase):
    def test_feed_viewers_and_rate(self):
        t = fv.Tracks('c', {'10.9.9.9': 'd'})
        t.rows(10.0, doc([track(REF, feed=None), track(VIDEO, feed=1, n=100)]))
        row = t.rows(12.0, doc([track(REF, feed=None), track(VIDEO, feed=2, n=160, viewers=3)]))[0]['tracks']
        self.assertEqual((row[VIDEO]['come'], row[VIDEO]['per_s'], row[VIDEO]['viewers']), (['b'], 30.0, 3))
        self.assertEqual(row[REF]['come'], [])  # no feed yet is not the peer still connecting
        again = t.rows(13.0, doc([track(VIDEO, feed=2, n=10)]))[0]['tracks']
        self.assertIsNone(again[VIDEO]['per_s'])

    def test_origin(self):
        row = fv.Tracks('a', {}).rows(1.0, doc([track(REF, fabric='none')]))[0]['tracks'][REF]
        self.assertEqual((row['origin'], row['come']), (True, []))

    def test_transit_counts_the_ingress_that_still_brings_data(self):
        t = fv.Tracks('c', {})
        t.rows(1.0, doc(transit=[through(VIDEO, 1, 7, 100)]))
        both = t.rows(2.0, doc(transit=[through(VIDEO, 1, 7, 150), through(VIDEO, 2, 8, 50)]))[0]['tracks'][VIDEO]
        self.assertEqual(both['come'], ['a', 'b'])
        moved = t.rows(3.0, doc(transit=[through(VIDEO, 1, 7, 150), through(VIDEO, 2, 8, 90)]))[0]['tracks'][VIDEO]
        self.assertEqual(moved['come'], ['b'])

    def test_older_readouts_say_nothing(self):
        old = doc([{'namespace': 't', 'name': 'probe', 'fabric': 'subscribed', 'local_viewers': 1}])
        del old['start_unix_ns']
        self.assertEqual(fv.Tracks('c', {}).rows(1.0, old), [])

    def context(self):
        meta = dict(order=['a', 'b', 'c'], links=[], adapter='aiomoqt-relay', namespace='t', track='probe',
                    video=dict(namespace='t-video', watch={}))
        return fv.context(meta, Path('/tmp/x'))

    def test_polls_on_docker_and_vms(self):
        body = json.dumps(doc([track(VIDEO, feed=1, n=5)]))
        docker = fv.parser_for('poll-c.jsonl', self.context())
        lines = [dict(t=1, name='peering', status=200, body=body), dict(t=2, name='peering', status=200),
                 dict(t=3, name='peering', status=0, body='refused'), dict(t=4, name='peering', status=0)]
        rows = [r for x in lines for r in docker.feed(json.dumps(x)) if r['k'] == 'tracks']
        self.assertEqual([r['tracks'] and r['tracks'][VIDEO]['per_s'] for r in rows], [None, 0.0, None, None])
        self.assertEqual([r['tracks'] is None for r in rows], [False, False, True, True])
        vm = fv.parser_for('monitor-c.jsonl', self.context())
        samples = [dict(t_wall=1, json={'peering': body}, json_status={'peering': 200}), dict(t_wall=1.5),
                   dict(t_wall=2, json={}, json_status={'peering': 200}),
                   dict(t_wall=3, json={'peering': 'refused'}, json_status={'peering': 0})]
        rows = [r for x in samples for r in vm.feed(json.dumps(x)) if r['k'] == 'tracks']
        self.assertEqual([(r['t'], r['tracks'] is None) for r in rows], [(1, False), (2, False), (3, True)])

    def test_event_log_rows(self):
        p = fv.parser_for('poll-events-c.jsonl', self.context())

        def line(start, kind, t, **kw):
            return json.dumps(dict(t=0, name='event', start=start, event=dict(kind=kind, t_unix_ns=t * 10 ** 9, **kw)))
        moved = dict(hash=VIDEO, track='t-video/video', remote_contact='b')
        rows = [r for x in (line(1, 'start', 1), line(1, 'feed_moved', 2, was=None, **moved),
                            line(1, 'feed_moved', 3, was=1, **moved), line(2, 'start', 9)) for r in p.feed(x)]
        self.assertEqual([(r['k'], r['t'], r.get('first')) for r in rows],
                         [('feed', 2, True), ('feed', 3, False), ('tracks', 9, None)])
        self.assertIsNone(rows[-1]['tracks'])


PAGE = r"""
const vm = require('vm'), fs = require('fs');
const html = fs.readFileSync(process.argv[1], 'utf8');
const stub = { dataset: {}, addEventListener() {} };
const c = vm.createContext({ console, URLSearchParams, location: { search: '' }, performance, setInterval() {}, setTimeout() {},
  localStorage: { getItem: () => null }, fetch: () => Promise.reject(new Error('offline')),
  document: { getElementById: () => stub, documentElement: stub, addEventListener() {} } });
vm.runInContext(html.split('<script>')[1].split('</script>')[0], c);
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
c.input = input;
console.log(JSON.stringify(vm.runInContext(`
  S = fresh({ view: input.view, mode: 'replay' });
  ingest(input.rows);
  ({ paths: input.ask.map(([node, hash, T]) => trackPaths(node, hash, 'a', T, carrying(T)).map(p => p.join('>'))),
     video: videoViewers(input.T).map(w => [w.node, w.viewers, w.rate, w.word]), derived: S.derived.map(d => d.text) })`, c)));
"""


@unittest.skipUnless(shutil.which('node'), 'needs node')
class Walk(unittest.TestCase):
    view = dict(order=['a', 'b', 'c'], links=[['a', 'b'], ['b', 'c'], ['a', 'c']], publisher='a', rate=10, object_size=100,
                namespace='t', track='probe', video_namespace='t-video')

    def page(self, rows, ask, at=10.0):
        r = subprocess.run(['node', '-e', PAGE, str(ROOT / 'lib/fabric-view.html')], capture_output=True, text=True,
                           input=json.dumps(dict(view=self.view, rows=rows, ask=ask, T=at)))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    @staticmethod
    def tracks(node, t, come, h=VIDEO, per_s=30, viewers=2):
        return dict(k='tracks', node=node, t=t, tracks={h: dict(come=come, origin=False, namespace='t-video',
                                                                name='video', viewers=viewers, per_s=per_s)})

    @staticmethod
    def link(src, dst, t=10.0):
        return dict(k='link', src=src, dst=dst, t=t, bps=1000)

    def test_follows_the_relays_not_the_links(self):
        rows = [self.tracks('c', 10, ['b']), self.tracks('b', 10, ['a'], viewers=0), self.link('a', 'c'),
                self.link('a', 'b'), self.link('b', 'c')]
        out = self.page(rows, [['c', VIDEO, 10]])
        self.assertEqual(out['paths'], [['a>b>c']])
        self.assertEqual(out['video'], [['c', 2, 30, 'Receiving']])

    def test_infers_where_a_relay_does_not_say(self):
        links = [self.link('a', 'b'), self.link('b', 'c')]
        out = self.page([self.tracks('c', 10, ['b']), *links], [['c', VIDEO, 10], ['c', None, 10]])
        self.assertEqual(out['paths'], [['a>b>c'], ['a>b>c']])
        stale = self.page([self.tracks('c', 2, ['a']), *links], [['c', VIDEO, 10]])
        self.assertEqual(stale['paths'], [['a>b>c']])

    def test_the_event_log_is_newer_word_until_the_relay_restarts(self):
        def feed(t, peer, first=False):
            return dict(k='feed', node='c', t=t, hash=VIDEO, track='t-video/video', peer=peer, first=first)
        rows = [self.tracks('b', 9, ['a'], viewers=0), self.tracks('b', 20, ['a'], viewers=0), feed(1, 'b', True),
                self.tracks('c', 9, ['b']), feed(9.5, 'a'), dict(k='tracks', node='c', t=20, tracks=None)]
        out = self.page(rows, [['c', VIDEO, 9.2], ['c', VIDEO, 9.6], ['c', VIDEO, 15], ['c', VIDEO, 20.5]])
        self.assertEqual(out['paths'], [['a>b>c'], ['a>c'], ['a>c'], []])
        self.assertEqual(out['derived'], ['c: video now fed by a'])

    def test_no_loop(self):
        out = self.page([self.tracks('c', 10, ['b']), self.tracks('b', 10, ['c'])], [['c', VIDEO, 10]])
        self.assertEqual(out['paths'], [[]])


if __name__ == '__main__':
    unittest.main()
