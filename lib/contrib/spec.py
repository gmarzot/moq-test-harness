"""Contribution deployments, suites and scenarios: load and validate.

A contribution deployment names a provider and its nodes: three namespaces (src, wan, dst) on one
Docker host, or two VMs (src, dst) reached over ssh, each with the address its peer dials, and optionally
a third (wan) that routes between them; a suite lists
lanes, profiles and the parameters to sweep, and may declare file sources (recorded TS files) by name;
a scenario sets the run shape (length, join window, source mode). Each file is found over the
MOQBENCH_CONFIG folders, like every other config.
"""
import ipaddress
import re

import config

PROVIDERS = {'docker', 'aws', 'oci'}
NAMESPACES = ('src', 'wan', 'dst')
DEPLOYMENT_KEYS = {'provider', 'host', 'region', 'zone', 'arch', 'tag', 'contribution', 'nodes'}
CONTRIB_KEYS = {'subnet', 'images', 'stack_dir', 'uid', 'gid'}
NODE_KEYS = {'name', 'roles', 'cpus', 'instance', 'ocpus', 'memory_gb', 'vcpus', 'host', 'address'}
VM_NODES = ('src', 'dst')
IMAGES = {'tools': 'moqbench-contrib-tools:dev', 'ffmpeg': 'moqbench-contrib-ffmpeg:n9.0.2',
          'moq2ts': 'moqbench-contrib-moq2ts:dev', 'aiomoqt': 'moqbench-contrib-aiomoqt:dev',
          'moqx': 'ghcr.io/openmoq/moqx:v0.3.7-amd64'}
PLACEMENTS = ('last-mile', 'first-mile')
RELAYS = {'moqx': 'bbr2', 'aiomoqt': 'bbr', 'none': None}
TEST_KEYS = {'type', 'lanes', 'profiles', 'source', 'scenario', 'repeats', 'placement', 'rtt_multiples',
             'rtt_floor_ms', 'budgets_ms', 'playout_ms', 'relay_cc', 'pub_cc', 'seconds', 'note', 'suffix',
             'dual_path', 'ingest', 'pub_timing', 'pub_deadline', 'sub_repair', 'srt_crypto', 'srt_fec', 'relay', 'capture',
             'msfts_packets', 'msfts_subgroup_ms', 'pub_cc_options', 'sub_deadline', 'capture_ts', 'srt_latency_ms',
             'srt_oheadbw', 'draft', 'subscribers', 'viewer', 'joins'}
CAPTURES = ('none', 'headers', 'full')
SUITE_KEYS = {'description', 'requires', 'test', 'lane', 'file_source'}
SCENARIO_KEYS = {'description', 'seconds', 'join_s', 'drain_s', 'source_mode', 'gap_ms', 'break_ms',
                 'calibration_s', 'soak'}
SCENARIO_DEFAULTS = dict(seconds=300, join_s=10, drain_s=5, source_mode='file', gap_ms=50, break_ms=200,
                         calibration_s=60, soak=False)
TEST_DEFAULTS = dict(source='mpeg2-20m', scenario='standard', repeats=1, placement='last-mile',
                     rtt_multiples=[2, 3, 4, 6], rtt_floor_ms=20, budgets_ms=[200, 300], playout_ms=[300, 200],
                     relay='moqx', relay_cc=None, pub_cc=['bbr'], dual_path=False, ingest='srt',
                     pub_timing=['none'], pub_deadline=['none'], sub_repair=['none'], srt_crypto=['none'], srt_fec=['none'],
                     capture='none', msfts_packets=[7], msfts_subgroup_ms=[0], pub_cc_options=['none'],
                     sub_deadline=['none'], capture_ts=False, srt_latency_ms=['budget'], srt_oheadbw=['auto'],
                     draft=[18], subscribers=1, viewer='moq2ts', joins=False)
MAX_SUBSCRIBERS = 200
VIEWER_NODE = 'viewers'    # docker only: cpus for the extra subscribers


class Deployment:
    def __init__(self, name, data, where):
        config.only_keys(where, data, DEPLOYMENT_KEYS)
        self.name = name
        self.provider = data.get('provider')
        if self.provider not in PROVIDERS:
            raise config.ConfigError(f'{where}: provider must be one of {", ".join(sorted(PROVIDERS))}')
        if 'contribution' not in data:
            raise config.ConfigError(f'{where}: a contribution deployment needs a [contribution] table')
        c = data['contribution']
        config.only_keys(f'{where}: contribution', c, CONTRIB_KEYS)
        self.host = data.get('host')
        if self.provider == 'docker' and not self.host:
            raise config.ConfigError(f'{where}: a docker deployment needs host: "local" or an ssh target')
        net = ipaddress.ip_network(c.get('subnet', '10.79.0.0/16'))
        if net.prefixlen > 16:
            raise config.ConfigError(f'{where}: contribution subnet must be a /16 or larger')
        self.subnet = net
        self.images = dict(IMAGES)
        images = c.get('images', {})
        config.only_keys(f'{where}: contribution.images', images, set(IMAGES))
        self.images.update(images)
        self.stack_dir = c.get('stack_dir', 'moqbench-contrib')
        self.uid, self.gid = c.get('uid'), c.get('gid')
        self.nodes = {}
        for node in data.get('nodes') or []:
            config.only_keys(f'{where}: node {node.get("name", "?")}', node, NODE_KEYS)
            if node.get('name') == VIEWER_NODE and self.provider == 'docker':
                if not node.get('cpus'):
                    raise config.ConfigError(f'{where}: node {VIEWER_NODE} needs cpus')
            elif node.get('name') not in NAMESPACES:
                raise config.ConfigError(f'{where}: contribution nodes are {", ".join(NAMESPACES)}, not {node.get("name")!r}')
            self.nodes[node['name']] = node
        if self.provider != 'docker':
            self.vm_nodes(where)
        self.tag = data.get('tag', '')
        self.region = data.get('region')

    def vm_nodes(self, where):
        """A VM deployment: src and dst, each an ssh host with the IPv4 address its peer dials, and a wan node
        when a router between them carries the impairment."""
        if set(self.nodes) - {'wan'} != set(VM_NODES):
            raise config.ConfigError(f'{where}: a VM deployment lists src and dst nodes, and wan when a router carries '
                                     'the impairment')
        if 'wan' in self.nodes and not self.nodes['wan'].get('host'):
            raise config.ConfigError(f'{where}: node wan needs host, an ssh target')
        for ns in VM_NODES:
            node = self.nodes[ns]
            if not node.get('host'):
                raise config.ConfigError(f'{where}: node {ns} needs host, an ssh target or "local"')
            try:
                ipaddress.IPv4Address(node.get('address', ''))
            except ValueError:
                raise config.ConfigError(f'{where}: node {ns} needs address, the IPv4 address its peer dials') from None
        if self.nodes['src']['address'] == self.nodes['dst']['address']:
            raise config.ConfigError(f'{where}: src and dst need different addresses')

    def cpus(self, ns):
        return (self.nodes.get(ns) or {}).get('cpus')


def load_deployment(name, root=config.ROOT):
    path = config.need('deployments', [f'{name}.toml', f'{name}.local.toml'], root)
    return Deployment(name, config.read_toml(path), config.shown(path, root))


class Test:
    def __init__(self, data, where, lane_opts, file_sources=None):
        config.only_keys(where, data, TEST_KEYS)
        if data.get('type') != 'contribution':
            raise config.ConfigError(f'{where}: type must be contribution')
        for key, value in TEST_DEFAULTS.items():
            setattr(self, key, data.get(key, value))
        from contrib import lanes, sources
        self.lanes = data.get('lanes') or []
        if not self.lanes:
            raise config.ConfigError(f'{where}: lanes names at least one of {", ".join(sorted(lanes.LANES))}')
        for lane in self.lanes:
            if lane not in lanes.LANES:
                raise config.ConfigError(f'{where}: lane {lane!r} is not one of {", ".join(sorted(lanes.LANES))}')
        self.profiles = data.get('profiles') or []
        if not self.profiles:
            raise config.ConfigError(f'{where}: profiles names at least one profile')
        self.file_sources = file_sources or {}
        if self.source not in sources.TIERS and self.source not in self.file_sources:
            raise config.ConfigError(f'{where}: source is one of {", ".join(sorted(sources.TIERS))} or a '
                                     f'[file_source.<name>] of the suite')
        if self.placement not in PLACEMENTS:
            raise config.ConfigError(f'{where}: placement is last-mile or first-mile')
        if self.relay not in RELAYS:
            raise config.ConfigError(f'{where}: relay is {" or ".join(RELAYS)}')
        if self.relay == 'none':
            if self.placement != 'first-mile' or self.relay_cc is not None:
                raise config.ConfigError(f'{where}: relay = "none" runs first-mile, with no relay_cc')
            need_relay = [n for n in self.lanes if lanes.LANES[n].relay and not lanes.LANES[n].direct]
            if need_relay:
                raise config.ConfigError(f'{where}: {", ".join(need_relay)} cannot run without a relay')
            self.relay_cc = [None]
        elif self.relay_cc is None:
            self.relay_cc = [RELAYS[self.relay]]
        for key in ('pub_cc', 'relay_cc'):
            if len(getattr(self, key)) > 1 and not any(key in lanes.LANES[n].cc_on_wan(self.placement)
                                                        for n in self.lanes):
                raise config.ConfigError(f'{where}: {key} sweeps a controller that no lane runs on the impaired '
                                         f'hop in {self.placement}')
        if self.capture not in CAPTURES:
            raise config.ConfigError(f'{where}: capture is one of {", ".join(CAPTURES)}')
        if not isinstance(self.capture_ts, bool):
            raise config.ConfigError(f'{where}: capture_ts is true or false')
        if self.ingest not in ('srt', 'stdin'):
            raise config.ConfigError(f'{where}: ingest is srt or stdin')
        if not set(self.pub_timing) <= {'none', 'mapping'}:
            raise config.ConfigError(f'{where}: pub_timing lists none and/or mapping')
        if not set(self.pub_deadline) <= {'none', 'budget', 'half'}:
            raise config.ConfigError(f'{where}: pub_deadline lists none, budget and/or half')
        if not set(self.sub_repair) <= {'none', 'half'}:
            raise config.ConfigError(f'{where}: sub_repair lists none and/or half')
        if not set(self.srt_crypto) <= set(lanes.SRT_CRYPTO):
            raise config.ConfigError(f'{where}: srt_crypto lists {", ".join(lanes.SRT_CRYPTO)}')
        if not set(self.srt_fec) <= set(lanes.SRT_FEC):
            raise config.ConfigError(f'{where}: srt_fec lists {", ".join(lanes.SRT_FEC)}')
        if not self.msfts_packets or not all(isinstance(n, int) and 1 <= n <= 5000 for n in self.msfts_packets):
            raise config.ConfigError(f'{where}: msfts_packets lists TS packets per object, 1-5000')
        if not self.msfts_subgroup_ms or not all(isinstance(n, int) and 0 <= n <= 1000 for n in self.msfts_subgroup_ms):
            raise config.ConfigError(f'{where}: msfts_subgroup_ms lists subgroup spans in ms, 0 (one per group)-1000')
        if not self.pub_cc_options or not all(isinstance(o, str) and re.fullmatch(r'none|[A-Za-z0-9.{}]+', o)
                                                  for o in self.pub_cc_options):
            raise config.ConfigError(f'{where}: pub_cc_options lists none or --cc-options strings, {{D}} for the budget')
        if not set(self.sub_deadline) <= {'none', 'budget'} or not self.sub_deadline:
            raise config.ConfigError(f'{where}: sub_deadline lists none and/or budget')
        lo, hi = lanes.SRT_LATENCY_MS
        if not self.srt_latency_ms or not all(v == 'budget' or int_in(v, lo, hi) for v in self.srt_latency_ms):
            raise config.ConfigError(f'{where}: srt_latency_ms lists budget and/or latencies in ms, {lo}-{hi}')
        lo, hi = lanes.SRT_OHEADBW
        if not self.srt_oheadbw or not all(v == 'auto' or int_in(v, lo, hi) for v in self.srt_oheadbw):
            raise config.ConfigError(f'{where}: srt_oheadbw lists auto and/or overhead ceilings in percent, {lo}-{hi}')
        if not self.draft or not all(int_in(d, min(lanes.DRAFTS), max(lanes.DRAFTS)) and d in lanes.DRAFTS for d in self.draft):
            raise config.ConfigError(f'{where}: draft lists MoQT drafts, of {", ".join(map(str, lanes.DRAFTS))}')
        if not int_in(self.subscribers, 1, MAX_SUBSCRIBERS):
            raise config.ConfigError(f'{where}: subscribers is 1-{MAX_SUBSCRIBERS}, the measured subscriber and its '
                                     'extra viewers')
        if self.viewer not in lanes.VIEWERS:
            raise config.ConfigError(f'{where}: viewer is {" or ".join(lanes.VIEWERS)}')
        if self.subscribers > 1 and not any(lanes.LANES[n].relay and (self.relay != 'none' or not lanes.LANES[n].direct)
                                            for n in self.lanes):
            raise config.ConfigError(f'{where}: subscribers > 1 needs a lane that runs a relay')
        if not isinstance(self.joins, bool):
            raise config.ConfigError(f'{where}: joins is true or false')
        if self.joins:
            if not set(self.lanes) <= set(lanes.JOIN_LANES) or self.placement != 'last-mile':
                raise config.ConfigError(f'{where}: joins runs {" and ".join(lanes.JOIN_LANES)}, last-mile')
            if self.source in self.file_sources or self.capture_ts:
                raise config.ConfigError(f'{where}: joins takes a synthetic source and no capture_ts')
            if self.sub_repair != ['none'] or self.sub_deadline != ['none']:
                raise config.ConfigError(f'{where}: joins sets the viewer\'s deadline to D; no sub_repair or sub_deadline')
        config.positive_int(where, 'repeats', self.repeats)
        self.seconds = data.get('seconds')
        self.note = data.get('note', '')
        self.suffix = data.get('suffix', '')
        self.lane_opts = lane_opts

    def file_source(self):
        """The test's FileSource, unresolved, or None for a synthetic tier."""
        return self.file_sources.get(self.source)

    def budgets(self, rtt_ms):
        """Latency budgets D in ms for a profile: multiples of max(RTT, floor), plus the fixed budgets."""
        base = max(rtt_ms, self.rtt_floor_ms)
        out = {int(round(m * base)) for m in self.rtt_multiples} | {int(b) for b in self.budgets_ms}
        return sorted(out)


def int_in(v, lo, hi):
    """v is an integer (not a bool) in [lo, hi]."""
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


class Suite:
    def __init__(self, name, data, where):
        config.only_keys(where, data, SUITE_KEYS)
        self.name = name
        self.description = data.get('description', '')
        lane_opts = data.get('lane', {})
        from contrib import sources
        self.file_sources = sources.parse_file_sources(f'{where}: file_source', data.get('file_source'))
        self.tests = [Test(t, f'{where}: test {i}', lane_opts, self.file_sources)
                      for i, t in enumerate(data.get('test') or [], 1)]
        if not self.tests:
            raise config.ConfigError(f'{where}: no tests')


def load_suite(name, root=config.ROOT):
    path = config.need('suites', [f'{name}.toml'], root)
    return Suite(name, config.read_toml(path), config.shown(path, root))


def load_scenario(name, root=config.ROOT):
    path = config.need('scenarios', [f'contrib/{name}.toml'], root)
    where = config.shown(path, root)
    data = config.read_toml(path)
    config.only_keys(where, data, SCENARIO_KEYS)
    out = dict(SCENARIO_DEFAULTS, **data)
    if out['source_mode'] not in ('file', 'live'):
        raise config.ConfigError(f'{where}: source_mode is file or live')
    for key in ('seconds', 'calibration_s'):
        config.positive_int(where, key, out[key])
    if not (isinstance(out['join_s'], int) and not isinstance(out['join_s'], bool) and out['join_s'] >= 0):
        raise config.ConfigError(f'{where}: join_s is whole seconds, 0 only for file sources')
    out['name'] = name
    return out
