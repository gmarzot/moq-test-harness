import importlib.machinery
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader('fabric_view', str(ROOT / 'bin/fabric-view'))
spec = importlib.util.spec_from_loader('fabric_view', loader)
sys.path.insert(0, str(ROOT / 'lib'))
from fabric import report  # noqa: E402
fv = importlib.util.module_from_spec(spec)
loader.exec_module(fv)

ADDRESSING = {'access': {'hosts': {'a': '10.9.0.1', 'b': '10.9.0.2', 'c': '10.9.0.3'}},
              'links': [{'pair': ['a', 'b'], 'a': '10.9.1.1', 'b': '10.9.1.2'},
                        {'pair': ['b', 'c'], 'b': '10.9.2.1', 'c': '10.9.2.2'}]}
META = {'label': '01-steady-line', 'deployment': 'example', 'provider': 'docker', 'order': ['a', 'b', 'c'],
        'links': [['a', 'b'], ['b', 'c']], 'adapters': {'a': 'aiomoqt-relay', 'b': 'moqx-peering', 'c': 'laps'},
        'scenario': {'publisher': 'ingest', 'description': 'steady'}, 'options': {'rate': 10, 'object_size': 100,
                                                                                  'group_size': 5},
        'named_subscribers': {'far': {'on': 'c'}}, 'addressing': ADDRESSING, 'track': 'probe'}


def recv(t, g, o, status=0):
    return f'{t} 2026-01-01 00:00:00.000 TRACE: MOQT stream(4): object {g}.{o} alias=0 100 bytes status={status}\n'


def sent(t, g, o):
    return f'{t} 2026-01-01 00:00:00.000 TRACE: MOQT send: object {g}.{o} alias=0 100 bytes\n'


def ctx(meta=META):
    return fv.context(meta, Path('/tmp/x'))


class Parsers(unittest.TestCase):
    def test_rate_once_per_second_and_reset(self):
        r = fv.Rate()
        out = [r.feed(t, v) for t, v in [(10.0, 0), (10.25, 25), (10.5, 50), (11.0, 100), (11.5, 150), (12.0, 200)]]
        self.assertEqual(out, [None, None, None, 100.0, None, 100.0])
        self.assertIsNone(r.feed(12.5, 10))  # a counter that went back restarts
        self.assertEqual(r.feed(13.5, 110), 100.0)
        self.assertIsNone(r.feed(14.5, None))
        self.assertIsNone(r.feed(15.5, 5))

    def test_missing(self):
        self.assertEqual(fv.missing((3, 1), (3, 2), 5), 0)
        self.assertEqual(fv.missing((3, 1), (3, 4), 5), 2)
        self.assertEqual(fv.missing((3, 3), (4, 1), 5), 2)   # 3.4 and 4.0
        self.assertEqual(fv.missing((3, 4), (5, 0), 5), 5)   # all of group 4
        self.assertEqual(fv.missing((3, 4), (3, 2), 5), 0)

    def test_arrivals_per_second(self):
        a = fv.Arrivals('sub', 'sub-c', 'c', 5)
        rows = []
        for line in [recv(100.1, 0, 0), recv(100.2, 0, 1), recv(100.9, 0, 3), recv(101.0, 0, 4, 'NORMAL'),
                     recv(101.1, 1, 0, status=3), recv(103.0, 1, 1), 'not a log line\n',
                     '103.5   Objects:     5\n']:
            rows += a.feed(line)
        subs = [r for r in rows if r['k'] == 'sub']
        self.assertEqual([(r['t'], r['n'], r['lost']) for r in subs], [(101, 3, 0), (102, 1, 0), (104, 1, 2)])
        self.assertAlmostEqual(subs[0]['gap_ms'], 700, delta=1)
        self.assertAlmostEqual(subs[2]['gap_ms'], 2000, delta=1)
        self.assertEqual(rows[-1], dict(k='done', name='sub-c', node='c', t=103.5))

    def lost(self, *arrivals):
        """Each row's lost count, then their sum and the report's count for the same log."""
        a, text = fv.Arrivals('sub', 'sub-c', 'c', 5), [recv(*x) for x in arrivals]
        rows = [r for line in text for r in a.feed(line)] + a.finish()
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'sub-c.log'
            log.write_text(''.join(text))
            sent = {(g, o): 100.0 + g + o / 10 for g in range(9) for o in range(5)}
            return [r['lost'] for r in rows], sum(r['lost'] for r in rows), report.delivery(report.subscriber(log), sent)['missing']

    def test_out_of_order_is_not_loss(self):
        # 1.0 overtakes the end of group 0.
        self.assertEqual(self.lost((100.1, 0, 2), (100.2, 1, 0), (100.3, 0, 3), (100.4, 0, 4), (101.6, 1, 1)), ([0, 0], 0, 0))
        # An object older than the first one seen widens the range.
        self.assertEqual(self.lost((100.1, 1, 0), (100.2, 0, 3), (102.0, 1, 1))[1:], (1, 1))

    def test_late_arrival_takes_its_loss_back(self):
        rows, total, missing = self.lost((100.1, 0, 0), (100.2, 0, 2), (101.5, 0, 3), (102.5, 0, 1), (103.5, 1, 1))
        self.assertEqual((rows, total, missing), ([0, 1, -1, 2], 2, 2))

    def test_delay_per_interval(self):
        rows = []
        for who, line in (('sub', '7.3   0-1s      2      1.0/s     39        30/s      243Kbps   34ms p99:35ms        131us    0.00% (0)'),
                          ('sub', '8.3   1-2s      3      1.0/s     69        30/s      243Kbps   480us p99:1.2ms      99us     0.00% (0)'),
                          ('sub', '9.3   2-3s      3      0.0/s     69        0/s       0bps      --                   99us     0.00% (0)'),
                          ('pub', '9.3   2-3s      3      1.0/s     69        30/s      243Kbps   34ms p99:35ms        99us     0.00% (0)')):
            rows += fv.Arrivals(who, 'sub-c', 'c', 5).feed(line + '\n')
        self.assertEqual(rows, [dict(k='delay', name='sub-c', node='c', t=7.3, ms=34.0),
                                dict(k='delay', name='sub-c', node='c', t=8.3, ms=0.48)])

    def test_publisher_counts_sends(self):
        p = fv.parser_for('pub.log', ctx())
        rows = [r for line in (sent(5.1, 0, 0), sent(5.6, 0, 1), sent(6.2, 0, 2)) for r in p.feed(line)] + p.flush()
        self.assertEqual([(r['t'], r['n'], r['node']) for r in rows], [(6, 2, 'a'), (7, 1, 'a')])

    def test_sessions_name_and_cost(self):
        names = fv.names_by_address(META)
        doc = {'node_type': 'edge', 'node_metric': 100, 'peers': [
            {'contact': 'a', 'status': 'connected', 'srtt_us': 1500, 'metric': 0, 'node_metric': 100},
            {'host': '10.9.2.2', 'status': 'kConnected', 'metric': 300, 'node_metric': 100, 'node_type': 'via'},
            {'host': '10.9.9.9', 'status': 'connected'}]}
        row = fv.peers_row('b', 1.0, doc, names)
        self.assertEqual(row['node_metric'], 100)
        self.assertEqual([(s['peer'], s['up'], s['metric'], s['srtt_ms'], s['role']) for s in row['sessions']],
                         [('a', True, 100, 1.5, None), ('c', True, 300, None, 'via')])
        aio = {'metric': 200, 'peers': [{'contact': 'b', 'status': 'connecting', 'metric': 200}]}
        row = fv.peers_row('a', 1.0, aio, names)
        self.assertEqual((row['node_metric'], row['sessions'][0]['up']), (200, False))

    def test_poll_rows(self):
        p = fv.parser_for('poll-b.jsonl', ctx())
        body = json.dumps({'peers': [{'contact': 'a', 'status': 'connected'}]})
        row = p.feed(json.dumps({'t': 1, 'name': 'peering', 'status': 200, 'body': body}))[0]
        self.assertEqual(row['sessions'][0]['peer'], 'a')
        self.assertEqual(p.feed(json.dumps({'t': 2, 'name': 'peering', 'status': 200})), [])
        self.assertIsNone(p.feed(json.dumps({'t': 3, 'name': 'peering', 'status': 0, 'body': ''}))[0]['sessions'])
        self.assertIsNone(fv.parser_for('poll-state-b.jsonl', ctx()))

    def test_netdev_maps_interfaces_to_peers(self):
        p = fv.parser_for('poll-net-b.jsonl', ctx())
        self.assertEqual(p.feed(json.dumps({'t': 0, 'name': 'ifaddr', 'body': {'eth0': '10.9.0.2', 'eth1': '10.9.1.2',
                                                                              'eth2': '10.9.2.1'}})), [])
        rows = []
        for t, ab, bc in [(0.1, 0, 0), (0.6, 50, 500), (1.1, 100, 1000)]:
            rows += p.feed(json.dumps({'t': t, 'name': 'netdev', 'dev': {'eth0': [0, 0, 9, 0], 'eth1': [0, 0, ab, 0],
                                                                         'eth2': [0, 0, bc, 0]}}))
        self.assertEqual(sorted((r['src'], r['dst'], round(r['bps'])) for r in rows),
                         [('b', 'a', 100), ('b', 'c', 1000)])

    def test_monitor_links_cpu_and_peering(self):
        p = fv.parser_for('monitor-b.jsonl', ctx())
        p.feed(json.dumps({'type': 'metadata', 'clock_ticks': 100}))
        doc = json.dumps({'peers': [{'contact': 'c', 'status': 'connected'}]})
        rows = []
        for t, ticks, count, out in [(0.5, 0, 1, 0), (1.5, 50, 1, 2000), (2.5, 50, 0, 4000)]:
            rows += p.feed(json.dumps({'t_wall': t, 'nft': {'out': {'c': [out, 1]}},
                                       'comm': {'ticks': ticks, 'rss_bytes': 2 ** 20, 'count': count},
                                       'json': {'peering': doc} if t == 1.5 else {}}))
        cpu = [r for r in rows if r['k'] == 'cpu']
        self.assertEqual([(r['cores'], r['basis']) for r in cpu], [(0.5, 'process'), (None, 'process')])
        self.assertEqual([round(r['bps']) for r in rows if r['k'] == 'link'], [2000, 2000])
        self.assertEqual([r['node'] for r in rows if r['k'] == 'peers'], ['b'])
        host = fv.parser_for('monitor-ref.jsonl', ctx())
        stat = 'cpu  0 0 0 {0} 0 0 0 0\ncpu0 0 0 0 {0} 0 0 0 0\n'
        rows = [r for t in (0, 1) for r in host.feed(json.dumps({'t_wall': t, 'monotonic': t, 'comm': None,
                                                                                    'cpu': stat.format(1000 + 25 * t)}))]
        self.assertEqual([(r['cores'], r['basis']) for r in rows], [(0.75, 'host')])

    def test_cgroup(self):
        p = fv.parser_for('cgroup.jsonl', ctx())
        rows = []
        for t, v in [(1, [0, 10]), (2, [500000, 20]), (3, None), (4, [0, 5]), (5, [250000, 6])]:
            rows += p.feed(json.dumps({'t': t, 'name': 'cgroup', 'cg': {'b': v}}))
        self.assertEqual([(r['t'], r['cores'], r['mem']) for r in rows], [(2, 0.5, 20), (3, None, None), (5, 0.25, 6)])

    def test_faults_and_unknown_files(self):
        p = fv.parser_for('faults.jsonl', ctx())
        row = p.feed(json.dumps({'verb': 'peer.metric', 'on': 'a', 'peer': 'b', 'metric': 300, 't0': 5.0, 't1': 5.1,
                                 'response': '{"ok": true}', 'subs': ['far']}))[0]
        self.assertEqual((row['k'], row['t'], row['metric']), ('event', 5.0, 300))
        self.assertNotIn('response', row)
        self.assertNotIn('subs', row)
        self.assertIsNone(fv.parser_for('relay-a.log', ctx()))
        self.assertIsNone(fv.parser_for('sub-nobody.log', ctx()))
        self.assertEqual(fv.parser_for('sub-far.log', ctx()).node, 'c')


def write_test(folder, meta=META, ended=True):
    folder.mkdir(parents=True)
    (folder / 'meta.json').write_text(json.dumps(dict(meta, **({'ended': 99.0} if ended else {}))))
    return folder


class Replay(unittest.TestCase):
    def test_rows_in_time_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            test = write_test(Path(tmp) / 'run' / '01-steady-line')
            (test / 'sub-far.log').write_text(recv(11.2, 0, 0) + recv(12.1, 0, 1))
            (test / 'pub.log').write_text(sent(10.5, 0, 0) + sent(11.5, 0, 1))
            (test / 'faults.jsonl').write_text(json.dumps({'verb': 'node.stop', 'on': 'b', 't0': 11.0}) + '\n')
            cg = [json.dumps({'t': t, 'cg': {'b': [t * 1e6, 1]}}) for t in (10, 11)]
            (test / 'cgroup.jsonl').write_text('\n'.join(cg))
            store = fv.Store('replay')
            fv.replay(test, store)
            self.assertEqual(store.view['publisher'], 'a')
            self.assertEqual(store.view['named'], {'far': 'c'})
            rows = list(store.rows)
            self.assertEqual([r['t'] for r in rows], sorted(r['t'] for r in rows))
            self.assertEqual({r['k'] for r in rows}, {'sub', 'pub', 'event', 'cpu'})


class LiveMode(unittest.TestCase):
    def test_running_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            done = write_test(root / 'r1' / '01-steady-line')
            self.assertIsNone(fv.running_test(root))
            running = write_test(root / 'r2' / '01-steady-line', ended=False)
            self.assertEqual(fv.running_test(root), running)
            self.assertEqual(fv.running_test(done), done)

    def test_follows_growing_files_and_newer_tests(self):
        old = fv.LIST_S, fv.STALE_S
        fv.LIST_S, fv.STALE_S = 0.1, 0.3
        stop = threading.Event()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / 'results'
                host_dirs = {}

                def sources(meta, test):
                    d = Path(tmp) / 'host' / test.parent.name / meta['label']
                    d.mkdir(parents=True, exist_ok=True)
                    host_dirs[test] = d
                    return [(fv.LocalHost(), str(d))]

                test = write_test(root / 'r1' / '01-steady-line', ended=False)
                store = fv.Store('live')
                store.view = {}
                fv.Live(root, store, stop, find_sources=sources).start()
                wait_for(lambda: test in host_dirs)
                log = host_dirs[test] / 'sub-c.log'
                with log.open('a') as f:
                    f.write(recv(50.1, 0, 0) + recv(50.2, 0, 1))
                    f.flush()
                    wait_for(lambda: store.view.get('label') == '01-steady-line')
                    f.write(recv(51.1, 0, 2))
                    f.flush()
                    # The first second arrives when the next begins; the open one once the log is quiet.
                    wait_for(lambda: [r['n'] for r in store.since(0) if r['k'] == 'sub'] == [2, 1])
                (test / 'faults.jsonl').write_text(json.dumps({'verb': 'node.kill', 'on': 'b', 't0': 50.5}) + '\n')
                wait_for(lambda: any(r['k'] == 'event' for r in store.since(0)))
                epoch = store.epoch
                newer = write_test(root / 'r2' / '02-steady-line', meta=dict(META, label='02-steady-line'), ended=False)
                wait_for(lambda: store.view.get('label') == '02-steady-line' and store.epoch > epoch)
                self.assertEqual(list(store.rows), [])
                (newer / 'meta.json').write_text(json.dumps(dict(META, label='02-steady-line', ended=60.0)))
                wait_for(lambda: store.view.get('ended') == 60.0)
        finally:
            stop.set()
            fv.LIST_S, fv.STALE_S = old


    def test_a_dropped_tail_resumes_without_repeating(self):
        stop = threading.Event()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'faults.jsonl'
                event = lambda t: json.dumps({'verb': 'node.stop', 'on': 'b', 't0': t}) + '\n'  # noqa: E731
                path.write_text(event(1) + event(2))
                store = fv.Store('live')
                f = fv.Follower(fv.LocalHost(), str(path), fv.Faults(), store, stop)
                f.start()
                wait_for(lambda: len(store.since(0)) == 2)
                f.proc.kill()
                with path.open('a') as out:
                    out.write(event(3))
                wait_for(lambda: len(store.since(0)) == 3)
                time.sleep(0.3)
                self.assertEqual([r['t'] for r in store.since(0)], [1, 2, 3])
        finally:
            stop.set()


def wait_for(cond, limit=10.0):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError('condition not met in time')


class Page(unittest.TestCase):
    def test_serves_page_and_history(self):
        store = fv.Store('replay')
        store.start(fv.view_of(META, Path('/tmp/x')))
        store.extend([dict(k='event', t=1.0, verb='node.stop', on='b')])
        fv.Handler.store = store
        server = fv.ThreadingHTTPServer(('127.0.0.1', 0), fv.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f'http://127.0.0.1:{server.server_address[1]}'
            with urllib.request.urlopen(base + '/') as r:
                self.assertIn('moq-fabric', r.read().decode())
            with urllib.request.urlopen(base + '/history') as r:
                history = json.loads(r.read())
            self.assertEqual((history['mode'], history['view']['publisher'], len(history['rows'])), ('replay', 'a', 1))
            store.heard -= 600
            with urllib.request.urlopen(base + '/events?since=0') as r:
                self.assertGreaterEqual(json.loads(r.readline().decode().removeprefix('data: '))['idle_s'], 600)
            store.extend([dict(k='event', t=2.0, verb='node.start', on='b')])
            self.assertLess(store.idle_s(), 5)
        finally:
            server.shutdown()
            server.server_close()

    @unittest.skipUnless(shutil.which('node'), 'needs node')
    def test_says_when_its_data_has_stopped(self):
        def shown(*args):
            out = subprocess.run(['node', str(ROOT / 'tests/fabric_view_page.cjs'), str(ROOT / 'lib/fabric-view.html'), *args],
                                 capture_output=True, text=True, check=True)
            return json.loads(out.stdout)
        self.assertEqual(shown('1', ''), ['LIVE', 'Receiving', 'Receiving'])
        self.assertEqual(shown('600', ''), ['NO DATA FOR 600 S', 'No data', 'No data'])
        self.assertEqual(shown('600', 'ended')[0], 'ENDED')


if __name__ == '__main__':
    unittest.main()
