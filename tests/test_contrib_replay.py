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
from contrib import emu, lanes, profiles, sources, spec, topology  # noqa: E402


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
    def test_nft_script_arms_one_shot_drops_after_the_outage_rule(self):
        script = emu.nft_script(topology.Paths('10.79.0.0/16'), drops=2)
        self.assertIn('set arm1 { type ifname; }', script)
        self.assertIn('counter drop1 { }', script)
        rule = 'iifname @arm0 limit rate 1/day burst 1 packets counter name "drop0" drop comment "drop0"'
        self.assertIn(rule, script)
        self.assertLess(script.index('comment "outage"'), script.index(rule))
        self.assertNotIn('arm0', emu.nft_script(topology.Paths('10.79.0.0/16')))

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
        self.assertEqual((plan['anchor'], plan['table']), (1000.0, 'mbc'))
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
points = [float(x) for x in sys.argv[2].split(',')]
prof = profiles.parse(dict(id='t', rtt_ms=2, event=[dict(kind='drop', at_ms=points, direction='fwd')]), 't')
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
pps, span = 2000, points[-1] / 1000 + 0.3
tx = subprocess.run(['ip', 'netns', 'exec', 'src', sys.executable, '-c', f"""
import socket, time
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
n = 0
while time.monotonic() < {anchor}:
    pass
while {anchor} + n / {pps} <= {anchor} + {span}:
    while time.monotonic() < {anchor} + n / {pps}:
        pass
    s.sendto(n.to_bytes(4, 'big') + bytes(1312), ('10.79.2.10', 7000))
    n += 1
print(n)"""], capture_output=True, text=True)
recs = e.finish_anchored(wait_s=3)
got = set(map(int, rx.communicate()[0].split()))
sent = int(tx.stdout)
print(json.dumps(dict(sent=sent, pps=pps, missing=sorted(set(range(sent)) - got), recs=recs)))
'''


def netns_ok():
    if not (shutil.which('unshare') and shutil.which('nft') and shutil.which('ip')):
        return False
    return subprocess.run(['unshare', '-rnm', 'nft', 'list', 'ruleset'], capture_output=True).returncode == 0


@unittest.skipUnless(sys.platform == 'linux' and netns_ok(), 'needs unshare, ip and nft in a user namespace')
class NetnsDrop(unittest.TestCase):
    def test_exactly_one_datagram_per_point_with_traffic_flowing(self):
        points = [300, 340, 400.5, 520, 700, 760]
        r = subprocess.run(['unshare', '-rnm', sys.executable, '-c', NETNS_CHILD, str(ROOT / 'lib'),
                            ','.join(map(str, points))], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        out = json.loads(r.stdout.strip().splitlines()[-1])
        if 'skip' in out:
            self.skipTest(out['skip'])
        drops = [x for x in out['recs'] if x['action'] == 'drop']
        self.assertEqual(len(out['missing']), len(points), out['missing'])
        self.assertEqual([d['dropped_packets'] for d in drops], [1] * len(points))
        self.assertEqual(out['recs'][-1], dict(action='anchor_end', errors=[]))
        for d, at, seq in zip(drops, points, out['missing']):
            sent_s = seq / out['pps']
            self.assertEqual(d['via'], 'netlink')
            self.assertEqual(d['size'], 1344)
            # the dropped datagram is the first at the wan ingress after the arm
            self.assertGreaterEqual(sent_s, at / 1000 - 0.001)
            self.assertLess(sent_s - d['t_s'], 2 / out['pps'] + 0.001)
            self.assertLess(abs(d['drop_s'] - sent_s), 0.002)
            self.assertLess(d['t_s'] - at / 1000, 0.05)


if __name__ == '__main__':
    unittest.main()
