"""moqbench router: deployment role, host list, generated commands and what a run did to the router."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import config  # noqa: E402
import inventory  # noqa: E402
import router  # noqa: E402


def deployment(*extra, provider='oci', **over):
    nodes = [dict(name='relay', instance='VM.Standard.E6.Flex', ocpus=8, roles=['relay']),
             dict(name='load', instance='VM.Standard.E6.Flex', ocpus=4, roles=['subscriber']), *extra]
    return config.Deployment('r', dict(provider=provider, nodes=nodes, **over))


ROUTER = dict(name='router', instance='VM.Standard.E6.Flex', ocpus=16, memory_gb=32, roles=['router'])


class Role(unittest.TestCase):
    def test_tfvars_name_the_router_only_when_there_is_one(self):
        out = deployment(ROUTER).tfvars()
        self.assertEqual({k: v for k, v in out.items() if k.startswith('router')},
                         dict(router_count=1, router_shape='VM.Standard.E6.Flex', router_ocpus=16, router_memory_gb=32))
        self.assertFalse([k for k in deployment().tfvars() if k.startswith('router')])

    def test_the_router_is_no_load_node(self):
        self.assertEqual([n['name'] for n in deployment(ROUTER).load_nodes], ['load'])

    def test_rejects(self):
        for nodes, over in (([dict(ROUTER, ocpus=6)], {}), ([dict(ROUTER, roles=['router', 'probe'])], {}),
                            ([ROUTER, dict(ROUTER, name='router2')], {}), ([ROUTER], dict(provider='aws'))):
            with self.subTest(nodes=nodes, over=over), self.assertRaises(config.ConfigError):
                deployment(*nodes, **over)

    def test_host_list(self):
        def out(**kw):
            return {k: {'value': v} for k, v in kw.items()}
        outputs = out(relay_public_ips=['203.0.113.1'], relay_private_ips=['10.42.1.10'], client_public_ips=['203.0.113.2'],
                      client_private_ips=['10.42.1.20'], router_public_ips=['203.0.113.3'], router_private_ips=['10.42.3.5'],
                      router_far_ips=['10.42.2.5'], client_far_ips=['10.42.2.20'], ssh_key_file='/k', instance_ids=['a', 'b', 'c'])
        inv = inventory.build(outputs, 'd', 'e', 'oci')
        self.assertEqual(inv['router'], dict(public='203.0.113.3', private='10.42.3.5', name='router', id='c', far='10.42.2.5'))
        self.assertEqual(inv['clients'][0]['far'], '10.42.2.20')
        plain = inventory.build({k: v for k, v in outputs.items() if not k.startswith(('router', 'client_far'))}, 'd', 'e', 'oci')
        self.assertNotIn('router', plain)
        self.assertNotIn('far', plain['clients'][0])
        with self.assertRaises(config.ConfigError):
            router.Router(plain)


class Commands(unittest.TestCase):
    def test_every_script_is_valid_shell(self):
        for script in (router.router_setup('10.42.2.5'), router.client_setup('10.42.2.20'),
                       router.client_path(['10.42.1.10'], 'router', '10.42.1.20'), router.impair_cmds(20), router.sample_cmd(['a', 'b']),
                       router.impair_cmds(5, 50, 60)):
            r = subprocess.run(['bash', '-n', '-c', script], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_client_reaches_every_relay_through_the_router_or_none(self):
        on = router.client_path(['10.42.1.10', '10.42.1.11'], 'router', '10.42.1.20')
        self.assertEqual(on.count('ip rule add to 10.42.1.1'), 2)
        self.assertEqual(on.count('ip rule add from 10.42.1.20 to 10.42.1.1'), 2, 'its primary address keeps its interface')
        self.assertNotIn('ip rule add', router.client_path(['10.42.1.10'], 'direct', '10.42.1.20'))

    def test_a_delay_sits_under_every_transmit_queue_and_a_rate_on_the_far_leg(self):
        delay = router.impair_cmds(delay_ms=20)
        self.assertEqual(delay.count('root handle 1: mq'), 2)
        self.assertEqual(delay.count('parent 1:$(printf %x $q) netem delay 20ms limit 1000000'), 2)
        self.assertEqual(delay.count('else sudo tc qdisc add dev'), 2, 'one transmit queue has no mq')
        both = router.impair_cmds(delay_ms=5, rate_mbit=1000, queue_ms=20)
        self.assertIn('tc qdisc add dev "$far" parent 1:1 handle 20: tbf rate 1000000000bit burst 125000 limit 2500000', both)
        self.assertEqual(both.count('tbf'), 1)
        self.assertIn('dev "$far" root handle 20: tbf', router.impair_cmds(rate_mbit=1000, queue_ms=20))
        self.assertNotIn('add', router.impair_cmds())

    def test_impairment_reads_each_setting_once(self):
        lines = ['qdisc mq 1: root ', 'qdisc netem a636: parent 1:4 limit 1000000 delay 20ms seed 28',
                 'qdisc netem a637: parent 1:3 limit 1000000 delay 20ms seed 29', 'qdisc fq_codel 0: parent 1:2 limit 10240p',
                 'qdisc tbf 20: parent 1:1 rate 50Mbit burst 6250b lat 59ms']
        self.assertEqual(router.impairment(lines), ['netem limit 1000000 delay 20ms', 'tbf rate 50Mbit burst 6250b lat 59ms'])


class Usage(unittest.TestCase):
    def sample(self, busy, idle, dropped=0, soft=0, t=100, packets=0):
        link = dict.fromkeys(('rx_packets', 'rx_bytes', 'tx_packets', 'tx_bytes', 'rx_dropped', 'tx_dropped',
                              'rx_missed_errors', 'rx_errors', 'tx_errors'), 0)
        return dict(t=t, stat=[[b, 0, 0, i, 0, 0, 0, 0] for b, i in zip(busy, idle)], softnet_dropped=soft,
                    links={'e0': dict(link, rx_missed_errors=dropped, rx_packets=packets)})

    def test_a_busy_core_or_a_drop_marks_the_router(self):
        zero = self.sample([0, 0], [0, 0], t=0)
        quiet = router.usage(zero, self.sample([10, 50], [90, 50]))
        self.assertEqual((quiet['busiest_cpu_pct'], quiet['cpu_pct'], quiet['limited']), (50.0, 30.0, False))
        self.assertTrue(router.usage(zero, self.sample([80, 0], [20, 100]))['limited'])
        self.assertTrue(router.usage(zero, self.sample([1, 1], [99, 99], dropped=20, packets=100000))['limited'])
        self.assertTrue(router.usage(zero, self.sample([1, 1], [99, 99], soft=20, packets=100000))['limited'])
        stray = router.usage(zero, self.sample([1, 1], [99, 99], dropped=2, packets=8000))
        self.assertEqual((stray['dropped'], stray['limited']), (2, False))

    def test_busy_is_wall_time_less_idle_not_the_ticks(self):
        """A forwarding CPU: 40 of 100 ticks not idle, one of them seen as busy."""
        use = router.usage(self.sample([0], [0], t=0), self.sample([1], [60]))
        self.assertEqual(use['busiest_cpu_pct'], 40.0)

    def test_the_verdict_says_whose_limit_it_was(self):
        quiet, busy = dict(limited=False), dict(limited=True)
        ok = (1.5, 0.0, 0)
        self.assertIsNone(router.judge(1, dict(a=ok, b=ok), quiet))
        self.assertIsNone(router.judge(1, dict(a=(1.5, 0.0124, 1), b=ok), quiet), 'one packet of 8,000')
        self.assertIn('did not count', router.judge(1, dict(a=(1.5, 0.5, 700), b=ok), quiet))
        self.assertIn('runs out of CPU', router.judge(1, dict(a=ok, b=ok), busy))
        self.assertIn('measured host', router.judge(4, dict(a=(3.9, 0.0, 0), b=(6.0, 0.0, 0)), quiet))

    def test_iperf_counts_what_arrived(self):
        doc = dict(end=dict(sum_received=dict(packets=100000, lost_packets=1000, seconds=1.0),
                            sum_received_bidir_reverse=dict(packets=50000, lost_packets=0, seconds=1.0)))
        got = router.iperf_result(json.loads(json.dumps(doc)))
        self.assertAlmostEqual(got['to clients'][0], 99000 * 1442 * 8 / 1e9)
        self.assertEqual((got['to clients'][1], got['to relays'][1]), (1.0, 0.0))
        self.assertEqual(router.iperf_result(doc, (1000, 0))['to clients'][1], 0.0, 'dropped by the receiving socket, after the router')


if __name__ == '__main__':
    unittest.main()
