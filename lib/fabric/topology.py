"""Topology shapes, link lists, dial direction, hop counts and addressing for a relay fabric.

A topology is a set of undirected links between relay nodes named in `order`.
Each link is dialed from one side only: the node earlier in `order` dials.
"""
from collections import deque
import ipaddress
import math
import random

SHAPES = {'line', 'star', 'ring', 'full', 'custom', 'ladder', 'grid', 'tree', 'random'}
LINK_PREFIXES = (24, 26, 28)


class TopologyError(ValueError):
    """A topology that cannot be built, and why."""


def links(shape, order, hub=None, custom=(), seed=1, degree=3):
    """Links of a shape over the nodes in order, each as (dialer, listener); seed and degree shape random."""
    order = list(order)
    if len(order) < 2:
        raise TopologyError('a fabric needs at least two relays')
    if len(set(order)) != len(order):
        raise TopologyError(f'order repeats a node: {order}')
    if shape not in SHAPES:
        raise TopologyError(f'topology must be one of {", ".join(sorted(SHAPES))}, not {shape!r}')
    if shape == 'line':
        pairs = list(zip(order, order[1:]))
    elif shape == 'ring':
        if len(order) < 3:
            raise TopologyError('a ring needs at least three relays')
        pairs = list(zip(order, order[1:])) + [(order[-1], order[0])]
    elif shape == 'star':
        hub = hub or order[0]
        if hub not in order:
            raise TopologyError(f'hub {hub!r} is not in order')
        pairs = [(hub, n) for n in order if n != hub]
    elif shape == 'full':
        pairs = [(a, b) for i, a in enumerate(order) for b in order[i + 1:]]
    elif shape == 'ladder':
        if len(order) < 4 or len(order) % 2:
            raise TopologyError('a ladder needs an even number of relays, at least four')
        top, bottom = order[:len(order) // 2], order[len(order) // 2:]
        pairs = list(zip(top, top[1:])) + list(zip(bottom, bottom[1:])) + list(zip(top, bottom))
    elif shape == 'grid':
        if len(order) < 4:
            raise TopologyError('a grid needs at least four relays')
        cols = math.ceil(math.sqrt(len(order)))
        pairs = [(order[i], order[i + 1]) for i in range(len(order) - 1) if (i + 1) % cols]
        pairs += [(order[i], order[i + cols]) for i in range(len(order) - cols)]
    elif shape == 'tree':
        pairs = [(order[(i - 1) // 2], order[i]) for i in range(1, len(order))]
    elif shape == 'random':
        pairs = random_regular(order, degree, seed)
    else:
        pairs = [tuple(p) for p in custom]
        if not pairs:
            raise TopologyError('a custom topology needs links')
    return normalize(pairs, order)


def random_regular(order, degree, seed):
    """A connected degree-regular graph over order, fixed by seed on every Python version: stubs are paired
    with Random.random() alone, restarting when no valid pair is left."""
    n = len(order)
    if not isinstance(degree, int) or isinstance(degree, bool) or not 2 <= degree < n or n * degree % 2:
        raise TopologyError(f'a random topology needs a degree from 2 to {n - 1} with relays × degree even, '
                            f'not {degree!r} over {n} relays')
    if not isinstance(seed, int) or isinstance(seed, bool):
        raise TopologyError(f'a random topology\'s seed is an integer, not {seed!r}')
    rng = random.Random(seed)
    for _ in range(1000):
        stubs = [m for m in order for _ in range(degree)]
        pairs = set()
        while stubs:
            for _ in range(100):
                i, j = int(rng.random() * len(stubs)), int(rng.random() * len(stubs))
                a, b = stubs[i], stubs[j]
                if a != b and (a, b) not in pairs and (b, a) not in pairs:
                    break
            else:
                break
            for k in sorted((i, j), reverse=True):
                stubs.pop(k)
            pairs.add((a, b))
        if not stubs and connected(pairs, order):
            return list(pairs)
    raise TopologyError(f'no connected {degree}-regular graph over {n} relays from seed {seed}')


def normalize(pairs, order):
    """Pairs as (dialer, listener), sorted by position in order, without duplicates."""
    pos = {n: i for i, n in enumerate(order)}
    out = set()
    for pair in pairs:
        if len(pair) != 2 or pair[0] == pair[1]:
            raise TopologyError(f'a link joins two different nodes, not {pair!r}')
        for n in pair:
            if n not in pos:
                raise TopologyError(f'link {pair!r} names {n!r}, which is not in order')
        a, b = sorted(pair, key=pos.get)
        out.add((a, b))
    return sorted(out, key=lambda p: (pos[p[0]], pos[p[1]]))


def dialer(a, b, order, dialers=()):
    """Which end dials the link a-b: the one an override names, else the earlier in order."""
    for d, listener in dialers:
        if {d, listener} == {a, b}:
            return d
    first, _ = normalize([(a, b)], order)[0]
    return first


def dial_lists(link_list, order, dialers=()):
    """The peers each node dials: an override's dialer, else every link's earlier node."""
    out = {n: [] for n in order}
    for a, b in normalize(link_list, order):
        d = dialer(a, b, order, dialers)
        out[d].append(b if d == a else a)
    return out


def hops(link_list, source):
    """Hop count from source to every node it can reach."""
    adj = {}
    for a, b in link_list:
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
    dist, queue = {source: 0}, deque([source])
    while queue:
        n = queue.popleft()
        for m in sorted(adj.get(n, ())):
            if m not in dist:
                dist[m] = dist[n] + 1
                queue.append(m)
    return dist


def connected(link_list, order):
    return set(hops(link_list, order[0])) == set(order)


def has_cycle(link_list, order):
    parent = {n: n for n in order}

    def root(n):
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n
    for a, b in normalize(link_list, order):
        ra, rb = root(a), root(b)
        if ra == rb:
            return True
        parent[ra] = rb
    return False


def resolve(name, order):
    """A node by name, or by role: ingest (first), egress (last), transit (second of three or more)."""
    if name in order:
        return name
    if name == 'ingest':
        return order[0]
    if name == 'egress':
        return order[-1]
    if name == 'transit' and len(order) >= 3:
        return order[1]
    raise TopologyError(f'{name!r} is neither a node nor ingest, egress or transit')


def addressing(order, clients, subnet='10.77.0.0/16', wire=None, link_prefix=24):
    """Static addresses: one access network for clients and relays, one link network (/24, /26 or /28 by
    link_prefix) per wired relay pair.

    wire is the set of pairs that get a link network, by default every pair, so a
    link can be added at runtime. Returns {'access': {...}, 'links': {(a, b): {...}}}.
    """
    net = ipaddress.ip_network(subnet)
    if net.prefixlen > 16:
        raise TopologyError(f'subnet {subnet} must be a /16 or larger')
    if link_prefix not in LINK_PREFIXES or isinstance(link_prefix, bool):
        raise TopologyError(f'link_prefix must be 24, 26 or 28, not {link_prefix!r}')
    base = int(net.network_address)
    access = {'subnet': f'{ipaddress.ip_address(base)}/24', 'hosts': {}}
    for i, c in enumerate(clients):
        access['hosts'][c] = str(ipaddress.ip_address(base + 10 + i))
    for i, r in enumerate(order):
        access['hosts'][r] = str(ipaddress.ip_address(base + 101 + i))
    pairs = normalize(wire if wire is not None else links('full', order), order)
    size = 1 << (32 - link_prefix)
    limit = 250 * (256 // size)
    if len(pairs) > limit:
        raise TopologyError(f'too many link networks for one /16: {len(pairs)}, at most {limit} '
                            f'/{link_prefix} networks')
    # Link networks fill x.y.1.0 to x.y.250.255; Docker holds .1 of each as its gateway.
    ends = (11, 12) if size >= 64 else (2, 3)
    out = {}
    for k, (a, b) in enumerate(pairs):
        first = base + 256 + k * size
        out[(a, b)] = {'name': f'l-{a}-{b}', 'subnet': f'{ipaddress.ip_address(first)}/{link_prefix}',
                       a: str(ipaddress.ip_address(first + ends[0])), b: str(ipaddress.ip_address(first + ends[1]))}
    return {'access': access, 'links': out}


def link_address(addr, a, b, of):
    """The address `of` (a or b) holds on the link network joining a and b."""
    for pair, link in addr['links'].items():
        if set(pair) == {a, b}:
            return link[of]
    raise TopologyError(f'no link network joins {a} and {b}')
