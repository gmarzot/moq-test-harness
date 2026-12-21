"""Contribution runs with a router VM (wan) between src and dst: spec, commands, emulator and report."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import config  # noqa: E402
from contrib import calibrate, cli, emu, profiles, report, spec, topology  # noqa: E402
from contrib import vm as contrib_vm  # noqa: E402

SRC, DST = '10.42.1.10', '10.42.2.20'


def data(*extra):
    return dict(provider='oci', contribution=dict(stack_dir='mbc'),
                nodes=[dict(name='src', host='u@src', address=SRC), dict(name='dst', host='u@dst', address=DST), *extra])


WAN = dict(name='wan', host='u@router')


def paths():
    return topology.RouterPaths(SRC, DST, lambda ns: dict(src='ens3', dst='enp1s0')[ns], lambda ns: dict(src='ens3', dst='enp1s0')[ns])


class Router(unittest.TestCase):
    def test_a_wan_node_is_optional_and_needs_a_host(self):
        self.assertFalse(contrib_vm.VmContrib(spec.Deployment('c', data(), 'c')).routed)
        prov = contrib_vm.VmContrib(spec.Deployment('c', data(WAN), 'c'))
        self.assertEqual(list(prov.nodes), ['src', 'wan', 'dst'])
        self.assertIsInstance(prov.paths, topology.RouterPaths)
        self.assertIsInstance(prov.emulator(20e6), emu.RouterEmulator)
        with self.assertRaises(config.ConfigError):
            spec.Deployment('c', data(dict(name='wan')), 'c')

    def test_a_router_on_one_interface_is_refused(self):
        prov = contrib_vm.VmContrib(spec.Deployment('c', data(WAN), 'c'))
        prov.nodes['wan'].host = SimpleNamespace(target='x', sh=lambda s, **k: SimpleNamespace(stdout='10.0.0.1 dev ens3 src x', returncode=0))
        with self.assertRaises(contrib_vm.FabricError):
            prov.leg('dst')

    def test_the_endpoints_keep_their_offloads_and_the_router_drops_its_own(self):
        cmds = cli.render_vm(spec.Deployment('c', data(WAN), 'c'))
        for ns in ('src', 'dst'):
            text = '\n'.join(cmds[ns])
            self.assertNotIn('ethtool', text)
            self.assertNotIn('ifb', text)
            self.assertIn('mbcmc0', text)
        wan = '\n'.join(cmds['wan'])
        self.assertIn('ethtool -K <leg to dst> gro off lro off gso off', wan)
        self.assertIn('rx-udp-gro-forwarding off', wan)
        self.assertIn(f'tc filter add dev <leg to dst> parent 100: protocol ip prio 1 flower src_ip {SRC} dst_ip {DST} classid 100:1', wan)
        self.assertIn(f'tc filter add dev <leg to src> parent 100: protocol ip prio 1 flower src_ip {DST} dst_ip {SRC} classid 100:1', wan)

    def test_trees_hang_under_the_lanes_class_on_the_leg_they_leave_by(self):
        ran = []
        e = emu.RouterEmulator(paths(), lambda cmd: ran.append(cmd) or (0, '{"nftables": []}' if 'nft -j' in cmd else ''), 20e6)
        e.build(profiles.load('bloat-cellular'))
        text = '\n'.join(ran)
        self.assertIn('tc qdisc add dev enp1s0 parent 100:1 handle 1: netem', text)
        self.assertIn('tc qdisc add dev enp1s0 parent 1:1 handle 20: tbf', text)
        self.assertIn('tc qdisc add dev ens3 parent 100:1 handle 1: netem', text)
        self.assertNotIn(' root ', text)
        self.assertIn('iifname "ens3" oifname "enp1s0" counter comment "fwd0"', text)
        self.assertIn('tc qdisc change dev enp1s0 parent 100:1 handle 1: netem', e.command('delay', dict(direction='fwd', delta_ms=5)))
        e.clear()
        self.assertIn('tc qdisc del dev enp1s0 parent 100:1', ran[-1])
        self.assertFalse(e.anchored)

    def test_both_captures_are_taken_on_the_router(self):
        self.assertEqual(paths().captures(), [[('src', 'wan', 'ens3'), ('dst', 'wan', 'enp1s0')]])
        plain = topology.VmPaths(SRC, DST, lambda ns: 'ens3')
        self.assertEqual(plain.captures(), [[('src', 'src', 'ens3'), ('dst', 'dst', 'mbcf0')]])

    def test_the_report_names_directions_by_link_not_by_device(self):
        q = dict(kind='netem', handle='1:', packets=90, drops=10)
        meta = dict(topology=dict(links=paths().links), emulator_final=dict(qdisc=[dict(q, dev='enp1s0'), dict(q, dev='ens3')],
                                                                         nft={'cross-fwd0': dict(packets=5)}))
        got = report.impairment(meta, Path('/nonexistent'))
        self.assertEqual((got['fwd0']['offered'], got['fwd0']['cross_packets'], got['rev0']['offered']), (100, 5, 100))

    def test_a_busy_router_marks_the_run(self):
        def sample(busy, idle):
            return dict(t=busy + idle, stat=[[busy, 0, 0, idle, 0, 0, 0, 0]], softnet_dropped=0, links={})
        meta = dict(path=dict(start=dict(router=sample(0, 0)), end=dict(router=sample(90, 10))))
        self.assertTrue(report.router_use(meta)['limited'])
        self.assertIsNone(report.router_use(dict(path=dict(start={}, end={}))))
        self.assertIsNone(report.router_use({}))

    def test_the_largest_load_is_the_largest_cap(self):
        test = dict(type='contribution', lanes=['srt'], source='mpeg2-20m', budgets_ms=[300])
        args = SimpleNamespace(only=None, lane=None, profile=None, repeats=None, variant=None)
        load = {p: cli.largest_load(SimpleNamespace(tests=[spec.Test(dict(test, profiles=p), 't', {})]), args)
                for p in (('bloat-cable',), ('clean-50',))}
        self.assertAlmostEqual(load[('bloat-cable',)], profiles.load('bloat-cable').forward.cap_bps(20e6))
        self.assertAlmostEqual(load[('clean-50',)], 2 * profiles.l2_bps(20e6))


class Host:
    """A node that answers route lookups, and says what lane its legs carry."""

    def __init__(self, routes, lane=''):
        self.target, self.routes, self.lane, self.cmds = 'x', routes, lane, []

    def sh(self, script, check=True, timeout=300, input=None):
        self.cmds.append(script)
        out = ''
        if script.startswith('printf %s'):
            out = '/home/u'
        elif script.startswith('ip -o route get'):
            dev = self.routes.get(script.split()[-1])
            out = f'x dev {dev} src y' if dev else 'unreachable'
        elif 'tc filter show' in script:
            out = self.lane
        return SimpleNamespace(stdout=out, stderr='', returncode=0)


def provider(lane='', legs=((SRC, 'ens3'), (DST, 'enp1s0'))):
    prov = contrib_vm.VmContrib(spec.Deployment('c', data(WAN), 'c'))
    prov.nodes['src'].host, prov.nodes['dst'].host = Host({DST: 'ens3'}), Host({SRC: 'enp1s0'})
    prov.nodes['wan'].host = Host(dict(legs), lane)
    return prov


class Down(unittest.TestCase):
    def test_another_deployments_lane_stops_up_and_survives_down(self):
        prov = provider(lane=f'{SRC}\n10.42.2.99\n')
        with self.assertRaisesRegex(contrib_vm.FabricError, '10.42.2.99'):
            prov.up()
        wan = '\n'.join(prov.nodes['wan'].host.cmds)
        self.assertNotIn('tc qdisc del', wan)
        self.assertNotIn('ethtool -K', wan)
        own = provider(lane=f'{SRC}\n{DST}\n')
        own.down()
        self.assertIn('tc qdisc del dev enp1s0 root', '\n'.join(own.nodes['wan'].host.cmds))

    def test_a_router_that_lost_a_leg_does_not_keep_dst_from_being_cleaned(self):
        prov = provider(legs=((SRC, 'ens3'),))
        with self.assertRaises(contrib_vm.FabricError):
            prov.down()
        self.assertIn('ip link del mbcmc0', '\n'.join(prov.nodes['dst'].host.cmds))

    def test_an_endpoint_also_loses_an_ifb_left_without_a_router(self):
        prov = provider()
        prov.down()
        self.assertIn('ip link del mbcf0', '\n'.join(prov.nodes['dst'].host.cmds))
        self.assertIn('mbcf0', prov.paths.leftover_cmd('enp1s0'))

    def test_an_older_record_is_compared_by_what_it_holds(self):
        prov = provider()
        node = prov.nodes['src']
        prov.interface = lambda *a: dict(offloads={'gro': 'on', 'rx-udp-gro-forwarding': 'off'}, mtu=9000)
        real = node.host.sh
        node.host.sh = lambda s, **k: (SimpleNamespace(stdout='{"offloads": {"gro": "on"}, "mtu": 9000}', stderr='', returncode=0)
                                       if s.startswith('cat ') else real(s, **k))
        prov.restore(node, 'ens3')
        self.assertTrue(node.host.cmds[-1].startswith('rm -f'))


class Calibration(unittest.TestCase):
    def test_two_hosts_stamp_the_wall_clock(self):
        started = []
        prov = SimpleNamespace(paths=paths(), start=lambda p, *a: started.append(p.cmd) or p.name, stop=lambda *a, **k: None,
                               state=lambda n: {})
        calibrate.probe(prov, '/r', '/b', '01', 'probe', 100, 0)
        self.assertTrue(all(' --wall' in c for c in started), started)


if __name__ == '__main__':
    unittest.main()
