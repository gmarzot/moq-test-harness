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
from contrib import lanes, profiles, regrade, report, run, spec  # noqa: E402
from test_contrib import FakeProv, make_test  # noqa: E402

HAVE_TOOLS = bool(shutil.which('ffmpeg')) and importlib.util.find_spec('av') is not None
T0 = 10 ** 12
MS = 1_000_000
REC = struct.Struct('<qI')


def ffmpeg_ts(path, codec, bf, noise=False, seconds=3, gop=25, cbr=False):
    src = 'testsrc2=size=160x96:rate=25' + (',noise=alls=8:allf=t' if noise else '')
    cmd = ['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', src, '-t', str(seconds), '-c:v', codec,
           '-bf', str(bf), '-g', str(gop), '-sc_threshold', '1000000000']
    if codec == 'libx264':
        cmd += ['-pix_fmt', 'yuv420p', '-x264-params', 'scenecut=0:open-gop=0' + (':nal-hrd=cbr' if cbr else '')]
    if cbr:
        cmd += ['-b:v', '2M', '-minrate', '2M', '-maxrate', '2M', '-bufsize', '1M']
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


def pes_packets(pid, units):
    """TS packets of one PES per (PTS or None, elementary stream bytes)."""
    out, cc = [], 0
    for pts, es in units:
        stamp = b'' if pts is None else bytes([0x21 | (pts >> 29) & 0x0E, (pts >> 22) & 0xFF, (pts >> 14) & 0xFE | 1,
                                               (pts >> 7) & 0xFF, (pts << 1) & 0xFE | 1])
        data = b'\x00\x00\x01\xe0\x00\x00\x80' + bytes([0x80 if stamp else 0, len(stamp)]) + stamp + es
        for i in range(0, len(data), 184):
            part = data[i:i + 184]
            pad = 184 - len(part)
            af = b'' if not pad else bytes([pad - 1]) + (b'\x00' + b'\xff' * (pad - 2) if pad > 1 else b'')
            out.append(bytes([0x47, (0x40 if i == 0 else 0) | pid >> 8, pid & 0xFF, (0x30 if pad else 0x10) | cc]) + af + part)
            cc = (cc + 1) & 15
    return out


def coded(packets):
    """(PSI packets ahead of the video, video PID, [(PTS, elementary stream)]) of a stream."""
    src = regrade.Source(capture(packets, [0] * len(packets)))
    es = [(p['pts'], regrade.tslib.pes_payload(b''.join(src.cap.payload(src.vid[q]) for q in range(p['p0'], p['p1']))))
          for p in src.pictures]
    return packets[:src.vid[0]], src.video_pid, es


def next_key(pics, k):
    return next(j for j in range(k + 1, len(pics)) if pics[j]['key'])


def grade(packets, offer, out_packets, arrival, budgets, w0=None, clocks=regrade.CLOCKS, held=False):
    src = regrade.Source(capture(packets, offer))
    out = capture(out_packets, arrival)
    return regrade.grade(src, out, offer[0] if w0 is None else w0, offer[-1] + 1, budgets, clocks, held=held)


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
        cls.h264_cbr = ffmpeg_ts(d / 'hc.ts', 'libx264', 0, cbr=True)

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
        self.assertEqual(res['min_budget_ms']['complete'], dict.fromkeys(regrade.CLOCKS))
        self.assertEqual(res['min_budget_ms']['pictures'], dict.fromkeys(regrade.CLOCKS))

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

    def test_a_replay_of_delivered_packets_loses_nothing(self):
        """A receiver that reconnects starts again at its group: stuffing and PSI repeat, with every later copy of
        them still to come."""
        for name in ('h264_cbr', 'mpeg2'):
            pkts = getattr(self, name)
            offer = [T0 + i * MS // 4 for i in range(len(pkts))]
            for at in (len(pkts) // 3, len(pkts) // 2):
                with self.subTest(name=name, at=at):
                    order = [*range(at), *range(at - len(pkts) // 6, at), *range(at, len(pkts))]
                    seen, arrival = 0, []
                    for i in order:
                        seen = max(seen, i)
                        arrival.append(offer[seen] + 30 * MS)
                    res = grade(pkts, offer, [pkts[i] for i in order], arrival, [1000])
                    self.assertEqual(res['acquired']['missing'], 0)
                    self.assertEqual(exact(res, 'pes', 1000), res['pictures']['in_scope'])
                    self.assertEqual(res['acquired']['max_lag_ms'], 30.0)
                    self.assertEqual((res['alignment']['unmatched'], res['alignment']['out_of_order']), (0, 0))

    def test_psi_a_receiver_adds_never_moves_the_position(self):
        pkts = self.mpeg2
        offer = [T0 + i * MS // 4 for i in range(len(pkts))]
        pats = [i for i, p in enumerate(pkts) if p[1:3] == b'\x40\x00']
        k = pats[2] + 1
        out, arrival = list(pkts), [t + 30 * MS for t in offer]
        out.insert(k, pkts[pats[-1]])
        arrival.insert(k, arrival[k])
        res = grade(pkts, offer, out, arrival, [1000])
        self.assertEqual(res['acquired']['missing'], 0)
        self.assertEqual(res['acquired']['max_lag_ms'], 30.0)

    def test_stuffing_and_psi_after_a_loss_keep_their_places(self):
        pkts = self.h264_cbr
        offer = [T0 + i * MS // 4 for i in range(len(pkts))]
        for first, n in ((len(pkts) // 2, 7), (len(pkts) // 3, 70), (len(pkts) // 4, 350)):
            with self.subTest(first=first, n=n):
                src = regrade.Source(capture(pkts, offer))
                keep = [i for i in range(len(pkts)) if not first <= i < first + n]
                arrival, stats = regrade.align(src, capture([pkts[i] for i in keep], [offer[i] + 30 * MS for i in keep]))
                lost = [i for i in src.seq if first <= i < first + n]
                missing = [i for i in src.seq if arrival[i] < 0]
                self.assertEqual(len(missing), len(lost))
                self.assertEqual(stats['unmatched'], 0)
                self.assertEqual({i for i in missing if i not in lost and src.cap.pids[i] != src.video_pid}, set())

    def test_no_match_to_stuffing_that_was_not_sent_yet(self):
        pkts = self.h264_cbr
        offer = [T0 + i * MS for i in range(len(pkts))]
        src = regrade.Source(capture(pkts, offer))
        stuffed = next(i for i in range(len(pkts) // 2, len(pkts)) if pkts.count(pkts[i]) > 1 and pkts[i] != pkts[i - 1])
        out = pkts[:stuffed + 1] + [pkts[stuffed + 1]]
        arrival, _ = regrade.align(src, capture(out, [offer[min(i, stuffed)] for i in range(len(out))]))
        self.assertEqual(arrival[stuffed], offer[stuffed])
        self.assertEqual(arrival[stuffed + 1], offer[stuffed] if pkts.count(pkts[stuffed + 1]) == 1 else -1)

    def test_a_held_output_is_graded_on_its_own_schedule(self):
        pkts = self.mpeg2
        pics = pictures(pkts)
        offer = [T0 + i * 3 * MS for i in range(len(pkts))]
        held = [t + 225 * MS for t in offer]
        res = grade(pkts, offer, pkts, held, [200, 225], held=True)
        n = res['pictures']['in_scope']
        self.assertEqual(res['output'], 'held')
        self.assertEqual(res['playout'], dict(rule='by own live edge + 50 ms', live_edge_ms=225.0, limit_ms=275.0))
        self.assertEqual(res['pictures']['exact'], {'playout': dict(n=n, pct=100.0)})
        self.assertEqual(res['pictures']['on_time'], {'playout': n})
        self.assertIsNone(res['min_budget_ms'])
        old = grade(pkts, offer, pkts, held, [200, 225], clocks=('cadence', 'pes'))
        self.assertEqual(old['output'], 'arrival')
        self.assertEqual(old['pictures']['exact']['pes']['225']['n'], 0)
        self.assertEqual(res['buffer_included'], dict(on_time=old['pictures']['on_time'], exact=old['pictures']['exact'],
                                                      first_good_at=old['pictures']['first_good_at'],
                                                      min_budget_ms=old['min_budget_ms']))
        self.assertEqual(list(res['buffer_included']['exact']), ['cadence', 'pes'])
        # A buffer that drifts later than the slack delivers late pictures.
        k = next_key(pics, next_key(pics, 0))
        for drift, want in ((40, n), (60, k)):
            with self.subTest(drift=drift):
                late = [t + (drift * MS if i >= pics[k]['first'] else 0) for i, t in enumerate(held)]
                got = grade(pkts, offer, pkts, late, [200], held=True)['pictures']['exact']['playout']['n']
                self.assertEqual(got, want)

    def test_the_same_delay_gives_a_held_and_an_arrival_output_the_same_grade(self):
        pkts = self.mpeg2_noise
        pics = pictures(pkts)
        k = next_key(pics, 0) + 5
        src = regrade.Source(capture(pkts, [0] * len(pkts)))
        lost = src.vid[(pics[k]['p0'] + pics[k]['p1']) // 2]
        offer = [T0 + i * 3 * MS for i in range(len(pkts))]
        clean = [t + 225 * MS for t in offer]
        drift = [t + (i >= pics[60]['first']) * 60 * MS for i, t in enumerate(clean)]
        for name, arrival, drop in (('clean', clean, None), ('lost', clean, lost), ('drift', drift, None)):
            with self.subTest(name=name):
                keep = [i for i in range(len(pkts)) if i != drop]
                args = pkts, offer, [pkts[i] for i in keep], [arrival[i] for i in keep], [225, 275]
                held, arrived = grade(*args, held=True), grade(*args)
                self.assertEqual(held['playout']['limit_ms'], 275.0)
                for field in ('exact', 'on_time', 'first_good_at'):
                    self.assertEqual(held['pictures'][field]['playout'], arrived['pictures'][field]['last_ts']['275'])
                n = exact(arrived, 'last_ts', 275)
                self.assertEqual(n, {'clean': 75, 'lost': 75 - (next_key(pics, k) - k), 'drift': 60}[name])
                # From a picture's start the same delivery also pays for the picture's own sending time.
                self.assertLess(exact(arrived, 'pes', 225), exact(arrived, 'last_ts', 225))
        self.assertEqual(grade(pkts, offer, pkts, clean, [225])['min_budget_ms']['complete']['last_ts'], 225.0)
        rec = dict(label='r', primary='raw', clocks=list(regrade.CLOCKS), outputs={'raw': grade(pkts, offer, pkts, clean, [225])})
        header, row = (next(ln for ln in regrade.markdown([rec]).splitlines() if ln.startswith(x)).split(' | ') for x in ('| run', '| r '))
        self.assertEqual(row[header.index('exact (last TS)')], '225: 100.0% (75/75)')
        self.assertEqual(header.index('exact (own schedule)'), header.index('exact (last TS)') + 1)
        self.assertIn('last TS 225: 100.0% (75/75)', regrade.line(rec))

    def test_pictures_without_a_pts_are_graded_and_counted(self):
        psi, pid, es = coded(self.mpeg2_noise)
        stream = psi + pes_packets(pid, [(None if k % 25 and k % 2 else pts, e) for k, (pts, e) in enumerate(es)])
        offer = [T0 + i * MS // 4 for i in range(len(stream))]
        arrival = [t + 30 * MS for t in offer]
        res = grade(stream, offer, stream, arrival, [1000])
        bare = sum(1 for k in range(len(es)) if k % 25 and k % 2)
        self.assertEqual((res['pictures']['in_scope'], res['pictures']['no_pts']), (len(es), bare))
        self.assertEqual(exact(res, 'cadence', 1000), len(es))
        pics = pictures(stream)
        lost = pics[33]['first'] + 2
        self.assertIsNone(pics[33]['pts'])
        res = grade(stream, offer, stream[:lost] + stream[lost + 1:], arrival[:lost] + arrival[lost + 1:], [1000])
        self.assertEqual(exact(res, 'pes', 1000), len(es) - (50 - 33))
        rec = dict(label='r', primary='raw', clocks=['cadence', 'pes'], outputs={'raw': res})
        self.assertIn(f'{bare} pictures without a PTS', regrade.line(rec))
        self.assertIn(f'- r: {bare} pictures without a PTS', regrade.markdown([rec]))

    def test_a_picture_in_several_pes_is_one_picture(self):
        for name in ('mpeg2_noise', 'h264'):
            with self.subTest(name=name):
                psi, pid, es = coded(getattr(self, name))
                units = []
                for k, (pts, e) in enumerate(es):
                    cut = len(e) // 2 if k == 50 else len(e)
                    units += [(pts, e[:cut])] + ([(None, e[cut:])] if k == 50 else [])
                stream = psi + pes_packets(pid, units)
                pics = pictures(stream)
                self.assertEqual((len(pics), len(pics[50]['pes'])), (len(es), 2))
                offer = [T0 + i * MS // 4 for i in range(len(stream))]
                arrival = [t + 30 * MS for t in offer]
                res = grade(stream, offer, stream, arrival, [1000])
                self.assertEqual((exact(res, 'pes', 1000), res['pictures']['no_pts']), (len(es), 0))
                tail = pics[50]['last'] - 1
                res = grade(stream, offer, stream[:tail] + stream[tail + 1:], arrival[:tail] + arrival[tail + 1:], [1000])
                self.assertEqual(exact(res, 'pes', 1000), 50)

    def test_cadence_and_pes_clocks_differ_on_a_late_offer(self):
        pkts = self.mpeg2
        pics = pictures(pkts)
        m = next_key(pics, 0) + 3
        offer = slot_times(pkts, late={m: 40 * MS})
        res = grade(pkts, offer, pkts, [t + 30 * MS for t in offer], [50])
        n = res['pictures']['in_scope']
        self.assertEqual(exact(res, 'pes', 50), n)
        self.assertEqual(exact(res, 'cadence', 50), n - (next_key(pics, m) - m))
        self.assertEqual(res['min_budget_ms']['complete'], {'cadence': 70.0, 'pes': 30.0, 'last_ts': 30.0})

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
            res = rec['outputs']['out']
            self.assertEqual(res['buffer_included']['exact']['cadence']['200']['n'], 75)
            md = (root / 'regrade.md').read_text()
            row = next(ln for ln in md.splitlines() if ln.startswith('| 001-srt-x-D200-r1 | out (held) | 0/'))
            self.assertIn(' | held | held | held | 100.0% (75/75) by 80.0 ms | held | held | 1.15 | ', row)
            self.assertIn('| exact % own schedule | 100.0 (100.0–100.0, n=1) |', md)
            self.assertNotIn('| min ', md.split('## Across repeats')[1])
            self.assertIn('wire ratio | 1.15 (1.15–1.15, n=1) |', md)
            self.assertIn(' out (held): TS missing 0/', regrade.line(rec))
            self.assertIn('exact on its own schedule 100.0% (75/75) by 80.0 ms', regrade.line(rec))
            # A record from before held outputs were graded apart shows no figure against the source's clock.
            old = dict(rec, outputs={'out': dict(acquired=res['acquired'], pictures=dict(
                res['pictures'], exact=res['buffer_included']['exact']), min_budget_ms=res['buffer_included']['min_budget_ms'])})
            self.assertIn('| held | held | held | - | held | held |', regrade.markdown([old]))
            self.assertEqual(list(cell.glob('ts-*.ts')), [])
            self.assertEqual(regrade.main([str(root)]), 1)
            self.assertTrue((root / 'regrade.md').is_file())


    def test_the_end_of_a_file_counts_however_it_was_paced(self):
        pkts = self.mpeg2
        null = bytes([0x47, 0x1F, 0xFF, 0x10]) + b'\xff' * 184
        n, step = len(pkts), 2 * MS
        offer = [T0] + [T0 + i * step + 8 * MS for i in range(1, n + 5)]
        with tempfile.TemporaryDirectory() as d:
            run_dir = Path(d)
            lost = n - 2
            for name, rows in (('in', list(zip(pkts + [null] * 5, offer))),
                               ('raw', [(p, t + 30 * MS) for p, t in zip(pkts[:lost], offer)])):
                (run_dir / f'ts-{name}.ts').write_bytes(b''.join(p for p, _ in rows))
                (run_dir / f'ts-{name}.times').write_bytes(b''.join(REC.pack(t, 188) for _, t in rows))
            meta = dict(label='x', lane='moqt-aiomoqt-msfts', variant={}, profile_id='lan', repeat=0, join_s=0,
                        seconds=n * step / 1e9, rtt_ms=20.0, budgets_ms=[1000], source=dict(tier='clip', kind='file'))
            (run_dir / 'meta.json').write_text(json.dumps(meta))
            res = regrade.regrade_cell(run_dir)['outputs']['raw']
            self.assertEqual(res['pictures']['in_scope'], 75)
            self.assertEqual(exact(res, 'pes', 1000), 74)
            self.assertEqual(res['acquired']['missing'], 2)


class Budgets(unittest.TestCase):
    def test_owd_holds_the_measured_base_delay_on_vms(self):
        meta = dict(rtt_ms=20.0, variant={'D': 200}, path=dict(start=dict(base_rtt_ms=dict(min=60.0))))
        self.assertEqual(regrade.cell_budgets(meta, []), [200, 240])
        self.assertEqual(regrade.cell_budgets(dict(rtt_ms=20.0, budgets_ms=[200, 300]), [50]), [50, 200, 210, 300, 310])

    def test_only_a_file_sources_window_reaches_its_last_datagram(self):
        meta = dict(join_s=1, seconds=2)
        self.assertEqual(report.window_ns(meta, 0, 4 * 10 ** 9), (10 ** 9, 3 * 10 ** 9))
        meta['source'] = dict(kind='file')
        self.assertEqual(report.window_ns(meta, 0, 4 * 10 ** 9), (10 ** 9, 4 * 10 ** 9 + 1))
        self.assertEqual(report.window_ns(meta, 0, 2 * 10 ** 9), (10 ** 9, 3 * 10 ** 9))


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

    def test_the_first_datagrams_time_is_sent_once_on_the_monotonic_clock(self):
        import socket
        import time
        null = bytes([0x47, 0x1F, 0xFF, 0x10]) + b'\xff' * 184
        es = bytes([0x47, 0x01, 0x00, 0x10]) + b'\x00' * 184
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(('127.0.0.1', 0))
        rx.settimeout(0.2)
        dest = f'127.0.0.1:{rx.getsockname()[1]}'
        for real in (False, True):
            with self.subTest(real=real), tempfile.TemporaryDirectory() as d:
                sink = tstap.Sink('in', d, False, False, 50, on_first=tstap.notifier(dest, real))
                now = time.monotonic_ns()
                t = now + (time.time_ns() - time.monotonic_ns() if real else 0)
                sink.take(null * 7, t - 5)
                sink.take(es * 7, t)
                sink.take(es * 7, t + 10)
                self.assertAlmostEqual(int(rx.recv(64)), now, delta=1_000_000)
                with self.assertRaises(socket.timeout):
                    rx.recv(64)
                sink.close()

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
