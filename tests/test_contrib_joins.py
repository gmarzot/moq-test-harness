"""Joins: one viewer that joins a running stream again and again, its commands, its runner and its scores."""
import json
from pathlib import Path
import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(ROOT / 'remote' / 'contrib'))
import config  # noqa: E402
import tstap  # noqa: E402
from contrib import lanes, profiles, report, run, spec  # noqa: E402
import test_contrib_cpu as cells  # noqa: E402
from test_contrib_taps import stream  # noqa: E402

MSFTS = 'moqt-aiomoqt-msfts'
MS = 1_000_000
T0 = 1_800_000_000 * report.NS
PSI, OBJ = 2 * 188, 7 * 188           # the test stream: PAT and PMT, then one 7-packet object per picture
SRC, DST = '10.79.1.10', '10.79.2.10'


def make_test(**over):
    data = dict(dict(type='contribution', joins=True, lanes=['srt', MSFTS], profiles=['clean-50'], relay='aiomoqt',
                     rtt_multiples=[], budgets_ms=[300]), **over)
    return spec.Test(data, 'test', {})


class ReceiveTags(unittest.TestCase):
    def test_subscribe_ok_reads_the_old_and_new_receive_tags(self):
        for tag in ('MOQT event: control message parsed:', 'MOQT recv:'):
            log = ('2026-12-24 10:00:00.100 DEBUG: MOQT send: Subscribe(request_id=2, track_namespace=["a"], '
                   'track_name="program-1", priority=None)\n'
                   f'2026-12-24 10:00:00.250 DEBUG: {tag} SubscribeOk(request_id=2, track_alias=1, content_exists=1, '
                   'largest_group_id=7, largest_object_id=3, parameters={})\n')
            self.assertEqual(report.subscribe_ok(log, 'program-1')[1:], (7, 3), tag)


class Setup(unittest.TestCase):
    def test_off_by_default_and_rejects(self):
        self.assertFalse(spec.Test(dict(type='contribution', lanes=['srt'], profiles=['lan']), 't', {}).joins)
        for over in (dict(joins='yes'), dict(lanes=['rist']), dict(lanes=['moqt-moq2ts']), dict(placement='first-mile'),
                     dict(capture_ts=True), dict(sub_repair=['half']), dict(sub_deadline=['budget'])):
            with self.subTest(over=over), self.assertRaises(config.ConfigError):
                make_test(**over)

    def test_the_suite_runs_each_draft_at_each_budget(self):
        tests = spec.load_suite('example-joins').tests
        self.assertEqual([t.subscribers for t in tests], [2, 1])
        vs = lanes.LANES[MSFTS].variants(tests[0], profiles.load('clean-50'))
        self.assertEqual([(v['D'], v.get('draft', 18)) for v in vs], [(300, 18), (300, 22)])
        self.assertNotIn('D', lanes.LANES[MSFTS].variants(make_test(joins=False), profiles.load('clean-50'))[0])

    def ctx(self, variant, joins=3, **over):
        c = cells.ctx(variant=variant, placement='last-mile', relay='aiomoqt', **over)
        c.joins = joins
        return c

    def test_the_srt_viewer_calls_a_listening_sender(self):
        srt, ctx = lanes.LANES['srt'], self.ctx(dict(D=300, lat=120))
        (tx,), join = srt.procs(ctx), srt.joiner(ctx)
        self.assertEqual((tx.name, tx.ns, join.ns), ('srt-snd', 'src', 'dst'))
        self.assertIn('"srt://:9000?mode=listener&latency=120&maxbw=0&inputbw=2500000&', tx.cmd)
        cmd = shlex.split(join.cmd)[-1]
        self.assertIn(f'"srt://{SRC}:9000?mode=caller&latency=120&', cmd)
        self.assertIn('"udp://239.79.0.2:{port}?ttl=1"', cmd)
        plain = srt.procs(self.ctx(dict(D=300), joins=0))
        self.assertEqual([p.name for p in plain], ['srt-rcv', 'srt-snd'])
        self.assertIn('mode=listener', plain[0].cmd)

    def test_the_moqt_viewer_holds_d_behind_live(self):
        lane, ctx = lanes.LANES[MSFTS], self.ctx(dict(cells.MSFTS, relay='aiomoqt', draft=22, D=300), subscribers=3)
        self.assertEqual([p.name for p in lane.procs(ctx)], ['relay', 'aiomoqt-pub'])
        self.assertNotIn('--pause-after', lane.procs(ctx)[0].cmd)
        alone = self.ctx(ctx.variant)
        self.assertTrue(lane.procs(alone)[0].cmd.endswith(' --pause-after 0.5'))
        cmd = shlex.split(lane.joiner(ctx).cmd)[-1]
        self.assertIn(f'sub_media moqt://{SRC}:4433/moq-relay -k --draft 22 -N test/msfts -t 0 --ts-out udp://239.79.0.2:{{port}} '
                      '--ts-playout 300 --playout-deadline 300 --arrival-log /out/join-{k}.jsonl', cmd)
        self.assertIn('--log-level INFO --log control=debug', cmd)
        self.assertNotIn('--delivery-timeout', cmd)
        self.assertEqual(list(lane.taps(ctx)), ['burst', 'j1', 'j2', 'j3'])
        first, other = lane.viewer_procs(ctx)
        self.assertIn('--ts-out udp://127.0.0.1:6020', first.cmd)
        self.assertIn('viewer3.bytes', other.cmd)
        self.assertIn('--ts-playout', lane.pending(dict(ts_udp=1, msfts=1, ts_out=1), dict(D=300)))

    def test_the_viewer_joins_when_the_window_opens_and_leaves_before_the_relay(self):
        clock = cells.Clock()
        prov, test = cells.FakeProv(clock, viewers_s=20.0), make_test(subscribers=2)
        scen = dict(spec.SCENARIO_DEFAULTS, join_s=10, seconds=120, drain_s=0, name='t')
        with tempfile.TemporaryDirectory() as d, mock.patch.object(run, 'time', clock), \
                mock.patch.object(run, 'ensure_source', lambda *a: ('/w', 'x.ts')), \
                mock.patch.object(run.report, 'analyze', return_value={}):
            c = run.Cell(prov, test, scen, lanes.LANES[MSFTS], profiles.load('clean-50'),
                         dict(cells.MSFTS, relay='aiomoqt', D=300), 0, 'r001-x', d)
            c.execute()
            meta = json.loads((c.out / 'meta.json').read_text())
        started = {p.name: t for p, t in prov.started.values()}
        self.assertEqual((meta['joins']['n'], meta['wall_clock']), (20, True))
        self.assertAlmostEqual(started['joiner'], started['source'] + meta['join_s'], delta=0.1)
        self.assertGreater(started['joiner'], started['viewer2'])
        self.assertEqual([x.split('-', 1)[1] for x in prov.stopped[0]][:2], ['joiner', 'viewer2'])
        self.assertNotIn('analyser', started)
        cmds = {k: v['cmd'] for k, v in meta['commands'].items()}
        self.assertIn('--udp viewer2=127.0.0.1:6020', cmds['tap-in'])
        self.assertIn(f'-w /out/joins.pcap udp and src host {DST} and not portrange', cmds['pcap-joins'])

    def runner(self, d, viewer, n=3):
        """JOIN_PY at a tenth of its pace: a join every 0.605 s, SIGTERM at 0.3 s, SIGKILL 0.2 s later."""
        py = lanes.JOIN_PY.replace('/out/', f'{d}/').replace('* 6.05', '* 0.605').replace('wait(4.8)', 'wait(0.3)')
        subprocess.run([sys.executable, '-c', py.replace('wait(1.2)', 'wait(0.2)'), str(n), f'sh -c {shlex.quote(viewer)}'],
                       check=True, timeout=20)
        return report.jsonl(Path(d, 'joins.jsonl'))

    def test_the_runner_ends_each_viewer_before_the_next_joins(self):
        with tempfile.TemporaryDirectory() as d:
            recs = self.runner(d, "trap 'sleep 0.1; echo bye {k} {port}; exit 7' TERM; echo hi; while :; do sleep 0.02; done")
            self.assertEqual([(r['join'], r['rc'], r['ended']) for r in recs], [(1, 7, 'term'), (2, 7, 'term'), (3, 7, 'term')])
            self.assertEqual(Path(d, 'join-2.log').read_text(), 'hi\nbye 2 6102\n')
            for a, b in zip(recs, recs[1:]):
                self.assertGreater(b['start_ns'] - a['stop_ns'], 80 * MS)

    def test_a_viewer_that_ignores_sigterm_is_killed_and_the_next_joins(self):
        with tempfile.TemporaryDirectory() as d:
            recs = self.runner(d, "trap '' TERM; while :; do sleep 0.02; done")
            self.assertEqual([(r['join'], r['rc'], r['ended']) for r in recs], [(1, -9, 'kill'), (2, -9, 'kill'), (3, -9, 'kill')])

    def test_a_viewer_that_ends_by_itself_is_recorded_so(self):
        with tempfile.TemporaryDirectory() as d:
            recs = self.runner(d, 'sleep 0.1; exit 3', n=1)
            self.assertEqual((recs[0]['rc'], recs[0]['ended']), (3, 'self'))
            self.assertLess(recs[0]['stop_ns'] - recs[0]['start_ns'], 250 * MS)

    @unittest.skipUnless(Path('/proc/sys/net/core/rmem_max').is_file()
                         and int(Path('/proc/sys/net/core/rmem_max').read_text()) >= 8 << 20, 'needs rmem_max of 8 MB')
    def test_the_tap_holds_a_group_sent_at_once(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]
        with tempfile.TemporaryDirectory() as d:
            tap = subprocess.Popen([sys.executable, str(ROOT / 'remote' / 'contrib' / 'tstap.py'), '--udp',
                                    f'burst=127.0.0.1:{port}', '--frames', '--out', d])
            send = lanes.burst_cmd().replace('239.79.0.2', '127.0.0.1').replace('6100', str(port)).replace('sleep(3)', 'sleep(1)')
            subprocess.run(['sh', '-c', send], check=True, timeout=20)
            time.sleep(1)
            tap.terminate()
            tap.wait(10)
            self.assertEqual(json.loads(Path(d, 'burst-summary.json').read_text())['packets'], lanes.BURST_DATAGRAMS * 7)


def udp(t, src, dst, payload=b'x' * 60):
    ip = struct.pack('>BBHHHBBH4s4s', 0x45, 0, 28 + len(payload), 0, 0, 64, 17, 0, socket.inet_aton(src), socket.inet_aton(dst))
    pkt = bytes(12) + b'\x08\x00' + ip + struct.pack('>HHHH', 5, 6, 8 + len(payload), 0) + payload
    return struct.pack('<IIII', t // report.NS, t % report.NS // 1000, len(pkt), len(pkt)) + pkt


class Case(unittest.TestCase):
    """A 20 s source, one picture and object every 40 ms in 1 s groups, 25 ms one way, D 300."""
    OWD, STEP = 25 * MS, 40 * MS
    burst_ms = {}    # source pictures sent late

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = Path(tmp.name)
        self.data, _ = stream(500)
        self.sinks, self.pcap, self.recs, self.ss = {}, [], [], []
        for i in range(500):
            self.out('in', i, T0 + i * self.STEP + self.burst_ms.get(i, 0) * MS)
        self.burst = 1900 * 7

    def out(self, tap, i, t, cut=0):
        """Picture i leaves at t; cut drops its last packets."""
        if tap not in self.sinks:
            self.sinks[tap] = tstap.Sink(tap, str(self.run), True, False, 50)
            self.sinks[tap].take(self.data[:PSI], t)
        self.sinks[tap].take(self.data[PSI + i * OBJ:PSI + (i + 1) * OBJ - cut * 188], t)

    def viewer(self, k, start, live, late=0, lose=(), head=None, cut=0, n=100, sends=True, ended=('term', 4800, 0)):
        """Join k: its program starts at `start` ms, its first datagram is 100 ms later. It plays picture `live` and on at
        D; `head` plays the pictures from there up to live at once, ahead of the first live one. `ended`: how the runner
        saw it end, after how many ms, with which exit code."""
        t0 = T0 + start * MS
        how, ms, rc = ended
        self.recs.append(dict(join=k, start_ns=t0, stop_ns=t0 + ms * MS, rc=rc, **({'ended': how} if how else {})))
        if not sends:
            return
        self.pcap += [(t0 + 100 * MS, DST, SRC, b'x' * 60),
                      (T0 + live * self.STEP + self.OWD, SRC, DST, struct.pack('>IIII', 1, 1, 0, 0) + b'G' * 40)]
        at = T0 + live * self.STEP + self.OWD + 300 * MS
        for i in range(head if head is not None else live, live):
            self.out(f'j{k}', i, at, cut if i == head else 0)
        for i in range(live, live + n):
            if i not in lose:
                self.out(f'j{k}', i, T0 + i * self.STEP + self.OWD + (300 + late) * MS)

    def log(self, k, live, largest=None, head=None, late=0):
        """sub_media's log and arrival log of a join whose first live object is picture `live`, `late` ms after the
        SUBSCRIBE_OK."""
        group, obj = largest or (live // 25, live % 25 - 1)
        ok = T0 // report.NS + (live * self.STEP + self.OWD) // report.NS
        stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(ok)) + f'.{(live * self.STEP + self.OWD) % report.NS // MS:03d}'
        (self.run / f'join-{k}.log').write_text(''.join(
            f'{stamp} DEBUG: MOQT send: Subscribe(request_id={r}, track_namespace=["a"], track_name="{name}", priority=None)\n'
            f'{stamp} DEBUG: MOQT event: control message parsed: SubscribeOk(request_id={r}, track_alias=1, content_exists=1, '
            f'largest_group_id={g}, largest_object_id={o}, parameters={{}})\n'
            for r, name, g, o in ((0, 'catalog', 99, 0), (2, 'program-1', group, obj), (4, 'program-1.timeline', group, 0))))
        ev = [dict(event='received', track='program-1', group=live // 25, object=live % 25, src='live',
                   rx_ns=T0 + live * self.STEP + self.OWD + late * MS)]
        ev += [dict(event='output', track='program-1', group=i // 25, object=i % 25, src='fetch')
               for i in range(live if head is None else head, live)]
        (self.run / f'join-{k}.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in ev))

    def score(self, lane='srt', n=None, variant=None, viewers=None):
        self.sinks['burst'] = tstap.Sink('burst', str(self.run), True, False, 50)
        self.sinks['burst'].take((b'\x47\x1f\xff\x10' + bytes(184)) * self.burst, T0)
        for s in self.sinks.values():
            s.close()
        (self.run / 'joins.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in self.recs))
        (self.run / 'joins.pcap').write_bytes(struct.pack('<IHHiIII', 0xA1B2C3D4, 2, 4, 0, 0, 96, 1)
                                              + b''.join(udp(*p) for p in sorted(self.pcap)))
        (self.run / 'ss-dst.jsonl').write_text(json.dumps(dict(out=''.join(
            f'UNCONN 0      0      239.79.0.2:{port}      0.0.0.0:*   \n\t skmem:(r0,rb16777216,t0,tb4194304,f0,w0,o48,bl0,d{drops})\n'
            for port, drops in self.ss))) + '\n')
        meta = dict(label='001-x', lane=lane, variant=variant or dict(D=300), repeat=0, placement='last-mile', profile_id='clean-50',
                    rtt_ms=50, source=dict(tier='mpeg2-20m', mux_bps=OBJ * 8 * 25), seconds=19, join_s=0, break_ms=200,
                    budgets_ms=[300], playout_ms=[300], taps=[], wall_clock=True, emulator_final={},
                    topology=dict(links=[dict(k=0, src_ip=SRC, dst_ip=DST, wan_a='va0', wan_b='vb0')]),
                    joins=dict(n=n or len(self.recs), every_s=6.05, run_s=4.8, view_s=4, packets=7, port=6100, burst=1900))
        if viewers:
            meta['viewers'] = viewers
        (self.run / 'meta.json').write_text(json.dumps(meta))
        s = report.analyze(self.run)
        return s, s['joins'], report.line(s)


class BurstySource(Case):
    burst_ms = {25: 35}

    def test_a_key_frame_sent_late_keeps_its_group(self):
        self.viewer(1, 1300, 40, head=25)
        self.log(1, 40, head=25)
        x, = self.score(MSFTS)[1]['each']
        self.assertEqual((x['start_pictures']['pictures'], x['live']['lost']), (16, 0))


class Scores(Case):
    def test_srt_waits_for_the_next_key_frame(self):
        self.viewer(1, 1300, 40)                            # enters 600 ms into the second group
        s, j, text = self.score()
        x, = j['each']
        self.assertEqual((x['position_ms'], x['first_byte_ms'], x['start']), (600.0, 525.0, None))
        self.assertEqual(x['first_picture_ms'], 925.0)      # picture 50, sent at 2000, out at 2325; from 1400
        self.assertEqual((x['behind_ms'], x['settled_ms'], x['viewed_s']), (300.0, 525.0, 4.0))
        self.assertEqual((x['live']['lost'], x['live']['late']), (0, 0))
        self.assertEqual((s['verdict'], j['by_position'][0]['position_ms']), ('OK', [500.0, 750.0]))
        self.assertIn('1 joins, 0 failed; p50/worst ms: first byte 525.0/525.0, first picture 925.0/925.0', text)

    def test_a_whole_start_gives_the_picture_at_once_and_is_scored_apart(self):
        self.viewer(1, 1300, 40, head=25)
        self.log(1, 40, head=25)
        _, j, text = self.score(MSFTS)
        x, = j['each']
        self.assertEqual((x['position_ms'], x['start']), (600.0, dict(output=15, sent=15)))
        self.assertEqual((x['first_byte_ms'], x['first_picture_ms'], x['behind_ms']), (525.0, 525.0, 300.0))
        self.assertEqual(x['start_pictures'], dict(whole=15, pictures=15))
        self.assertEqual((x['live']['lost'], x['live']['late']), (0, 0))
        self.assertIn("group's start whole in 1, none in 0 of 1", text)

    def test_a_cut_key_frame_is_no_picture(self):
        self.viewer(1, 1300, 40, head=25, cut=3)
        self.log(1, 40, head=26)
        _, j, _ = self.score(MSFTS)
        x, = j['each']
        self.assertEqual((x['first_byte_ms'], x['first_picture_ms']), (525.0, 925.0))
        # A continuity error also marks the picture after the cut one.
        self.assertEqual((j['start'], x['start_pictures']), (dict(joins=1, whole=0, none=0, later_group=0), dict(whole=13, pictures=15)))

    def test_live_after_a_pause_starts_in_a_later_group(self):
        self.viewer(1, 1300, 50)
        self.log(1, 50, largest=(1, 7))
        _, j, text = self.score(MSFTS)
        x, = j['each']
        # Placed by SUBSCRIBE_OK's time, at the start of the group live begins in.
        self.assertEqual((x['position_ms'], x['start'], x['later_group']), (0.0, None, True))
        self.assertEqual((x['live']['lost'], x['first_picture_ms']), (0, 925.0))
        self.assertNotIn('start_pictures', x)
        self.assertEqual(j['start'], dict(joins=0, whole=0, none=0, later_group=1))
        self.assertIn("none in 0 of 0, 1 joined where live began in a later group", text)

    def test_a_late_first_live_object_keeps_its_group(self):
        self.viewer(1, 1300, 40, head=25)
        self.log(1, 40, head=25)
        on_time = self.score(MSFTS)[1]['each'][0]
        for late in (950, 1200):
            with self.subTest(late=late):
                self.log(1, 40, head=25, late=late)
                x = report.join_metrics(self.run, json.loads((self.run / 'meta.json').read_text()), report.pcrs(self.run, 'in'),
                                        0, 1 << 62)['each'][0]
                self.assertEqual((x['position_ms'], x['live'], x['start_pictures']),
                                 (600.0, on_time['live'], on_time['start_pictures']))

    def test_a_viewer_that_did_not_end_as_told_fails_its_join(self):
        self.viewer(1, 1300, 40, ended=('self', 1300, 1))      # its first picture out, then gone
        self.viewer(2, 7300, 190, ended=('term', 4800, 1))
        self.viewer(3, 13300, 340, ended=('kill', 4800, -9))
        self.viewer(4, 16300, 415, ended=(None, 2000, 0))   # a runner that wrote no `ended`
        s, j, _ = self.score()
        self.assertEqual([x.get('failed') for x in j['each']],
                         ['exited early, rc 1', 'exited with rc 1', 'killed after SIGTERM', 'exited early, rc 0'])
        self.assertIn('first_picture_ms', j['each'][0])
        self.assertEqual((j['failed'], j['first_picture_ms']['p50'], s['verdict']), (4, None, 'FAIL'))

    def test_live_pictures_lost_and_late(self):
        self.viewer(1, 1300, 40, lose=(60, 61))
        self.viewer(2, 7300, 190, late=80)
        _, j, _ = self.score()
        a, b = j['each']
        self.assertEqual((a['live']['lost'], a['live']['late']), (3, 0))    # 60, 61, and 62 for its continuity error
        self.assertEqual((b['live']['lost'], b['live']['late'], b['behind_ms']), (0, b['live']['pictures'], 380.0))

    def test_a_join_that_gets_nothing_is_failed_and_counts_as_the_worst(self):
        self.viewer(1, 1300, 40)
        self.viewer(2, 7300, 190, n=0)                      # connects, no output
        self.viewer(3, 13300, 340, sends=False)
        s, j, text = self.score(n=4)                        # and one never started
        self.assertEqual([x.get('failed') for x in j['each']], [None, 'no output', 'no datagram sent', 'not started'])
        self.assertEqual((j['n'], j['failed'], j['first_picture_ms']), (4, 3, dict(p50=None, worst=None)))
        self.assertEqual(sum(x['n'] for x in j['by_position']), 4)
        self.assertIn('4 joins, 3 failed; p50/worst ms: first byte none/none', text)
        self.assertEqual(s['verdict'], 'OK')

    def test_a_median_with_half_failed_is_none(self):
        self.assertEqual(report.spread([925.0, None]), dict(p50=None, worst=None))
        self.assertEqual(report.spread([3.0, 1.0, 2.0, 4.0]), dict(p50=3.0, worst=4.0))
        self.viewer(1, 1300, 40)
        self.viewer(2, 7300, 190, n=0)
        self.assertEqual(self.score()[1]['first_picture_ms'], dict(p50=None, worst=None))

    def test_no_whole_key_frame_is_a_failed_join(self):
        self.viewer(1, 1300, 40, n=9)
        s, j, _ = self.score()
        self.assertEqual((j['each'][0]['failed'], s['verdict']), ('no whole key frame', 'FAIL'))

    def test_the_taps_own_drops_are_not_the_transports(self):
        self.viewer(1, 1300, 40)
        self.viewer(2, 7300, 190, lose=range(195, 240))
        self.ss = [(6100, 0), (6101, 0), (6102, 45)]
        s, j, text = self.score()
        self.assertEqual((j['n'], j['live']['lost'], j['tap']['joins_dropped'], s['verdict']), (1, 0, 1, 'FAIL'))
        self.assertIn('OUTPUT TAP TOO SLOW: 13300 of 13300 packets of the burst, 1 joins left unscored', text)

    def test_a_burst_the_tap_cannot_hold_fails_the_run(self):
        self.viewer(1, 1300, 40)
        self.burst -= 70
        s, _, text = self.score()
        self.assertEqual(s['verdict'], 'FAIL')
        self.assertIn('13230 of 13300', text)

    def test_the_staying_viewers_delay_during_and_between_joins(self):
        self.viewer(1, 1300, 40, head=25)
        self.log(1, 40, head=25)
        for i in range(480):
            self.out('viewer2', i, T0 + i * self.STEP + (30 if 35 <= i < 135 else 10) * MS)
        s, j, _ = self.score(MSFTS, viewers=dict(n=1, up_s=2.0))
        d = j['first_viewer_delay_ms']
        self.assertEqual((d['during']['p50'], d['between']['p50'], d['between']['max']), (30.0, 10.0, 10.0))
        self.assertEqual((s['viewers']['received'], s['verdict']), (1, 'OK'))


if __name__ == '__main__':
    unittest.main()
