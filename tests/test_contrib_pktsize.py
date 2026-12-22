"""Datagram sizes from synthetic src captures: the size in use, its changes, and the run line."""
import gzip
from pathlib import Path
import struct
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
from contrib import capture, pktsize, report  # noqa: E402

NS, MS = 1_000_000_000, 1_000_000
T0 = 1_000 * NS
SRC, DST = '10.79.1.10', '10.79.2.10'
META = {'lane': 'moqt-aiomoqt-msfts', 'topology': {'links': [{'k': 0, 'src_ip': SRC, 'dst_ip': DST}]}}


def frame(src, dst, ulen):
    ip = struct.pack('>BBHHHBBH4s4s', 0x45, 0, 20 + ulen, 0, 0, 64, 17, 0, capture.ip4(src), capture.ip4(dst))
    return b'\0' * 12 + b'\x08\x00' + ip + struct.pack('>HHHH', 4433, 4433, ulen, 0) + b'\x40' * 54


def write(path, dgrams, snap=96):
    """dgrams: (t_ns, src, dst, UDP payload bytes)."""
    out = [struct.pack('<IHHiIII', 0xa1b2c3d4, 2, 4, 0, 0, snap, 1)]
    for t, s, d, b in sorted(dgrams):
        f = frame(s, d, b + 8)
        cap = f[:snap]
        out.append(struct.pack('<IIII', t // NS, (t % NS) // 1000, len(cap), len(f)) + cap)
    with gzip.open(path, 'wb') as fh:
        fh.write(b''.join(out))


def flow(seconds, size_at, per_s=200, probes=()):
    """per_s datagrams a second at size_at(second), every fifth a short one, plus single probes and the peer's ACKs."""
    out = []
    for s in range(seconds):
        for i in range(per_s):
            t = T0 + s * NS + i * (NS // per_s)
            out.append((t, SRC, DST, 300 if i % 5 == 4 else size_at(s)))
            if i % 10 == 0:
                out.append((t + MS, DST, SRC, 45))
    out += [(T0 + int(at * NS) + 7, SRC, DST, b) for at, b in probes]
    return out


class PacketSizes(unittest.TestCase):
    def run_dir(self, dgrams):
        d = Path(tempfile.mkdtemp())
        write(d / 'src0.pcap.gz', dgrams)
        return d

    def test_discovery_climbs_once(self):
        run = self.run_dir(flow(10, lambda s: 1252 if s < 3 else 1440, probes=[(1.5, 1500), (2.5, 1440)]))
        v = pktsize.packet_sizes(run, META)['0']
        self.assertEqual((v['first_b'], v['largest_b'], v['last_b'], v['largest_from_s']), (1252, 1440, 1440, 3))
        self.assertEqual(v['changes'], [[3, 1252, 1440]])
        self.assertEqual((v['datagrams'], v['per_s']), (2002, 200))
        self.assertAlmostEqual(v['at_largest_pct'], 56.0, delta=0.1)
        self.assertFalse(pktsize.small(META, {'0': v}))

    def test_single_probes_do_not_count(self):
        # Discovery stepping down after each lost probe: one datagram each of several sizes, three in one second.
        probes = [(1.2, 1440), (1.4, 1400), (1.6, 1326), (3.4, 1289), (4.1, 1440), (4.5, 1440)]
        run = self.run_dir(flow(6, lambda s: 1252, probes=probes))
        v = pktsize.packet_sizes(run, META)['0']
        self.assertEqual((v['largest_b'], v['changes']), (1252, []))
        self.assertTrue(pktsize.small(META, {'0': v}))

    def test_a_drop_and_a_one_second_flap(self):
        sizes = {0: 1252, 1: 1440, 2: 1440, 3: 1300, 4: 1440, 5: 1440, 6: 1200, 7: 1200, 8: 1200}
        run = self.run_dir(flow(9, sizes.get))
        v = pktsize.packet_sizes(run, META)['0']
        self.assertEqual(v['changes'], [[1, 1252, 1440], [6, 1440, 1200]])
        self.assertEqual(v['last_b'], 1200)

    def test_handshake_and_outage_seconds_have_no_size(self):
        dgrams = flow(6, lambda s: 1440)
        dgrams = [d for d in dgrams if not (T0 + 3 * NS <= d[0] < T0 + 4 * NS)]
        dgrams += [(T0 - NS + i * MS, SRC, DST, 314) for i in range(5)]
        v = pktsize.packet_sizes(self.run_dir(dgrams), META)['0']
        self.assertEqual((v['first_b'], v['largest_from_s'], v['changes']), (1440, 1, []))

    def test_srt_and_rist_are_never_small(self):
        run = self.run_dir(flow(4, lambda s: 1200))
        for lane in ('srt', 'rist'):
            meta = dict(META, lane=lane)
            v = pktsize.packet_sizes(run, meta)
            self.assertEqual(v['0']['largest_b'], 1200)
            self.assertFalse(pktsize.small(meta, v))
        self.assertTrue(pktsize.small(META, v))

    def test_a_move_in_the_last_second_is_not_a_change(self):
        v = pktsize.packet_sizes(self.run_dir(flow(10, lambda s: 1440 if s == 9 else 1252)), META)['0']
        self.assertEqual(v['changes'], [])

    def test_only_datagrams_to_the_link_dst_count(self):
        dgrams = flow(4, lambda s: 1252) + [(T0 + i * 10 * MS, SRC, '10.79.9.9', 1472) for i in range(300)]
        v = pktsize.packet_sizes(self.run_dir(dgrams), META)['0']
        self.assertEqual((v['largest_b'], v['datagrams']), (1252, 800))

    def test_a_truncated_capture_is_skipped(self):
        run = self.run_dir(flow(4, lambda s: 1440))
        whole = (run / 'src0.pcap.gz').read_bytes()
        (run / 'src0.pcap.gz').write_bytes(whole[:len(whole) // 2])
        self.assertIsNone(pktsize.packet_sizes(run, META))

    def test_no_capture_and_an_idle_link(self):
        self.assertIsNone(pktsize.packet_sizes(Path(tempfile.mkdtemp()), META))
        self.assertEqual(pktsize.text(None), '')
        v = pktsize.packet_sizes(self.run_dir([(T0, SRC, DST, 300), (T0 + MS, SRC, DST, 1440)]), META)['0']
        self.assertEqual((v['largest_b'], v['first_b']), (None, None))
        self.assertIn('mean/largest 870/- B', pktsize.text({'0': v}))

    def test_run_line(self):
        run = self.run_dir(flow(5, lambda s: 1252))
        sizes = pktsize.packet_sizes(run, META)
        s = {'label': 'x', 'lane': 'moqt-aiomoqt-msfts', 'profile': 'lan', 'variant': {}, 'verdict': 'OK',
             'frames': {}, 'packets': sizes, 'packets_small': pktsize.small(META, sizes)}
        text = report.line(s)
        self.assertIn('datagrams 200/s, mean/largest 1062/1252 B', text)
        self.assertTrue(text.endswith('SMALLPKT'))


if __name__ == '__main__':
    unittest.main()
