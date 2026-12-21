"""Deployments, suites and plans: load, validate, and resolve into sweep points.

A deployment says what hardware exists and what each node does. A suite says
which tests to run, with no hardware in it. A plan pairs them with the relays,
builds and tuning of one series, and is what `moqbench run` executes.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import string
import tomllib

ROOT = Path(__file__).resolve().parents[1]
ROLES = {'relay', 'subscriber', 'publisher', 'probe', 'peer', 'router'}
PROVIDERS = {'aws', 'oci', 'static', 'docker'}
TOOLS = {'aiomoqt': 'aio', 'moqperf': 'mp'}
TEST_TYPES = {'capacity': 'ramp until the latency SLO is crossed',
              'ceiling': 'ramp past the SLO to the egress plateau',
              'fabric': 'a scenario on a relay fabric (moqbench fabric run)'}
BUILDS = {'pgo', 'reg'}
# Relays built from source on the relay host, and the plan's builds key for each one's git ref.
SOURCE_RELAYS = {'moqdev': 'moqdev', 'cf': 'moq_rs', 'aiomoqt': 'aiomoqt'}
# Source relays that provisioning installs with the load tools, so no relay-build.sh step.
PROVISIONED_RELAYS = {'aiomoqt'}
# moq-rs closes the moqperf publisher's session at moxygen's 30 s keepalive.
UNSUPPORTED = {('moqperf', 'cf')}
GENERATED = '# Written by moqbench from deployments/'

# Settings a test can set, the environment variable each becomes, and its default.
SETTINGS = {
    'draft': ('DRAFT', 18), 'step_subs': ('STEP_SUBS', 250), 'join_s': ('JOIN', 10), 'stagger_s': ('STAGGER', 0.02),
    'shortfall': ('SHORTFALL', 0.7), 'delivery_timeout_ms': ('DELIVERY_TIMEOUT', 500), 'mp_threads': ('MP_THREADS', 32),
    'mp_ramp': ('MP_RAMP', 64), 'moqx_send': ('MOQX_SEND', 16), 'moqx_recv': ('MOQX_RECV', 256), 'moqx_gro': ('MOQX_GRO', ''),
    'aiomoqt_env': ('AIOMOQT_ENV', ''),
    'aiomoqt_extra': ('AIOMOQT_EXTRA', ''), 'stop_at_ceiling': ('STOP_AT_CEILING', 0),
    'relay_cpus': ('RELAY_CPUS', ''), 'aiomoqt_workers': ('AIOMOQT_WORKERS', ''),
    'aiomoqt_relay_args': ('AIOMOQT_RELAY_ARGS', ''), 'aiomoqt_relay_env': ('AIOMOQT_RELAY_ENV', ''),
    'moqx_stack': ('MOQX_STACK', 'mvfst'), 'hold_s': ('HOLD', 0), 'confirm_s': ('CONFIRM', 30),
    'join_search': ('JOIN_SEARCH', ''), 'join_max': ('JOIN_MAX', ''), 'searcher_subs': ('SEARCHER_SUBS', ''),
    'join_bound_ms': ('JOIN_BOUND', 1000), 'trial_gap_s': ('TRIAL_GAP', 5), 'base_s': ('BASE_S', 45),
    'join_rate': ('JOIN_RATE', ''), 'join_rate_s': ('JOIN_RATE_S', 30), 'join_rate_max': ('JOIN_RATE_MAX', ''),
}


class ConfigError(Exception):
    """A file that cannot be used, and why."""


def read_toml(path):
    try:
        return tomllib.loads(Path(path).read_text())
    except OSError as exc:
        raise ConfigError(f'{path}: {exc.strerror}') from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f'{path}: {exc}') from exc


def config_dirs(root=ROOT):
    """Folders holding deployments/, suites/ and plans/: each MOQBENCH_CONFIG folder in order, then root."""
    extra = [Path(p).expanduser() for p in os.environ.get('MOQBENCH_CONFIG', '').split(os.pathsep) if p]
    return [*extra, Path(root)]


def find(kind, names, root=ROOT):
    """The first <folder>/<kind>/<name> over config_dirs(root), trying names in order in each folder; None if absent."""
    for folder in config_dirs(root):
        for name in names:
            if (folder / kind / name).is_file():
                return folder / kind / name
    return None


def need(kind, names, root=ROOT):
    path = find(kind, names, root)
    if path is None:
        raise ConfigError(f'no {kind}/{names[0]} in {", ".join(map(str, config_dirs(root)))}')
    return path


def shown(path, root=ROOT):
    """A config file's path, relative to root when it is inside it."""
    try:
        return str(Path(path).relative_to(root))
    except ValueError:
        return str(path)


def deployment_names(root=ROOT):
    """Every deployment over config_dirs(root), leaving out the account files."""
    names = set()
    for folder in config_dirs(root):
        for path in (folder / 'deployments').glob('*.toml'):
            name = path.stem.removesuffix('.local')
            if not (path.name.endswith('.local.toml') and name in PROVIDERS):
                names.add(name)
    return sorted(names)


def only_keys(where, data, allowed):
    unknown = set(data) - set(allowed)
    if unknown:
        raise ConfigError(f'{where}: unknown {", ".join(sorted(unknown))} (expected: {", ".join(sorted(allowed))})')


MAX_DELAY_MS = 10000


def delay_ms(value, positive=False):
    """True for a static link delay in milliseconds: a number from 0 (above 0 when positive) to MAX_DELAY_MS."""
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and (value > 0 if positive else value >= 0) and value <= MAX_DELAY_MS)


def positive_int(where, key, value):
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ConfigError(f'{where}: {key} must be a positive integer, not {value!r}')


class Fabric:
    """A deployment's [fabric] table: which relays peer, how, and with what images.

    adapter and image are defaults; a relay node's own adapter and image win.
    """
    KEYS = {'adapter', 'image', 'topology', 'order', 'hub', 'links', 'wire', 'subnet', 'threads',
            'check_interval_ms', 'draft', 'aiomoqt', 'aiopquic', 'lab_image', 'stack_dir', 'client_python',
            'dial', 'metrics', 'peer_pip', 'peer_command', 'peer_image', 'link_delay_ms', 'link_delays', 'clip',
            'player', 'viewer_address', 'moqx_api', 'scope_id'}
    ADAPTERS = {'moqx-peering', 'laps', 'aiomoqt-relay'}
    DEFAULT_IMAGES = {'moqx-peering': 'moqx-peering:latest'}
    # moqx's peering config and admin routes: peering.method and /peering, or the fabric block alone and /fabric.
    MOQX_APIS = ('peering', 'fabric')
    # Adapters whose relays take a session metric at startup.
    START_METRICS = {'moqx-peering'}
    # Adapters whose relays take a session metric once their links are up (peer.metric).
    RUNTIME_METRICS = {'aiomoqt-relay'}
    # Adapters whose relays take a node metric (node_metric) at startup.
    NODE_METRICS = {'moqx-peering', 'aiomoqt-relay'}
    # Adapters whose relays take extra arguments (relay_args).
    RELAY_ARGS = {'aiomoqt-relay'}
    DEFAULT_NODE_METRIC = 100
    PEER_COMMAND = 'moq-fabric-probe {peers} -p 0 --node-id {node} -t {seconds} -i 5 -o {output}'
    PEER_FIELDS = {'peers', 'node', 'seconds', 'output', 'namespace', 'track'}

    def __init__(self, data, relays, where, nodes=None):
        from fabric import topology
        only_keys(f'{where}: fabric', data, self.KEYS)
        self.nodes = nodes or {}
        # {relay: its host}: relays the harness does not run, which accept peers only.
        self.outside = {n: node['external'] for n, node in self.nodes.items() if 'external' in node}
        self.adapter = data.get('adapter', 'moqx-peering')
        if self.adapter not in self.ADAPTERS:
            raise ConfigError(f'{where}: fabric adapter must be one of {", ".join(sorted(self.ADAPTERS))}')
        self.image = data.get('image', self.DEFAULT_IMAGES.get(self.adapter))
        self.moqx_api = data.get('moqx_api', 'peering')
        if self.moqx_api not in self.MOQX_APIS:
            raise ConfigError(f'{where}: fabric moqx_api must be one of {", ".join(self.MOQX_APIS)}')
        self.scope_id = data.get('scope_id')
        if self.scope_id is not None:
            if type(self.scope_id) is not int or not 0 <= self.scope_id < 2**63:
                raise ConfigError(f'{where}: fabric scope_id must be a whole number, not {self.scope_id!r}')
            if self.moqx_api != 'fabric':
                raise ConfigError(f'{where}: fabric scope_id needs moqx_api = "fabric"')
        self.order = list(data.get('order') or relays)
        if sorted(self.order) != sorted(relays):
            raise ConfigError(f'{where}: fabric order must name every relay node once: {", ".join(relays)}')
        if all(n in self.outside for n in self.order):
            raise ConfigError(f'{where}: a fabric needs a relay the harness runs, not only outside ones')
        self.topology = data.get('topology', 'line')
        self.hub = data.get('hub')
        self.custom = [tuple(p) for p in data.get('links') or []]
        self.wire = data.get('wire', 'full')
        if self.wire not in ('full', 'topology'):
            raise ConfigError(f'{where}: fabric wire must be full (a network for every relay pair) or topology')
        self.subnet = data.get('subnet', '10.77.0.0/16')
        self.threads = data.get('threads', 2)
        self.check_interval_ms = data.get('check_interval_ms', 5000)
        self.draft = data.get('draft', 18)
        self.aiomoqt = data.get('aiomoqt', '0.15.0rc4')
        self.aiopquic = data.get('aiopquic', '0.8.0rc3')
        self.lab_image = data.get('lab_image') or f'moqbench-lab:{self.aiomoqt}-{self.aiopquic}'
        self.stack_dir = data.get('stack_dir', 'moqbench-fabric')
        self.client_python = data.get('client_python', 'Projects/aiomoqt/.venv/bin/python')
        self.peer_pip = data.get('peer_pip', 'git+https://github.com/gmarzot/aiomoqt@gmarzot-0.15.0')
        self.peer_command = data.get('peer_command', self.PEER_COMMAND)
        # An mp4 a video test publishes, the player page its links open, and where viewer_ports are published.
        self.clip = Path(data['clip']).expanduser() if data.get('clip') else None
        if self.clip is not None and not self.clip.is_absolute():
            self.clip = ROOT / self.clip
        self.player = data.get('player')
        self.viewer_address = data.get('viewer_address', '127.0.0.1')
        spec_id = hashlib.sha256(self.peer_pip.encode()).hexdigest()[:8]
        self.peer_image = data.get('peer_image') or f'moqbench-peer:{self.aiomoqt}-{self.aiopquic}-{spec_id}'
        for n in self.order:
            adapter = self.node_adapter(n)
            if adapter not in self.ADAPTERS:
                raise ConfigError(f'{where}: node {n}: adapter must be one of {", ".join(sorted(self.ADAPTERS))}')
            if n in self.outside:
                continue
            if not self.node_image(n):
                raise ConfigError(f'{where}: node {n}: a {adapter} relay needs an image')
            metric = self.nodes.get(n, {}).get('node_metric')
            if metric is not None:
                if adapter not in self.NODE_METRICS:
                    raise ConfigError(f'{where}: node {n}: a {adapter} relay takes no node_metric')
                if not isinstance(metric, int) or isinstance(metric, bool) or metric < 0:
                    raise ConfigError(f'{where}: node {n}: node_metric must be an integer of 0 or more')
            args = self.nodes.get(n, {}).get('relay_args')
            if args is not None:
                if adapter not in self.RELAY_ARGS:
                    raise ConfigError(f'{where}: node {n}: a {adapter} relay takes no relay_args')
                if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                    raise ConfigError(f'{where}: node {n}: relay_args must be a list of strings')
        self.peers = [name for name, node in self.nodes.items() if 'peer' in node.get('roles', [])]
        for name in self.peers:
            node = self.nodes[name]
            try:
                fields = {f for _, f, _, _ in string.Formatter().parse(node.get('command', self.peer_command)) if f}
                dials = [topology.resolve(d, self.order) for d in node.get('dials', ['ingest'])]
            except (topology.TopologyError, ValueError) as exc:
                raise ConfigError(f'{where}: peer node {name}: {exc}') from exc
            if fields - self.PEER_FIELDS:
                raise ConfigError(f'{where}: peer node {name}: command fields are {", ".join(sorted(self.PEER_FIELDS))}, '
                                  f'not {", ".join(sorted(fields - self.PEER_FIELDS))}')
            if not dials:
                raise ConfigError(f'{where}: peer node {name}: dials names no relay')
            far = sorted(set(dials) & set(self.outside))
            if far:
                raise ConfigError(f'{where}: peer node {name}: dials {", ".join(far)}, an outside relay; peer nodes '
                                  'dial the harness\'s relays only (without dials, the ingest relay, first in order)')
        self.dial_entries = []
        for pair in data.get('dial') or []:
            if (not isinstance(pair, list) or len(pair) != 2 or pair[0] == pair[1]
                    or any(n not in self.order for n in pair)):
                raise ConfigError(f'{where}: fabric dial entries are [dialer, listener] relay pairs, not {pair!r}')
            if pair[0] in self.outside:
                raise ConfigError(f'{where}: fabric dial [{pair[0]}, {pair[1]}]: {pair[0]} is an outside relay, '
                                  'which accepts peers only')
            self.dial_entries.append(tuple(pair))
        # The harness's relay dials each link to an outside relay.
        self.dialers = self.dial_entries + [(n, o) for n in self.order if n not in self.outside for o in self.outside]
        self.metrics = {}
        for entry in data.get('metrics') or []:
            if (not isinstance(entry, list) or len(entry) != 3 or any(n not in self.order for n in entry[:2])
                    or not isinstance(entry[2], int) or isinstance(entry[2], bool) or entry[2] < 0):
                raise ConfigError(f'{where}: fabric metrics entries are [node, peer, metric], not {entry!r}')
            if entry[0] in self.outside:
                raise ConfigError(f'{where}: fabric metrics [{entry[0]}, {entry[1]}]: {entry[0]} is an outside '
                                  'relay; its costs are set by whoever runs it')
            if self.node_adapter(entry[0]) not in self.START_METRICS | self.RUNTIME_METRICS:
                raise ConfigError(f'{where}: {entry[0]} is a {self.node_adapter(entry[0])} relay, which takes no '
                                  'session metric at startup; set it with a peer.metric event')
            self.metrics[(entry[0], entry[1])] = entry[2]
        self.link_delay_ms = data.get('link_delay_ms')
        if self.link_delay_ms is not None and not delay_ms(self.link_delay_ms, positive=True):
            raise ConfigError(f'{where}: fabric link_delay_ms must be a number of milliseconds above 0 and '
                              f'at most {MAX_DELAY_MS}, not {self.link_delay_ms!r}')
        self.link_delays = {}
        for entry in data.get('link_delays') or []:
            if (not isinstance(entry, list) or len(entry) != 3 or entry[0] == entry[1]
                    or any(n not in self.order for n in entry[:2]) or not delay_ms(entry[2])):
                raise ConfigError(f'{where}: fabric link_delays entries are [relay, relay, milliseconds], '
                                  f'at most {MAX_DELAY_MS}, not {entry!r}')
            pair = frozenset(entry[:2])
            if pair & set(self.outside):
                raise ConfigError(f'{where}: fabric link_delays [{entry[0]}, {entry[1]}] names an outside relay, '
                                  'whose links have their real delay')
            if pair in self.link_delays:
                raise ConfigError(f'{where}: fabric link_delays names {entry[0]}-{entry[1]} twice')
            self.link_delays[pair] = entry[2]
        for key in ('threads', 'check_interval_ms', 'draft'):
            positive_int(f'{where}: fabric', key, getattr(self, key))
        if self.check_interval_ms < 2000:
            raise ConfigError(f'{where}: fabric check_interval_ms must be at least 2000')
        try:
            self.links = topology.links(self.topology, self.order, self.hub, self.custom)
            topology.addressing(self.order, [], self.subnet, self.wired())
        except (topology.TopologyError, ValueError) as exc:
            raise ConfigError(f'{where}: fabric: {exc}') from exc
        self.check_links(self.links, where)

    def node_adapter(self, name):
        return self.nodes.get(name, {}).get('adapter', self.adapter)

    def node_image(self, name):
        """A relay's own image, else its adapter's: the fabric image, a default, or for aiomoqt-relay the peer image."""
        node = self.nodes.get(name, {})
        if 'image' in node:
            return node['image']
        adapter = self.node_adapter(name)
        image = self.image if adapter == self.adapter else self.DEFAULT_IMAGES.get(adapter)
        return image or (self.peer_image if adapter == 'aiomoqt-relay' else None)

    def runtime_metrics(self):
        """Metrics entries applied through peer.metric once the links are up."""
        return {k: m for k, m in self.metrics.items() if self.node_adapter(k[0]) not in self.START_METRICS}

    def node_metric(self, name):
        return self.nodes.get(name, {}).get('node_metric', self.DEFAULT_NODE_METRIC)

    def node_admin_image(self, name):
        """The image a relay's control sidecar runs, when its adapter needs one."""
        return self.nodes.get(name, {}).get('admin_image')

    def peer_dials(self, name):
        from fabric import topology
        return [topology.resolve(d, self.order) for d in self.nodes[name].get('dials', ['ingest'])]

    def peer_template(self, name):
        return self.nodes[name].get('command', self.peer_command)

    def peer_node_image(self, name):
        """A peer node's own image, else the one built from peer_pip."""
        return self.nodes[name].get('image') or self.peer_image

    def check_links(self, link_list, where):
        """Every dial and metrics entry names a link of this topology, and a metric sits on its dialer."""
        from fabric import topology
        links = {frozenset(p) for p in link_list}
        for a, b in self.dial_entries:
            if frozenset((a, b)) not in links:
                raise ConfigError(f'{where}: fabric dial [{a}, {b}] is not a link of this topology')
        for (a, b) in self.metrics:
            if frozenset((a, b)) not in links:
                raise ConfigError(f'{where}: fabric metrics [{a}, {b}] is not a link of this topology')
            if topology.dialer(a, b, self.order, self.dialers) != a:
                raise ConfigError(f'{where}: fabric metrics [{a}, {b}]: {a} does not dial that link')

    def link_delay(self, a, b):
        """One-way delay in ms on the link a-b in each direction: its link_delays entry, else link_delay_ms;
        0 for none, and on a link to an outside relay."""
        if {a, b} & set(self.outside):
            return 0
        return self.link_delays.get(frozenset((a, b)), self.link_delay_ms or 0)

    def wired(self, link_list=None):
        """Relay pairs that get a link network: every pair, or only the topology's links."""
        from fabric import topology
        if self.wire == 'full':
            return topology.links('full', self.order)
        return link_list or self.links


class Deployment:
    NODE_KEYS = {'name', 'instance', 'roles', 'vcpus', 'ocpus', 'memory_gb', 'address', 'cpus', 'fabric_role',
                 'adapter', 'image', 'admin_image', 'dials', 'command', 'node_metric', 'relay_args', 'viewer_port',
                 'region', 'external', 'viewer_url', 'client_url'}
    # An outside relay: one the harness does not run, at the host external names.
    OUTSIDE_KEYS = {'name', 'roles', 'adapter', 'external', 'viewer_url', 'client_url'}
    RELAY_ONLY = {'adapter', 'admin_image', 'node_metric', 'relay_args', 'viewer_port'}
    PEER_ONLY = {'dials', 'command'}
    KEYS = {'provider', 'region', 'zone', 'arch', 'tag', 'network_type', 'os', 'nodes', 'host', 'fabric'}
    OS = ('ubuntu', 'oraclelinux')
    # The deployment this one is a region's part of.
    part_of = None
    # The settings file of an earlier up, in a deployment read back from one.
    record = None

    def __init__(self, name, data, account=None, where=None):
        self.name, self.account = name, account or {}
        where = where or f'deployments/{name}.toml'
        if 'contribution' in data:
            raise ConfigError(f'{where}: a contribution deployment runs with moqbench contrib (CONTRIB.md)')
        only_keys(where, data, self.KEYS)
        self.provider = data.get('provider')
        if self.provider not in PROVIDERS:
            raise ConfigError(f'{where}: provider must be one of {", ".join(sorted(PROVIDERS))}')
        self.region, self.zone, self.arch = data.get('region'), data.get('zone'), data.get('arch')
        self.tag = data.get('tag', '')
        self.network_type = data.get('network_type')
        if self.network_type and self.provider != 'oci':
            raise ConfigError(f'{where}: network_type applies only to oci')
        self.os = data.get('os')
        if self.os and self.provider != 'oci':
            raise ConfigError(f'{where}: os applies only to oci')
        if self.os and self.os not in self.OS:
            raise ConfigError(f'{where}: os must be one of {", ".join(self.OS)}')
        self.host = data.get('host')
        if self.provider == 'docker' and not self.host:
            raise ConfigError(f'{where}: a docker deployment needs host: "local" or the ssh target of a Docker host')
        if self.provider == 'docker' and 'fabric' not in data:
            raise ConfigError(f'{where}: a docker deployment needs a [fabric] table')
        nodes = data.get('nodes') or []
        if not nodes:
            raise ConfigError(f'{where}: no nodes')
        seen = set()
        for node in nodes:
            only_keys(f'{where}: node {node.get("name", "?")}', node, self.NODE_KEYS)
            if not node.get('name') or node['name'] in seen:
                raise ConfigError(f'{where}: every node needs its own name ({node.get("name")!r})')
            seen.add(node['name'])
            bad = set(node.get('roles') or ['']) - ROLES
            if bad:
                raise ConfigError(f'{where}: node {node["name"]}: unknown role {", ".join(sorted(bad))} (roles: {", ".join(sorted(ROLES))})')
            if 'external' in node:
                self.check_outside(node, where)
                continue
            if {'viewer_url', 'client_url'} & set(node):
                raise ConfigError(f'{where}: node {node["name"]}: viewer_url and client_url apply only to outside '
                                  'relays (external)')
            key = {'static': 'address', 'docker': None}.get(self.provider, 'instance')
            if key and not node.get(key):
                raise ConfigError(f'{where}: node {node["name"]} needs {key}')
            roles = set(node.get('roles') or [])
            if 'image' in node and not roles & {'relay', 'peer'}:
                raise ConfigError(f'{where}: node {node["name"]}: image applies only to relay and peer nodes')
            for keys, role in ((self.RELAY_ONLY, 'relay'), (self.PEER_ONLY, 'peer')):
                if keys & set(node) and role not in roles:
                    raise ConfigError(f'{where}: node {node["name"]}: {", ".join(sorted(keys & set(node)))} '
                                      f'apply only to {role} nodes')
            if node.get('fabric_role', 'edge') not in ('edge', 'via', 'stub'):
                raise ConfigError(f'{where}: node {node["name"]}: fabric_role must be edge, via or stub')
            if 'cpus' in node and not re.fullmatch(r'(\d+(-\d+)?)(,\d+(-\d+)?)*', str(node['cpus'])):
                raise ConfigError(f'{where}: node {node["name"]}: cpus must be a Linux CPU list such as "2-3"')
        # Hosts the harness creates or runs; outside relays are fabric nodes only.
        self.nodes = [n for n in nodes if 'external' not in n]
        self.external = [n for n in nodes if 'external' in n]
        if not self.nodes:
            raise ConfigError(f'{where}: no nodes the harness runs')
        if self.external and 'fabric' not in data:
            raise ConfigError(f'{where}: outside relays (external) need a [fabric] table')
        relays = [n['name'] for n in nodes if 'relay' in n['roles']]
        self.fabric = (Fabric(data['fabric'], relays, where, {n['name']: n for n in nodes})
                       if 'fabric' in data else None)
        if self.fabric is None and any('peer' in n['roles'] for n in self.nodes):
            raise ConfigError(f'{where}: peer nodes need a [fabric] table')
        if self.fabric is None and any('relay_args' in n for n in self.nodes):
            raise ConfigError(f'{where}: relay_args need a [fabric] table')
        self.check_viewer_ports(where)
        self.check_regions(where)
        if self.fabric is None and len(relays) != 1:
            raise ConfigError(f'{where}: exactly one node has the relay role (several need a [fabric] table)')
        self.check_router(where)
        if not self.with_role('subscriber'):
            raise ConfigError(f'{where}: no node has the subscriber role')
        if self.provider in ('aws', 'oci') and len({n['instance'] for n in self.load_nodes}) > 1:
            raise ConfigError(f'{where}: load nodes must share one instance type on {self.provider}')
        if self.provider in ('aws', 'oci') and len({(n['instance'], n.get('ocpus'), n.get('memory_gb'))
                                                    for n in self.with_role('relay')}) > 1:
            raise ConfigError(f'{where}: relay nodes must share one shape on {self.provider}')

    def check_router(self, where):
        """The router: one oci node of its own, at least as large as every relay and load node."""
        routers = self.with_role('router')
        if not routers:
            return
        if self.provider != 'oci' or self.fabric is not None or len(routers) > 1:
            raise ConfigError(f'{where}: an oci deployment without a [fabric] table takes one router node')
        node = routers[0]
        if node['roles'] != ['router']:
            raise ConfigError(f'{where}: node {node["name"]}: a router has no other role')
        largest = max((n.get('ocpus', 0) for n in self.with_role('relay') + self.load_nodes), default=0)
        if 'ocpus' in node and node['ocpus'] < largest:
            raise ConfigError(f'{where}: node {node["name"]} carries both directions: give it at least {largest} ocpus, '
                              f'as the largest relay or load node has')

    def check_outside(self, node, where):
        name = node['name']
        extra = set(node) - self.OUTSIDE_KEYS
        if extra:
            raise ConfigError(f'{where}: node {name} is an outside relay, which takes no {", ".join(sorted(extra))} '
                              f'(it takes {", ".join(sorted(self.OUTSIDE_KEYS - {"name"}))})')
        if node.get('roles') != ['relay']:
            raise ConfigError(f'{where}: node {name}: an outside relay has the relay role only')
        host = node['external']
        if not isinstance(host, str) or not re.fullmatch(r'[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?', host):
            raise ConfigError(f'{where}: node {name}: external is a host name or IPv4 address, not {host!r}')
        if not str(node.get('viewer_url', 'https://')).startswith('https://'):
            raise ConfigError(f'{where}: node {name}: viewer_url is the relay\'s https:// WebTransport URL')
        if not str(node.get('client_url', 'moqt://')).startswith(('moqt://', 'https://')):
            raise ConfigError(f'{where}: node {name}: client_url is a moqt:// or https:// URL')

    @property
    def regions(self):
        """The nodes' regions in file order; one unless nodes name their own."""
        return list(dict.fromkeys(n.get('region', self.region) for n in self.nodes))

    def check_regions(self, where):
        if not any('region' in n for n in self.nodes):
            return
        if self.provider != 'oci' or self.fabric is None:
            raise ConfigError(f'{where}: nodes name a region only in an oci fabric')
        for region in self.regions:
            if region is None:
                raise ConfigError(f'{where}: name a region for every node, or a default one')
            relays = [n['name'] for n in self.with_role('relay') if n.get('region', self.region) == region]
            if len(self.regions) > 1 and len(relays) != 1:
                raise ConfigError(f'{where}: a fabric across regions has one relay in each; {region} has {len(relays)}')
            if len(self.regions) > 1 and len(f'{self.name}-{region}') > 31:
                raise ConfigError(f'{where}: {self.name}-{region} is over 31 characters; give the deployment a shorter name')

    def parts(self):
        """{region: this deployment's nodes there, as a deployment of their own}, or just itself in one region."""
        if len(self.regions) == 1:
            return {self.regions[0]: self}
        out = {}
        for region in self.regions:
            part = copy.copy(self)
            part.name, part.part_of, part.region = f'{self.name}-{region}', self.name, region
            part.nodes = [n for n in self.nodes if n.get('region', self.region) == region]
            # An image's OCID holds in one region only.
            part.account = {k: v for k, v in self.account.items() if not k.startswith('image_ocid')}
            out[region] = part
        return out

    def check_viewer_ports(self, where):
        ports = {}
        for node in self.nodes:
            port = node.get('viewer_port')
            if port is None:
                continue
            name = node['name']
            if self.fabric is None:
                raise ConfigError(f'{where}: node {name}: viewer_port applies only to fabrics')
            if not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536:
                raise ConfigError(f'{where}: node {name}: viewer_port must be a UDP port number')
            if self.provider == 'docker' and port in ports:
                raise ConfigError(f'{where}: nodes {ports[port]} and {name} share viewer_port {port}')
            ports[port] = name

    def with_role(self, role):
        return [n for n in self.nodes if role in n['roles']]

    @property
    def load_nodes(self):
        """Hosts the harness calls clients, in inventory order."""
        return [n for n in self.nodes if {'subscriber', 'publisher'} & set(n['roles']) and 'relay' not in n['roles']]

    @property
    def relay(self):
        return self.with_role('relay')[0]

    def role_counts(self):
        return {role: len(self.with_role(role)) for role in ROLES}

    def pub_host(self):
        """The publisher's place in relay-load.sh's terms."""
        nodes = self.with_role('publisher')
        if not nodes or 'relay' in nodes[0]['roles']:
            return 'relay'
        if 'probe' in nodes[0]['roles']:
            return 'probe'
        return f'client:{self.load_nodes.index(nodes[0]) + 1}'

    def sub_hosts(self, count=None):
        """Subscriber placement in relay-load.sh's terms, on the first count subscriber nodes."""
        nodes = self.with_role('subscriber')
        count = count or len(nodes)
        if count > len(nodes):
            raise ConfigError(f'{self.name}: {count} subscriber nodes asked for, it has {len(nodes)}')
        if count == len(self.load_nodes):
            return 'clients'
        if count == 1:
            return f'client:{self.load_nodes.index(nodes[0]) + 1}'
        raise ConfigError(f'{self.name}: subscribers on {count} of {len(self.load_nodes)} load nodes is not supported')

    def relay_vcpus(self):
        return self.relay.get('vcpus')

    def tfvars(self):
        """Terraform variables for this deployment, account settings included."""
        load = self.load_nodes
        probes = self.with_role('probe')
        out = dict(self.account)
        if self.region:
            out['region'] = self.region
        if self.provider == 'aws':
            if self.zone:
                out['availability_zone'] = self.zone
            if self.arch:
                out['arch'] = self.arch
            out.update(relay_instance_type=self.relay['instance'], relay_count=len(self.with_role('relay')),
                       client_count=len(load), probe_count=len(probes))
            if load:
                out['client_instance_type'] = load[0]['instance']
            if probes:
                out['probe_instance_type'] = probes[0]['instance']
        elif self.provider == 'oci':
            # Account image keys, most specific first: image_ocid_<os>_<arch>, image_ocid_<os>,
            # then for Ubuntu image_ocid_<arch> and image_ocid.
            images = {k: out.pop(k) for k in list(out) if k.startswith('image_ocid_')}
            os_name = self.os or 'ubuntu'
            arch = [f'_{self.arch}'] if self.arch else []
            keys = [f'image_ocid_{os_name}{a}' for a in arch + ['']]
            if os_name == 'ubuntu':
                keys += [f'image_ocid{a}' for a in arch]
            chosen = next((images[k] for k in keys if k in images), None)
            if chosen:
                out['image_ocid'] = chosen
            elif os_name != 'ubuntu' and not self.part_of:
                raise ConfigError(f'{self.name}: os = "{os_name}" needs {" or ".join(keys)} in the account settings')
            if self.os:
                out['os'] = self.os
            if self.zone:
                out['availability_domain'] = self.zone
            if self.network_type:
                out['network_type'] = self.network_type
            out.update(relay_count=len(self.with_role('relay')), client_count=len(load), probe_count=len(probes))
            router = next(iter(self.with_role('router')), None)
            for prefix, node in (('relay', self.relay), ('client', load[0] if load else None),
                                 ('probe', probes[0] if probes else None), ('router', router)):
                if node:
                    out[f'{prefix}_shape'] = node['instance']
                    for key, var in (('ocpus', 'ocpus'), ('memory_gb', 'memory_gb')):
                        if key in node:
                            out[f'{prefix}_{var}'] = node[key]
            if router:
                out['router_count'] = 1
        else:
            raise ConfigError(f'{self.name}: a {self.provider} deployment has no Terraform variables')
        return out


def load_deployment(name, root=ROOT):
    """deployments/<name>.toml, or <name>.local.toml; deployments/<provider>.local.toml adds account settings."""
    path = need('deployments', [f'{name}.toml', f'{name}.local.toml'], root)
    data = read_toml(path)
    account = {}
    account_file = find('deployments', [f'{data.get("provider")}.local.toml'], root)
    if account_file:
        account = read_toml(account_file).get('account', {})
    return Deployment(name, data, account, where=shown(path, root))


def tfvars_header(name):
    return f'{GENERATED}{name}.toml; edit that instead.'


def tfvars_owner(path):
    """The deployment an environment file was written for, '' if written by hand, None if there is none."""
    if not path.exists():
        return None
    head = path.read_text().partition('\n')[0]
    name = head.removeprefix(GENERATED).partition('.toml;')[0]
    return name if head == tfvars_header(name) else ''


def render_tfvars(deployment):
    lines = [tfvars_header(deployment.part_of or deployment.name)]
    for key, value in deployment.tfvars().items():
        lines.append(f'{key} = {json.dumps(value)}')
    return '\n'.join(lines) + '\n'


def write_tfvars(deployment, root=ROOT):
    """Write the environment file bin/testbed.sh reads, refusing to replace one written by hand."""
    path = Path(root) / deployment.provider / 'envs' / f'{deployment.name}.local.tfvars'
    owner, own = tfvars_owner(path), deployment.part_of or deployment.name
    if owner == '':
        raise ConfigError(f'{path} was not written by moqbench; move it away or rename the deployment')
    if owner not in (None, own):
        raise ConfigError(f'{path} belongs to deployments/{owner}.toml; rename deployments/{own}.toml')
    path.write_text(render_tfvars(deployment))
    return path


def read_tfvars(name, root=ROOT, provider='oci'):
    """{file: its settings} for the environment files write_tfvars made from deployments/<name>.toml."""
    out = {}
    for path in sorted((Path(root) / provider / 'envs').glob('*.local.tfvars')):
        if tfvars_owner(path) == name:
            lines = path.read_text().splitlines()[1:]
            try:
                out[path] = {key: json.loads(value) for key, _, value in (line.partition(' = ') for line in lines if line.strip())}
            except ValueError as exc:
                raise ConfigError(f'{path}: not as moqbench wrote it: {exc}') from exc
    return out


class Suite:
    KEYS = {'description', 'requires', 'test'}
    TEST_KEYS = {'type', 'tool', 'video', 'max_per_box', 'seconds', 'suffix', 'subscriber_nodes', 'relay', 'threads', 'note', *SETTINGS}
    FABRIC_KEYS = {'type', 'scenario', 'topology', 'links', 'seconds', 'suffix', 'note', 'draft', 'pub_draft',
                   'sub_draft', 'object_size', 'rate', 'group_size', 'pub_ns', 'peering_poll_s', 'slo_ms', 'subs'}

    def __init__(self, name, data):
        self.name = name
        where = f'suites/{name}.toml'
        only_keys(where, data, self.KEYS)
        self.description = data.get('description', '')
        self.requires = data.get('requires', {})
        bad = set(self.requires) - ROLES
        if bad:
            raise ConfigError(f'{where}: requires an unknown role {", ".join(sorted(bad))}')
        self.tests = data.get('test') or []
        if not self.tests:
            raise ConfigError(f'{where}: no tests')
        shapes = json.loads((ROOT / 'scenarios/shapes.json').read_text())
        for i, test in enumerate(self.tests):
            at = f'{where}: test {i + 1}'
            if test.get('type') == 'fabric':
                self.check_fabric_test(at, test)
                continue
            if test.get('type') == 'contribution':
                raise ConfigError(f'{at}: contribution tests run with moqbench contrib (CONTRIB.md)')
            only_keys(at, test, self.TEST_KEYS)
            if not isinstance(test.get('note', ''), str) or '\n' in test.get('note', ''):
                raise ConfigError(f'{at}: note must be one line of text')
            if test.get('type') not in TEST_TYPES:
                raise ConfigError(f'{at}: type must be one of {", ".join(sorted(TEST_TYPES))}')
            if test.get('tool') not in TOOLS:
                raise ConfigError(f'{at}: tool must be one of {", ".join(sorted(TOOLS))}')
            if test.get('video') not in shapes:
                raise ConfigError(f'{at}: video must be one of {", ".join(sorted(shapes))}')
            if test['type'] == 'ceiling' and test['tool'] != 'moqperf':
                raise ConfigError(f'{at}: a ceiling test needs moqperf; aiomoqt backs off at the SLO')
            if not re.fullmatch(r'(\d+(-\d+)?)(,\d+(-\d+)?)*', str(test.get('relay_cpus', '0'))):
                raise ConfigError(f'{at}: relay_cpus must be a Linux CPU list such as "0-3"')
            if test.get('moqx_stack', 'mvfst') not in ('mvfst', 'picoquic'):
                raise ConfigError(f'{at}: moqx_stack must be mvfst or picoquic')
            for key in ('hold_s', 'confirm_s'):
                if not isinstance(test.get(key, 0), (int, float)) or test.get(key, 0) < 0:
                    raise ConfigError(f'{at}: {key} must be seconds')
            if test.get('hold_s') and test['tool'] != 'aiomoqt':
                raise ConfigError(f'{at}: hold_s needs the aiomoqt tool')
            if 'join_search' in test:
                for key in ('join_search', 'searcher_subs'):
                    if not isinstance(test.get(key), int) or test[key] < 1:
                        raise ConfigError(f'{at}: join_search needs join_search and searcher_subs as positive counts')
                if test['tool'] != 'aiomoqt' or test.get('hold_s'):
                    raise ConfigError(f'{at}: join_search needs the aiomoqt tool and no hold_s')
            if 'join_rate' in test:
                for key in ('join_rate', 'searcher_subs'):
                    if not isinstance(test.get(key), int) or test[key] < 1:
                        raise ConfigError(f'{at}: join_rate needs join_rate (joins/s) and searcher_subs as positive counts')
                if test['tool'] != 'aiomoqt' or test.get('hold_s') or 'join_search' in test:
                    raise ConfigError(f'{at}: join_rate needs the aiomoqt tool, no hold_s and no join_search')
                window = test.get('join_rate_s', 30)
                if not isinstance(window, (int, float)) or window <= 0:
                    raise ConfigError(f'{at}: join_rate_s must be seconds')
                top = test.get('join_rate_max', test['join_rate'])
                if not isinstance(top, int) or top < test['join_rate']:
                    raise ConfigError(f'{at}: join_rate_max must be a rate of at least join_rate')
            if 'aiomoqt_workers' in test:
                positive_int(at, 'aiomoqt_workers', test['aiomoqt_workers'])
            if not re.fullmatch(r'[A-Za-z0-9 ._=,:/-]*', test.get('aiomoqt_relay_args', '')):
                raise ConfigError(f'{at}: aiomoqt_relay_args must be plain flags and values')
            if not re.fullmatch(r'( *[A-Z_][A-Z0-9_]*=[A-Za-z0-9._=,:/-]*)* *', test.get('aiomoqt_relay_env', '')):
                raise ConfigError(f'{at}: aiomoqt_relay_env must be NAME=value words')
            positive_int(at, 'max_per_box', test.get('max_per_box'))
            positive_int(at, 'seconds', test.get('seconds'))


    @staticmethod
    def check_fabric_test(at, test):
        from fabric import topology
        only_keys(at, test, Suite.FABRIC_KEYS)
        if not test.get('scenario') or find('scenarios', [f'fabric/{test["scenario"]}.toml']) is None:
            raise ConfigError(f'{at}: scenario must name a file in scenarios/fabric/, not {test.get("scenario")!r}')
        if test.get('topology', 'line') not in topology.SHAPES:
            raise ConfigError(f'{at}: topology must be one of {", ".join(sorted(topology.SHAPES))}')
        positive_int(at, 'seconds', test.get('seconds'))
        for key in ('draft', 'pub_draft', 'sub_draft', 'object_size', 'rate', 'group_size', 'slo_ms', 'subs'):
            if key in test:
                positive_int(at, key, test[key])
        if test.get('pub_ns', False) not in (True, False, 'both'):
            raise ConfigError(f'{at}: pub_ns must be true, false or "both"')
        if not isinstance(test.get('note', ''), str) or '\n' in test.get('note', ''):
            raise ConfigError(f'{at}: note must be one line of text')

    @property
    def fabric_tests(self):
        return [t for t in self.tests if t['type'] == 'fabric']


def load_suite(name, root=ROOT):
    return Suite(name, read_toml(need('suites', [f'{name}.toml'], root)))


class Plan:
    KEYS = {'description', 'deployment', 'relays', 'suites', 'tune', 'budget', 'teardown', 'builds', 'threads', 'slo_ms'}
    BUILD_KEYS = {'moqx', 'aiomoqt', 'aiopquic', 'moxygen', 'python', *SOURCE_RELAYS.values()}

    def __init__(self, name, data, root=ROOT, path=None):
        self.name = name
        self.path = path
        where = shown(path, root) if path else f'plans/{name}.toml'
        only_keys(where, data, self.KEYS)
        self.description = data.get('description', '')
        self.deployment = load_deployment(data.get('deployment') or '', root)
        self.relays = data.get('relays') or ['moqx:pgo']
        self.suites = [s if isinstance(s, Suite) else load_suite(s, root) for s in data.get('suites') or []]
        if not self.suites:
            raise ConfigError(f'{where}: no suites')
        self.tune = data.get('tune', {})
        only_keys(f'{where}: tune', self.tune, {'rps'})
        self.budget_hours = data.get('budget', {}).get('hours')
        self.teardown = data.get('teardown', True)
        self.builds = data.get('builds', {})
        only_keys(f'{where}: builds', self.builds, self.BUILD_KEYS)
        self.threads = data.get('threads', 'all')
        self.slo_ms = data.get('slo_ms', 500)
        if self.deployment.fabric is not None or any(s.fabric_tests for s in self.suites):
            raise ConfigError(f'{where}: fabric deployments and suites run with moqbench fabric run, not in a plan')
        for relay in self.relays:
            relay_name, _, build = relay.partition(':')
            if relay_name in SOURCE_RELAYS and build == 'src':
                if SOURCE_RELAYS[relay_name] not in self.builds:
                    raise ConfigError(f'{where}: relay {relay!r} needs a git ref in builds.{SOURCE_RELAYS[relay_name]}')
            elif relay_name != 'moqx' or build not in BUILDS:
                raise ConfigError(f'{where}: relay {relay!r}: moqbench runs moqx:pgo, moqx:reg, moqdev:src, cf:src and aiomoqt:src; others go through bin/sweep.sh')
        counts = self.deployment.role_counts()
        for suite in self.suites:
            for role, need in suite.requires.items():
                if counts[role] < need:
                    raise ConfigError(f'suite {suite.name} needs {need} {role} node(s); {self.deployment.name} has {counts[role]}')

    def resolved_threads(self):
        if self.threads != 'all':
            positive_int(f'plans/{self.name}.toml', 'threads', self.threads)
            return self.threads
        vcpus = self.deployment.relay_vcpus()
        if not vcpus:
            raise ConfigError(f'threads = "all" needs vcpus on the relay node of {self.deployment.name}')
        return vcpus

    def points(self, suite):
        """One sweep point per test of a suite and relay, with each setting's value and source."""
        out = []
        for relay in self.relays:
            relay_name, _, build = relay.partition(':')
            for test in suite.tests:
                if test.get('relay', relay_name) != relay_name:
                    continue
                if (test['tool'], relay_name) in UNSUPPORTED:
                    raise ConfigError(f'suite {suite.name}: {test["tool"]} cannot run against {relay_name}')
                sub_hosts = self.deployment.sub_hosts(test.get('subscriber_nodes'))
                boxes = 1 if sub_hosts.startswith('client:') else len(self.deployment.load_nodes)
                threads = test.get('threads') or self.resolved_threads()
                env = {}
                for key, (var, default) in SETTINGS.items():
                    env[var] = (test[key], 'test') if key in test else (default, 'default')
                env['THREADS'] = (threads, 'test' if 'threads' in test else 'plan' if self.threads != 'all' else 'relay vCPUs')
                env['LATENCY_MS'] = (self.slo_ms, 'plan')
                env['PUB_HOST'] = (self.deployment.pub_host(), 'deployment')
                env['SUB_HOSTS'] = (sub_hosts, 'deployment' if 'subscriber_nodes' not in test else 'test')
                if relay_name != 'moqx':
                    env['RELAY'] = (relay_name, 'plan')
                video = test['video'].removesuffix('p')
                label = build if relay_name == 'moqx' else relay_name
                run = f'{TOOLS[test["tool"]]}-{label}{threads}-{boxes}b-{video}'
                for part in (self.deployment.tag, test.get('suffix')):
                    if part:
                        run += f'-{part}'
                out.append(dict(run=run, type=test['type'], tool=TOOLS[test['tool']], build=build, shape=test['video'],
                                max_per_box=test['max_per_box'], seconds=test['seconds'], note=test.get('note', ''),
                                env=env))
        return out

    def sweep_text(self, suite):
        """The suite as a bin/sweep.sh plan; every point states its whole environment. Comments carry descriptions and notes."""
        lines = [f'# Written by moqbench from plans/{self.name}.toml and suites/{suite.name}.toml.']
        lines += [f'# {k}: {" ".join(v.split())}' for k, v in (('plan', self.description), ('suite', suite.description)) if v]
        for point in self.points(suite):
            lines += [f'{var}={value}' for var, (value, _) in sorted(point['env'].items())]
            if point['note']:
                lines.append(f'# note: {point["note"]}')
            lines.append(f'{point["tool"]} {point["build"]} {point["shape"]} {point["max_per_box"]} {point["seconds"]} {point["run"]}')
        return '\n'.join(lines) + '\n'

    def seconds(self):
        return sum(p['seconds'] for s in self.suites for p in self.points(s))


def load_plan(name, root=ROOT):
    path = need('plans', [f'{name}.toml'], root)
    return Plan(name, read_toml(path), root, path)
