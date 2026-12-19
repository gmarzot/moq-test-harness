"""Mesh topologies (ladder, grid, tree, random) and link networks smaller than a /24."""
import ipaddress
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
from fabric import topology  # noqa: E402


def nodes(n):
    return [f'r{i}' for i in range(1, n + 1)]


def degrees(link_list):
    out = {}
    for a, b in link_list:
        out[a] = out.get(a, 0) + 1
        out[b] = out.get(b, 0) + 1
    return out


class Shapes(unittest.TestCase):
    def test_ladder(self):
        self.assertEqual(topology.links('ladder', list('abcdef')),
                         [('a', 'b'), ('a', 'd'), ('b', 'c'), ('b', 'e'), ('c', 'f'), ('d', 'e'), ('e', 'f')])
        self.assertEqual({frozenset(p) for p in topology.links('ladder', list('abcd'))},
                         {frozenset(p) for p in topology.links('ring', list('abdc'))})
        for n in (8, 12):
            self.assertEqual(len(topology.links('ladder', nodes(n))), 3 * n // 2 - 2)
        for n in (2, 3, 5):
            with self.subTest(n=n), self.assertRaisesRegex(topology.TopologyError, 'even number'):
                topology.links('ladder', nodes(n))

    def test_grid(self):
        self.assertEqual(topology.links('grid', list('abcde')),
                         [('a', 'b'), ('a', 'd'), ('b', 'c'), ('b', 'e'), ('d', 'e')])
        for n, count in ((4, 4), (9, 12), (12, 17), (16, 24)):
            grid = topology.links('grid', nodes(n))
            self.assertEqual(len(grid), count)
            self.assertTrue(topology.connected(grid, nodes(n)))
        self.assertTrue(all(topology.connected(topology.links('grid', nodes(n)), nodes(n)) for n in range(4, 40)))
        with self.assertRaisesRegex(topology.TopologyError, 'grid'):
            topology.links('grid', nodes(3))

    def test_tree(self):
        self.assertEqual(topology.links('tree', list('abcdefg')),
                         [('a', 'b'), ('a', 'c'), ('b', 'd'), ('b', 'e'), ('c', 'f'), ('c', 'g')])
        for n in range(2, 20):
            tree = topology.links('tree', nodes(n))
            self.assertEqual(len(tree), n - 1)
            self.assertTrue(topology.connected(tree, nodes(n)))
            self.assertFalse(topology.has_cycle(tree, nodes(n)))
            self.assertLessEqual(max(degrees(tree).values()), 3)

    def test_random_is_regular_connected_and_seeded(self):
        for n, d in ((4, 3), (6, 3), (8, 3), (10, 3), (16, 3), (32, 3), (12, 4), (7, 2), (20, 6)):
            with self.subTest(n=n, d=d):
                graph = topology.links('random', nodes(n), degree=d)
                self.assertEqual(set(degrees(graph).values()), {d})
                self.assertEqual(len(graph), n * d // 2)
                self.assertTrue(topology.connected(graph, nodes(n)))
                self.assertEqual(graph, topology.links('random', nodes(n), degree=d))
        self.assertNotEqual(topology.links('random', nodes(10)), topology.links('random', nodes(10), seed=2))
        self.assertEqual(topology.links('random', nodes(8)),
                         [('r1', 'r2'), ('r1', 'r4'), ('r1', 'r6'), ('r2', 'r4'), ('r2', 'r5'), ('r3', 'r5'),
                          ('r3', 'r6'), ('r3', 'r7'), ('r4', 'r7'), ('r5', 'r8'), ('r6', 'r8'), ('r7', 'r8')])

    def test_random_rejects(self):
        for kw in (dict(degree=3, order=nodes(5)), dict(degree=4, order=nodes(4)), dict(degree=1, order=nodes(4)),
                   dict(degree=True, order=nodes(4)), dict(degree=2.0, order=nodes(4))):
            with self.subTest(kw=kw), self.assertRaisesRegex(topology.TopologyError, 'degree from 2'):
                topology.links('random', kw['order'], degree=kw['degree'])
        with self.assertRaisesRegex(topology.TopologyError, 'seed is an integer'):
            topology.links('random', nodes(4), seed='x')

    def test_shapes_are_known(self):
        self.assertLessEqual({'ladder', 'grid', 'tree', 'random'}, topology.SHAPES)
        with self.assertRaisesRegex(topology.TopologyError, 'ladder'):
            topology.links('hypercube', nodes(4))


class Addressing(unittest.TestCase):
    def check(self, addr, prefix):
        """Every link network is a /prefix inside the /16, apart from the access /24 and the others, with both
        ends inside it and clear of its gateway."""
        access = ipaddress.ip_network(addr['access']['subnet'])
        nets = []
        for pair, link in addr['links'].items():
            net = ipaddress.ip_network(link['subnet'])
            self.assertEqual(net.prefixlen, prefix)
            self.assertFalse(net.overlaps(access))
            self.assertTrue(net.subnet_of(ipaddress.ip_network('10.77.0.0/16')))
            for n in pair:
                ip = ipaddress.ip_address(link[n])
                self.assertIn(ip, net)
                self.assertNotIn(ip, (net.network_address, net.network_address + 1, net.broadcast_address))
            nets.append(net)
        self.assertFalse(any(a.overlaps(b) for i, a in enumerate(nets) for b in nets[i + 1:]))

    def test_24_is_unchanged(self):
        order = nodes(6)
        addr = topology.addressing(order, ['client'])
        self.assertEqual(addr, topology.addressing(order, ['client'], link_prefix=24))
        self.assertEqual(addr['links'][('r1', 'r2')], {'name': 'l-r1-r2', 'subnet': '10.77.1.0/24',
                                                       'r1': '10.77.1.11', 'r2': '10.77.1.12'})
        self.assertEqual(addr['links'][('r5', 'r6')]['subnet'], '10.77.15.0/24')
        self.check(addr, 24)

    def test_26_and_28(self):
        order = ['a', 'b', 'c']
        addr = topology.addressing(order, ['client'], link_prefix=26)
        self.assertEqual(addr['links'][('a', 'c')], {'name': 'l-a-c', 'subnet': '10.77.1.64/26',
                                                     'a': '10.77.1.75', 'c': '10.77.1.76'})
        addr = topology.addressing(order, ['client'], link_prefix=28)
        self.assertEqual(addr['links'][('b', 'c')], {'name': 'l-b-c', 'subnet': '10.77.1.32/28',
                                                     'b': '10.77.1.34', 'c': '10.77.1.35'})
        for prefix in (24, 26, 28):
            self.check(topology.addressing(nodes(12), ['client'], link_prefix=prefix), prefix)

    def test_limits(self):
        for prefix, limit in ((24, 250), (26, 1000), (28, 4000)):
            with self.subTest(prefix=prefix):
                order = nodes(90)
                pairs = topology.links('full', order)[:limit + 1]
                addr = topology.addressing(order, [], wire=pairs[:limit], link_prefix=prefix)
                last = ipaddress.ip_network(addr['links'][pairs[limit - 1]]['subnet'])
                self.assertEqual(str(last.broadcast_address), '10.77.250.255')
                with self.assertRaisesRegex(topology.TopologyError, f'at most {limit} /{prefix}'):
                    topology.addressing(order, [], wire=pairs, link_prefix=prefix)
        for prefix in (25, 30, '24', True):
            with self.subTest(prefix=prefix), self.assertRaisesRegex(topology.TopologyError, 'link_prefix'):
                topology.addressing(nodes(3), [], link_prefix=prefix)


if __name__ == '__main__':
    unittest.main()
