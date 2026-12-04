"""moqbench monitor: spec checks, generated scripts and units, and the per-second rollup."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(ROOT / 'remote' / 'monitor'))

from monitor import deploy, spec  # noqa: E402
import rollup  # noqa: E402

SPEC = '''
name = "t"
[receiver]
ssh = "u@192.0.2.10"
dir = "mon"
python = "venv/bin/python"
srt = "/opt/srt/bin/srt-live-transmit"
[sender]
ssh = "src"
dir = "/srv/p2p"
python = "/srv/venv/bin/python"
srt = "/srv/srt/bin/srt-live-transmit"
cpus = "6-7"
source = "docker rm -f s 2>/dev/null; exec docker run --rm --name s img -O ip 127.0.0.1:{port}"
source_stop = "docker rm -f s"
[[lane]]
name = "relay-a"
kind = "relay"
url = "moqt://relay.example:4433"
namespace = "a/b/c"
[[lane]]
name = "moqt"
kind = "moqt"
port = 4440
buffers = [500, 240]
[[lane]]
name = "moqt-repair"
kind = "moqt"
port = 4441
buffers = [500]
repair_ms = 250
[[lane]]
name = "srt-500"
kind = "srt"
port = 4442
latency_ms = 500
rtt_ms = 60
'''


def load(text=SPEC):
    with tempfile.NamedTemporaryFile('w', suffix='.toml', delete=False) as f:
        f.write(text)
    try:
        return spec.load(f.name)
    finally:
        os.unlink(f.name)


class SpecTest(unittest.TestCase):
    def test_lanes(self):
        mon = load()
        self.assertEqual([x.name for x in mon.lanes], ['relay-a', 'moqt', 'moqt-repair', 'srt-500'])
        self.assertEqual(mon.lanes[0].buffers, list(spec.RELAY_BUFFERS))
        self.assertEqual(mon.lanes[3].buffers, [500])
        self.assertEqual(mon.receiver.address, '192.0.2.10')

    def test_rejected(self):
        bad = {
            'p2p lanes without a sender': SPEC.split('[sender]')[0] + SPEC.split('cpus = "6-7"\n')[1].split('\n', 1)[1],
            'repeated port': SPEC.replace('port = 4441', 'port = 4440'),
            'unknown kind': SPEC.replace('kind = "srt"', 'kind = "rist"'),
            'srt without latency': SPEC.replace('latency_ms = 500\n', ''),
            'moqt without buffers': SPEC.replace('buffers = [500]\n', ''),
            'bad name': SPEC.replace('name = "moqt"\n', 'name = "MoQT"\n'),
            'unknown key': SPEC.replace('rtt_ms = 60', 'rtt_ms = 60\nlatency = 1'),
        }
        for why, text in bad.items():
            with self.subTest(why), self.assertRaises(spec.SpecError):
                load(text)


class ScriptTest(unittest.TestCase):
    def setUp(self):
        self.mon = load()

    def test_relay_lane(self):
        s = deploy.rx_lane_script(self.mon, 0, self.mon.lanes[0], '/home/u')
        self.assertIn('sub_media moqt://relay.example:4433 -N a/b/c --draft 18 --analyze -i 1 --report - -t 0', s)
        self.assertIn('/home/u/venv/bin/python /home/u/mon/bin/stamp.py data --watchdog 30 -- '
                      '/home/u/venv/bin/python -m aiomoqt.tools.sub_media', s)
        self.assertIn('[ $((SECONDS - s)) -ge 30 ] && sleep 1 || sleep 10; done', s)

    def test_ha_relay_lane(self):
        mon = load(SPEC + '[[lane]]\nname = "ha"\nkind = "relay"\nurl = ["moqt://a:4433", "moqt://b:4433"]\n'
                          'ha = "failover"\nnamespace = "a/b/c"\n')
        s = deploy.rx_lane_script(mon, 0, mon.lanes[-1], '/home/u')
        self.assertIn('sub_media moqt://a:4433 moqt://b:4433 -N a/b/c --draft 18 --ha failover --analyze', s)
        for bad in ('url = ["moqt://a:4433", "moqt://b:4433"]', 'url = "moqt://a:4433"\nha = "merge"',
                    'url = ["moqt://a:4433", "moqt://b:4433"]\nha = "both"'):
            with self.assertRaises(spec.SpecError):
                load(SPEC + f'[[lane]]\nname = "ha"\nkind = "relay"\n{bad}\nnamespace = "a/b/c"\n')

    def test_moqt_lane_ports_match(self):
        s = deploy.rx_lane_script(self.mon, 1, self.mon.lanes[1], '/home/u')
        p0, outs = deploy.tap_ports(1, self.mon.lanes[1])
        self.assertIn(f'--ts-out udp://127.0.0.1:{p0}', s)
        self.assertIn(f'playout.py --udp 127.0.0.1:{p0} --out 500:127.0.0.1:{outs[500]} --out 240:127.0.0.1:{outs[240]}', s)
        self.assertIn(f'--udp b500=127.0.0.1:{outs[500]} --udp b240=127.0.0.1:{outs[240]} --clock real', s)
        self.assertIn('-Q -p 4440 --cert tls/cert.pem --key tls/key.pem -N moqmon/t/moqt', s)
        self.assertNotIn('--repair', s)
        self.assertIn('--repair 250', deploy.rx_lane_script(self.mon, 2, self.mon.lanes[2], '/home/u'))

    def test_srt_lane(self):
        s = deploy.rx_lane_script(self.mon, 3, self.mon.lanes[3], '/home/u')
        self.assertIn('srt://:4442?mode=listener&latency=500', s)
        self.assertIn('/opt/srt/bin/srt-live-transmit', s)
        p0, _ = deploy.tap_ports(3, self.mon.lanes[3])
        self.assertIn(f'udp://127.0.0.1:{p0}', s)
        self.assertIn(f'--udp out=127.0.0.1:{p0}', s)

    def test_sender(self):
        tx = deploy.tx_scripts(self.mon, '/home/s')
        self.assertEqual(set(tx), {'source', 'fan', 'moqt', 'moqt-repair', 'srt-500'})
        self.assertIn('ip 127.0.0.1:5000', tx['source'])
        self.assertIn('udpfan.py 127.0.0.1:5000 127.0.0.1:5001 127.0.0.1:5002 127.0.0.1:5003', tx['fan'])
        self.assertIn('pub_media moqt://192.0.2.10:4440 -k --pub-ns --draft 18 -N moqmon/t/moqt '
                      '--ts udp://@127.0.0.1:5001 --msfts --msfts-packets 348', tx['moqt'])
        self.assertNotIn('--fetch-history', tx['moqt'])
        self.assertIn('--fetch-history', tx['moqt-repair'])
        self.assertIn('"udp://127.0.0.1:5003" "srt://192.0.2.10:4442?mode=caller&latency=500', tx['srt-500'])

    def test_units(self):
        files, units = deploy.sender_files(self.mon, '/srv', 'gm')
        self.assertTrue(all('CPUAffinity=6-7' in u for u in units.values()))
        self.assertIn("ExecStop=-/bin/bash -c 'docker rm -f s'\nExecStopPost=-/bin/bash -c 'docker rm -f s'\n"
                      "SuccessExitStatus=137 143", units['moqmon-t-tx-source.service'])
        self.assertNotIn('ExecStopPost', units['moqmon-t-tx-fan.service'])
        files, units = deploy.receiver_files(self.mon, '/home/u', 'u')
        self.assertIn('moqmon-t-rx-relay-a.service', units)
        self.assertIn('moqmon-t-rx-rollup.service', units)
        self.assertTrue(all(u.startswith('# moqmon-hash ') for u in units.values()))
        self.assertEqual(json.loads(files['monitor.json'])['lanes'][3], dict(name='srt-500', kind='srt', buffers=[500]))

    def test_hash_follows_what_a_unit_runs(self):
        a = deploy.unit('d', 'u', '/w', '/w/run.sh', deps='x')
        self.assertEqual(a, deploy.unit('d', 'u', '/w', '/w/run.sh', deps='x'))
        self.assertNotEqual(a.split('\n')[0], deploy.unit('d', 'u', '/w', '/w/run.sh', deps='y').split('\n')[0])


T0 = 1_800_000_000  # a whole minute


STAMP = ROOT / 'remote' / 'monitor' / 'stamp.py'
CHILD = ("import json, sys, time\n"
         "for i in range({n}):\n"
         "    print(json.dumps(dict(type='interval', ts_packets={packets}, buffers={{'500': dict(late={late})}})))\n"
         "    sys.stdout.flush()\n"
         "    time.sleep(0.1)\n")


class StampTest(unittest.TestCase):
    def stamp(self, packets, late, n, watchdog):
        with tempfile.TemporaryDirectory() as d:
            child = CHILD.format(n=n, packets=packets, late=late)
            t0 = time.monotonic()
            subprocess.run([sys.executable, str(STAMP), d, '--watchdog', str(watchdog), '--',
                            sys.executable, '-c', child], check=True, timeout=20)
            rows = [json.loads(x) for f in sorted(Path(d).glob('*.jsonl')) for x in f.read_text().splitlines()]
            return rows, time.monotonic() - t0

    def test_clean_exit(self):
        rows, _ = self.stamp(100, 0, 5, 1)
        self.assertEqual([r['type'] for r in rows], ['interval'] * 5 + ['exit'])
        self.assertEqual(rows[-1], dict(type='exit', rc=0, wall=rows[-1]['wall']))

    def test_no_media(self):
        rows, took = self.stamp(0, 0, 1000, 1)
        self.assertEqual(rows[-1]['watchdog'], 'no media')
        self.assertNotEqual(rows[-1]['rc'], 0)
        self.assertLess(took, 5)

    def test_late_at_every_buffer(self):
        rows, took = self.stamp(100, 100, 1000, 1)
        self.assertEqual(rows[-1]['watchdog'], 'late')
        self.assertLess(took, 5)

    def test_partly_late_is_healthy(self):
        rows, _ = self.stamp(100, 99, 20, 1)
        self.assertNotIn('watchdog', rows[-1])


def interval(wall, packets=13300, cc=0, lost=0, late=None):
    late = late or {}
    return dict(type='interval', wall=wall, ts_packets=packets, cc_errors_total=cc,
                objects=dict(lost=lost, groups_missing=0), delay_ms=dict(p99=5.0, p100=9.0),
                e2e_ms=dict(p50=40.0), buffers={str(d): dict(late=late.get(d, 0), breaks=0)
                                                for d in spec.RELAY_BUFFERS})


class RollupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        lanes = [dict(name='relay-a', kind='relay', buffers=list(spec.RELAY_BUFFERS)),
                 dict(name='moqt', kind='moqt', buffers=[500]),
                 dict(name='srt-500', kind='srt', buffers=[500])]
        (self.root / 'monitor.json').write_text(json.dumps(dict(name='t', lanes=lanes)))

    def tearDown(self):
        self.tmp.cleanup()

    def rows(self, lane, rows):
        d = self.root / 'lanes' / lane / 'data'
        d.mkdir(parents=True, exist_ok=True)
        with open(d / '2027-01-15.jsonl', 'a') as f:
            for r in rows:
                f.write(json.dumps(r) + '\n')

    def tap(self, lane, name, secs, gaps=(), playout=None):
        d = self.root / 'lanes' / lane / 'tap' / 'run1'
        d.mkdir(parents=True, exist_ok=True)
        (d / f'{name}-sec.csv').write_text('t_s,datagrams,bytes,packets,nulls,cc_errors\n' + ''.join(
            f'{s},1900,2500400,13300,0,{cc}\n' for s, cc in secs))
        (d / f'{name}-gaps.csv').write_text('t_before_ns,t_after_ns\n' + ''.join(f'{a},{b}\n' for a, b in gaps))
        if playout is not None:
            (d / 'playout.jsonl').write_text(''.join(json.dumps(dict(t=t, outs={'500': dict(late=n)})) + '\n'
                                                     for t, n in playout))

    def run_rollup(self, now):
        r = rollup.Rollup(str(self.root))
        r.step(now)
        out = self.root / 'www' / 'data'
        return {n: json.loads((out / f'{n}.json').read_text()) for n in ('status', 'seconds', 'minutes', 'events')}

    def view(self, out, name, window='all'):
        return next(v for v in out['status']['views'] if v['view'] == name)['windows'][window]

    def test_relay_seconds(self):
        rows = [interval(T0 + i + 1.002) for i in range(100)]
        rows[10] = interval(T0 + 11.002, cc=2)
        rows[20] = interval(T0 + 21.002, late={100: 3})
        del rows[50:60]                                  # ten seconds with no report: down
        rows.insert(30, dict(type='exit', rc=1, wall=T0 + 31.5))
        self.rows('relay-a', rows)
        out = self.run_rollup(T0 + 100 + rollup.EDGE_S + 1)
        w500, w100 = self.view(out, 'relay-a@500'), self.view(out, 'relay-a@100')
        self.assertEqual(w500['observed'], 100)
        self.assertEqual(w500['causes']['continuity'], 1)
        self.assertEqual(w500['causes']['down'], 10)
        self.assertEqual(w500['errored'], 11)
        self.assertEqual(w100['errored'], 12)            # late at 100 ms only
        self.assertEqual(w500['nines'], 0.96)
        s = out['seconds']['views']['relay-a@500']
        s = s[len(s) - (out['seconds']['edge'] - T0):]   # from T0
        self.assertEqual(s[10], 'C')
        self.assertEqual(s[50:60], 'D' * 10)
        ev = [e for e in out['events'] if e['view'] == 'relay-a@500']
        self.assertEqual(sorted((e['start'] - T0, e['seconds']) for e in ev), [(10, 1), (50, 10)])
        lane = out['minutes']['lanes']['relay-a']
        self.assertEqual(lane['exits'][0], 1)
        self.assertAlmostEqual(lane['mbps'][0], 13300 * 188 * 8 / 1e6, places=2)

    def test_tap_seconds_and_sources(self):
        secs = [(T0 + i, 0) for i in range(60) if i not in (20, 21)]
        secs[5] = (T0 + 5, 7)
        self.tap('srt-500', 'out', secs, gaps=[((T0 + 40) * 10**9 + 1, (T0 + 40) * 10**9 + 300_000_000)])
        self.tap('moqt', 'b500', [(T0 + i, 0) for i in range(60)], playout=[(T0 + 30.9, 0), (T0 + 31.9, 2)])
        (self.root / 'events.tsv').write_text(f'{T0 + 20}\t{T0 + 22}\tsrt-500\trenewal\n')
        out = self.run_rollup(T0 + 59 + rollup.EDGE_S + 1)
        srt = self.view(out, 'srt-500@500')
        self.assertEqual(srt['causes']['continuity'], 1)
        self.assertEqual(srt['causes']['gap'], 1)
        self.assertEqual(srt['source'], 2)               # the missing seconds fell in the source event
        self.assertEqual(srt['errored'], 2)
        self.assertEqual(srt['observed'], 58)
        moqt = self.view(out, 'moqt@500')
        self.assertEqual((moqt['errored'], moqt['causes']['late']), (1, 1))
        self.assertTrue(any(e['source'] for e in out['events'] if e['view'] == 'srt-500@500'))
        strip = out['seconds']['views']['srt-500@500']
        strip = strip[len(strip) - (out['seconds']['edge'] - T0):]
        self.assertEqual((strip[5], strip[20:22], strip[40]), ('C', 'SS', 'G'))
        es = out['minutes']['views']['srt-500@500']['es']
        self.assertEqual(es[0], 2)                      # the source seconds are not errored

    def test_open_pause_runs_to_now(self):
        self.tap('srt-500', 'out', [(T0 + i, 0) for i in range(30)])
        (self.root / 'events.tsv').write_text(f'{T0 + 30}\t-\tsrt-500\tpaused\n')
        out = self.run_rollup(T0 + 120)
        w = self.view(out, 'srt-500@500')
        self.assertEqual((w['observed'], w['errored']), (30, 0))
        self.assertGreater(w['source'], 60)

    def test_overlapping_events_count_once(self):
        self.tap('srt-500', 'out', [(T0 + i, 0) for i in range(60) if i not in (12, 13)])
        (self.root / 'events.tsv').write_text(f'{T0 + 10}\t{T0 + 30}\tsrt-500\tpaused\n'
                                              f'{T0 + 12}\t{T0 + 14}\tsrt-500\trestart\n'
                                              f'{T0 + 25}\t{T0 + 35}\t*\tbooking\n')
        w = self.view(self.run_rollup(T0 + 59 + rollup.EDGE_S + 1), 'srt-500@500')
        self.assertEqual((w['observed'], w['errored'], w['source']), (35, 0, 25))
        self.assertEqual(rollup.union([(5, 9), (0, 3), (2, 4), (9, 10)]), [(0, 4), (5, 10)])

    def test_covered(self):
        self.assertTrue(rollup.covered(5, 10, [(0, 6), (6, 12)]))
        self.assertFalse(rollup.covered(5, 10, [(0, 6), (7, 12)]))
        self.assertFalse(rollup.covered(5, 10, []))

    def test_clean_run_bounds_nines(self):
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(3000)])
        w = self.view(self.run_rollup(T0 + 3000 + rollup.EDGE_S + 1), 'relay-a@500')
        self.assertEqual((w['errored'], w['availability'], w['nines']), (0, 1.0, None))
        self.assertEqual(w['nines95'], 3.0)

    def test_incremental_and_stall(self):
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(30)])
        r = rollup.Rollup(str(self.root))
        r.step(T0 + 30 + rollup.EDGE_S + 1)
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(30, 40)])
        r.step(T0 + 40 + rollup.EDGE_S + 1)
        self.assertEqual(r.views['relay-a@500'].last, T0 + 39)
        r.step(T0 + 40 + rollup.EDGE_S + rollup.STALL_S + 20)   # silent since: down to the edge
        out = json.loads((self.root / 'www' / 'data' / 'status.json').read_text())
        w = next(v for v in out['views'] if v['view'] == 'relay-a@500')['windows']['all']
        self.assertGreater(w['causes']['down'], rollup.STALL_S)
        self.assertEqual(w['errored'], w['causes']['down'])


if __name__ == '__main__':
    unittest.main()
