"""contrib regrade: alignment, scopes, clocks and pixel-exact grading on small ffmpeg-made streams with
synthetic captures; capture_ts in the spec and the taps."""
import importlib.util
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(ROOT / 'remote' / 'contrib'))
import config  # noqa: E402
import tstap  # noqa: E402
from contrib import lanes, profiles, regrade, run, spec  # noqa: E402
from test_contrib import FakeProv, make_test  # noqa: E402

HAVE_TOOLS = bool(shutil.which('ffmpeg')) and importlib.util.find_spec('av') is not None
T0 = 10 ** 12
MS = 1_000_000
REC = struct.Struct('<qI')


def ffmpeg_ts(path, codec, bf, noise=False, seconds=3, gop=25):
    src = 'testsrc2=size=160x96:rate=25' + (',noise=alls=8:allf=t' if noise else '')
    cmd = ['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', src, '-t', str(seconds), '-c:v', codec,
           '-bf', str(bf), '-g', str(gop), '-sc_threshold', '1000000000']
    if codec == 'libx264':
        cmd += ['-pix_fmt', 'yuv420p', '-x264-params', 'scenecut=0:open-gop=0']
    subprocess.run(cmd + ['-f', 'mpegts', '-y', str(path)], check=True)
    data = Path(path).read_bytes()
    return [data[i:i + 188] for i in range(0, len(data), 188)]


def capture(packets, times):
    return regrade.Capture(None, data=b''.join(packets), records=b''.join(REC.pack(t, len(p)) for p, t in zip(packets, times)))


def pictures(packets):
    return regrade.Source(capture(packets, [0] * len(packets))).pictures


def slot_times(packets, late=None):
    """Offer times: every packet at the cadence slot of the latest picture begun; `late` maps a picture
    number to extra offer delay in ns."""
    pics = pictures(packets)
    pts0 = pics[0]['pts']
    starts = {p['first']: T0 + (p['pts'] - pts0) * 100_000 // 9 + (late or {}).get(k, 0) for k, p in enumerate(pics)}
    out, cur = [], T0
    for i in range(len(packets)):
        cur = starts.get(i, cur)
        out.append(cur)
    return out


def next_key(pics, k):
    return next(j for j in range(k + 1, len(pics)) if pics[j]['key'])


def grade(packets, offer, out_packets, arrival, budgets, w0=None, clocks=regrade.CLOCKS):
    src = regrade.Source(capture(packets, offer))
    out = capture(out_packets, arrival)
    return regrade.grade(src, out, offer[0] if w0 is None else w0, offer[-1] + 1, budgets, clocks)


def exact(res, clock, b):
    return res['pictures']['exact'][clock][str(b)]['n']


@unittest.skipUnless(HAVE_TOOLS, 'needs ffmpeg and PyAV')
class Regrade(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        cls.mpeg2 = ffmpeg_ts(d / 'm2.ts', 'mpeg2video', 0)
        cls.mpeg2_noise = ffmpeg_ts(d / 'm2n.ts', 'mpeg2video', 0, noise=True)
        cls.mpeg2_b = ffmpeg_ts(d / 'm2b.ts', 'mpeg2video', 2)
        cls.h264 = ffmpeg_ts(d / 'h.ts', 'libx264', 0)
        cls.h264_b = ffmpeg_ts(d / 'hb.ts', 'libx264', 2)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_clean_delivery_is_exact_and_needs_the_lag(self):
        for name in ('mpeg2', 'h264'):
            with self.subTest(name=name):
                pkts = getattr(self, name)
                offer = slot_times(pkts)
                res = grade(pkts, offer, pkts, [t + 30 * MS for t in offer], [20, 50])
                pics = res['pictures']
                self.assertEqual(pics['in_scope'], 75)
                self.assertEqual(pics['reference_missing'], 0)
                self.assertEqual(res['acquired']['missing'], 0)
                for c in regrade.CLOCKS:
                    self.assertEqual(exact(res, c, 50), 75)
                    self.assertEqual(exact(res, c, 20), 0)
                    self.assertEqual(res['min_budget_ms']['complete'][c], 30.0)
                    self.assertEqual(res['min_budget_ms']['pictures'][c], 30.0)
                    self.assertEqual(res['pictures']['first_good_at'][c]['50']['index'], 0)
                    self.assertIsNone(res['pictures']['first_good_at'][c]['20'])
                self.assertEqual(res['alignment']['unmatched'], 0)
                fg = res['pictures']['first_good']
                self.assertEqual(fg['index'], 0)
                p0 = pictures(pkts)[0]
                src = regrade.Source(capture(pkts, offer))
                self.assertEqual(fg['at_ms'], round((offer[src.vid[p0['p1'] - 1]] + 30 * MS - offer[0]) / 1e6, 3))

    def test_first_good_picture_skips_a_lost_first_group(self):
        pkts = self.mpeg2
        pics = pictures(pkts)
        k = next_key(pics, 0)
        offer = slot_times(pkts)
        keep = [i for i in range(len(pkts)) if i >= pics[k]['first']]
        res = grade(pkts, offer, [pkts[i] for i in keep], [offer[i] + 30 * MS for i in keep], [1000])
        fg = res['pictures']['first_good']
        self.assertEqual(fg['index'], k)
        self.assertGreater(fg['at_ms'], (offer[pics[k]['first']] - offer[0]) / 1e6)

    def test_b_frames_are_matched_on_pts(self):
        for name in ('mpeg2_b', 'h264_b'):
            with self.subTest(name=name):
                pkts = getattr(self, name)
                offer = [T0 + i * MS for i in range(len(pkts))]
                res = grade(pkts, offer, pkts, [t + 30 * MS for t in offer], [1000])
                n = res['pictures']['in_scope']
                self.assertGreaterEqual(n, 70)
                self.assertEqual(exact(res, 'cadence', 1000), n)
                self.assertEqual(exact(res, 'pes', 1000), n)
                self.assertIsNotNone(res['min_budget_ms']['complete']['pes'])

    def test_a_dropped_ts_breaks_its_picture_to_the_next_keyframe(self):
        pkts = self.mpeg2_noise
        pics = pictures(pkts)
        k = next_key(pics, 0) + 3
        p = pics[k]
        src = regrade.Source(capture(pkts, [0] * len(pkts)))
        drop = src.vid[(p['p0'] + p['p1']) // 2]
        offer = slot_times(pkts)
        keep = [i for i in range(len(pkts)) if i != drop]
        res = grade(pkts, offer, [pkts[i] for i in keep], [offer[i] + 30 * MS for i in keep], [1000])
        n = res['pictures']['in_scope']
        self.assertEqual(exact(res, 'cadence', 1000), n - (next_key(pics, k) - k))
        self.assertEqual(res['acquired']['missing'], 1)
        self.assertEqual(res['acquired']['first_missing'], drop)
        self.assertEqual(res['min_budget_ms']['complete'], {'cadence': None, 'pes': None})
        self.assertEqual(res['min_budget_ms']['pictures'], {'cadence': None, 'pes': None})

    def test_a_late_ts_fails_its_budget_and_passes_a_larger_one(self):
        pkts = self.mpeg2_noise
        pics = pictures(pkts)
        k = next_key(pics, 0) + 2
        p = pics[k]
        src = regrade.Source(capture(pkts, [0] * len(pkts)))
        j = src.vid[(p['p0'] + p['p1']) // 2]
        offer = slot_times(pkts)
        held = offer[j] + 300 * MS
        arrival = [t + 30 * MS if i < j else max(t + 30 * MS, held) for i, t in enumerate(offer)]
        res = grade(pkts, offer, pkts, arrival, [100, 400])
        n = res['pictures']['in_scope']
        for c in regrade.CLOCKS:
            self.assertEqual(exact(res, c, 100), n - (next_key(pics, k) - k))
            self.assertEqual(exact(res, c, 400), n)
            self.assertEqual(res['min_budget_ms']['complete'][c], 300.0)
        self.assertEqual(res['acquired']['late']['100'], sum(1 for i in range(j, len(pkts)) if arrival[i] - offer[i] > 100 * MS
                                                               and pkts[i][1:3] != b'\x1f\xff'))

    def test_extra_psi_and_a_missing_prefix_still_align(self):
        pkts = self.h264
        pics = pictures(pkts)
        offer = slot_times(pkts)
        k2 = next_key(pics, 0)
        a0 = pics[k2]['first']
        pat_after = next(i for i in range(a0, len(pkts)) if pkts[i][1:3] == b'\x40\x00')
        foreign_pat = bytearray(pkts[pat_after])
        foreign_pat[8] ^= 0xFF
        foreign_pid = bytes([0x47, 0x1F, 0xF0, 0x10]) + b'\xAB' * 184
        out, arr = [bytes(foreign_pat), foreign_pid], [offer[a0], offer[a0]]
        for i in range(a0, len(pkts)):
            out.append(pkts[i])
            arr.append(offer[i] + 30 * MS)
            if i == pat_after:
                out += [pkts[i], foreign_pid]
                arr += [arr[-1], arr[-1]]
        res = grade(pkts, offer, out, arr, [1000], w0=offer[pics[5]['first']])
        self.assertEqual(res['acquired']['start_index'], a0)
        self.assertEqual(res['acquired']['missing'], 0)
        self.assertGreater(res['window']['missing'], 0)
        self.assertEqual(res['alignment']['duplicates'], 1)
        self.assertEqual(res['alignment']['unmatched'], 3)
        n = res['pictures']['in_scope']
        self.assertEqual(n, len(pics) - k2)
        self.assertEqual(exact(res, 'pes', 1000), n)
        self.assertEqual(res['min_budget_ms']['complete']['pes'], 30.0)

    def test_cadence_and_pes_clocks_differ_on_a_late_offer(self):
        pkts = self.mpeg2
        pics = pictures(pkts)
        m = next_key(pics, 0) + 3
        offer = slot_times(pkts, late={m: 40 * MS})
        res = grade(pkts, offer, pkts, [t + 30 * MS for t in offer], [50])
        n = res['pictures']['in_scope']
        self.assertEqual(exact(res, 'pes', 50), n)
        self.assertEqual(exact(res, 'cadence', 50), n - (next_key(pics, m) - m))
        self.assertEqual(res['min_budget_ms']['complete'], {'cadence': 70.0, 'pes': 30.0})

    def test_a_run_folder_gets_regrade_json_and_md(self):
        pkts = self.mpeg2
        offer = slot_times(pkts)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            cell = root / '001-srt-x-D200-r1'
            cell.mkdir()
            for name, times in (('in', offer), ('out', [t + 30 * MS for t in offer])):
                (cell / f'ts-{name}.ts').write_bytes(b''.join(pkts))
                (cell / f'ts-{name}.times').write_bytes(b''.join(REC.pack(t, 188) for t in times))
            meta = dict(label=cell.name, lane='srt', variant={'D': 200}, profile_id='lan', repeat=0, join_s=0, seconds=60,
                        rtt_ms=20.0)
            (cell / 'meta.json').write_text(json.dumps(meta))
            summary = dict(wire=dict(source_bytes=1000, fwd_bytes=1100, rev_bytes=50),
                           outputs={'out': {'late_or_lost_pct': {'200': 0.0}}})
            (cell / 'summary.json').write_text(json.dumps(summary))
            self.assertEqual(regrade.main([str(root)], budgets=[10], delete_ts=True), 0)
            rec = json.loads((cell / 'regrade.json').read_text())
            self.assertEqual(rec['budgets_ms'], [10, 200, 210])
            self.assertEqual(rec['primary'], 'out')
            self.assertEqual(rec['wire']['ratio'], 1.15)
            self.assertEqual(rec['late_or_lost_pct'], {'200': 0.0})
            self.assertEqual(exact(rec['outputs']['out'], 'cadence', 200), 75)
            md = (root / 'regrade.md').read_text()
            self.assertIn('| 001-srt-x-D200-r1 | out | 0/', md)
            self.assertIn('wire ratio | 1.15 (1.15–1.15, n=1) |', md)
            self.assertEqual(list(cell.glob('ts-*.ts')), [])
            self.assertEqual(regrade.main([str(root)]), 1)
            self.assertTrue((root / 'regrade.md').is_file())


class CaptureSetup(unittest.TestCase):
    def test_capture_ts_is_a_bool(self):
        self.assertFalse(make_test().capture_ts)
        self.assertTrue(make_test(capture_ts=True).capture_ts)
        for bad in ('yes', 1, 'true'):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                make_test(capture_ts=bad)

    def cell(self, lane, variant, **over):
        test = make_test(lanes=[lane], profiles=['transcontinental'], **over)
        return run.Cell(FakeProv(), test, spec.load_scenario('standard'), lanes.LANES[lane],
                        profiles.load('transcontinental'), variant, 0, f'r001-{lane}', '/nonexistent')

    def test_taps_capture_the_source_and_arrival_outputs(self):
        procs = {p.name: p.cmd for p in self.cell('srt', {'D': 200}, capture_ts=True).helpers()}
        self.assertIn(' --capture in ', procs['tap-in'])
        self.assertIn(' --capture out ', procs['tap-out'])
        procs = {p.name: p.cmd for p in self.cell('moqt-moq2ts', {'relay_cc': 'bbr2'}, capture_ts=True).helpers()}
        self.assertIn(' --capture raw ', procs['tap-out'])
        self.assertNotIn('--capture po', procs['tap-out'])
        procs = {p.name: p.cmd for p in self.cell('srt', {'D': 200}).helpers()}
        self.assertNotIn('--capture', procs['tap-in'] + procs['tap-out'])

    def test_tap_writes_bytes_and_times(self):
        pkt = bytes([0x47, 0x1F, 0xFF, 0x10]) + b'\xff' * 184
        with tempfile.TemporaryDirectory() as d:
            sink = tstap.Sink('x', d, False, False, 50, capture=True)
            sink.take(pkt * 2 + pkt[:100], 1000)
            sink.take(pkt[100:], 2000)
            sink.close()
            self.assertEqual((Path(d) / 'ts-x.ts').read_bytes(), pkt * 3)
            self.assertEqual(list(REC.iter_unpack((Path(d) / 'ts-x.times').read_bytes())), [(1000, 476), (2000, 88)])
            self.assertEqual(json.loads((Path(d) / 'x-summary.json').read_text())['capture']['ts'], 'ts-x.ts')
            cap = regrade.Capture.load(Path(d), 'x')
            self.assertEqual(list(cap.t), [1000, 1000, 2000])
            plain = tstap.Sink('y', d, False, False, 50)
            plain.take(pkt, 1)
            plain.close()
            self.assertFalse((Path(d) / 'ts-y.ts').exists())

    def test_a_psi_only_prelude_is_captured_but_not_the_start(self):
        null = bytes([0x47, 0x1F, 0xFF, 0x10]) + b'\xff' * 184
        pat = bytes([0x47, 0x40, 0x00, 0x10, 0x00, 0x00, 0xB0, 0x0D, 0x00, 0x01, 0xC1, 0x00, 0x00, 0x00, 0x01, 0xF0,
                     0x00, 0, 0, 0, 0]) + b'\xff' * 167
        pmt = bytes([0x47, 0x50, 0x00, 0x10]) + b'\xff' * 184
        es = bytes([0x47, 0x01, 0x00, 0x10]) + b'\x00' * 184
        with tempfile.TemporaryDirectory() as d:
            sink = tstap.Sink('x', d, False, False, 50, capture=True)
            sink.take(pat + pmt + null * 5, 1000)
            sink.take(es * 7, 3_000_000_000)
            sink.close()
            summary = json.loads((Path(d) / 'x-summary.json').read_text())
            self.assertEqual((summary['first_ns'], summary['datagrams']), (3_000_000_000, 1))
            self.assertEqual(list(REC.iter_unpack((Path(d) / 'ts-x.times').read_bytes())),
                             [(1000, 1316), (3_000_000_000, 1316)])


if __name__ == '__main__':
    unittest.main()
