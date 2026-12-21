"""Contribution mode: profiles, configuration, topology, lanes and the emulator, without Docker."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import config  # noqa: E402
import argparse  # noqa: E402
from contrib import calibrate, cli, emu, lanes, profiles, run, sources, spec, topology  # noqa: E402
from contrib import docker as contrib_docker  # noqa: E402
from types import SimpleNamespace  # noqa: E402

# Mean forward loss in percent each profile is built for.
TARGET_LOSS = {'lan': 0.0, 'regional-clean': 0.02, 'national-managed': 0.1, 'transcontinental': 0.5, 'intercontinental-good': 0.3, 'longhaul-lossy': 1.0, 'intercontinental-bad': 3.0, 'cellular-handover': 2.0, 'leo-satellite': 0.4,
               'outage-ladder': 0.5, 'random-loss': 0.5, 'bloat-cable': 0.0, 'bloat-cellular': 0.0, 'cable-fqcodel': 0.0,
               'cloud-path': 0.0, 'cloud-lossy': 0.5, 'cloud-bloat': 0.0, 'cloud-outage-ladder': 0.5,
               'clean-50': 0.0, 'clean-100': 0.0, 'provisioned': 0.01, 'isp-transit': 0.0, 'geo-satellite': 0.01,
               'starlink-business': 0.4, 'transit-outage-ladder': 0.0, 'random-stress': 3.0,
               'fifo30-q35-rtt20': 0.0, 'fifo30-q35-rtt90': 0.0}


def make_test(**over):
    data = dict(type='contribution', lanes=['srt', 'rist', 'moqt-moq2ts', 'moqt-aiomoqt-loc'], profiles=['transcontinental'])
    data.update(over)
    return spec.Test(data, 'test', {})


def ctx(lane_variant, placement='last-mile', rtt=80, features=None, playout=(300, 200)):
    return lanes.Ctx(paths=topology.Paths('10.79.0.0/16'), placement=placement, tier=sources.TIERS['mpeg2-20m'],
                     rtt_ms=rtt, variant=lane_variant, playout_ms=list(playout), slot_max_ms=16,
                     features=features or {})


class Profiles(unittest.TestCase):
    def test_every_profile_loads_and_meets_its_loss_target(self):
        names = profiles.names()
        self.assertEqual(set(TARGET_LOSS), set(names))
        for name in names:
            with self.subTest(profile=name):
                p = profiles.load(name)
                self.assertAlmostEqual(p.forward.mean_loss_pct(), TARGET_LOSS[name], delta=0.06 * max(1, TARGET_LOSS[name]))
                self.assertNotEqual(p.seeds(0)[0], p.seeds(0)[1])

    def test_roles(self):
        self.assertEqual(profiles.load('random-stress').role, 'envelope')
        self.assertEqual(profiles.load('transit-outage-ladder').role, 'envelope')
        with self.assertRaises(config.ConfigError):
            profiles.parse(dict(id='x', role='typical', rtt_ms=10), 'x')

    def test_ge_helpers(self):
        self.assertAlmostEqual(profiles.ge_mean(0.17, 33, 100, 0), 0.5126, places=3)
        p, r, bad, good = profiles.ge_for(0.5, 3)
        self.assertAlmostEqual(profiles.ge_mean(p, r, bad, good), 0.5, places=3)
        self.assertAlmostEqual(100 / r, 3, places=3)

    def test_tree_keeps_order_and_restates_everything(self):
        p = profiles.load('transcontinental')
        cmds = p.forward.build('vb0', 20e6, seed=7)
        self.assertTrue(cmds[0].startswith('tc qdisc del dev vb0 root'))
        root = cmds[1]
        for part in ('handle 1: netem', 'limit 100000', 'delay 40ms', 'slot 0ms 16ms', 'rate 1gbit',
                     'loss gemodel 0.17% 33% 100% 0%', 'seed 7'):
            self.assertIn(part, root)
        self.assertIn('parent 1:1 handle 10: netem', cmds[2])
        self.assertIn('reorder 0.01%', cmds[2])
        self.assertIn('parent 10:1 handle 20: tbf rate 30', cmds[3])
        change = p.forward.change_delay('vb0', 48, seed=7)
        self.assertTrue(change.startswith('tc qdisc change dev vb0 root handle 1: netem'))
        self.assertIn('delay 48ms', change)
        self.assertIn('loss gemodel', change)
        self.assertIn('seed 7', change)
        self.assertIn('tbf rate', p.forward.change_rate('vb0', 20e6, 0.5))

    def test_cap_is_a_multiple_of_the_wire_rate(self):
        p = profiles.load('transcontinental')
        self.assertAlmostEqual(p.forward.cap_bps(20e6), 1.5 * 20e6 * 1358 / 1316)
        self.assertIsNone(profiles.load('random-loss').forward.cap_bps(20e6))

    def test_the_queue_is_its_label_at_every_tier(self):
        for name in profiles.names():
            p = profiles.load(name)
            for side in (p.forward, p.reverse):
                for tier in sources.TIERS.values():
                    if not side.cap_bps(tier.mux_bps) or side.cap_burst is not None:
                        continue
                    with self.subTest(profile=name, mux=tier.mux_bps):
                        self.assertAlmostEqual(side.queue_ms(tier.mux_bps), side.cap_latency_ms, delta=0.01)
                        self.assertGreaterEqual(side.tbf_bytes(tier.mux_bps)[0], 2 * profiles.MAX_FRAME)

    def test_a_rate_change_keeps_the_queue_in_bytes(self):
        import re
        side = profiles.load('bloat-cellular').forward
        built, dip = side.build('vb0', 20e6)[2], side.change_rate('vb0', 20e6, 0.5)
        size = [re.search(r'burst \d+ limit \d+', c).group(0) for c in (built, dip)]
        self.assertEqual(size[0], size[1])
        self.assertIn(f'rate {int(side.cap_bps(20e6) * 0.5)}bit', dip)

    def test_a_profiles_own_bucket_adds_to_its_queue(self):
        side = profiles.load('provisioned').forward
        burst, limit = side.tbf_bytes(20e6)
        self.assertEqual((burst, limit - burst), (65536, int(side.cap_bps(20e6) / 8000 * 5)))
        for bad in ('64 kb', 'x', 1000):
            with self.subTest(burst=bad), self.assertRaises(config.ConfigError):
                profiles.side_from('t', dict(cap=1.5, cap_burst=bad), 0)

    def test_reference_profile(self):
        p = profiles.load('random-loss')
        self.assertEqual(p.forward.netem_args(), 'limit 100000 delay 50ms rate 1gbit loss random 0.5% seed 2001')
        self.assertEqual(p.reverse.mean_loss_pct(), 0.0)

    def test_timeline_expands_repeats_and_ladders(self):
        p6 = profiles.load('intercontinental-bad')
        acts = p6.timeline(300, start_s=10)
        outages = [a for a in acts if a[1] == 'outage_on']
        self.assertEqual(sum(1 for a in outages if a[2]['name'].startswith('outage-1600ms')), 2)
        self.assertTrue(all(10 <= t < 310 + 2 for t, _, _ in acts))
        self.assertEqual(acts, sorted(acts, key=lambda a: a[0]))
        p9 = profiles.load('outage-ladder')
        self.assertEqual(p9.rtt_ms, 80)
        self.assertEqual(p9.forward.loss, profiles.load('transcontinental').forward.loss)
        ladder = [a for a in p9.timeline(p9.run_s) if a[1] == 'outage_on']
        self.assertEqual([a[2]['direction'] for a in ladder], ['fwd'] * 4 + ['both'] * 4)
        off = {args['name']: t for t, kind, args in p9.timeline(p9.run_s) if kind == 'outage_off'}
        self.assertAlmostEqual(off['fwd-30s'] - 160, 30)

    def test_bufferbloat_profiles(self):
        b1, b2, b3 = (profiles.load(n) for n in ('bloat-cable', 'bloat-cellular', 'cable-fqcodel'))
        tree = b1.forward.build('vb0', 20e6, seed=7)
        self.assertIn('handle 20: tbf rate 51595744bit burst 6449 limit 3224734', tree[2])
        self.assertEqual(len(tree), 3)
        tree = b3.forward.build('vb0', 20e6, seed=7)
        self.assertEqual(tree[3], 'tc qdisc add dev vb0 parent 20:1 handle 30: fq_codel')
        self.assertEqual(b3.events, b1.events)
        self.assertAlmostEqual(b2.forward.queue_ms(20e6), 1000, places=2)
        acts = b1.timeline(300, start_s=10)
        on = [a for a in acts if a[1] == 'cross_on']
        off = [a for a in acts if a[1] == 'cross_off']
        self.assertEqual(len(on), 7)
        self.assertEqual(on[0], (30, 'cross_on', dict(name='tcp-upload#1', port=5201, proto='tcp', load=None, streams=1,
                                                       cc=None, for_s=20)))
        self.assertEqual(off[0], (50, 'cross_off', dict(name='tcp-upload#1', port=5201)))
        self.assertEqual(b1.summary(20e6)['cross'], 1)
        self.assertEqual(b3.summary(20e6)['cap_aqm'], 'fq_codel')
        two = profiles.parse(dict(id='X', forward=dict(cap=2), event=[
            dict(kind='cross', at_s=1, for_s=2), dict(kind='cross', at_s=5, for_s=2, proto='udp', load=0.5)]), 't')
        self.assertEqual([a[2]['port'] for a in two.timeline(10) if a[1] == 'cross_on'], [5201, 5202])

    def test_rejects(self):
        bad = [dict(id='X', forward=dict(loss={'gemodel': [120]})), dict(id='X', forward=dict(slot_ms=[5, 1])),
               dict(id='X', forward=dict(cap_aqm='fq_codel')), dict(id='X', forward=dict(cap=2, cap_aqm='red')),
               dict(id='X', event=[dict(kind='cross', at_s=1, for_s=2, proto='udp')]),
               dict(id='X', event=[dict(kind='cross', at_s=1, for_s=2, load=0.5)]),
               dict(id='X', event=[dict(kind='cross', at_s=1, for_s=2, proto='sctp')]),
               dict(id='X', event=[dict(kind='cross', at_s=1)]),
               dict(id='X', event=[dict(kind='outage', at_s=1)]), dict(id='X', event=[dict(kind='rate', at_s=1, factor=0.5, for_s=1)]),
               dict(id='X', forward=dict(jitter=3))]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(config.ConfigError):
                profiles.parse(data, 'test')


class Spec(unittest.TestCase):
    def test_example_deployment_and_suite(self):
        dep = spec.load_deployment('docker-contrib-example')
        self.assertEqual(dep.provider, 'docker')
        self.assertEqual(dep.cpus('wan'), '6-7')
        self.assertEqual(dep.images['moqx'], 'ghcr.io/openmoq/moqx:v0.3.7-amd64')
        suite = spec.load_suite('example-contrib')
        self.assertEqual(suite.tests[0].placement, 'last-mile')
        self.assertEqual(suite.tests[1].placement, 'first-mile')
        for test in suite.tests:
            for pid in test.profiles:
                profiles.load(pid)

    def test_budgets_are_rtt_multiples_with_a_floor_and_the_fixed_budgets(self):
        t = make_test()
        self.assertEqual(t.budgets(80), [160, 200, 240, 300, 320, 480])
        self.assertEqual(t.budgets(1), [40, 60, 80, 120, 200, 300])

    def test_variant_filters_apply_only_to_their_own_keys(self):
        a = argparse.Namespace(only=[1], lane=['srt', 'moqt-moq2ts', 'moqt-aiomoqt-msfts'], profile=['transcontinental'], repeats=1,
                               variant=['D=4xRTT', 'relay_cc=bbr2', 'pub_cc=bbr'])
        got = [(lane.name, v) for _, lane, _, _, v in cli.cells(spec.load_suite('example-contrib'), a)]
        self.assertEqual(got, [('srt', {'D': 320}), ('moqt-moq2ts', {'relay_cc': 'bbr2'}),
                               ('moqt-aiomoqt-msfts', {'pub_cc': 'bbr', 'relay_cc': 'bbr2', 'timing': 'none'}),
                               ('moqt-aiomoqt-msfts', {'pub_cc': 'bbr', 'relay_cc': 'bbr2', 'timing': 'mapping'})])

    def test_rejects(self):
        for over in (dict(lanes=['carrier-pigeon']), dict(lanes=[]), dict(source='h265'), dict(placement='middle'),
                     dict(relay='quiche'),
                     dict(type='fabric'), dict(colour='red')):
            with self.subTest(over=over), self.assertRaises(config.ConfigError):
                make_test(**over)
        with self.assertRaises(config.ConfigError):
            spec.Deployment('x', dict(provider='docker', host='local'), 'x')
        with self.assertRaises(config.ConfigError):
            spec.Deployment('x', dict(provider='docker', host='local', contribution=dict(subnet='10.79.0.0/24')), 'x')

    def test_scenarios(self):
        for name in ('standard', 'dev', 'soak'):
            s = spec.load_scenario(name)
            self.assertEqual(s['break_ms'], 200)
        self.assertEqual(spec.load_scenario('soak')['source_mode'], 'live')


class Topology(unittest.TestCase):
    def test_addresses_routes_and_offloads(self):
        p = topology.Paths('10.79.0.0/16')
        self.assertEqual(p.src_ip(), '10.79.1.10')
        self.assertEqual(p.dst_ip(), '10.79.2.10')
        self.assertEqual(p.fwd_dev, ['vb0'])
        self.assertEqual(p.rev_dev, ['va0'])
        cmds = p.ns_cmds()
        self.assertIn('ip route add 10.79.2.0/24 via 10.79.1.1', cmds['src'])
        self.assertIn('ip route add 10.79.1.0/24 via 10.79.2.1', cmds['dst'])
        self.assertTrue(any('gso off gro off tso off tx-udp-segmentation off' in c for c in cmds['wan']))
        self.assertTrue(any('239.0.0.0/8 dev mc0' in c for c in cmds['dst']))
        self.assertEqual(p.rx_devs()['dst'], ['wb0', 'mc0'])
        self.assertEqual(p.veth_cmds({'src': 1, 'wan': 2, 'dst': 3})[0],
                         'ip link add va0 netns 2 type veth peer name wa0 netns 1')

    def test_dual_path_and_placement(self):
        p = topology.Paths('10.79.0.0/16', dual=True)
        self.assertEqual(p.fwd_dev, ['vb0', 'vb1'])
        self.assertEqual(p.dst_ip(1), '10.79.4.10')
        self.assertEqual(p.relay_addresses('last-mile'), ('src', '127.0.0.1', '10.79.1.10'))
        self.assertEqual(p.relay_addresses('first-mile'), ('dst', '10.79.2.10', '127.0.0.1'))


class Lanes(unittest.TestCase):
    def test_srt_follows_the_traps(self):
        procs = {p.name: p for p in lanes.LANES['srt'].procs(ctx(dict(D=320)))}
        tx, rx = procs['srt-snd'].cmd, procs['srt-rcv'].cmd
        for cmd in (tx, rx):
            self.assertIn('-chunk:1316', cmd)
            self.assertIn('lossmaxttl=32', cmd)
            self.assertIn('latency=320', cmd)
        self.assertIn('udp://239.79.0.1:5000', tx)
        self.assertIn('srt://10.79.2.10:9000?mode=caller', tx)
        fc, buf = lanes.srt_buffers(320, 80, 20e6)
        self.assertGreaterEqual(buf, (0.320 + 0.080) * 20e6 / 8)
        self.assertGreaterEqual(fc * 1316, (0.320 + 0.080) * 20e6 / 8)

    def test_srt_encryption_variants(self):
        t = make_test(lanes=['srt'], rtt_multiples=[4], budgets_ms=[], srt_crypto=['none', 'aes-ctr', 'aes-gcm'])
        srt = lanes.LANES['srt']
        vs = srt.variants(t, profiles.load('transcontinental'))
        self.assertEqual(vs, [dict(D=320), dict(D=320, crypto='aes-ctr'), dict(D=320, crypto='aes-gcm')])
        plain, ctr, gcm = ({p.name: p.cmd for p in srt.procs(ctx(v))} for v in vs)
        self.assertNotIn('passphrase', plain['srt-snd'] + plain['srt-rcv'])
        for cmd in (ctr['srt-snd'], ctr['srt-rcv']):
            self.assertIn('&passphrase=moqbench-contribution&pbkeylen=16"', cmd)
        for cmd in (gcm['srt-snd'], gcm['srt-rcv']):
            self.assertIn('&pbkeylen=16&cryptomode=2"', cmd)
        self.assertIn('AES-GCM', srt.pending({}, vs[2]))
        self.assertIsNone(srt.pending({'srt_aead': True}, vs[2]))
        self.assertIsNone(srt.pending({}, vs[1]))
        with self.assertRaises(config.ConfigError):
            make_test(srt_crypto=['aes-256'])
        f = make_test(lanes=['srt'], rtt_multiples=[4], budgets_ms=[], srt_fec=['none', 'fec-10x5'])
        fv = srt.variants(f, profiles.load('transcontinental'))
        self.assertEqual(fv, [dict(D=320), dict(D=320, fec='fec-10x5')])
        fec = {p.name: p.cmd for p in srt.procs(ctx(fv[1]))}
        for cmd in fec.values():
            self.assertIn('&packetfilter=fec,cols:10,rows:5,layout:staircase,arq:onreq"', cmd)
        self.assertIn('&oheadbw=100&', fec['srt-snd'])
        self.assertIn('&oheadbw=50&', plain['srt-snd'])
        row = {p.name: p.cmd for p in srt.procs(ctx(dict(D=320, fec='fec-row10')))}
        for cmd in row.values():
            self.assertIn('&packetfilter=fec,cols:10,rows:1,arq:always"', cmd)
        self.assertIn('&oheadbw=100&', row['srt-snd'])
        self.assertEqual(len(srt.variants(make_test(lanes=['srt'], rtt_multiples=[4], budgets_ms=[],
                                                    srt_fec=['none', 'fec-10x5', 'fec-row10']),
                                          profiles.load('transcontinental'))), 3)
        with self.assertRaises(config.ConfigError):
            make_test(srt_fec=['fec-2d'])

    def test_rist(self):
        procs = {p.name: p for p in lanes.LANES['rist'].procs(ctx(dict(D=320)))}
        self.assertIn('-p 1', procs['rist-snd'].cmd)
        self.assertIn('buffer=320', procs['rist-rcv'].cmd)
        self.assertIn('udp://@239.79.0.1:5000', procs['rist-snd'].cmd)

    def test_variants(self):
        t = make_test(lanes=['srt', 'moqt-moq2ts', 'moqt-aiomoqt-loc', 'moqt-aiomoqt-dual'],
                      relay_cc=['bbr2', 'bbr', 'cubic'], pub_cc=['bbr', 'bbr1'])
        p = profiles.load('transcontinental')
        self.assertEqual([v['D'] for v in lanes.LANES['srt'].variants(t, p)], t.budgets(80))
        self.assertEqual(len(lanes.LANES['moqt-moq2ts'].variants(t, p)), 3)
        self.assertEqual(len(lanes.LANES['moqt-aiomoqt-loc'].variants(t, p)), 6)

    def test_moq2ts_matches_the_setup(self):
        procs = {p.name: p for p in lanes.LANES['moqt-moq2ts'].procs(ctx(dict(relay_cc='bbr2')))}
        pub = procs['moq2ts-pub'].cmd
        for part in ('--transparent', '--draft 18', '--quic-idle-timeout 3000', '--srt-config /out/srt.json',
                     'moqt://127.0.0.1:4433/moq-relay', '--namespace test/spts'):
            self.assertIn(part, pub)
        self.assertIn('--latency 100', procs['srt-ingest'].cmd)
        rx = procs['moq2ts-rcv'].cmd
        self.assertIn('moqt://10.79.1.10:4433/moq-relay', rx)
        self.assertIn('--draft 18', rx)
        self.assertIn('--out 300:239.79.0.2:6000', rx)
        self.assertIn('--out 200:239.79.0.2:6001', rx)
        self.assertIn('reconnecting', rx)
        self.assertIn("trap 'kill -TERM $pid 2>/dev/null; wait $pid; exit 0' TERM INT", rx)
        relay = procs['relay']
        self.assertEqual(relay.ns, 'src')
        self.assertEqual(relay.env['MOQX_MOQT_VERSIONS'], '[18, 16]')
        self.assertEqual(relay.env['MOQX_CACHE'], 'true')
        self.assertEqual(relay.env['MALLOC_CONF'], 'thp:always')
        first = {p.name: p for p in lanes.LANES['moqt-moq2ts'].procs(ctx(dict(relay_cc='bbr'), placement='first-mile'))}
        self.assertEqual(first['relay'].ns, 'dst')
        self.assertEqual(first['relay'].env['MOQX_CC'], 'bbr')
        self.assertIn('moqt://10.79.2.10:4433', first['moq2ts-pub'].cmd)
        c = ctx(dict(relay_cc='bbr2'))
        c.ingest = 'stdin'
        self.assertIn('--video /dev/stdin', {p.name: p for p in lanes.Moq2ts().procs(c)}['moq2ts-pub'].cmd)

    def test_relay_choice(self):
        moqx = make_test()
        self.assertEqual(moqx.relay_cc, ['bbr2'])
        self.assertNotIn('relay', lanes.LANES['moqt-moq2ts'].variants(moqx, profiles.load('transcontinental'))[0])
        t = make_test(lanes=['moqt-moq2ts', 'moqt-aiomoqt-msfts'], relay='aiomoqt', relay_cc=['bbr', 'bbr1'])
        msfts = lanes.LANES['moqt-aiomoqt-msfts']
        self.assertEqual([v['relay'] for v in msfts.variants(t, profiles.load('transcontinental'))], ['aiomoqt', 'aiomoqt'])
        self.assertEqual(make_test(relay='aiomoqt').relay_cc, ['bbr'])
        c = ctx(dict(relay='aiomoqt', pub_cc='bbr', relay_cc='bbr1'))
        c.relay = 'aiomoqt'
        relay = {p.name: p for p in msfts.procs(c)}['relay']
        self.assertEqual((relay.ns, relay.image), ('src', 'aiomoqt'))
        for part in ('openssl req -x509', 'moq_interop_relay --quic --port 4433', '--cert /tmp/cert.pem',
                     '--key /tmp/priv.key', '--cc-algo bbr1'):
            self.assertIn(part, relay.cmd)
        self.assertEqual(relay.env['AIOPQUIC_GSO'], '0')
        self.assertEqual(msfts.relay_impl(c), 'aiomoqt')
        dual = lanes.LANES['moqt-aiomoqt-dual']
        self.assertEqual((dual.relay_ns(c), dual.relay_impl(ctx({}))), ('dst', 'aiomoqt'))

    def test_mixed_lanes(self):
        t = make_test(lanes=['moqt-moq2ts-aiomoqt', 'moqt-aiomoqt-moq2ts'], sub_repair=['none', 'half'])
        p = profiles.load('transcontinental')
        m2a, a2m = lanes.LANES['moqt-moq2ts-aiomoqt'], lanes.LANES['moqt-aiomoqt-moq2ts']
        self.assertEqual(m2a.variants(t, p), lanes.LANES['moqt-moq2ts'].variants(t, p))
        msfts = [v for v in lanes.LANES['moqt-aiomoqt-msfts'].variants(t, p) if 'repair' not in v]
        self.assertEqual(a2m.variants(t, p), msfts)
        feats = dict(ts_udp=True, msfts=True, ts_out=True)
        procs = {x.name: x for x in m2a.procs(ctx(dict(relay_cc='bbr2'), features=feats))}
        self.assertIn('--namespace test/spts', procs['moq2ts-pub'].cmd)
        sub = procs['aiomoqt-sub']
        self.assertEqual((sub.ns, sub.image, sub.stage), ('dst', 'aiomoqt', 'subscriber'))
        self.assertIn('sub_media moqt://10.79.1.10:4433/moq-relay -k --draft 18 -N test/spts -t 0 '
                      '--ts-out udp://127.0.0.1:6010', sub.cmd)
        self.assertIn('--udp 127.0.0.1:6010 --out 300:239.79.0.2:6000', procs['playout'].cmd)
        self.assertNotIn('moq2ts-rcv', procs)
        self.assertEqual(m2a.pending({}), 'aiomoqt lacks sub_media --ts-out')
        procs = {x.name: x for x in a2m.procs(ctx(dict(pub_cc='bbr', relay_cc='bbr2', timing='none'), features=feats))}
        self.assertIn('-N test/msfts --ts udp://@239.79.0.1:5000 --msfts --msfts-packets 7', procs['aiomoqt-pub'].cmd)
        rx = procs['moq2ts-rcv']
        self.assertEqual((rx.ns, rx.image), ('dst', 'moq2ts'))
        for part in ('--url moqt://10.79.1.10:4433/moq-relay', '--namespace test/msfts',
                     'playout.py --stdin --out 300:239.79.0.2:6000'):
            self.assertIn(part, rx.cmd)
        self.assertNotIn('aiomoqt-sub', procs)
        self.assertIn('msfts', a2m.pending({}))
        for name in ('moqt-moq2ts-aiomoqt', 'moqt-aiomoqt-moq2ts'):
            with self.assertRaises(config.ConfigError):
                make_test(lanes=[name], relay='none', placement='first-mile')

    def test_direct_lane(self):
        t = make_test(lanes=['srt', 'moqt-aiomoqt-msfts'], relay='none', placement='first-mile', pub_cc=['bbr', 'bbr1'])
        self.assertEqual(t.relay_cc, [None])
        msfts = lanes.LANES['moqt-aiomoqt-msfts']
        vs = msfts.variants(t, profiles.load('transcontinental'))
        self.assertEqual(vs, [dict(relay='none', pub_cc='bbr', timing='none'), dict(relay='none', pub_cc='bbr1', timing='none')])
        self.assertEqual(msfts.label(vs[0]), 'relaynone-pub_ccbbr-timingnone')
        c = ctx(vs[0], placement='first-mile', features=dict(ts_udp=True, msfts=True, ts_out=True))
        c.relay = 'none'
        procs = {p.name: p for p in msfts.procs(c)}
        self.assertNotIn('relay', procs)
        pub = procs['aiomoqt-pub']
        self.assertEqual((pub.ns, pub.image), ('src', 'aiomoqt'))
        for part in ('pub_media moqt://10.79.2.10:4433/ -k --pub-ns --draft 18', '--msfts --msfts-packets 7',
                     '--cc-algo bbr ', ' --reconnect '):
            self.assertIn(part, pub.cmd)
        sub = procs['aiomoqt-sub']
        self.assertEqual((sub.ns, sub.stage), ('dst', 'receiver'))
        self.assertLess(run.STAGES.index(sub.stage), run.STAGES.index(pub.stage))
        self.assertTrue(sub.cmd.startswith('openssl req -x509'))
        self.assertIn('sub_media -Q -p 4433 --cert /tmp/cert.pem --key /tmp/priv.key --draft 18', sub.cmd)
        self.assertNotIn(' -k ', sub.cmd)
        self.assertEqual(msfts.cc_on_wan('first-mile'), {'pub_cc'})
        relayed = {p.name: p for p in msfts.procs(ctx(dict(pub_cc='bbr', relay_cc='bbr2', timing='none'),
                                                      placement='first-mile', features=c.features))}
        self.assertIn('pub_media moqt://10.79.2.10:4433/moq-relay -k --draft 18', relayed['aiomoqt-pub'].cmd)
        self.assertIn(' --reconnect ', relayed['aiomoqt-pub'].cmd)
        self.assertIn('sub_media moqt://127.0.0.1:4433/moq-relay -k --draft 18', relayed['aiomoqt-sub'].cmd)
        self.assertNotIn('openssl', relayed['aiomoqt-sub'].cmd)
        self.assertEqual(relayed['aiomoqt-sub'].stage, 'subscriber')

    def test_publisher_deadline_arm(self):
        t = make_test(lanes=['srt', 'moqt-aiomoqt-msfts'], relay='none', placement='first-mile', pub_cc=['c4'],
                      rtt_multiples=[4], budgets_ms=[], pub_deadline=['none', 'budget'])
        msfts = lanes.LANES['moqt-aiomoqt-msfts']
        vs = msfts.variants(t, profiles.load('transcontinental'))
        self.assertEqual(vs, [dict(relay='none', pub_cc='c4', timing='none'),
                              dict(relay='none', pub_cc='c4', timing='none', deadline=320)])
        self.assertEqual(msfts.label(vs[1]), 'relaynone-pub_ccc4-timingnone-deadline320')
        self.assertEqual(len(lanes.LANES['srt'].variants(t, profiles.load('transcontinental'))), 1)
        feats = dict(ts_udp=True, msfts=True, ts_out=True, delivery_timeout=True)
        cmds = []
        for v in vs:
            c = ctx(v, placement='first-mile', features=feats)
            c.relay = 'none'
            cmds.append({p.name: p for p in msfts.procs(c)}['aiomoqt-pub'].cmd)
        self.assertNotIn('--delivery-timeout', cmds[0])
        self.assertTrue(cmds[1].endswith(' --delivery-timeout 320'))
        self.assertIsNone(msfts.pending(feats, vs[1]))
        old = dict(feats, delivery_timeout=False)
        self.assertIn('--delivery-timeout', msfts.pending(old, vs[1]))
        self.assertIsNone(msfts.pending(old, vs[0]))
        with self.assertRaises(config.ConfigError):
            make_test(pub_deadline=['D'])

    def test_repair_arm(self):
        t = make_test(lanes=['moqt-aiomoqt-msfts'], relay='none', placement='first-mile', pub_cc=['c4'],
                      rtt_multiples=[4], budgets_ms=[], pub_deadline=['half'], sub_repair=['none', 'half'])
        msfts = lanes.LANES['moqt-aiomoqt-msfts']
        vs = msfts.variants(t, profiles.load('transcontinental'))
        self.assertEqual(vs, [dict(relay='none', pub_cc='c4', timing='none', deadline=160),
                              dict(relay='none', pub_cc='c4', timing='none', deadline=160, repair=160)])
        self.assertEqual(msfts.label(vs[1]), 'relaynone-pub_ccc4-timingnone-deadline160-repair160')
        feats = dict(ts_udp=True, msfts=True, ts_out=True, delivery_timeout=True, repair=True)
        procs = []
        for v in vs:
            c = ctx(v, placement='first-mile', features=feats)
            c.relay = 'none'
            procs.append({p.name: p for p in msfts.procs(c)})
        self.assertNotIn('--fetch-history', procs[0]['aiomoqt-pub'].cmd)
        self.assertNotIn('--repair', procs[0]['aiomoqt-sub'].cmd)
        self.assertIn('--msfts-packets 7 --fetch-history 75000000 ', procs[1]['aiomoqt-pub'].cmd)
        self.assertIn(' --delivery-timeout 160', procs[1]['aiomoqt-pub'].cmd)
        self.assertIn('--ts-out udp://127.0.0.1:6010 --repair 160 ', procs[1]['aiomoqt-sub'].cmd)
        self.assertIn('--repair', msfts.pending(dict(feats, repair=False), vs[1]))
        self.assertIsNone(msfts.pending(dict(feats, repair=False), vs[0]))
        for bad in (dict(sub_repair=['budget']), dict(pub_deadline=['quarter'])):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                make_test(**bad)

    def test_msfts_packets_arm(self):
        t = make_test(lanes=['moqt-aiomoqt-msfts'], relay='none', placement='first-mile', rtt_multiples=[4],
                      budgets_ms=[], pub_deadline=['budget'], sub_repair=['half'], msfts_packets=[7, 348])
        msfts = lanes.LANES['moqt-aiomoqt-msfts']
        vs = msfts.variants(t, profiles.load('transcontinental'))
        self.assertEqual(vs, [dict(relay='none', pub_cc='bbr', timing='none', deadline=320, repair=160),
                              dict(relay='none', pub_cc='bbr', timing='none', deadline=320, repair=160, pkts=348)])
        self.assertEqual(msfts.label(vs[1]), 'relaynone-pub_ccbbr-timingnone-deadline320-repair160-pkts348')
        feats = dict(ts_udp=True, msfts=True, ts_out=True, delivery_timeout=True, repair=True)
        cmds = []
        for v in vs:
            c = ctx(v, placement='first-mile', features=feats)
            c.relay = 'none'
            cmds.append({p.name: p for p in msfts.procs(c)}['aiomoqt-pub'].cmd)
        self.assertIn(' --msfts --msfts-packets 7 --fetch-history ', cmds[0])
        self.assertIn(' --msfts --msfts-packets 348 --fetch-history ', cmds[1])
        self.assertNotIn('--msfts-packets 7 ', cmds[1])
        self.assertIn(' --delivery-timeout 320', cmds[1])
        a2m = lanes.LANES['moqt-aiomoqt-moq2ts']
        t = make_test(lanes=['moqt-aiomoqt-moq2ts'], msfts_packets=[348])
        self.assertEqual([v.get('pkts') for v in a2m.variants(t, profiles.load('transcontinental'))], [348])
        self.assertEqual(lanes.LANES['moqt-moq2ts'].variants(t, profiles.load('transcontinental')),
                         lanes.LANES['moqt-moq2ts'].variants(make_test(lanes=['moqt-moq2ts']),
                                                             profiles.load('transcontinental')))
        for bad in ([], [0], [5001], ['7']):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                make_test(msfts_packets=bad)

    def test_msfts_subgroup_arm(self):
        t = make_test(lanes=['moqt-aiomoqt-msfts'], relay='none', placement='first-mile', rtt_multiples=[4],
                      budgets_ms=[], pub_deadline=['budget'], msfts_subgroup_ms=[0, 100])
        msfts = lanes.LANES['moqt-aiomoqt-msfts']
        vs = msfts.variants(t, profiles.load('transcontinental'))
        self.assertEqual(vs, [dict(relay='none', pub_cc='bbr', timing='none', deadline=320),
                              dict(relay='none', pub_cc='bbr', timing='none', deadline=320, slice=100)])
        self.assertEqual(msfts.label(vs[1]), 'relaynone-pub_ccbbr-timingnone-deadline320-slice100')
        feats = dict(ts_udp=True, msfts=True, ts_out=True, delivery_timeout=True, msfts_subgroup=True)
        cmds = []
        for v in vs:
            c = ctx(v, placement='first-mile', features=feats)
            c.relay = 'none'
            cmds.append({p.name: p for p in msfts.procs(c)}['aiomoqt-pub'].cmd)
        self.assertNotIn('--msfts-subgroup-ms', cmds[0])
        self.assertIn(' --delivery-timeout 320 --msfts-subgroup-ms 100', cmds[1])
        self.assertIn('--msfts-subgroup-ms', msfts.pending(dict(feats, msfts_subgroup=False), vs[1]))
        self.assertIsNone(msfts.pending(dict(feats, msfts_subgroup=False), vs[0]))
        a2m = lanes.LANES['moqt-aiomoqt-moq2ts']
        t = make_test(lanes=['moqt-aiomoqt-moq2ts'], msfts_subgroup_ms=[100])
        self.assertEqual([v.get('slice') for v in a2m.variants(t, profiles.load('transcontinental'))], [100])
        for bad in ([], [-1], [1001], ['100']):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                make_test(msfts_subgroup_ms=bad)

    def test_cc_options_and_sub_deadline_arms(self):
        t = make_test(lanes=['moqt-aiomoqt-msfts'], relay='none', placement='first-mile', rtt_multiples=[4],
                      budgets_ms=[], pub_cc=['bbr1-floor'], pub_deadline=['budget'],
                      pub_cc_options=['none', 'L{D}O{D}'], sub_deadline=['budget'])
        msfts = lanes.LANES['moqt-aiomoqt-msfts']
        vs = msfts.variants(t, profiles.load('transcontinental'))
        base = dict(relay='none', pub_cc='bbr1-floor', timing='none', deadline=320)
        self.assertEqual(vs, [dict(base, sdl=320), dict(base, cco='L320O320', sdl=320)])
        self.assertEqual(msfts.label(vs[1]),
                         'relaynone-pub_ccbbr1-floor-timingnone-deadline320-ccoL320O320-sdl320')
        feats = dict(ts_udp=True, msfts=True, ts_out=True, delivery_timeout=True, cc_options=True,
                     sub_delivery_timeout=True)
        c = ctx(vs[1], placement='first-mile', features=feats)
        c.relay = 'none'
        procs = {p.name: p for p in msfts.procs(c)}
        self.assertIn('--cc-algo bbr1-floor --cc-options L320O320 ', procs['aiomoqt-pub'].cmd)
        self.assertIn(' --delivery-timeout 320 ', procs['aiomoqt-sub'].cmd)
        c0 = ctx(vs[0], placement='first-mile', features=feats)
        c0.relay = 'none'
        self.assertNotIn('--cc-options', {p.name: p for p in msfts.procs(c0)}['aiomoqt-pub'].cmd)
        self.assertIn('--cc-options', msfts.pending(dict(feats, cc_options=False), vs[1]))
        self.assertIn('sub_media --delivery-timeout', msfts.pending(dict(feats, sub_delivery_timeout=False), vs[1]))
        t = make_test(lanes=['moqt-aiomoqt-msfts'], pub_cc_options=['K1.3'])
        self.assertEqual({v.get('cco') for v in msfts.variants(t, profiles.load('transcontinental'))}, {'K1.3'})
        for bad in (dict(pub_cc_options=[]), dict(pub_cc_options=['L 3']), dict(sub_deadline=['half']),
                    dict(sub_deadline=[])):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                make_test(**bad)

    def test_direct_lane_needs_first_mile_and_a_direct_lane(self):
        for over in (dict(placement='last-mile'), dict(placement='first-mile', relay_cc=['bbr']),
                     dict(placement='first-mile', lanes=['moqt-aiomoqt-msfts', 'moqt-moq2ts']),
                     dict(placement='first-mile', lanes=['moqt-aiomoqt-dual'])):
            data = dict(lanes=['moqt-aiomoqt-msfts'], relay='none')
            data.update(over)
            with self.subTest(over=over), self.assertRaises(config.ConfigError):
                make_test(**data)

    def test_controller_sweeps_must_reach_the_impaired_hop(self):
        for over in (dict(pub_cc=['bbr', 'bbr1']),
                     dict(placement='first-mile', relay_cc=['bbr2', 'cubic']),
                     dict(lanes=['srt', 'moqt-moq2ts'], placement='first-mile', pub_cc=['bbr', 'c4'])):
            with self.subTest(over=over), self.assertRaises(config.ConfigError):
                make_test(**over)
        make_test(placement='first-mile', pub_cc=['bbr', 'bbr1'])
        make_test(lanes=['moqt-aiomoqt-dual'], pub_cc=['bbr', 'bbr1'])
        make_test(relay_cc=['bbr2', 'cubic'])

    def test_aiomoqt_lanes_follow_the_probed_flags(self):
        loc = lanes.LANES['moqt-aiomoqt-loc']
        old_ctx = ctx(dict(pub_cc='bbr1', relay_cc='bbr2'))
        old = {p.name: p for p in loc.procs(old_ctx)}
        self.assertIn('udp2pipe.py 239.79.0.1:5000 | python -m aiomoqt.tools.pub_media', old['aiomoqt-pub'].cmd)
        self.assertIn('--cc-algo bbr1', old['aiomoqt-pub'].cmd)
        self.assertIn('--annexb', old['aiomoqt-sub'].cmd)
        self.assertEqual(loc.in_tap_hash(old_ctx), 'vcl')
        self.assertEqual(old['aiomoqt-pub'].env['AIOPQUIC_GSO'], '0')
        self.assertEqual(loc.taps(old_ctx), {})
        new_ctx = ctx(dict(pub_cc='bbr', relay_cc='bbr2'), features=dict(ts_udp=True, ts_out=True, frame_log=True, msfts=True))
        new = {p.name: p for p in loc.procs(new_ctx)}
        self.assertIn('--ts udp://@239.79.0.1:5000', new['aiomoqt-pub'].cmd)
        self.assertIn('--frame-log /out/frames-$(date +%s%N).jsonl', new['aiomoqt-sub'].cmd)
        self.assertIn('--draft 18', new['aiomoqt-sub'].cmd)
        self.assertEqual(loc.in_tap_hash(new_ctx), 'loc')
        msfts = lanes.LANES['moqt-aiomoqt-msfts']
        self.assertIn('--msfts', msfts.pending({}))
        self.assertIsNone(msfts.pending(dict(ts_udp=True, msfts=True, ts_out=True)))
        procs = {p.name: p for p in msfts.procs(new_ctx)}
        self.assertIn('--ts udp://@239.79.0.1:5000 --msfts --msfts-packets 7', procs['aiomoqt-pub'].cmd)
        self.assertNotIn('--timestamp-mapping', procs['aiomoqt-pub'].cmd)
        for p in procs.values():
            self.assertNotIn(' -T ', p.cmd)
        mapped = ctx(dict(pub_cc='bbr', relay_cc='bbr2', timing='mapping'), features=new_ctx.features)
        self.assertIn('--msfts --msfts-packets 7 --timestamp-mapping',
                      {p.name: p for p in msfts.procs(mapped)}['aiomoqt-pub'].cmd)
        t = make_test(pub_timing=['none', 'mapping'])
        self.assertEqual([v['timing'] for v in msfts.variants(t, profiles.load('transcontinental'))], ['none', 'mapping'])
        self.assertIn('--ts-out udp://127.0.0.1:6010', procs['aiomoqt-sub'].cmd)
        self.assertIn('--udp 127.0.0.1:6010', procs['playout'].cmd)
        self.assertIn('po300', msfts.taps(new_ctx))
        self.assertIsNone(msfts.in_tap_hash(new_ctx))


class FakeWan:
    def __init__(self):
        self.cmds = []

    def __call__(self, cmd):
        self.cmds.append(cmd)
        if cmd.startswith('t0='):
            return 0, '{"t0": 1.0, "t1": 1.1, "rc": 0}\n'
        if cmd.startswith('nft -j'):
            return 0, '{"nftables": [{"rule": {"comment": "outage", "expr": [{"counter": {"packets": 9, "bytes": 99}}]}}]}'
        return 0, ''


class ShellWan:
    """A wan namespace stand-in that runs each command in sh, with nft and tc as 5 ms stubs and each call
    taking `overhead` more seconds, split around it, as a container exec does."""

    def __init__(self, overhead=0.0):
        self.overhead = overhead

    def __call__(self, cmd):
        import subprocess
        import time
        time.sleep(self.overhead / 2)
        stubs = ('nft() { cat >/dev/null 2>&1 </dev/null; sleep 0.005; [ "$1" = -j ] && echo \'{"nftables": []}\'; true; }; '
                 'tc() { sleep 0.005; }; ')
        r = subprocess.run(['sh', '-c', stubs + cmd], capture_output=True, text=True)
        time.sleep(self.overhead / 2)
        return r.returncode, r.stdout


class Delivered(unittest.TestCase):
    def test_loss_periods_and_distances(self):
        got = set(range(20)) - {3, 4, 5, 10, 17}
        self.assertEqual(calibrate.loss_periods(got, 20), ([3, 1, 1], [7, 7]))
        self.assertEqual(calibrate.loss_periods(set(range(5)), 7), ([2], []))
        self.assertAlmostEqual(profiles.load('transcontinental').forward.burst_pkts(), 100 / 33, places=3)
        self.assertAlmostEqual(profiles.load('random-stress').forward.burst_pkts(), 1 / 0.97, places=3)
        self.assertIsNone(profiles.load('clean-50').forward.burst_pkts())

    def test_the_overload_probe_reads_rate_queue_and_burst(self):
        prof = profiles.load('transcontinental')
        side, mux = prof.forward, 2.2e6
        plan = calibrate.cap_plan(side, mux)
        cap, limit = side.cap_bps(mux), side.tbf_bytes(mux)[1]

        def bottleneck(bucket, limit):
            """A token bucket in front of a FIFO of limit bytes, 40 ms further on."""
            frame, n = calibrate.FRAME, int(plan['pps'] * plan['seconds'])
            sends = [k / plan['pps'] for k in range(n)]
            sends += [plan['seconds'] + plan['idle_s'] + 1e-6 * k for k in range(plan['burst'])]
            free, tokens, last, got = 0.0, bucket, 0.0, []
            for seq, t in enumerate(sends):
                if max(0.0, free - t) * cap / 8 + frame > limit:
                    continue
                start = max(t, free)
                tokens = min(bucket, tokens + (start - last) * cap / 8)
                done = start if tokens >= frame else start + (frame - tokens) * 8 / cap
                tokens = tokens - frame if tokens >= frame else 0.0
                free = last = done
                got.append((seq, int(1e9 * t), int(1e9 * (done + 0.040))))
            return n + plan['burst'], got

        with tempfile.TemporaryDirectory() as d:
            for bucket, depth, ok in ((3028, limit, True), (65536, limit, False), (3028, 3 * limit, False)):
                sent, got = bottleneck(bucket, depth)
                (Path(d) / 'cap-send.csv').write_text('seq,t_send_ns,t_echo_ns\n' + ''.join(f'{s},{a},{b + 40_000_000}\n' for s, a, b in got) + f'# sent {sent}\n')
                (Path(d) / 'cap-echo.csv').write_text('seq,t_send_ns,t_recv_ns,t_user_ns\n' + ''.join(
                    f'{s},{a},{b},{b}\n' for s, a, b in got))
                r = calibrate.analyse_cap(Path(d), prof, mux, plan)
                with self.subTest(bucket=bucket, depth=depth):
                    self.assertEqual(r['ok'], ok, r)
                    self.assertTrue(r['ok_rate'], r)
        codel = profiles.load('cable-fqcodel').forward
        self.assertGreater(calibrate.cap_plan(codel, mux)['idle_s'], calibrate.cap_plan(profiles.load('bloat-cable').forward, mux)['idle_s'])
        self.assertIsNone(calibrate.bottleneck_only(profiles.load('transcontinental')).forward.loss)

    def test_queue_fill_reads_the_bottleneck_backlog(self):
        import json
        from contrib import report
        tbf = dict(kind='tbf', handle='20:', options=dict(rate=2_500_000, burst=65535, lat=100_000), backlog=125_000)
        with tempfile.TemporaryDirectory() as d:
            lines = [dict(t=1.0, name='fwd', out=json.dumps([dict(kind='netem', handle='1:'), dict(tbf, backlog=b)]))
                     for b in (0, 125_000, 50_000)]
            (Path(d) / 'qdisc-wan.jsonl').write_text(''.join(json.dumps(x) + '\n' for x in lines))
            self.assertEqual(report.queue_fill(Path(d)), {'fwd': dict(max_ms=50.0, depth_ms=126.214)})
            self.assertEqual(report.queue_fill(Path(d) / 'missing'), {})


class Emulator(unittest.TestCase):
    def test_each_netem_change_restates_a_fresh_seed(self):
        import re
        wan = FakeWan()
        e = emu.Emulator(topology.Paths('10.79.0.0/16'), wan, 20e6)
        p = profiles.load('isp-transit')
        e.build(p, repeat=0)
        built = int(re.search(r'dev vb0 root handle 1: netem .*?seed (\d+)', '\n'.join(wan.cmds)).group(1))
        seeds = [int(re.search(r'dev vb0 root handle 1: netem .*?seed (\d+)', e.command('delay', dict(direction='fwd', delta_ms=d))).group(1))
                 for d in (8, 0, 8)]
        self.assertEqual(len({built, *seeds}), 4)
        e.build(p, repeat=0)
        again = int(re.search(r'seed (\d+)', e.command('delay', dict(direction='fwd', delta_ms=8))).group(1))
        self.assertEqual(again, seeds[0])

    def test_build_events_and_clear(self):
        wan = FakeWan()
        e = emu.Emulator(topology.Paths('10.79.0.0/16'), wan, 20e6)
        p = profiles.load('cellular-handover')
        e.build(p, repeat=1)
        text = '\n'.join(wan.cmds)
        self.assertIn('tc qdisc add dev vb0 root handle 1: netem', text)
        self.assertIn(f'seed {p.forward.seed + 10}', text)
        self.assertIn('tc qdisc add dev va0 root handle 1: netem', text)
        self.assertIn('nft -f -', text)
        on = e.command('outage_on', dict(direction='both'))
        self.assertEqual(on, 'nft add element inet mbc blocked { "va0", "vb0" }')
        self.assertEqual(e.command('outage_off', dict(direction='fwd')), 'nft delete element inet mbc blocked { "va0" }')
        step = e.command('delay', dict(direction='both', delta_ms=60))
        self.assertIn('dev vb0 root handle 1: netem limit 100000 delay 90ms', step)
        self.assertIn('dev va0 root handle 1: netem limit 100000 delay 90ms', step)
        self.assertIn('tbf rate', e.command('rate', dict(factor=0.533)))
        rec = e.apply('outage_off', dict(name='x', direction='fwd'))
        self.assertEqual(rec['drops'], 9)
        self.assertEqual(rec['t0'], 1.0)
        e.clear()
        self.assertIn('nft delete table inet mbc', wan.cmds[-1])

    def test_nft_script_counts_before_dropping(self):
        script = emu.nft_script(topology.Paths('10.79.0.0/16'))
        self.assertLess(script.index('comment "fwd0"'), script.index('@blocked counter drop'))
        self.assertLess(script.index('comment "cross-rev0"'), script.index('@blocked counter drop'))
        self.assertIn('iifname "va0" oifname "vb0" meta l4proto { tcp, udp } th dport 5201-5208 counter', script)
        self.assertIn('set blocked { type ifname; }', script)

    def test_timeline_hands_cross_traffic_to_its_handlers(self):
        wan = FakeWan()
        e = emu.Emulator(topology.Paths('10.79.0.0/16'), wan, 20e6)
        e.build(profiles.load('bloat-cable'))
        seen = []
        handlers = {'cross_on': lambda a: seen.append(a) or dict(action='cross_on', t0=1.0)}
        acts = [(0, 'cross_on', dict(name='c#1', port=5201)), (0, 'rate', dict(name='r', factor=0.5))]
        with tempfile.TemporaryDirectory() as d:
            done = e.run_timeline(acts, 0, f'{d}/faults.jsonl', handlers=handlers)
        self.assertEqual(seen, [dict(name='c#1', port=5201)])
        self.assertEqual([r['action'] for r in done], ['cross_on', 'rate'])
        self.assertIn('tbf rate 25797872bit', wan.cmds[-1])

    def test_timeline_goes_on_when_an_event_falls_due_between_two_clock_readings(self):
        """The first reading is just before the event, the second just after it."""
        e = emu.Emulator(topology.Paths('10.79.0.0/16'), FakeWan(), 20e6)
        e.build(profiles.load('bloat-cable'))
        readings = iter([0.9999, 1.0001, 1.0002, 1.9999, 2.0001, 2.0002])
        clock = SimpleNamespace(monotonic=lambda: next(readings), sleep=time.sleep, time=time.time)
        acts = [(1, 'rate', dict(name='r', factor=0.5)), (2, 'rate', dict(name='r', factor=1.0))]
        with tempfile.TemporaryDirectory() as d, mock.patch.object(emu, 'time', clock):
            done = e.run_timeline(acts, 0, f'{d}/faults.jsonl')
        self.assertEqual([r['at_s'] for r in done], [1, 2])

    def test_an_outage_lasts_its_plan_when_qdisc_changes_share_its_time(self):
        """starlink-business at 27 s: a 60 ms outage, a rate change and a delay change planned together."""
        wan = ShellWan()
        e = emu.Emulator(topology.Paths('10.79.0.0/16'), wan, 20e6)
        p = profiles.load('starlink-business')
        e.build(p)
        wan.overhead = 0.08
        acts = [a for a in p.timeline(28) if a[0] < 28]
        self.assertEqual([a for t, a, _ in acts if t >= 27], ['outage_on', 'rate', 'delay', 'outage_off'])
        wall, mono = time.time(), time.monotonic()
        start = mono - 26.7
        with tempfile.TemporaryDirectory() as d:
            done = e.run_timeline(acts, start, f'{d}/faults.jsonl')
            logged = [json.loads(ln) for ln in Path(f'{d}/faults.jsonl').read_text().splitlines()]
        self.assertEqual(len(logged), len(acts))
        by = {(r['action'], r['name']): r for r in done}
        for name in ('reconfiguration#1', 'reconfiguration#2'):
            on, off = by[('outage_on', name)], by[('outage_off', name)]
            self.assertLessEqual(off['t1'] - on['t1'], 0.060 + 0.040, name)
            self.assertGreaterEqual(off['t1'] - on['t1'], 0.060, name)
            self.assertEqual((on['at_s'], off['at_s']), (on['at_s'], round(on['at_s'] + 0.06, 6)))
        planned = wall + (start + 27 - mono)
        for action, name in (('rate', 'capacity-2#1'), ('delay', 'delay-2#1')):
            self.assertLess(abs(by[(action, name)]['t1'] - planned), 0.25, action)


class RemoteWork(unittest.TestCase):
    def provider(self, stack_dir, home='/home/u'):
        dep = SimpleNamespace(host='remote', subnet='10.79.0.0/16', name='dep', stack_dir=stack_dir)
        prov = contrib_docker.DockerContrib(dep)
        calls = []

        def sh(script, check=True, timeout=300):
            calls.append(script)
            return SimpleNamespace(stdout=home, stderr='', returncode=0)
        prov.host = SimpleNamespace(local=False, sh=sh)
        return prov, calls

    def test_a_relative_stack_dir_sits_under_the_remote_home(self):
        prov, calls = self.provider('moqbench-contrib')
        self.assertEqual(prov.work, '/home/u/moqbench-contrib/dep')
        self.assertEqual(prov.work, '/home/u/moqbench-contrib/dep')
        self.assertEqual(len(calls), 1)

    def test_an_absolute_stack_dir_is_used_as_given(self):
        prov, calls = self.provider('/srv/mb')
        self.assertEqual(prov.work, '/srv/mb/dep')
        self.assertEqual(calls, [])

    def test_no_home_is_an_error(self):
        prov, _ = self.provider('moqbench-contrib', home='')
        with self.assertRaises(contrib_docker.FabricError):
            prov.work


class FakeProv:
    def __init__(self):
        self.paths = topology.Paths('10.79.0.0/16')
        self.started, self.stopped, self.shell = [], [], []

    def sh(self, script, check=True, timeout=300):
        self.shell.append(script)

    def start(self, proc, run_dir, bin_dir, cell, sources_dir=None):
        self.started.append(proc)
        return f'mbc-{cell}'

    def stop(self, names, signal='TERM', grace_s=5):
        self.stopped.append((names, signal))


class Cell(unittest.TestCase):
    def cell(self, profile, lane='srt', out='/nonexistent', variant=None, **over):
        test = make_test(lanes=[lane], profiles=[profile], **over)
        return run.Cell(FakeProv(), test, spec.load_scenario('standard'), lanes.LANES[lane], profiles.load(profile),
                        variant or {}, 0, f'r001-{lane}', out)

    def test_capture(self):
        self.assertFalse(any(p.name.startswith(('pcap', 'qdisc')) for p in self.cell('bloat-cable').helpers()))
        procs = {p.name: p for p in self.cell('bloat-cable', capture='headers').helpers()}
        self.assertEqual(procs['pcap-src0'].cmd, 'tcpdump -i wa0 -p -n -s 96 -U -w /out/src0.pcap not portrange 5201-5208')
        self.assertEqual((procs['pcap-dst0'].ns, procs['pcap-dst0'].root), ('dst', True))
        self.assertIn('--cmd fwd="tc -s -j qdisc show dev vb0" --cmd rev="tc -s -j qdisc show dev va0" --interval 0.1',
                      procs['qdisc-wan'].cmd)
        full = {p.name: p for p in self.cell('bloat-cable', capture='full').helpers()}
        self.assertIn('-s 0 ', full['pcap-src0'].cmd)
        c = self.cell('transcontinental', lane='moqt-aiomoqt-msfts', capture='full', placement='first-mile',
                      variant=dict(pub_cc='bbr', relay_cc='bbr2', pub_timing='none'))
        lane_procs = c.lane.procs(c.ctx)
        self.assertEqual(c.capture_env(lane_procs, '/run'), ['qlog-aiomoqt-pub', 'qlog-aiomoqt-sub'])
        pub = next(p for p in lane_procs if p.name == 'aiomoqt-pub')
        self.assertEqual(pub.env['AIOPQUIC_QLOG_DIR'], '/out/qlog-aiomoqt-pub')
        self.assertEqual(pub.env['SSLKEYLOGFILE'], '/out/keys-aiomoqt-pub.log')
        self.assertEqual(pub.env['AIOPQUIC_TEXTLOG_FILE'], '/dev/null')
        self.assertIn('mkdir -p -m 777 /run/qlog-aiomoqt-pub', c.prov.shell)
        with self.assertRaises(config.ConfigError):
            make_test(capture='yes')

    def test_captures_are_gzipped(self):
        import gzip
        with tempfile.TemporaryDirectory() as d:
            c = self.cell('bloat-cable', out=d, capture='headers')
            (c.out / 'qlog-aiomoqt-pub').mkdir(parents=True)
            (c.out / 'src0.pcap').write_bytes(b'pcap')
            (c.out / 'qlog-aiomoqt-pub' / 'x.qlog').write_text('{}')
            (c.out / 'srt-snd.json').write_text('{}')
            c.compress_captures()
            self.assertEqual(sorted(str(f.relative_to(c.out)) for f in c.out.rglob('*') if f.is_file()),
                             ['qlog-aiomoqt-pub/x.qlog.gz', 'src0.pcap.gz', 'srt-snd.json'])
            self.assertEqual(gzip.open(c.out / 'src0.pcap.gz').read(), b'pcap')

    def test_cross_servers_and_clients(self):
        c = self.cell('bloat-cable')
        servers = [p for p in c.helpers() if p.name.startswith('cross-srv')]
        self.assertEqual([(p.name, p.ns, p.cmd) for p in servers],
                         [('cross-srv1', 'dst', 'iperf3 -s -p 5201 -J --logfile /out/cross-srv1.json')])
        on, off = (c.cross_handlers('/run', '/bin')[k] for k in ('cross_on', 'cross_off'))
        rec = on(dict(name='tcp-upload#2', port=5201, proto='tcp', load=None, streams=2, cc='cubic', for_s=20))
        proc = c.prov.started[-1]
        self.assertEqual((proc.name, proc.ns), ('cross-tcp-upload-2', 'src'))
        self.assertEqual(proc.cmd, 'iperf3 -c 10.79.2.10 -p 5201 -t 20 -i 1 -J --connect-timeout 3000 '
                                   '--logfile /out/cross-tcp-upload-2.json -P 2 -C cubic')
        self.assertEqual(rec['action'], 'cross_on')
        off(dict(name='tcp-upload#2', port=5201))
        self.assertEqual(c.prov.stopped, [(['mbc-r001-cross-tcp-upload-2'], 'INT')])
        on(dict(name='u', port=5202, proto='udp', load=0.5, streams=1, cc=None, for_s=5))
        self.assertTrue(c.prov.started[-1].cmd.endswith('-u -l 1200 -b 10319148'))
        self.assertFalse(any(p.name.startswith('cross') for p in self.cell('transcontinental').helpers()))


class Calibration(unittest.TestCase):
    def test_spread_grows_with_burstiness(self):
        bursty = profiles.load('intercontinental-bad').forward
        random = profiles.parse(dict(id='R', forward=dict(loss={'random': 2.952})), 't').forward
        self.assertGreater(calibrate.ge_sigma_pct(bursty, 40000), 3 * calibrate.ge_sigma_pct(random, 40000))
        self.assertEqual(calibrate.ge_sigma_pct(profiles.load('lan').forward, 1000), 0.0)

    def test_analyse(self):
        with tempfile.TemporaryDirectory() as d:
            run = Path(d)
            sent = 1000
            lost = {10, 11, 500}
            with open(run / 'probe-echo.csv', 'w') as f:
                f.write('seq,t_send_ns,t_recv_ns,t_user_ns\n')
                order = [s for s in range(sent) if s not in lost]
                order[100], order[101] = order[101], order[100]
                for s in order:
                    f.write(f'{s},{s * 1000000},{s * 1000000 + 40_500_000},0\n')
            with open(run / 'probe-send.csv', 'w') as f:
                f.write('seq,t_send_ns,t_echo_ns\n')
                for s in range(sent):
                    if s not in lost:
                        f.write(f'{s},{s * 1000000},{s * 1000000 + 81_000_000}\n')
                f.write(f'# sent {sent}\n')
            r = calibrate.analyse(run, profiles.load('transcontinental'), 1900, 1)
        self.assertAlmostEqual(r['fwd_loss_pct'], 0.3)
        self.assertEqual(r['rev_loss_pct'], 0.0)
        self.assertEqual(r['reorder_events'], 1)
        self.assertEqual(r['owd_ms']['p50'], 40.5)
        self.assertTrue(r['ok_delay'])


if __name__ == '__main__':
    unittest.main()


class Tiers(unittest.TestCase):
    def test_30fps_tiers_keep_rate_and_gop(self):
        for name, size in (('h264-720p30', '1280x720'), ('h264-1080p30', '1920x1080')):
            t = sources.TIERS[name]
            args = t.ffmpeg_args(120)
            self.assertIn(f'testsrc2=size={size}:rate=30', args)
            self.assertEqual(args[args.index('-g') + 1], '60')
            self.assertEqual(args[args.index('-keyint_min') + 1], '60')
            self.assertLess(int(args[args.index('-b:v') + 1].rstrip('k')) * 1000 + 192_000, t.mux_bps)
        old = sources.TIERS['h264-20m'].ffmpeg_args(60)
        self.assertIn('testsrc2=size=1920x1080:rate=25', old)
        self.assertEqual(old[old.index('-g') + 1], '25')
