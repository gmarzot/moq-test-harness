"""Replay of short scenarios on a recorded TS: file sources, anchored events, one-shot drops, SRT and
MSFTS knobs and the profile search path."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import config  # noqa: E402
from contrib import emu, lanes, profiles, run, sources, spec, topology  # noqa: E402
from types import SimpleNamespace  # noqa: E402

SHA = 'ab' * 32


def drop_profile(points, direction='fwd', **extra):
    return profiles.parse(dict(id='t', rtt_ms=20, event=[dict(kind='drop', at_ms=points, direction=direction, **extra)]), 't')


class Profiles(unittest.TestCase):
    def test_generic_fifo_profiles(self):
        for rtt in (20, 90):
            p = profiles.load(f'fifo30-q35-rtt{rtt}')
            for side in (p.forward, p.reverse):
                self.assertEqual((side.cap_mbit, side.cap_latency_ms, side.cap_aqm, side.loss), (30, 35, 'fifo', None))
                self.assertEqual(side.delay_ms, rtt / 2)
                self.assertEqual(side.tbf_args(20e6), 'rate 30000000bit burst 64kb latency 35ms')
            self.assertEqual(p.events, [])

    def test_drop_points_and_timeline(self):
        p = profiles.parse(dict(id='t', rtt_ms=20, event=[
            dict(kind='drop', at_ms=[1000, 1020.5], label='hit'), dict(kind='outage', at_s=0.5, for_ms=40),
            dict(kind='drop', at_ms=[3000], direction='both')]), 't')
        self.assertEqual(p.drop_points(), [dict(slot=0, name='hit#1', direction='fwd', at_ms=1000.0),
                                           dict(slot=1, name='hit#2', direction='fwd', at_ms=1020.5),
                                           dict(slot=2, name='drop-3#1', direction='both', at_ms=3000.0)])
        self.assertEqual(p.timeline(2.5), [(0.5, 'outage_on', dict(name='outage-2', direction='both')),
                                           (0.54, 'outage_off', dict(name='outage-2', direction='both')),
                                           (1.0, 'drop', dict(name='hit#1', direction='fwd', slot=0)),
                                           (1.0205, 'drop', dict(name='hit#2', direction='fwd', slot=1))])
        self.assertEqual(p.summary(20e6)['drops'], 3)

    def test_drop_rejects(self):
        for ev in (dict(at_ms=[]), dict(at_ms=[100, 110]), dict(at_ms=[200, 100]), dict(at_ms=[-1]),
                   dict(at_ms=500), dict(at_ms=[100], at_s=1), dict(at_ms=[100], direction='up'), dict(at_ms=[True])):
            with self.subTest(ev=ev), self.assertRaises(config.ConfigError):
                profiles.parse(dict(id='t', rtt_ms=20, event=[dict(kind='drop', **ev)]), 't')
        with self.assertRaises(config.ConfigError):
            drop_profile([i * 20 for i in range(profiles.DROP_MAX + 1)])

    def test_profiles_also_load_from_the_config_folder(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / 'profiles' / 'contrib'
            folder.mkdir(parents=True)
            (folder / 'replay-x.toml').write_text('id = "replay-x"\nbase = "fifo30-q35-rtt20"\n\n[[event]]\n'
                                                  'kind = "drop"\nat_ms = [1500.25, 2600]\n')
            (folder / 'clean-50.toml').write_text('id = "clean-50"\nrtt_ms = 7\n')
            with mock.patch.dict(os.environ, {'MOQBENCH_CONFIG': d}):
                p = profiles.load('replay-x')
                self.assertEqual(p.forward.cap_mbit, 30)
                self.assertEqual([x['at_ms'] for x in p.drop_points()], [1500.25, 2600.0])
                self.assertEqual(profiles.load('clean-50').rtt_ms, 7)
                self.assertIn('replay-x', profiles.names())
            self.assertEqual(profiles.load('clean-50').rtt_ms, 50)


def make_test(**over):
    data = dict(type='contribution', lanes=['srt', 'moqt-aiomoqt-msfts'], profiles=['fifo30-q35-rtt20'])
    data.update(over)
    return spec.Test(data, 'test', {})


def ctx(variant, relay='moqx', tier=None):
    return lanes.Ctx(paths=topology.Paths('10.79.0.0/16'), placement='first-mile', tier=tier or sources.TIERS['mpeg2-20m'],
                     rtt_ms=20, variant=variant, playout_ms=[300], relay=relay,
                     features=dict(ts_udp=True, msfts=True, ts_out=True))


class Knobs(unittest.TestCase):
    def test_srt_latency_and_overhead_are_variant_keys_on_both_ends(self):
        t = make_test(srt_latency_ms=['budget', 120], srt_oheadbw=['auto', 25], budgets_ms=[300], rtt_multiples=[])
        srt = lanes.LANES['srt']
        vs = srt.variants(t, profiles.load('fifo30-q35-rtt20'))
        self.assertEqual(vs, [dict(D=300), dict(D=300, ohead=25), dict(D=300, lat=120), dict(D=300, lat=120, ohead=25)])
        self.assertEqual([srt.label(v) for v in vs], ['D300', 'D300-ohead25', 'D300-lat120', 'D300-lat120-ohead25'])
        rx, tx = (p.cmd for p in srt.procs(ctx(dict(D=300, lat=120, ohead=25))))
        self.assertIn('mode=listener&latency=120&', rx)
        self.assertIn('mode=caller&latency=120&maxbw=0&inputbw=2500000&oheadbw=25&', tx)
        fc, buf = lanes.srt_buffers(120, 20, 20e6)
        self.assertIn(f'&fc={fc}&sndbuf={buf}', tx)
        _, tx = (p.cmd for p in srt.procs(ctx(dict(D=300, fec='fec-10x5'))))
        self.assertIn('latency=300&', tx)
        self.assertIn('oheadbw=100&', tx)
        _, tx = (p.cmd for p in srt.procs(ctx(dict(D=300, fec='fec-10x5', ohead=60))))
        self.assertIn('oheadbw=60&', tx)

    def test_msfts_draft_reaches_pub_media_and_sub_media(self):
        t = make_test(draft=[18, 22], relay='aiomoqt', placement='first-mile', lanes=['moqt-aiomoqt-msfts'])
        msfts = lanes.LANES['moqt-aiomoqt-msfts']
        vs = msfts.variants(t, profiles.load('fifo30-q35-rtt20'))
        self.assertEqual([v.get('draft') for v in vs], [None, 22])
        self.assertTrue(msfts.label(vs[1]).endswith('-draft22'))
        procs = {p.name: p.cmd for p in msfts.procs(ctx(vs[1], relay='aiomoqt'))}
        self.assertIn(' --draft 22 ', procs['aiomoqt-pub'])
        self.assertIn(' --draft 22 ', procs['aiomoqt-sub'])
        self.assertNotIn('--draft 18', procs['aiomoqt-pub'] + procs['aiomoqt-sub'])
        procs = {p.name: p.cmd for p in msfts.procs(ctx(vs[0], relay='aiomoqt'))}
        self.assertIn(' --draft 18 ', procs['aiomoqt-pub'])
        feats = dict(ts_udp=True, msfts=True, ts_out=True)
        self.assertIn('moqx runs drafts 18 and 16', msfts.pending(feats, dict(pub_cc='bbr', draft=22)))
        self.assertIsNone(msfts.pending(feats, dict(pub_cc='bbr', draft=16)))
        self.assertIsNone(msfts.pending(feats, dict(pub_cc='bbr', relay='aiomoqt', draft=22)))
        self.assertIsNone(lanes.LANES['moqt-aiomoqt-dual'].pending(dict(feats, relay=True), dict(pub_cc='bbr', draft=20)))

    def test_rejects(self):
        for over in (dict(srt_latency_ms=[]), dict(srt_latency_ms=[5]), dict(srt_latency_ms=[120.5]),
                     dict(srt_latency_ms=['half']), dict(srt_oheadbw=[1]), dict(srt_oheadbw=[150]),
                     dict(srt_oheadbw=[True]), dict(draft=[19]), dict(draft=[]), dict(draft=['18'])):
            with self.subTest(over=over), self.assertRaises(config.ConfigError):
                make_test(**over)
        t = make_test()
        self.assertEqual((t.srt_latency_ms, t.srt_oheadbw, t.draft), (['budget'], ['auto'], [18]))


def ts_file(path, mux_bps, packets, pcr_every=10, pid=0x100, start_pcr=0):
    """A TS of null-ish packets with a PCR every pcr_every packets, paced at mux_bps."""
    out = bytearray()
    for n in range(packets):
        if n % pcr_every == 0:
            pcr = (start_pcr + round(n * 188 * 8 * 27_000_000 / mux_bps)) % sources.PCR_WRAP
            base, ext = divmod(pcr, 300)
            af = bytes([7, 0x10, (base >> 25) & 0xff, (base >> 17) & 0xff, (base >> 9) & 0xff, (base >> 1) & 0xff,
                        ((base & 1) << 7) | 0x7e | (ext >> 8), ext & 0xff])
            pkt = bytes([0x47, pid >> 8, pid & 0xff, 0x30]) + af
        else:
            pkt = bytes([0x47, 0x1f, 0xff, 0x10])
        out += pkt + bytes(188 - len(pkt))
    Path(path).write_bytes(bytes(out))


def suite(**file_source):
    data = dict(file_source={'clip': dict(dict(file='clip.ts', sha256=SHA), **file_source)},
                test=[dict(type='contribution', lanes=['srt', 'moqt-aiomoqt-loc'], profiles=['fifo30-q35-rtt20'],
                           source='clip')])
    return spec.Suite('s', data, 's')


class ShellProv:
    """A provider whose work folder is local and whose shell is sh; the tools image runs as local python."""

    def __init__(self, work):
        self.work = str(work)
        self.paths = topology.Paths('10.79.0.0/16')
        self.cmds = []

    def image(self, key):
        return f'img-{key}'

    def sh(self, script, check=True, timeout=300):
        self.cmds.append(script)
        if script.startswith('docker run'):
            path = script.split()[-1].replace('/sources', f'{self.work}/sources')
            return subprocess.run([sys.executable, '-c', sources.SCAN_PY, path], capture_output=True, text=True)
        r = subprocess.run(['sh', '-c', script], capture_output=True, text=True)
        if check and r.returncode:
            raise RuntimeError(r.stderr)
        return r


class FileSources(unittest.TestCase):
    def test_suite_declares_file_sources_tests_name_them(self):
        st = suite(codec='h264', mux_bps=8_000_000)
        src = st.tests[0].file_source()
        self.assertEqual((src.name, src.filename, src.sha256, src.codec, src.mux_bps), ('clip', 'clip.ts', SHA, 'h264', 8_000_000))
        self.assertIsNone(make_test().file_source())
        self.assertIn('[file_source.<name>]', str(self.raises(dict(), 'clip')))

    def raises(self, file_source, source='clip'):
        with self.assertRaises(config.ConfigError) as cm:
            spec.Suite('s', dict(file_source={'other': dict(file='o.ts', sha256=SHA)} if not file_source else file_source,
                                 test=[dict(type='contribution', lanes=['srt'], profiles=['lan'], source=source)]), 's')
        return cm.exception

    def test_rejects(self):
        for fs in (dict(sha256=SHA), dict(file='clip.ts'), dict(file='clip.ts', sha256='AB' * 32),
                   dict(file='clip.ts', sha256=SHA[:-1]), dict(file='../clip.ts', sha256=SHA),
                   dict(file='clip.ts', sha256=SHA, codec='vp9'), dict(file='clip.ts', sha256=SHA, mux_bps=20.5e6),
                   dict(file='clip.ts', sha256=SHA, mux_bps=10), dict(file='clip.ts', sha256=SHA, loop=True)):
            with self.subTest(fs=fs):
                self.raises({'clip': fs})
        self.raises({'mpeg2-20m': dict(file='clip.ts', sha256=SHA)}, 'mpeg2-20m')

    def test_scenario_join_s_may_be_zero_for_a_file_source_only(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / 'scenarios' / 'contrib').mkdir(parents=True)
            (Path(d) / 'scenarios' / 'contrib' / 'replay.toml').write_text('join_s = 0\ndrain_s = 3\n')
            (Path(d) / 'scenarios' / 'contrib' / 'bad.toml').write_text('join_s = -1\n')
            with mock.patch.dict(os.environ, {'MOQBENCH_CONFIG': d}):
                scen = spec.load_scenario('replay')
                with self.assertRaises(config.ConfigError):
                    spec.load_scenario('bad')
        prof = profiles.load('fifo30-q35-rtt20')
        clip = sources.FileSource('clip', 'clip.ts', SHA, mux_bps=8_000_000, duration_s=12.5)
        self.assertEqual(run.source_seconds(scen, prof, make_test(seconds=60), clip), (12.5, None))
        self.assertEqual(run.source_seconds(dict(scen, join_s=2), prof, make_test(), clip), (10.5, None))
        with self.assertRaises(config.ConfigError):
            run.source_seconds(scen, prof, make_test(), sources.TIERS['mpeg2-20m'])
        with self.assertRaises(config.ConfigError):
            run.source_seconds(dict(scen, join_s=13), prof, make_test(), clip)
        self.assertEqual(run.source_seconds(dict(scen, join_s=10, seconds=60), prof, make_test(), sources.TIERS['mpeg2-20m']),
                         (60, 83))

    def test_pcr_scan_measures_the_multiplex_rate(self):
        with tempfile.TemporaryDirectory() as d:
            for start in (0, sources.PCR_WRAP - 27_000_000 // 10):
                ts_file(f'{d}/a.ts', 8_000_000, 2001, start_pcr=start)
                r = subprocess.run([sys.executable, '-c', sources.SCAN_PY, f'{d}/a.ts'], capture_output=True, text=True)
                scan = sources.scan_text(r.stdout)
                self.assertEqual((scan['packets'], scan['pcr_pid'], scan['first_pkt'], scan['last_pkt']), (2001, 0x100, 0, 2000))
                self.assertAlmostEqual(sources.mux_from_scan(scan), 8_000_000, delta=10)
        with self.assertRaises(ValueError):
            sources.mux_from_scan(dict(packets=10, pcr_pid=None))

    def test_resolve_checks_presence_and_digest_and_never_encodes(self):
        import hashlib
        with tempfile.TemporaryDirectory() as d:
            prov = ShellProv(d)
            (Path(d) / 'sources').mkdir()
            src = suite().tests[0].file_source()
            with self.assertRaisesRegex(RuntimeError, 'missing; copy the recording there'):
                run.resolve_file_source(prov, src)
            ts_file(f'{d}/sources/clip.ts', 4_000_000, 4001)
            with self.assertRaisesRegex(RuntimeError, f'has sha256 [0-9a-f]{{64}}, not {SHA}'):
                run.resolve_file_source(prov, src)
            digest = hashlib.sha256(Path(f'{d}/sources/clip.ts').read_bytes()).hexdigest()
            got = run.resolve_file_source(prov, sources.FileSource('clip', 'clip.ts', digest))
            self.assertEqual((got.mux_from, got.size), ('pcr', 4001 * 188))
            self.assertAlmostEqual(got.mux_bps, 4_000_000, delta=10)
            self.assertAlmostEqual(got.duration_s, 4001 * 188 * 8 / 4_000_000, places=3)
            given = run.resolve_file_source(prov, sources.FileSource('clip', 'clip.ts', digest, mux_bps=5_000_000))
            self.assertEqual((given.mux_from, given.mux_bps), ('config', 5_000_000))
            self.assertFalse(any('ffmpeg' in c for c in prov.cmds))

    def test_cell_source_and_pending(self):
        clip = sources.FileSource('clip', 'clip.ts', SHA, mux_bps=8_000_000, duration_s=10.0)
        test = suite().tests[0]
        cache = {'clip': clip}
        self.assertEqual(run.cell_source(None, test, lanes.LANES['srt'], cache), (clip, None))
        _, why = run.cell_source(None, test, lanes.LANES['moqt-aiomoqt-loc'], cache)
        self.assertIn('needs an H.264 source', why)
        self.assertEqual(run.cell_source(None, make_test(), lanes.LANES['moqt-aiomoqt-loc'], {}),
                         (sources.TIERS['h264-20m'], None))
        docker = SimpleNamespace(emulator=lambda mux: SimpleNamespace(anchored=True))
        vm = SimpleNamespace(emulator=lambda mux: SimpleNamespace(anchored=False))
        drops = drop_profile([1000])
        self.assertIsNone(run.anchor_pending(docker, drops, clip))
        self.assertEqual(run.anchor_pending(docker, drops, sources.TIERS['mpeg2-20m']), 'drop events need a file source')
        self.assertEqual(run.anchor_pending(vm, drops, clip), 'drop events need the docker provider')
        self.assertIsNone(run.anchor_pending(vm, profiles.load('lan'), sources.TIERS['mpeg2-20m']))

    def test_mux_rate_reaches_srt_and_repair_history(self):
        clip = sources.FileSource('clip', 'clip.ts', SHA, mux_bps=12_000_000, duration_s=10.0)
        _, tx = (p.cmd for p in lanes.LANES['srt'].procs(ctx(dict(D=200), tier=clip)))
        self.assertIn('inputbw=1500000&', tx)
        self.assertIn(f'-s:{int(clip.pps)} ', tx)
        pub = lanes.LANES['moqt-aiomoqt-msfts'].pub_cmd(ctx(dict(pub_cc='bbr', repair=100), tier=clip), 'moqt://x')
        self.assertIn(f'--fetch-history {lanes.REPAIR_HISTORY_S * 12_000_000 // 8}', pub)


class Anchor(unittest.TestCase):
    def test_play_cmd_regulates_at_the_mux_rate_and_feeds_at_the_anchor(self):
        cmd = sources.play_cmd('clip.ts', 1234.5678901, 20_000_000, 2.0)
        self.assertTrue(cmd.startswith('mkfifo /tmp/source.ts && { tsp --buffer-size-mb 1 -I file /tmp/source.ts '
                                       '-P regulate --bitrate 20000000 --packet-burst 7 -O ip --packet-burst 7 '))
        self.assertTrue(cmd.endswith(f" 1234.5678901 /sources/clip.ts /tmp/source.ts /out/source-feed.json "
                                     f"{sources.GROUP_IN} {sources.PORT_IN} 2.0; wait; }}"))
        self.assertIn('--pcr-synchronous', sources.tsp_cmd('/sources/x.ts'))

    def test_feeder_warms_up_then_writes_the_file_and_nulls_from_the_anchor(self):
        import socket
        import time
        null = b'\x47\x1f\xff\x10' + b'\xff' * 184
        pat = bytes([0x47, 0x40, 0x00, 0x10, 0x00, 0x00, 0xB0, 0x0D, 0x00, 0x01, 0xC1, 0x00, 0x00, 0x00, 0x01, 0xF0,
                     0x00, 0, 0, 0, 0]) + b'\xff' * 167
        pmt = bytes([0x47, 0x50, 0x00, 0x10]) + b'\xff' * 184
        es = bytes([0x47, 0x01, 0x00, 0x10]) + b'\x00' * 184
        data = pat + pmt + es * 1598
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(('127.0.0.1', 0))
        rx.settimeout(5)
        with tempfile.TemporaryDirectory() as d:
            Path(f'{d}/in.ts').write_bytes(data)
            os.mkfifo(f'{d}/fifo')
            reader = subprocess.Popen(['sh', '-c', f'cat {d}/fifo > {d}/out.ts'])
            anchor = time.monotonic() + 0.4
            p = subprocess.Popen([sys.executable, '-c', sources.FEED_PY, repr(anchor), f'{d}/in.ts', f'{d}/fifo',
                                  f'{d}/feed.json', '127.0.0.1', str(rx.getsockname()[1]), '0.2'])
            warm = rx.recv(2048)
            t_warm = time.monotonic()
            p.wait(timeout=20)
            reader.wait(timeout=10)
            out = Path(f'{d}/out.ts').read_bytes()
            feed = json.loads(Path(f'{d}/feed.json').read_text())
        self.assertEqual(warm, pat + pmt + null * 5)
        self.assertLess(t_warm, anchor - 0.15)
        self.assertEqual(out, data + null * 350)
        self.assertGreaterEqual(feed['start_mono'], anchor)
        self.assertLess(feed['late_ms'], 20)
        self.assertEqual((feed['bytes'], feed['tail_nulls']), (len(data), 350))
        self.assertAlmostEqual(feed['warmup_s'], -0.2, delta=0.02)

    def cell(self, d, exec_out='100.0 1700000000.0'):
        clip = sources.FileSource('clip', 'clip.ts', SHA, mux_bps=8_000_000, duration_s=10.0, size=10_000_000)
        prov = SimpleNamespace(paths=topology.Paths('10.79.0.0/16'), exec=lambda ns, cmd: (0, exec_out))
        scen = dict(spec.SCENARIO_DEFAULTS, join_s=0, name='replay')
        return run.Cell(prov, suite().tests[0], scen, lanes.LANES['srt'], profiles.load('fifo30-q35-rtt20'),
                        dict(D=200), 0, 'r001-srt', d, source=clip)

    def test_anchor_and_first_datagram(self):
        with tempfile.TemporaryDirectory() as d:
            c = self.cell(d)
            self.assertNotIn('--notify', c.helpers()[0].cmd)
            self.assertEqual((c.seconds, c.length), (10.0, None))
            a = c.anchor()
            self.assertEqual((a['mono'], a['real'], a['lead_s']), (100.0 + run.ANCHOR_LEAD_S, 1700000000.0 + run.ANCHOR_LEAD_S,
                                                                   run.ANCHOR_LEAD_S))
            self.assertIsNone(c.first_datagram(a))
            c.out.mkdir(parents=True)
            (c.out / 'in-summary.json').write_text(json.dumps(dict(first_ns=103_001_500_000)))
            self.assertEqual(c.first_datagram(a), dict(ns=103_001_500_000, clock='monotonic', offset_ms=1.5))
            c.wall = True
            (c.out / 'in-summary.json').write_text(json.dumps(dict(first_ns=1_700_000_003_000_250_000)))
            self.assertEqual(c.first_datagram(a)['offset_ms'], 0.25)
            m = c.source_meta('clip.ts')
            self.assertEqual((m['kind'], m['tier'], m['mux_bps'], m['duration_s'], m['sha256']), ('file', 'clip', 8_000_000, 10.0, SHA))
            with self.assertRaises(RuntimeError):
                self.cell(d, exec_out='oops').anchor()


class FakeEmu:
    anchored = True

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def call(*args, **kw):
            self.calls.append((name, args))
            return {'counters': {}, 'qdisc_stats': [], 'leftovers': []}.get(name)
        return call


class FakeProv:
    def __init__(self, emu_):
        self.paths, self.emu, self.started = topology.Paths('10.79.0.0/16'), emu_, []
        self.work = '/w'

    def run_dir(self, label, out):
        return str(out)

    def bin_dir(self):
        return '/bin'

    def emulator(self, mux):
        return self.emu

    def image(self, key):
        return key

    def exec(self, ns, cmd):
        return 0, '500.0 1700000000.0\n'

    def start(self, proc, run_dir, bin_dir, cell, sources_dir=None):
        self.started.append((proc.name, proc.cmd, sources_dir))
        return cell

    def state(self, name):
        return {'Running': False, 'ExitCode': 0}

    def logs(self, name):
        return ''

    def stop(self, *a, **k):
        pass

    remove = collect = stop


class Execute(unittest.TestCase):
    def test_a_file_source_cell_anchors_source_and_wan_events_on_one_deadline(self):
        clip = sources.FileSource('clip', 'clip.ts', SHA, mux_bps=8_000_000, duration_s=4.0, size=4_000_000)
        prof = profiles.parse(dict(id='t', rtt_ms=20, event=[dict(kind='drop', at_ms=[1500.5]),
                                                             dict(kind='outage', at_s=2.25, for_ms=50),
                                                             dict(kind='cross', at_s=1, for_s=1)]), 't')
        fe = FakeEmu()
        prov = FakeProv(fe)
        scen = dict(spec.SCENARIO_DEFAULTS, join_s=0, drain_s=0, name='replay')
        with tempfile.TemporaryDirectory() as d, mock.patch.object(run.report, 'analyze', return_value={}):
            c = run.Cell(prov, suite().tests[0], scen, lanes.LANES['srt'], prof, dict(D=200), 0, 'r001-srt', d, source=clip)
            c.execute()
            meta = json.loads((c.out / 'meta.json').read_text())
        tap = next(x for x in prov.started if x[0] == 'tap-in')
        self.assertIn(' --notify in=10.79.1.1:5200 ', tap[1])
        src = next(x for x in prov.started if x[0] == 'source')
        self.assertEqual(src[1], sources.play_cmd('clip.ts', 500.0 + run.ANCHOR_LEAD_S, 8_000_000, 0.0))
        self.assertEqual(src[2], '/w/sources')
        calls = dict((n, a) for n, a in fe.calls)
        wan, anchor = calls['start_anchored']
        self.assertEqual(anchor, 500.0 + run.ANCHOR_LEAD_S)
        self.assertEqual([(t, a) for t, a, _ in wan], [(1.5005, 'drop'), (2.25, 'outage_on'), (2.3, 'outage_off')])
        local = calls['run_timeline'][0]
        self.assertEqual([a for _, a, _ in local], ['cross_on', 'cross_off'])
        self.assertIn('finish_anchored', calls)
        self.assertEqual(meta['anchor']['mono'], 500.0 + run.ANCHOR_LEAD_S)
        self.assertEqual(meta['source_started'], 1700000000.0 + run.ANCHOR_LEAD_S)
        self.assertEqual((meta['seconds'], meta['join_s'], meta['source']['kind']), (4.0, 0, 'file'))
        self.assertEqual([e['action'] for e in meta['events_planned']], ['cross_on', 'drop', 'cross_off', 'outage_on', 'outage_off'])


class Wan:
    """A wan stand-in that records commands and answers nft listings with given counters."""

    def __init__(self, counters=None, waiter=''):
        self.cmds, self.counters, self.waiter = [], counters or {}, waiter

    def __call__(self, cmd):
        self.cmds.append(cmd)
        if cmd.startswith('nft -j list'):
            return 0, json.dumps({'nftables': [{'counter': dict(name=k, packets=p, bytes=b)}
                                               for k, (p, b) in self.counters.items()]})
        if cmd.startswith('cat /tmp/mbc-anchor.jsonl'):
            return 0, self.waiter
        if cmd.startswith('kill -0'):
            return 1, ''
        return 0, ''


class Anchored(unittest.TestCase):
    def test_the_waiters_times_do_not_follow_the_wall_clock(self):
        """A waiter whose wall clock jumps 5 s once it has started."""
        import time
        jump = ("import time\nreal, t0 = time.time, time.monotonic()\n"
                "time.time = lambda: real() + (5 if time.monotonic() > t0 + 0.2 else 0)\n")
        anchor = time.monotonic() + 0.5
        plan = dict(anchor=anchor, table='none', start_port=0, cross=[5201, 5208],
                    actions=[dict(t=0.1, action='rate', args={}, sh='true')])
        # No tap reports a first datagram here: wait 0.05 s for one, not 1 s.
        waiter = emu.WAITER_PY.replace('START_MAX_S = 0.1, 0.01, 8, 1.0', 'START_MAX_S = 0.1, 0.01, 8, 0.05')
        self.assertNotEqual(waiter, emu.WAITER_PY)
        r = subprocess.run([sys.executable, '-c', jump + waiter, json.dumps(plan)], capture_output=True, text=True, timeout=20)
        rec = next(x for x in map(json.loads, r.stdout.splitlines()) if x['action'] == 'rate')
        self.assertLess(abs(rec['arm_s'][0] - 0.1), 0.1)
        self.assertLess(rec['arm_s'][1] - rec['arm_s'][0], 0.5)

    def test_nft_script_arms_one_shot_drops_after_the_outage_rule(self):
        script = emu.nft_script(topology.Paths('10.79.0.0/16'), drops=2)
        self.assertIn('set arm1 { type ifname; }', script)
        self.assertIn('counter drop1 { }', script)
        rule = 'iifname @arm0 limit rate 1/day burst 1 packets counter name "drop0" drop comment "drop0"'
        self.assertIn(rule, script)
        self.assertLess(script.index('comment "outage"'), script.index(rule))
        for cross in ('iifname "va0" oifname "vb0" meta l4proto { tcp, udp } th dport 5201-5208 accept',
                      'iifname "vb0" oifname "va0" meta l4proto { tcp, udp } th sport 5201-5208 accept'):
            self.assertLess(script.index('comment "outage"'), script.index(cross))
            self.assertLess(script.index(cross), script.index(rule))
        plain = emu.nft_script(topology.Paths('10.79.0.0/16'))
        self.assertNotIn('arm0', plain)
        self.assertNotIn(' accept\n', plain)

    def test_named_counters_are_read_and_rule_references_skipped(self):
        text = json.dumps({'nftables': [
            {'counter': dict(family='inet', name='drop0', table='mbc', packets=1, bytes=1344)},
            {'rule': dict(comment='drop0', expr=[{'counter': 'drop0'}, {'drop': None}])},
            {'rule': dict(comment='fwd0', expr=[{'counter': dict(packets=5, bytes=50)}])}]})
        self.assertEqual(emu.parse_counters(text), {'drop0': dict(packets=1, bytes=1344), 'fwd0': dict(packets=5, bytes=50)})

    def test_plan_puts_set_changes_on_netlink_and_qdisc_changes_in_a_shell(self):
        p = profiles.parse(dict(id='t', rtt_ms=20, forward=dict(cap_mbit=30), event=[
            dict(kind='drop', at_ms=[1500.25], direction='both'), dict(kind='outage', at_s=0.25, for_ms=60, direction='fwd'),
            dict(kind='rate', at_s=2, for_s=1, factor=0.5)]), 't')
        e = emu.Emulator(topology.Paths('10.79.0.0/16'), Wan(), 20e6)
        e.build(p)
        plan = e.plan(p.timeline(5), 1000.0)
        self.assertEqual((plan['anchor'], plan['table'], plan['start_port'], plan['cross']), (1000.0, 'mbc', 5200, [5201, 5208]))
        acts = {a['action'] + str(a['t']): a for a in plan['actions']}
        self.assertEqual(acts['outage_on0.25']['set'], dict(op='add', name='blocked', devs=['va0']))
        self.assertEqual(acts['outage_off0.31']['set'], dict(op='delete', name='blocked', devs=['va0']))
        self.assertEqual(acts['drop1.50025']['set'], dict(op='add', name='arm0', devs=['va0', 'vb0']))
        self.assertEqual(acts['drop1.50025']['sniff'], ['va0', 'vb0'])
        self.assertIn('tbf rate 15000000bit', acts['rate2.0']['sh'])
        compile(emu.WAITER_PY, 'waiter', 'exec')

    def test_start_and_finish(self):
        recs = [dict(action='anchor_ready', anchor=1000.0),
                dict(action='drop', name='d#1', direction='fwd', slot=0, at_s=1.5, t_s=1.50004,
                     seen=[[1.5002, 'va0', 1200], [1.5006, 'va0', 1344]]),
                dict(action='drop', name='d#2', direction='fwd', slot=1, at_s=2.5, t_s=2.5, seen=[])]
        wan = Wan(counters={'drop0': (1, 1344), 'drop1': (0, 0)}, waiter=''.join(json.dumps(r) + '\n' for r in recs))
        e = emu.Emulator(topology.Paths('10.79.0.0/16'), wan, 20e6)
        e.build(drop_profile([1500, 2500]))
        e.start_anchored([(1.5, 'drop', dict(name='d#1', direction='fwd', slot=0))], 1000.0)
        self.assertTrue(any(c.startswith('rm -f /tmp/mbc-anchor.*; nohup python3 -c ') and c.endswith('echo $! >/tmp/mbc-anchor.pid')
                            for c in wan.cmds))
        with tempfile.TemporaryDirectory() as d:
            got = e.finish_anchored(f'{d}/faults.jsonl')
            self.assertEqual(len(Path(f'{d}/faults.jsonl').read_text().splitlines()), 3)
        d1, d2 = got[1], got[2]
        self.assertEqual((d1['dropped_packets'], d1['size'], d1['drop_s']), (1, 1344, 1.5006))
        self.assertEqual((d2['dropped_packets'], d2['drop_s']), (0, None))
        self.assertIsNone(emu.drop_time([[1.0, 'va0', 1344]], dict(packets=2, bytes=2688)))


NETNS_CHILD = r'''
import json, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
from contrib import emu, profiles, topology
events, opt = json.loads(sys.argv[2]), json.loads(sys.argv[3])

def sh(cmd):
    r = subprocess.run(['sh', '-c', cmd], capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr

setup = """mount -t tmpfs none /run && mkdir -p /run/netns && ip netns add src && ip netns add dst && ip link set lo up &&
ip link add va0 type veth peer name wa0 netns src && ip link add vb0 type veth peer name wb0 netns dst &&
ip addr add 10.79.1.1/24 dev va0 && ip addr add 10.79.2.1/24 dev vb0 && ip link set va0 up && ip link set vb0 up &&
ip netns exec src sh -c 'ip addr add 10.79.1.10/24 dev wa0 && ip link set wa0 up && ip route add 10.79.2.0/24 via 10.79.1.1' &&
ip netns exec dst sh -c 'ip addr add 10.79.2.10/24 dev wb0 && ip link set wb0 up && ip route add 10.79.1.0/24 via 10.79.2.1' &&
sysctl -qw net.ipv4.ip_forward=1 && nft list ruleset"""
rc, out = sh(setup)
if rc:
    print(json.dumps(dict(skip=out[-300:])))
    sys.exit()
prof = profiles.parse(dict(id='t', rtt_ms=2, event=events), 't')
profiles.Side.build = lambda *a, **k: []
e = emu.Emulator(topology.Paths('10.79.0.0/16'), sh, 20e6)
e.build(prof)
rx = subprocess.Popen(['ip', 'netns', 'exec', 'dst', sys.executable, '-c', """
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(('0.0.0.0', 7000)); s.settimeout(2)
got = []
try:
    while True:
        got.append(int.from_bytes(s.recv(2000)[:4], 'big'))
except socket.timeout:
    pass
print(' '.join(map(str, got)))"""], stdout=subprocess.PIPE, text=True)
time.sleep(0.3)
anchor = time.monotonic() + 0.5
e.start_anchored(prof.timeline(10), anchor)
# The stream starts opt['lag'] s after the anchor and reports its first datagram, as the source tap does. Per media
# datagram it sends opt['cross'] smaller ones on a cross-traffic port; dst sends one every opt['rev'] s.
pps, span, start = 2000, opt['span'], anchor + opt['lag']
SEND = """
import json, socket, sys, time
dest, start, gap, span, cross, notify = sys.argv[1], *map(float, sys.argv[2:6]), int(sys.argv[6])
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
n, sent = 0, []
while n * gap <= span:
    while time.monotonic() < start + n * gap:
        pass
    for _ in range(int(cross)):
        s.sendto(bytes(1000), (dest, 5201))
    s.sendto(n.to_bytes(4, 'big') + bytes(1312), (dest, 7000))
    sent.append(time.monotonic())
    if n == 0 and notify:
        s.sendto(str(int(sent[0] * 1e9)).encode(), ('10.79.1.1', notify))
    n += 1
print(json.dumps([round(t - sent[0], 6) for t in sent]))"""
back = subprocess.Popen(['ip', 'netns', 'exec', 'dst', sys.executable, '-c', SEND, '10.79.1.10', str(start), str(opt['rev']),
                         str(span), '0', '0'], stdout=subprocess.DEVNULL) if opt['rev'] else None
tx = subprocess.run(['ip', 'netns', 'exec', 'src', sys.executable, '-c', SEND, '10.79.2.10', str(start), str(1 / pps),
                     str(span), str(opt['cross']), str(getattr(emu, 'START_PORT', 5200))], capture_output=True, text=True)
recs = e.finish_anchored(wait_s=3)
got = set(map(int, rx.communicate()[0].split()))
if back:
    back.wait()
sent = json.loads(tx.stdout)
print(json.dumps(dict(sent=sent, missing=sorted(set(range(len(sent))) - got), recs=recs)))
'''


def netns_ok():
    if not (shutil.which('unshare') and shutil.which('nft') and shutil.which('ip')):
        return False
    return subprocess.run(['unshare', '-rnm', 'nft', 'list', 'ruleset'], capture_output=True).returncode == 0


@unittest.skipUnless(sys.platform == 'linux' and netns_ok(), 'needs unshare, ip and nft in a user namespace')
class NetnsDrop(unittest.TestCase):
    def play(self, *events, lag=0.0, rev=0.0, cross=0, span=1.0):
        r = subprocess.run(['unshare', '-rnm', sys.executable, '-c', NETNS_CHILD, str(ROOT / 'lib'), json.dumps(events),
                            json.dumps(dict(lag=lag, rev=rev, cross=cross, span=span))], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        out = json.loads(r.stdout.strip().splitlines()[-1])
        if 'skip' in out:
            self.skipTest(out['skip'])
        self.assertEqual(out['recs'][-1], dict(action='anchor_end', errors=[]))
        return out

    def test_exactly_one_datagram_per_point_timed_from_the_first_source_datagram(self):
        points = [300, 340, 400.5, 520, 700, 760]
        out = self.play(dict(kind='drop', at_ms=points, direction='fwd'), lag=0.06, span=1.06)
        drops = [x for x in out['recs'] if x['action'] == 'drop']
        self.assertEqual(len(out['missing']), len(points), out['missing'])
        self.assertEqual([d['dropped_packets'] for d in drops], [1] * len(points))
        start = next(x for x in out['recs'] if x['action'] == 'first_datagram')
        self.assertTrue(start['seen'])
        self.assertAlmostEqual(start['offset_ms'], 60, delta=20)
        sent = out['sent']
        for d, at, seq in zip(drops, points, out['missing']):
            self.assertEqual(d['via'], 'netlink')
            self.assertEqual(d['size'], 1344)
            self.assertGreaterEqual(d['t_s'], at / 1000)
            self.assertLess(d['t_s'] - at / 1000, 0.05)
            # the datagram taken is the first sent after the arm, and the one the collector names
            self.assertGreaterEqual(sent[seq], at / 1000 - 0.001)
            self.assertLessEqual(sent[seq - 1], d['arm_s'][1] + 0.001)
            self.assertGreaterEqual(sent[seq], d['arm_s'][0] - 0.001)
            self.assertLess(abs(d['drop_s'] - sent[seq]), 0.005)

    def test_a_drop_on_a_quiet_direction_never_delays_the_next_event(self):
        out = self.play(dict(kind='drop', at_ms=[300, 320, 340, 360], direction='rev'),
                        dict(kind='outage', at_s=0.6, for_ms=60, direction='both'),
                        dict(kind='drop', at_ms=[650], direction='rev'), rev=0.2)
        timed = [r for r in out['recs'] if 'at_s' in r]
        self.assertEqual([round(r['at_s'], 6) for r in timed], [0.3, 0.32, 0.34, 0.36, 0.6, 0.65, 0.66])
        # Listening for a datagram that does not come takes 100 ms.
        self.assertLess(max(r['t_s'] - r['at_s'] for r in timed), 0.05)

    def test_drops_never_take_cross_traffic(self):
        points = [200, 300, 400, 500, 600, 700]
        out = self.play(dict(kind='drop', at_ms=points, direction='fwd'), cross=3)
        drops = [x for x in out['recs'] if x['action'] == 'drop']
        self.assertEqual([(d['dropped_packets'], d['size']) for d in drops], [(1, 1344)] * len(points))
        self.assertEqual(len(out['missing']), len(points))
        self.assertTrue(all(d['drop_s'] is not None for d in drops))


if __name__ == '__main__':
    unittest.main()
