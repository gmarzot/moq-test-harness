"""Contribution taps, playout and analysis on synthetic transport streams, without Docker."""
import json
from pathlib import Path
import random
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(ROOT / 'remote' / 'contrib'))
import tslib  # noqa: E402
import tstap  # noqa: E402
import playout  # noqa: E402
from contrib import report  # noqa: E402

VPID, APID, PMT = 256, 257, 4096


def packet(pid, payload=b'', pusi=False, cc=0, pcr=None):
    """One 188-byte packet; an adaptation field carries the PCR and stuffs a short payload."""
    room = 184 - len(payload)
    af = b''
    if pcr is not None or room > 0:
        body = b''
        flags = 0
        if pcr is not None:
            base, ext = divmod(pcr, 300)
            body = bytes([(base >> 25) & 0xFF, (base >> 17) & 0xFF, (base >> 9) & 0xFF, (base >> 1) & 0xFF,
                          ((base & 1) << 7) | 0x7E | (ext >> 8), ext & 0xFF])
            flags = 0x10
        n = room - 1
        if n < 0:
            raise ValueError('payload too long for the adaptation field')
        af = bytes([n]) + (bytes([flags]) + body + b'\xff' * max(0, n - 1 - len(body)) if n else b'')
    afc = (2 if af else 0) | (1 if payload else 0)
    hdr = bytes([0x47, (0x40 if pusi else 0) | (pid >> 8), pid & 0xFF, (afc << 4) | (cc & 0xF)])
    pkt = hdr + af + payload
    assert len(pkt) == 188, len(pkt)
    return pkt


def psi(table_id, body):
    length = len(body) + 5 + 4
    sec = bytes([table_id, 0xB0 | (length >> 8), length & 0xFF, 0, 1, 0xC1, 0, 0]) + body + b'\0\0\0\0'
    return b'\x00' + sec


def pat():
    return packet(0, psi(0, bytes([0, 1, 0xE0 | (PMT >> 8), PMT & 0xFF])), pusi=True)


def pmt(vtype):
    streams = bytes([vtype, 0xE0 | (VPID >> 8), VPID & 0xFF, 0xF0, 0, 0x04, 0xE0 | (APID >> 8), APID & 0xFF, 0xF0, 0])
    return packet(PMT, psi(2, bytes([0xE0 | (VPID >> 8), VPID & 0xFF, 0xF0, 0]) + streams), pusi=True)


def pes(pts, es):
    p = bytes([0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, ((pts >> 14) & 0xFE) | 1, (pts >> 7) & 0xFF,
               ((pts << 1) & 0xFE) | 1])
    return b'\x00\x00\x01\xe0\x00\x00\x80\x80\x05' + p + es


def mpeg2_picture(key, n):
    rng = random.Random(n)
    return b'\x00\x00\x01\x00\x00' + bytes([(1 if key else 2) << 3]) + bytes(rng.getrandbits(8) for _ in range(900))


def h264_au(key, n, params=False, aud=False):
    rng = random.Random(n)
    nal = bytes([0x65 if key else 0x41, 0x88]) + bytes(rng.randrange(1, 256) for _ in range(700))
    units = []
    if aud:
        units.append(b'\x09\xf0')
    if params:
        units += [b'\x67\x42\x00\x1f\xaa', b'\x68\xce\x38\x80']
    units.append(nal)
    return b''.join(b'\x00\x00\x00\x01' + u for u in units)


def stream(frames=50, codec='mpeg2v', drop=None, pcr_shift=0):
    """(bytes, [(pcr, pts, key)]): PAT and PMT, then one PES per frame on the video PID, the first packet
    of each carrying a PCR, at 25 frames per second."""
    vtype = 0x02 if codec == 'mpeg2v' else 0x1B
    out, cc, meta = [pat(), pmt(vtype)], 0, []
    for n in range(frames):
        key = n % 25 == 0
        pts = 90000 + n * 3600
        pcr = pts * 300 - 27_000_000 // 10 + pcr_shift
        es = mpeg2_picture(key, n) if codec == 'mpeg2v' else h264_au(key, n, params=key, aud=True)
        data = pes(pts, es)
        first = True
        while data:
            take = 176 if first else 184
            chunk, data = data[:take], data[take:]
            pkt = packet(VPID, chunk, pusi=first, cc=cc, pcr=pcr if first else None)
            if drop is None or len(out) != drop:
                out.append(pkt)
            else:
                out.append(None)
            cc = (cc + 1) & 0xF
            first = False
        meta.append((pcr, pts, key))
        out.append(packet(0x1FFF, b'\xff' * 184))
    return b''.join(p for p in out if p), meta


class Demux(unittest.TestCase):
    def test_pcr_frames_and_keys(self):
        data, meta = stream(50)
        pcrs, frames = [], []
        d = tslib.Demux(on_pcr=lambda pid, pcr, t: pcrs.append((pid, pcr)), on_frame=frames.append, frames=True)
        pos = 0
        rng = random.Random(1)
        while pos < len(data):
            n = rng.randrange(1, 3000)
            d.feed(data[pos:pos + n], pos)
            pos += n
        d.flush()
        self.assertEqual(d.video_pid, VPID)
        self.assertEqual(d.video_codec, 'mpeg2v')
        self.assertEqual(d.pcr_pid, VPID)
        self.assertEqual(pcrs, [(VPID, m[0]) for m in meta])
        self.assertEqual([f['pts'] for f in frames], [m[1] for m in meta])
        self.assertEqual([f['key'] for f in frames], [int(m[2]) for m in meta])
        self.assertEqual(d.cc_errors, {})
        self.assertEqual(d.nulls, 50)

    def test_daily_tap_goes_on_in_a_new_folder_each_utc_day(self):
        data, meta = stream(50)
        midnight = 1_800_057_600 * 10**9                       # a UTC day boundary
        with tempfile.TemporaryDirectory() as d:
            first = Path(d, '20270115T235959Z')
            sink = tstap.Sink('out', str(first), True, False, 50, daily=True)
            for i in range(0, len(data), 1316):
                sink.take(data[i:i + 1316], midnight - 10**9 + (i // 1316) * 30_000_000)
            sink.close()
            second = Path(d, '20270116T000000Z')
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()), [first.name, second.name])
            rows = {p: (p / 'out-pcr.csv').read_text().splitlines()[1:] for p in (first, second)}
            self.assertTrue(rows[first] and rows[second])
            times = [int(r.split(',')[2]) for p in (first, second) for r in rows[p]]
            self.assertEqual(times, sorted(times))
            self.assertTrue(all(int(r.split(',')[2]) < midnight for r in rows[first]))
            self.assertEqual(len(times), len(meta))
            secs = [int(r.split(',')[0]) for p in (first, second) for r in (p / 'out-sec.csv').read_text().splitlines()[1:]]
            self.assertEqual(secs, [midnight // 10**9 - 1] + list(range(midnight // 10**9, secs[-1] + 1)))
            self.assertTrue((first / 'out-summary.json').exists() and (second / 'out-summary.json').exists())

    def test_continuity_error_breaks_the_frame(self):
        data, _ = stream(10, drop=12)
        frames = []
        d = tslib.Demux(on_frame=frames.append, frames=True)
        d.feed(data, 0)
        d.flush()
        self.assertEqual(sum(d.cc_errors.values()), 1)
        self.assertEqual(sum(f['broken'] for f in frames), 1)

    def test_resync(self):
        data, meta = stream(5)
        pcrs = []
        d = tslib.Demux(on_pcr=lambda pid, pcr, t: pcrs.append(pcr))
        d.feed(b'\x00\x13' + data, 0)
        self.assertEqual(pcrs, [m[0] for m in meta])
        self.assertGreater(d.sync_losses, 0)

    def test_h264_hash_survives_remux(self):
        """The frame hash a TS tap computes equals the one an Annex-B tap computes after a receiver
        drops the delimiter and repeats the parameter sets."""
        data, _ = stream(30, codec='h264')
        ts_frames = []
        d = tslib.Demux(on_frame=ts_frames.append, frames=True, hashes=True)
        d.feed(data, 0)
        d.flush()
        es_frames = []
        a = tslib.AnnexB(es_frames.append)
        for n in range(30):
            a.feed(h264_au(n % 25 == 0, n, params=n % 25 == 0), n)
        a.close()
        self.assertEqual([f['hash'] for f in ts_frames], [f['hash'] for f in es_frames])
        self.assertEqual([f['key'] for f in ts_frames], [f['key'] for f in es_frames])
        self.assertEqual(len({f['hash'] for f in ts_frames}), 30)


class Playout(unittest.TestCase):
    def test_media_time_follows_the_pcr(self):
        clock = playout.Clock()
        data, meta = stream(10)
        times = []
        for i in range(0, len(data), 188):
            m, resolved = clock.media_time(data[i:i + 188], 1_000_000_000)
            times += [rm for _, rm in resolved]
            if m is not None:
                times.append(m)
        self.assertEqual(len(times), len(data) // 188)
        self.assertEqual(times, sorted(times))
        self.assertAlmostEqual(times[-1] - times[0], meta[-1][0] - meta[0][0], delta=0.05 * 27_000_000)
        due = clock.due_ns(meta[1][0], 300_000_000)
        self.assertEqual(due - clock.anchor[0], int((meta[1][0] - clock.anchor[1]) * 1000 / 27) + 300_000_000)


    def test_due_time_holds_across_the_pcr_wrap(self):
        clock, hour = playout.Clock(), 3600 * tslib.PCR_HZ
        start = tslib.PCR_WRAP - 2 * hour
        for i in range(20):                              # one PCR an hour of media, across the wrap
            m, _ = clock.media_time(packet(VPID, pcr=(start + i * hour) % tslib.PCR_WRAP), 0)
        self.assertEqual(clock.reanchors, 0)
        self.assertEqual(clock.due_ns(m, 0) - clock.anchor[0], 19 * 3600 * 10**9)

    def test_discontinuity_sends_what_is_queued(self):
        a, _ = stream(50, pcr_shift=3600 * 27_000_000)
        b, _ = stream(50)
        total = (len(a) + len(b)) // 188
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(('127.0.0.1', 0))
        rx.settimeout(0.2)
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
        probe.close()
        got = 0
        with tempfile.TemporaryDirectory() as d:
            proc = subprocess.Popen([sys.executable, str(ROOT / 'remote' / 'contrib' / 'playout.py'),
                                     '--udp', f'127.0.0.1:{port}', '--out', f'100:127.0.0.1:{rx.getsockname()[1]}',
                                     '--settle-s', '0.2', '--log', f'{d}/playout.jsonl'])
            try:
                time.sleep(1.0)
                tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                for data in (a, b):
                    for i in range(0, len(data), 1316):
                        tx.sendto(data[i:i + 1316], ('127.0.0.1', port))
                deadline = time.monotonic() + 8
                while got < total - (playout.CHUNK - 1) and time.monotonic() < deadline:
                    try:
                        got += len(rx.recv(65536)) // 188
                    except socket.timeout:
                        pass
            finally:
                proc.terminate()
                proc.wait(5)
        self.assertGreaterEqual(got, total - (playout.CHUNK - 1))


def write_run(d, delays, lost=(), gap_at=None, lane='srt', taps=('out',), step=None, wall_clock=False,
              budgets=(100, 300)):
    """A run folder with source and output taps fed synthetic datagrams: one PCR per frame at 25 fps,
    output delayed per frame, some frames lost, an optional output gap and a backward clock step."""
    data, meta = stream(len(delays))
    run = Path(d)
    sinks = {'in': tstap.Sink('in', d, True, False, 50)}
    for name in taps:
        sinks[name] = tstap.Sink(name, d, True, False, 50)
    t0 = 1_000_000_000_000
    per = len(data) // len(delays)
    out_events = []
    for i in range(len(delays)):
        chunk = data[i * per:(i + 1) * per] if i < len(delays) - 1 else data[i * per:]
        t_in = t0 + i * 40_000_000
        sinks['in'].take(chunk, t_in)
        if i not in lost:
            t_out = t_in + int(delays[i] * 1e6) + (300_000_000 if gap_at is not None and i >= gap_at else 0)
            out_events.append((t_out, chunk))
    for t_out, chunk in sorted(out_events, key=lambda e: e[0]):
        for name in taps:
            sinks[name].take(chunk, t_out if step is None or t_out < step[0] else t_out + step[1])
    for s in sinks.values():
        s.close()
    if step is not None:
        rewrite = run / 'in-pcr.csv'
        lines = rewrite.read_text().splitlines()
        fixed = [lines[0]] + [f'{p},{c},{int(t) + step[1] if int(t) >= step[0] else t},{n}'
                              for p, c, t, n in (ln.split(',') for ln in lines[1:])]
        rewrite.write_text('\n'.join(fixed) + '\n')
    if step is not None:
        (run / 'clock-dst.csv').write_text(f't_ns,kind,ms\n{step[0]},step,{step[1] / 1e6}\n')
    meta = dict(label='001-x', lane=lane, variant={}, repeat=0, placement='last-mile', profile_id='transcontinental', rtt_ms=80,
                source=dict(tier='mpeg2-20m'), seconds=len(delays) * 0.04 - 0.5, join_s=0.2, break_ms=200,
                budgets_ms=list(budgets), playout_ms=[300, 200], taps=list(taps), topology=dict(links=[]),
                emulator_final={}, wall_clock=wall_clock)
    (run / 'meta.json').write_text(json.dumps(meta))
    return run


class Analysis(unittest.TestCase):
    def test_delay_loss_and_breaks(self):
        delays = [100.0] * 200
        delays[50] = 250.0
        with tempfile.TemporaryDirectory() as d:
            s = report.analyze(write_run(d, delays, lost={80, 81}, gap_at=150))
        o = s['outputs']['out']
        self.assertEqual(o['pcr_missing'], 2)
        self.assertEqual(o['delay_ms']['p50'], 100.0)
        self.assertGreaterEqual(o['delay_ms']['max'], 400.0)
        self.assertEqual(o['breaks']['count'], 1)
        self.assertGreater(o['breaks']['longest_ms'], 300)
        self.assertGreater(o['breaks']['break_free_s'], 4.5)
        self.assertLess(o['breaks']['break_free_s'], 6.2)
        lol = o['late_or_lost_pct']
        self.assertGreater(lol['100'], lol['300'])
        self.assertAlmostEqual(o['ts']['residual_loss_pct'], 100 * 2 / 200, delta=0.6)
        self.assertEqual(o['frames']['missing'], 2)
        self.assertEqual(s['verdict'], 'OK')

    def test_zero_errors_on_lan(self):
        with tempfile.TemporaryDirectory() as d:
            run = write_run(d, [5.0] * 100)
            m = json.loads((run / 'meta.json').read_text())
            m['profile_id'] = 'lan'
            (run / 'meta.json').write_text(json.dumps(m))
            s = report.analyze(run)
        self.assertEqual(s['verdict'], 'PASS')
        self.assertEqual(s['outputs']['out']['ts']['residual_loss_pct'], 0.0)

    def test_run_line_scores_late_or_lost_on_raw_arrivals(self):
        out = dict(delay_ms=dict(p50=400, p99=450, max=500), pcr_lost_pct=0.0, breaks=dict(count=0, longest_ms=0.0),
                   ts=dict(cc_errors=0))
        s = dict(label='001-x', lane='moqt-aiomoqt-msfts', profile='transcontinental', variant={}, verdict='OK',
                 outputs=dict(raw=dict(out, late_or_lost_pct={'320': 2.9}), po300=dict(out, late_or_lost_pct={'320': 0.0})))
        text = report.line(s)
        self.assertIn('po300: delay p50/p99/max 400/450/500 ms', text)
        self.assertIn("late|lost@D (raw) 320: 2.9%", text)
        s['outputs'] = dict(out=dict(out, late_or_lost_pct={'320': 0.1}))
        self.assertIn("out: delay", report.line(s))
        self.assertIn("late|lost@D 320: 0.1%", report.line(s))
        s['outputs'] = dict(raw=dict(out, pcrs=1000, late_or_lost_pct={'320': 2.9}, late_or_lost_n={'320': 29},
                                     anchor_offset_ms=12.5, late_or_lost_abs={'320': dict(pct=4.0, late=40, total=1000)}),
                            po300=dict(out, pcrs=1000, pcr_missing=0))
        s['short_run'] = True
        text = report.line(s)
        self.assertIn('PCR lost 0.0% (0/1000)', text)
        self.assertIn('late|lost@D (raw) 320: 2.9% (29/1000), anchor +12.5 ms over owd, owd+D 320: 4.0% (40/1000)', text)
        self.assertTrue(text.endswith('OK  SHORT'))

    def test_wire_bytes_against_the_source_over_the_scored_seconds(self):
        with tempfile.TemporaryDirectory() as d:
            run = write_run(d, [100.0] * 200, lost={80})
            m = json.loads((run / 'meta.json').read_text())
            m['source_started'] = 5000.0
            (run / 'meta.json').write_text(json.dumps(m))
            src = sum(int(r['bytes']) for r in report.rows(run / 'in-sec.csv') if 1001 <= int(r['t_s']) < 1008)
            per_s = src / 7

            def nft(t):
                cross = 500 * t
                return {'fwd0': dict(packets=0, bytes=int(1.1 * per_s * t) + cross),
                        'cross-fwd0': dict(packets=0, bytes=cross), 'rev0': dict(packets=0, bytes=int(0.01 * per_s * t))}
            (run / 'emu-samples.jsonl').write_text(
                ''.join(json.dumps(dict(t=5000.0 + t, nft=nft(t))) + '\n' for t in range(10)))
            s = report.analyze(run)
            self.assertNotIn('wire', report.analyze(write_run(tempfile.mkdtemp(dir=d), [100.0] * 200)))
        w = s['wire']
        self.assertEqual(w['source_bytes'], src)
        self.assertAlmostEqual(w['fwd_ratio'], 1.1, delta=0.002)
        self.assertAlmostEqual(w['rev_ratio'], 0.01, delta=0.0002)
        lol = s['outputs']['out']['late_or_lost_pct']['300']
        self.assertAlmostEqual(w['goodput_per_wire']['300'], (1 - lol / 100) / 1.1, delta=0.002)
        self.assertIn('wire fwd/rev 1.1/0.01x src', report.line(s))

    def test_nothing_delivered_fails(self):
        with tempfile.TemporaryDirectory() as d:
            s = report.analyze(write_run(d, [5.0] * 50, lost=set(range(50))))
        self.assertEqual(s['verdict'], 'FAIL')

    def test_a_clock_step_marks_the_run(self):
        with tempfile.TemporaryDirectory() as d:
            s = report.analyze(write_run(d, [100.0] * 200, step=(1_000_000_000_000 + 4_000_000_000, -60_000_000),
                                         wall_clock=True))
        self.assertTrue(s['clock_disturbed'])
        self.assertEqual(s['clock']['dst']['largest_step_ms'], -60.0)
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(report.analyze(write_run(d, [100.0] * 50, step=(1_000_000_500_000, -60_000_000)))['clock_disturbed'])

    def test_absolute_deadline_sees_the_backlog_the_live_edge_hides(self):
        with tempfile.TemporaryDirectory() as d:
            s = report.analyze(write_run(d, [500.0] * 200, lane='moqt-aiomoqt-msfts', taps=('raw', 'po300')))
        raw = s['outputs']['raw']
        n = raw['pcrs']
        self.assertEqual(raw['owd_ms'], 40.0)
        self.assertAlmostEqual(raw['anchor_offset_ms'], 460.0, delta=1)
        self.assertEqual(raw['late_or_lost_pct'], {'100': 0.0, '300': 0.0})
        self.assertEqual(raw['late_or_lost_n'], {'100': 0, '300': 0})
        self.assertEqual(raw['late_or_lost_abs']['300'], dict(pct=100.0, late=n, total=n))
        self.assertNotIn('late_or_lost_abs', s['outputs']['po300'])
        self.assertIn('anchor_offset_ms', s['outputs']['po300'])

    def test_lossless_pictures_need_their_whole_gop_on_time(self):
        """Keyframes every 25 pictures; frame 80's datagram is lost; from frame 150 on, 300 ms more delay."""
        with tempfile.TemporaryDirectory() as d:
            s = report.analyze(write_run(d, [100.0] * 200, lost={80}, gap_at=150, lane='moqt-aiomoqt-msfts',
                                         taps=('raw', 'po300'), budgets=[100, 400]))
        raw = s['outputs']['raw']['pictures']
        self.assertEqual(raw['rule'], 'owd+D')
        at400, at100 = raw['400'], raw['100']
        lost_gop = at400['damaged']
        self.assertTrue(19 <= lost_gop <= 22, at400)
        self.assertEqual(at400['damaged_gops'], 1)
        self.assertAlmostEqual(at400['damaged_gop_s'], 1.0)
        self.assertAlmostEqual(at400['longest_damaged_s'], lost_gop * 0.04)
        self.assertEqual(at400['lossless'] + lost_gop, at400['total'])
        # Frame 149 may end in the delayed datagram 150.
        late = at100['damaged'] - lost_gop
        frames = {first: [k for k in range(first, 200) if 0.2 <= k * 0.04 < 0.2 + 7.5] for first in (149, 150)}
        first = next(f for f, ks in frames.items() if len(ks) == late)
        self.assertEqual(at100['longest_damaged_s'], round(late * 0.04, 3))
        self.assertEqual(at100['damaged_gops'], 1 + len({k // 25 for k in frames[first]}))
        po = s['outputs']['po300']['pictures']
        self.assertEqual(po['rule'], 'by own live edge + 50 ms')
        # The 300 ms step puts po300 behind its own live edge: those pictures are late, as at the raw tap.
        self.assertEqual(po['playout']['damaged'], lost_gop + late)
        self.assertGreater(po['limit_ms'], 0)
        self.assertIn('lossless 100: ', report.line(s))

    def test_start_times_count_from_the_source_and_need_a_whole_keyframe(self):
        """Keyframes every 25 pictures, 40 ms apart, each sent as one datagram with a 100 ms delay."""
        def start(lost=(), variant=None, lane='srt', taps=('out',), key=None):
            with tempfile.TemporaryDirectory() as d:
                run = write_run(d, [100.0] * 100, lost=lost, lane=lane, taps=taps)
                meta = json.loads((run / 'meta.json').read_text())
                (run / 'meta.json').write_text(json.dumps(dict(meta, variant=variant or {})))
                s = report.analyze(run)
            return s['outputs'][key or taps[0]].get('start'), report.line(s)
        st, text = start()
        self.assertEqual((st['ttfb_ms'], st['skipped_pictures']), (100.0, 0))
        # A picture can end in the next datagram.
        self.assertIn(st['ttff_ms'], (100.0, 140.0))
        self.assertEqual(st['output'], 'held')
        self.assertIn(f"first byte/picture out (after the receive buffer) 100.0/{st['ttff_ms']} ms", text)
        self.assertNotIn('on arrival', text)
        self.assertNotIn('skipped', text)
        # The end of the first keyframe is lost: bytes come on time, a whole picture only with the next keyframe.
        late, text = start(lost={1})
        self.assertEqual((late['ttfb_ms'], late['skipped_pictures']), (100.0, 25))
        self.assertIn(late['ttff_ms'], (1100.0, 1140.0))
        self.assertIn('after 25 skipped', text)
        none, _ = start(lost=set(range(100)))
        self.assertEqual(none, dict(output='held', ttfb_ms=None, ttff_ms=None, skipped_pictures=None))
        # Through a relay the receiver joins after the source has started.
        moqt = dict(lane='moqt-aiomoqt-msfts', taps=('raw', 'po300'))
        raw, text = start(variant={'relay': 'none'}, **moqt)
        self.assertEqual(raw, dict(st, output='arrival'))
        self.assertEqual(start(variant={'relay': 'none'}, key='po300', **moqt)[0], st)
        times = f"100.0/{st['ttff_ms']} ms"
        self.assertIn(f'first byte/picture raw (on arrival) {times}, po300 (after the receive buffer) {times}', text)
        self.assertIsNone(start(variant={'relay': 'aiomoqt'}, **moqt)[0])
        self.assertIsNone(start(**moqt)[0])

    def test_short_run_is_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            run = write_run(d, [100.0] * 200)
            self.assertFalse(report.analyze(run)['short_run'])
            m = json.loads((run / 'meta.json').read_text())
            m['seconds'] = 20
            (run / 'meta.json').write_text(json.dumps(m))
            s = report.analyze(run)
        self.assertTrue(s['short_run'])
        self.assertEqual(s['units']['expected'], 500)
        self.assertLess(s['units']['observed'], 200)
        self.assertIn('SHORT', report.line(s))

    def test_a_run_whose_link_events_did_not_all_happen_fails(self):
        """8 s run joined at 1 s: the capacity falls at 3 s and is back at 5 s; the event at 20 s is after the end."""
        down, up = (dict(action='rate', name='dip', factor=f, at_s=t, rc=0) for t, f in ((3, 0.4), (5, 1.0)))
        planned = [dict(t_s=t, action='rate', name=n, factor=f)
                   for t, n, f in ((3, 'dip', 0.4), (5, 'dip', 1.0), (20, 'late', 0.4))]

        def score(events, plan=planned):
            with tempfile.TemporaryDirectory() as d:
                run = write_run(d, [100.0] * 250)
                m = dict(json.loads((run / 'meta.json').read_text()), join_s=1, seconds=8)
                (run / 'meta.json').write_text(json.dumps(m if plan is None else dict(m, events_planned=plan)))
                (run / 'faults.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events))
                return report.analyze(run)
        for events, plan in (([down, up], planned), ([], []), ([], None)):
            s = score(events, plan)
            self.assertEqual((s['verdict'], s.get('missed_events')), ('OK', None))
            self.assertNotIn('EVENTS', report.line(s))
        for events in ([down], [down, dict(up, rc=2)]):
            s = score(events)
            self.assertEqual(s['missed_events'], [dict(t_s=5, action='rate', name='dip')])
            self.assertEqual(s['verdict'], 'FAIL')
            self.assertTrue(report.line(s).endswith('FAIL  EVENTS'))
        # The change fails and its undo runs: the undo does not stand in for it.
        s = score([dict(down, rc=2), up])
        self.assertEqual(s['missed_events'], [dict(t_s=3, action='rate', name='dip')])
        late_undo = [dict(t_s=3, action='rate', name='dip', factor=0.4), dict(t_s=10, action='rate', name='dip', factor=1.0)]
        self.assertEqual(score([dict(down, rc=2), dict(up, at_s=10)], late_undo)['verdict'], 'FAIL')

    def test_offline_playout_breaks(self):
        units = [(i * 20_000_000, i * 20_000_000 + 100_000_000) for i in range(100)]
        units[50] = (units[50][0], units[50][1] + 400_000_000)
        anchor = units[0]
        self.assertEqual(report.playout_breaks(units, anchor, 300, 200)['count'], 0)
        self.assertEqual(report.playout_breaks(units, anchor, 100, 200)['count'], 1)
        a = report.live_anchor(units)
        self.assertEqual(a[1] - a[0], 100_000_000)


if __name__ == '__main__':
    unittest.main()
