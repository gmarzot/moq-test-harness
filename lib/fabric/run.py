"""Run one fabric scenario: bring the fabric up in the test's topology, drive clients and events, collect.

Every publisher and reference subscriber runs on the one client target (the
client container, or the reference VM), so their latency needs no clock sync.
Subscriber populations run on the load targets. Client output is prefixed with
the time each line was read (remote/fabric/tsline.py); per-object TRACE lines
give the send and arrival timeline that gap, duplicate and recovery figures
come from.
"""
import json
from pathlib import Path
import re
import shlex
import shutil
import time
import urllib.parse
import uuid

import config
from fabric import certs, faults, topology
from fabric.adapter import Unsupported
from fabric.docker import CLIP, DockerFabric, FabricError, link_delays

MODES = {'stream', 'setup', 'media', 'fetch', 'tuples', 'announce', 'sessions', 'config'}
# Namespaces that concatenate alike under the run's namespace, and each publisher's extra object size.
TUPLES = (('a', ('a', 'bc'), 0), ('b', ('ab', 'c'), 300))
SCENARIO_KEYS = {'description', 'mode', 'publisher', 'subscribers', 'pub_ns', 'sub_start_s', 'peering_poll_s',
                 'state_poll_ms', 'settle_s', 'gap_s', 'warm_s', 'cold_order', 'namespace_check', 'netdev_s',
                 'event', 'population', 'audio_frames_per_group', 'fetch_history', 'expect_across', 'datagram',
                 'expect_remote', 'subscriber', 'expect_path', 'pub_start_s', 'sub_stop_s', 'expect_links',
                 'back_publisher', 'track', 'late_s', 'rendezvous_s', 'video', 'relay_events'}
EXPECT_REMOTE_KEYS = {'publisher_adapter', 'expect', 'defect'}
POPULATION_KEYS = {'edge', 'subs', 'subs_per_proc'}
SUBSCRIBER_KEYS = {'name', 'on', 'expect'}
PATH_KEYS = {'node', 'from_s', 'to_s', 'carries', 'subscribed', 'own_subscribe', 'label'}
PATH_STATES = ('carries', 'subscribed', 'own_subscribe')
LINK_KEYS = {'from_s', 'to_s', 'carries', 'label'}
DEFAULTS = dict(object_size=1000, rate=30, group_size=30)
# How often relay_events reads the relays' event logs.
EVENTS_S = 0.5
# A publisher trace line for the first object of a group, after its tsline host time.
GROUP_START = re.compile(r'^(\S+) .*TRACE: MOQT send: object \d+\.0 ')
# A video test's playout buffer, in the catalog and the player links.
VIDEO_LATENCY_MS = 500
# Where config-check mounts its files in the relay's image.
CHECK_DIR = '/check'


class DraftRefused(config.ConfigError):
    """A relay in the test does not take a MoQT draft its clients would use there."""


def seconds(value, positive=False):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and (value > 0 if positive else value >= 0)


def window(at, exp, keys):
    """Check an expectation window from_s-to_s and its boolean keys."""
    t0, t1 = exp.get('from_s'), exp.get('to_s')
    if not all(isinstance(t, (int, float)) for t in (t0, t1)) or not 0 <= t0 < t1:
        raise config.ConfigError(f'{at}: from_s and to_s are seconds from the run start, from_s first')
    states = [k for k in keys if k in exp]
    if not states or any(not isinstance(exp[k], bool) for k in states):
        named = ', '.join(keys[:-1]) + ' or ' + keys[-1] if len(keys) > 1 else keys[0]
        raise config.ConfigError(f'{at}: give {named} as true or false')


def load_scenario(name):
    path = config.need('scenarios', [f'fabric/{name}.toml'])
    where = config.shown(path)
    data = config.read_toml(path)
    config.only_keys(where, data, SCENARIO_KEYS)
    if data.get('mode') not in MODES:
        raise config.ConfigError(f'{where}: mode must be one of {", ".join(sorted(MODES))}')
    if data.get('cold_order', 'nearest') not in ('nearest', 'farthest'):
        raise config.ConfigError(f'{where}: cold_order must be nearest or farthest')
    if data.get('expect_across', 'pass') not in ('pass', 'fail'):
        raise config.ConfigError(f'{where}: expect_across must be pass or fail')
    remote = data.get('expect_remote')
    if remote is not None:
        config.only_keys(f'{where}: expect_remote', remote, EXPECT_REMOTE_KEYS)
        if remote.get('expect') != 'fail' or not remote.get('defect'):
            raise config.ConfigError(f'{where}: expect_remote needs expect = "fail" and a defect description')
    for i, pop in enumerate(data.get('population', []), 1):
        config.only_keys(f'{where}: population {i}', pop, POPULATION_KEYS)
        config.positive_int(f'{where}: population {i}', 'subs', pop.get('subs'))
    names = set()
    for i, sub in enumerate(data.get('subscriber', []), 1):
        at = f'{where}: subscriber {i}'
        config.only_keys(at, sub, SUBSCRIBER_KEYS)
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]*', str(sub.get('name', ''))) or sub['name'] in names:
            raise config.ConfigError(f'{at}: name must be a distinct lower-case word such as far-1')
        names.add(sub['name'])
        if not isinstance(sub.get('on'), str):
            raise config.ConfigError(f'{at}: on must name a relay or a role')
        if sub.get('expect', 'complete') not in ('complete', 'none'):
            raise config.ConfigError(f'{at}: expect must be complete or none')
    for i, exp in enumerate(data.get('expect_path', []), 1):
        at = f'{where}: expect_path {i}'
        config.only_keys(at, exp, PATH_KEYS)
        if not isinstance(exp.get('node'), str):
            raise config.ConfigError(f'{at}: node must name a relay or a role')
        window(at, exp, PATH_STATES)
    for i, exp in enumerate(data.get('expect_links', []), 1):
        at = f'{where}: expect_links {i}'
        config.only_keys(at, exp, LINK_KEYS)
        window(at, exp, ('carries',))
    for key in ('video', 'relay_events'):
        if not isinstance(data.get(key, False), bool):
            raise config.ConfigError(f'{where}: {key} must be true or false')
    stream_only = [k for k in ('subscriber', 'expect_path', 'expect_links', 'back_publisher', 'pub_start_s',
                               'sub_stop_s', 'rendezvous_s', 'video', 'relay_events') if data.get(k)]
    if stream_only and data['mode'] != 'stream':
        raise config.ConfigError(f'{where}: {", ".join(stream_only)} need mode = "stream"')
    if data.get('pub_ns', False) not in (True, False, 'both'):
        raise config.ConfigError(f'{where}: pub_ns must be true, false or "both"')
    if not isinstance(data.get('track', ''), str):
        raise config.ConfigError(f'{where}: track must be a track name, which may be empty')
    for key in ('pub_start_s', 'sub_start_s', 'sub_stop_s'):
        if key in data and not seconds(data[key]):
            raise config.ConfigError(f'{where}: {key} must be seconds from the run start')
    if 'sub_stop_s' in data and data['sub_stop_s'] <= data.get('sub_start_s', 2):
        raise config.ConfigError(f'{where}: sub_stop_s must come after sub_start_s')
    if not seconds(data.get('gap_s', 0)):
        raise config.ConfigError(f'{where}: gap_s must be seconds, 0 or more')
    for key in ('late_s', 'rendezvous_s'):
        if key in data and not seconds(data[key], positive=True):
            raise config.ConfigError(f'{where}: {key} must be seconds above 0')
    if not isinstance(data.get('back_publisher', ''), str):
        raise config.ConfigError(f'{where}: back_publisher must name a relay or a role')
    for key in ('event', 'population', 'subscriber', 'expect_path', 'expect_links'):
        data.setdefault(key, [])
    return data


def subscriber_nodes(scen, order):
    """The relays subscribers run on: every relay (all), every relay but the publisher's (others), or those named."""
    want = scen.get('subscribers', ['all'])
    if want == ['all']:
        return list(order)
    if want == ['others']:
        publisher = topology.resolve(scen.get('publisher', 'ingest'), order)
        return [n for n in order if n != publisher]
    return [topology.resolve(n, order) for n in want]


def provider(deployment, link_list=None):
    """The fabric for a deployment: Docker on one host, or the selected testbed's VMs."""
    if deployment.provider == 'docker':
        return DockerFabric(deployment, link_list)
    from fabric.vm import VMFabric
    return VMFabric(deployment, link_list)


class Run:
    def __init__(self, deployment, test, label, out_root):
        self.dep, self.test, self.label = deployment, test, label
        spec = deployment.fabric
        self.scen = load_scenario(test['scenario'])
        at = f'test {test["scenario"]}'
        try:
            self.subs = {s['name']: dict(on=topology.resolve(s['on'], spec.order), expect=s.get('expect', 'complete'))
                         for s in self.scen['subscriber']}
            self.paths = [dict(e, node=topology.resolve(e['node'], spec.order)) for e in self.scen['expect_path']]
            self.back = (topology.resolve(self.scen['back_publisher'], spec.order)
                         if self.scen.get('back_publisher') else None)
            faults.validate(self.scen['event'], spec.order, self.subs)
        except (topology.TopologyError, faults.FaultError) as exc:
            raise config.ConfigError(f'{at}: {exc}') from exc
        clash = set(self.subs) & set(spec.order)
        if clash:
            raise config.ConfigError(f'{at}: subscriber names {", ".join(sorted(clash))} are relay names')
        late = [e['to_s'] for e in self.paths + self.scen['expect_links'] if e['to_s'] > test['seconds']]
        if late or self.scen.get('sub_stop_s', 0) > test['seconds']:
            raise config.ConfigError(f'{at}: expectation windows or sub_stop_s end after the test\'s '
                                     f'{test["seconds"]} s')
        if self.scen['mode'] == 'stream' and self.scen.get('gap_s'):
            last = max((t for t, _ in self.sub_starts(spec.order)), default=0)
            end = self.scen.get('sub_stop_s', test['seconds'] - 2)
            if last >= min([end, *(e['at_s'] for e in self.scen['event'])]):
                raise config.ConfigError(f'{at}: with gap_s the last subscriber starts at {last:g} s, which must come '
                                         'before the first event and the subscribers\' end')
        if 'subs' in test and not self.scen['population']:
            raise config.ConfigError(f'{at}: subs sets the size of a population, and {test["scenario"]} has none')
        if self.back and self.back == topology.resolve(self.scen.get('publisher', 'ingest'), spec.order):
            raise config.ConfigError(f'{at}: back_publisher is the publisher\'s relay')
        shape = test.get('topology', spec.topology)
        custom = [tuple(p) for p in test.get('links') or spec.custom]
        self.links = topology.links(shape, spec.order, spec.hub, custom, test.get('seed', spec.seed),
                                    test.get('degree', spec.degree))
        spec.check_links(self.links, f'test {test["scenario"]}')
        self.fab = provider(deployment, self.links)
        self.draft = test.get('draft', spec.draft)
        self.pub_draft = test.get('pub_draft', self.draft)
        self.sub_draft = test.get('sub_draft', self.draft)
        try:
            used = self.client_drafts()
        except topology.TopologyError as exc:
            raise config.ConfigError(f'{at}: {exc}') from exc
        for n, want in used.items():
            drafts = self.fab.adapter_for(n).drafts
            bad = sorted(d for d in want if drafts and d not in drafts)
            if bad:
                raise DraftRefused(f'test {test["scenario"]}: {n} ({self.fab.adapter_for(n).name}) takes '
                                   f'MoQT draft {", ".join(map(str, drafts))} only, not {bad[0]}')
        self.out = Path(out_root) / label
        self.dir = self.fab.results_dir(label)
        self.ns = f'fab-{uuid.uuid4().hex[:6]}'
        self.back_ns = f'{self.ns}-back'
        self.video_ns = f'{self.ns}-video' if self.scen.get('video') else None
        if self.video_ns:
            self.check_clip(at)
        self.track = self.scen.get('track', 'probe')
        self.opts = {k: test.get(k, v) for k, v in DEFAULTS.items()}
        self.where = {}
        self.events = []
        self.t_start = None
        self.t_zero = None

    def check_clip(self, at):
        clip = self.fab.spec.clip
        if clip is None:
            raise config.ConfigError(f'{at}: publishes a video; name an mp4 as clip in [fabric]')
        if not clip.is_file():
            raise config.ConfigError(f'{at}: no clip at {clip} (FABRIC.md, Video, has an ffmpeg line for one)')

    def launch(self, name, argv, where=None, limit_s=None, pidfile=None):
        where = where or self.fab.client()
        if pidfile:
            argv = ['sh', '-c', f'echo $$ > {pidfile}; exec "$@"', 'sh', *argv]
        cmd = ' '.join(shlex.quote(str(a)) for a in argv)
        if limit_s:
            cmd = f'timeout -s INT {int(limit_s)} {cmd}'
        script = (f'export PYTHONUNBUFFERED=1; mkdir -p {self.dir}; set -o pipefail; '
                  f'{cmd} 2>&1 | python3 {self.fab.bin_dir}/tsline.py > {self.dir}/{name}.log; '
                  f'echo $? > {self.dir}/{name}.rc')
        self.fab.exec(where, f'bash -c {shlex.quote(script)}', user=self.fab.user, detach=True)
        self.where[name] = where

    def tool(self, module):
        return [self.fab.python, '-m', module]

    def node(self, role):
        return topology.resolve(self.scen.get(role, 'ingest'), self.fab.order)

    def client_drafts(self):
        """{relay: MoQT drafts its clients use}: the publishers' draft where they publish, the subscribers'
        where they subscribe."""
        order, mode = self.fab.order, self.scen['mode']
        if mode in ('sessions', 'config'):
            return {}
        out = {}
        for n in [self.node('publisher')] + ([self.back] if self.back else []):
            out.setdefault(n, set()).add(self.pub_draft)
        subs = set(subscriber_nodes(self.scen, order)) | {s['on'] for s in self.subs.values()}
        for pop in self.scen['population']:
            subs |= set(self.fab.managed) if pop.get('edge') == 'each' else {topology.resolve(pop['edge'], order)}
        if mode == 'fetch':
            subs.add(self.node('publisher'))
        for n in subs:
            out.setdefault(n, set()).add(self.sub_draft)
        return out

    def media_off(self):
        """True when a stream starts no subscriber of any kind, so its links carry only mesh control."""
        return (self.scen['mode'] == 'stream' and not subscriber_nodes(self.scen, self.fab.order)
                and not self.subs and not self.scen['population'] and not self.back and not self.video_ns)

    def pub_ns(self, default):
        """The publisher's announcement: the test's pub_ns, else the scenario's, else default."""
        return self.test.get('pub_ns', self.scen.get('pub_ns', default))

    def pub_argv(self, seconds, pub_ns=False, extra=(), ns=None, size=None, node=None):
        """pub_bench on node (the publisher's relay); pub_ns True announces the namespace only, "both" the
        namespace and the track."""
        argv = [*self.tool('aiomoqt.tools.pub_bench'), self.fab.client_url(node or self.node('publisher')), '-k',
                '--draft', self.pub_draft, '-N', ns or self.ns, '-T', self.track, '-s', size or self.opts['object_size'],
                '-r', self.opts['rate'], '-g', self.opts['group_size'], '-t', int(seconds), '--log', 'data=trace']
        announce = {True: ['--pub-ns'], 'both': ['--pub-both']}.get(pub_ns, [])
        return argv + announce + (['-D'] if self.scen.get('datagram') else []) + list(extra)

    def sub_argv(self, node, seconds, ns=None, where=None):
        """sub_bench on node; with rendezvous_s its SUBSCRIBE carries RENDEZVOUS_TIMEOUT, which draft 18 added."""
        wait = self.scen.get('rendezvous_s')
        return [*self.tool('aiomoqt.tools.sub_bench'), self.fab.client_url(node, where), '-k', '--draft', self.sub_draft,
                '-N', ns or self.ns, '-T', self.track, '-t', int(seconds), '-i', 1, '--log', 'data=trace',
                *(['--rendezvous-timeout', wait] if wait and int(self.sub_draft) >= 18 else [])]

    def discover_argv(self, node, seconds):
        return [self.fab.python, f'{self.fab.bin_dir}/discover.py', self.fab.client_url(node), '-k',
                '--draft', self.sub_draft, '--prefix', self.ns, '-t', int(seconds)]

    def peer_argv(self, name, seconds):
        """A peer node's command from its template: {peers} dials each relay it names."""
        fab = self.fab
        peers = ' '.join(f'--peer {fab.access(n)}:{fab.adapter_for(n).peer_port}' for n in fab.spec.peer_dials(name))
        text = fab.spec.peer_template(name).format(peers=peers, node=name, seconds=int(seconds),
                                                   output=f'{self.dir}/peer-{name}.json',
                                                   namespace=self.ns, track=self.track)
        return shlex.split(text)

    def sub_action(self, verb, name):
        """Start a named subscriber until the run's end, or signal it: INT to stop (it prints its
        summary), KILL to kill. Returns {on, t0, t1, rc} on the host clock."""
        node, log = self.subs[name]['on'], f'sub-{name}'
        pidfile = f'{self.dir}/{log}.pid'
        if verb == 'sub.start':
            left = self.test['seconds'] - (time.monotonic() - self.t_start) - 2
            t0 = self.fab.now()
            where = self.fab.sub_target(node)
            self.launch(log, self.sub_argv(node, max(1, left), where=where), where=where, pidfile=pidfile)
            return dict(on=node, t0=t0, t1=self.fab.now(), rc=0)
        signal = 'INT' if verb == 'sub.stop' else 'KILL'
        r = self.fab.exec(self.where[log], faults.timed(f'kill -{signal} "$(cat {pidfile})"'))
        return dict(on=node, **json.loads(r.stdout))

    def start_peers(self, seconds):
        for name in getattr(self.fab, 'peers', []):
            self.launch(f'peer-{name}', self.peer_argv(name, seconds), where=self.fab.peer_target(name))

    def sample_namespaces(self):
        """Namespaces once from each relay whose state is not polled, as ns-sample-<node>.json."""
        fab = self.fab
        for n in fab.order:
            adapter = fab.adapter_for(n)
            if 'state' in adapter.poll_urls(n):
                continue
            try:
                t = fab.now()
                found = adapter.namespaces(fab, n)
            except (FabricError, ValueError, Unsupported):
                continue
            if found is not None:
                (self.out / f'ns-sample-{n}.json').write_text(json.dumps({'t': t, 'namespaces': sorted(found)}) + '\n')

    def populations(self, seconds):
        """load_sim subscribers on each population's edge, spread over the load targets. "each" is every relay the
        harness runs; an outside relay gets a population only when one names it."""
        targets = self.fab.load_targets()
        k = 0
        for pop in self.scen['population']:
            edges = self.fab.managed if pop.get('edge') == 'each' else [topology.resolve(pop['edge'], self.fab.order)]
            for edge in edges:
                where = targets[k % len(targets)]
                k += 1
                name = f'pop-{edge}-{k}'
                argv = [*self.tool('aiomoqt.tools.load_sim'), self.fab.client_url(edge), '-k', '--draft', self.sub_draft,
                        '--role', 'sub', '-N', self.ns, '-T', self.track, '-s', self.opts['object_size'],
                        '-r', self.opts['rate'], '-g', self.opts['group_size'],
                        '--subs', self.test.get('subs', pop['subs']), '--subs-per-proc', pop.get('subs_per_proc', 100),
                        '-t', int(seconds), '-i', 1, '--report', f'{self.dir}/{name}.csv']
                self.launch(name, argv, where=where)

    def wait(self, names, limit_s):
        end = time.time() + limit_s
        while True:
            done = set()
            for target in {self.where[n] for n in names}:
                done |= self.fab.done(self.label, target)
            if set(names) <= done or time.time() > end:
                return sorted(set(names) - done)
            time.sleep(1)

    def sub_starts(self, order):
        """[(seconds from the run start, relay)] of a stream's reference subscribers, gap_s apart."""
        first, gap = self.scen.get('sub_start_s', 2), self.scen.get('gap_s', 0)
        return [(first + gap * i, n) for i, n in enumerate(subscriber_nodes(self.scen, order))]

    def stream(self):
        """The publisher at pub_start_s (and a second one on back_publisher, whose track every subscriber
        relay also receives), reference subscribers from sub_start_s (gap_s apart) to sub_stop_s, and the events."""
        secs = self.test['seconds']
        sub_start, pub_start = self.scen.get('sub_start_s', 2), self.scen.get('pub_start_s', 0)
        sub_end = self.scen.get('sub_stop_s', secs - 2)
        self.fab.telemetry(self.label, secs + 10, peering_s=self.test.get('peering_poll_s', self.scen.get('peering_poll_s', 5)),
                           netdev_s=self.scen.get('netdev_s', 0.25),
                           events_s=EVENTS_S if self.scen.get('relay_events') else None)
        self.t_zero = self.fab.now()
        start = self.t_start = time.monotonic()
        steps = [(pub_start, 0, None), *((at, 1, n) for at, n in self.sub_starts(self.fab.order)), (sub_start, 2, None)]
        for at, step, n in sorted(steps, key=lambda s: s[:2]):
            time.sleep(max(0.0, start + at - time.monotonic()))
            if step == 0:
                self.launch('pub', self.pub_argv(secs + 5 - pub_start, self.pub_ns(False)))
                if self.back:
                    self.launch('pub-back', self.pub_argv(secs + 5 - pub_start, self.pub_ns(False), ns=self.back_ns,
                                                          node=self.back))
                if self.video_ns:
                    self.launch('video', self.video_argv(secs + 5 - pub_start))
                self.start_peers(secs)
            elif step == 1:
                where = self.fab.sub_target(n)
                self.launch(f'sub-{n}', self.sub_argv(n, sub_end - at, where=where), where=where)
                if self.back:
                    self.launch(f'back-{n}', self.sub_argv(n, sub_end - at, ns=self.back_ns, where=where), where=where)
            elif self.scen['population']:
                self.populations(sub_end - sub_start - 2)
        self.events = faults.Timeline(self.scen['event'], self.out / 'faults.jsonl').run(
            self.fab, start, subs=self.sub_action, group_clock=self.group_clock)
        return self.wait(list(self.where), secs + 90)

    def group_clock(self):
        """(host time the publisher's latest group started, group length in seconds), or None before its first
        group."""
        where = self.where.get('pub')
        if where is None:
            return None
        r = self.fab.exec(where, f"grep -E 'TRACE: MOQT send: object [0-9]+\\.0 ' {self.dir}/pub.log | tail -1",
                          check=False)
        m = GROUP_START.match(r.stdout.strip())
        if not m:
            return None
        return float(m[1]), self.opts['group_size'] / self.opts['rate']

    def video_argv(self, seconds):
        """pub_media looping the deployment's clip on the publisher's relay, under its own namespace."""
        return [*self.tool('aiomoqt.tools.pub_media'), self.fab.client_url(self.node('publisher')), '-k',
                '--draft', self.pub_draft, '-N', self.video_ns, '--mp4', f'{self.fab.bin_dir}/{CLIP}', '--loop',
                '--target-latency', VIDEO_LATENCY_MS, '-t', int(seconds)]

    def watch_links(self):
        """{relay: player link} for each relay with a viewer_port or viewer_url; without a player page, the link's
        query alone. An outside relay's certificate is its own, so its link carries no hash."""
        links = {}
        page = self.fab.spec.player or ''
        for node, url in self.fab.viewers().items():
            pin = {} if node in self.fab.outside else dict(hash=certs.fingerprint(self.fab.certificate(node)))
            query = dict(url=url, ns=self.video_ns, v=self.sub_draft, **pin, catalogBootstrap='subscribe',
                         cushion=VIDEO_LATENCY_MS)
            links[node] = page + ('&' if '?' in page else '?') + urllib.parse.urlencode(query)
        return links

    def cold_warm(self):
        subs = subscriber_nodes(self.scen, self.fab.order)
        if self.scen.get('cold_order', 'nearest') == 'farthest':
            subs.reverse()
        return subs

    def setup(self):
        settle, gap, warm = self.scen.get('settle_s', 5), self.scen.get('gap_s', 2), self.scen.get('warm_s', 6)
        subs = self.cold_warm()
        total = settle + 2 * gap * len(subs) + warm + 4
        self.fab.telemetry(self.label, total + 5, peering_s=self.test.get('peering_poll_s', self.scen.get('peering_poll_s', 2)),
                           netdev_s=self.scen.get('netdev_s', 0.25),
                           state_ms=self.scen.get('state_poll_ms', 20) if self.scen.get('namespace_check') else None,
                           state_s=settle + 2)
        time.sleep(0.5)
        self.launch('pub', self.pub_argv(total + 5, self.pub_ns(True)))
        self.start_peers(total)
        time.sleep(settle)
        if self.scen.get('namespace_check'):
            self.sample_namespaces()
        for i, n in enumerate(subs):
            self.launch(f'cold-{n}', self.sub_argv(n, total - settle - gap * i))
            time.sleep(gap)
        for n in subs:
            self.launch(f'warm-{n}', self.sub_argv(n, warm))
            time.sleep(gap)
        return self.wait(list(self.where), total + 60)

    def media(self):
        """pub_media (catalog and tone) on the publisher's relay; one late sub_media --analyze per relay."""
        settle, gap, warm = self.scen.get('settle_s', 5), self.scen.get('gap_s', 2), self.scen.get('warm_s', 10)
        subs = self.cold_warm()
        total = settle + gap * len(subs) + warm + 4
        self.fab.telemetry(self.label, total + 5, peering_s=self.scen.get('peering_poll_s', 5),
                           netdev_s=self.scen.get('netdev_s', 0.25))
        argv = [*self.tool('aiomoqt.tools.pub_media'), self.fab.client_url(self.node('publisher')), '-k',
                '--draft', self.pub_draft, '-N', self.ns, '-t', int(total + 5)]
        if self.scen.get('audio_frames_per_group'):
            argv += ['--audio-frames-per-group', self.scen['audio_frames_per_group']]
        self.launch('pub', argv)
        time.sleep(settle)
        for n in subs:
            self.launch(f'media-{n}', [*self.tool('aiomoqt.tools.sub_media'), self.fab.client_url(n), '-k',
                                       '--draft', self.sub_draft, '-N', self.ns, '--analyze', '--inspect', 3,
                                       '-i', 1, '-t', int(warm), '--report', f'{self.dir}/media-{n}.csv'])
            time.sleep(gap)
        return self.wait(list(self.where), total + 60)

    def fetch(self):
        """A joining FETCH for groups already published, on the publisher's relay (the control) and on
        every other relay, one at a time."""
        settle, gap, warm = self.scen.get('settle_s', 5), self.scen.get('gap_s', 2), self.scen.get('warm_s', 6)
        subs = self.cold_warm()
        total = settle + (gap + warm) * len(subs) + 4
        self.fab.telemetry(self.label, total + 5, peering_s=self.scen.get('peering_poll_s', 5),
                           netdev_s=self.scen.get('netdev_s', 0.25))
        history = self.scen.get('fetch_history', 1048576)
        self.launch('pub', self.pub_argv(total + 5, extra=['--fetch-history', history]))
        # A publisher sends nothing until a subscriber asks; this one makes the history exist.
        time.sleep(0.5)
        self.launch(f'hold-{self.node("publisher")}', self.sub_argv(self.node('publisher'), total))
        time.sleep(settle)
        for n in subs:
            self.launch(f'fetch-{n}', [*self.tool('aiomoqt.examples.join_example'), self.fab.client_url(n), '-k',
                                       '--draft', self.sub_draft, '-N', self.ns, '-T', self.track, '-d'],
                        limit_s=warm)
            time.sleep(warm + gap)
        return self.wait(list(self.where), 60)

    def tuple_spec(self):
        """{key: {namespace, object_size}} of the tuples mode's two publishers."""
        return {key: dict(namespace='/'.join((self.ns, *parts)), object_size=self.opts['object_size'] + extra)
                for key, parts, extra in TUPLES}

    def tuples(self):
        """Two publishers on the publisher's relay whose namespaces concatenate alike, then a subscriber to
        each on every relay; each must receive only its own track."""
        settle, warm = self.scen.get('settle_s', 5), self.scen.get('warm_s', 10)
        total = settle + warm + 6
        self.fab.telemetry(self.label, total + 5, peering_s=self.scen.get('peering_poll_s', 5),
                           netdev_s=self.scen.get('netdev_s', 0.25))
        spec = self.tuple_spec()
        for key, t in spec.items():
            self.launch(f'pub-{key}', self.pub_argv(total + 5, ns=t['namespace'], size=t['object_size']))
        self.start_peers(total)
        time.sleep(settle)
        for n in subscriber_nodes(self.scen, self.fab.order):
            for key, t in spec.items():
                self.launch(f'tuple-{key}-{n}', self.sub_argv(n, warm, ns=t['namespace']))
        return self.wait(list(self.where), total + 60)

    def announce_spec(self):
        """{key: {namespace, track, pub_ns}} of the announce mode's publishers: one PUBLISH_NAMESPACE, one PUBLISH."""
        return {'namespace': dict(namespace=f'{self.ns}/namespace', track=self.track, pub_ns=True),
                'track': dict(namespace=f'{self.ns}/track', track=self.track, pub_ns=False)}

    def announce(self):
        """A discovery client on every subscriber relay, then the publishers on the publisher's relay for warm_s;
        gap_s after they end, a late discovery client per relay for late_s."""
        settle, warm = self.scen.get('settle_s', 3), self.scen.get('warm_s', 10)
        gap, late = self.scen.get('gap_s', 5), self.scen.get('late_s', 5)
        total = settle + warm + gap + late + 4
        self.fab.telemetry(self.label, total + 5,
                           peering_s=self.test.get('peering_poll_s', self.scen.get('peering_poll_s', 5)),
                           netdev_s=self.scen.get('netdev_s', 0.25))
        self.t_zero = self.fab.now()
        nodes = subscriber_nodes(self.scen, self.fab.order)
        for n in nodes:
            self.launch(f'discover-{n}', self.discover_argv(n, settle + warm + gap))
        time.sleep(settle)
        for key, a in self.announce_spec().items():
            self.launch(f'pub-{key}', self.pub_argv(warm, a['pub_ns'], ns=a['namespace'],
                                                    extra=['--log', 'control=info']))
        time.sleep(warm + gap)
        for n in nodes:
            self.launch(f'late-{n}', self.discover_argv(n, late))
        return self.wait(list(self.where), late + 60)

    def sessions(self):
        """Each relay's peer sessions and its own identity, settle_s after the links are up, as sessions-<node>.json."""
        fab = self.fab
        self.t_zero = fab.now()
        time.sleep(self.scen.get('settle_s', 5))
        for n in fab.order:
            ad = fab.adapter_for(n)
            doc = {'t': fab.now()}
            for key, call in (('peers', ad.peer_state), ('identity', ad.node_identity)):
                try:
                    doc[key] = call(fab, n)
                except Unsupported as exc:
                    doc.update({key: None, f'{key}_skipped': str(exc)})
                except (FabricError, ValueError) as exc:
                    doc.update({key: None, f'{key}_error': str(exc)})
            (self.out / f'sessions-{n}.json').write_text(json.dumps(doc, indent=1) + '\n')
        return []

    def check_folder(self, node, files):
        """A local folder of config variants and certificates for config_check: the node's own certificate and key,
        that key readable by its group, and an expired certificate from the testbed CA."""
        fab = self.fab
        folder = fab.local_dir / 'check' / node
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
        own = fab.local_dir / 'stack' / 'nodes' / node / 'certs'
        pem, key = certs.expired_leaf(fab.local_dir / 'certs', 'expired')
        for src, name, mode in ((own / 'relay.pem', 'relay.pem', 0o644), (own / 'relay.key', 'relay.key', 0o600),
                                (own / 'relay.key', 'group.key', 0o640), (pem, 'expired.pem', 0o644),
                                (key, 'expired.key', 0o600)):
            (folder / name).write_bytes(Path(src).read_bytes())
            (folder / name).chmod(mode)
        for name, text in files.items():
            (folder / name).write_text(text)
        return folder

    def config_check(self):
        """Each relay image's config validation, once per image: variants of a node's rendered config through the
        relay's validator, and a node started with its other peering method, whose peer verbs must be refused."""
        fab = self.fab
        self.t_zero = fab.now()
        rows, checked, ctx = [], set(), fab.ctx()
        for n in fab.order:
            ad, image = fab.adapter_for(n), fab.spec.node_image(n)
            if n in fab.outside:
                rows.append(dict(node=n, adapter=ad.name, skipped=f'{n} is an outside relay'))
                continue
            try:
                cases = ad.config_cases(n, ctx, CHECK_DIR)
            except Unsupported as exc:
                rows.append(dict(node=n, adapter=ad.name, skipped=str(exc)))
                continue
            if image in checked:
                continue
            checked.add(image)
            try:
                other = ad.other_method(n, ctx, CHECK_DIR)
            except Unsupported:
                other = None
            files = {f'{c["case"]}.yaml': c['config'] for c in cases}
            if other:
                files[other['name']] = other['config']
            folder = self.check_folder(n, files)
            for c in cases:
                r = fab.image_run(n, image, folder, ad.validate_argv(f'{CHECK_DIR}/{c["case"]}.yaml'), CHECK_DIR)
                rows.append(dict(node=n, adapter=ad.name, image=image, case=c['case'], expect=c['expect'],
                                 says=c['says'], rc=r['rc'], out=r['out']))
            if other:
                rows += self.other_method_check(n, ad, image, folder, other)
        (self.out / 'config-check.json').write_text(json.dumps(rows, indent=1) + '\n')
        return []

    def other_method_check(self, node, ad, image, folder, other, limit_s=30):
        """Start the node's image on its other peering method beside the relay, and send it the peer verbs."""
        fab = self.fab
        name = f'{fab.relay(node)}-{other["method"]}'
        head = dict(node=node, adapter=ad.name, image=image)
        rows = []
        r = fab.image_run(node, image, folder, other['argv'], CHECK_DIR, name=name)
        try:
            end = time.time() + limit_s
            up = None
            while r['rc'] == 0 and up is None and time.time() < end:
                try:
                    got = fab.admin(node, 'GET', other['ready'], base=other['base'])
                    up = got if got['status'] == 200 else None
                except (FabricError, ValueError):
                    up = None
                if up is None:
                    time.sleep(1)
            if up is not None:
                try:
                    body = json.loads(up['body'])
                except ValueError:
                    body = {}
                reports = other.get('reports') or {}
                rows.append(dict(head, case=f'{other["ready"]} on a {other["method"]} node', expect_body=reports,
                                 body={k: (body or {}).get(k) for k in reports}, out=up['body'][:500]))
                peer = next(p for p in fab.order if p != node)
                for v in ad.other_method_verbs(fab, node, peer, other['base']):
                    rows.append(dict(head, case=f'{v["verb"]} on a {other["method"]} node', expect_status=v['expect'],
                                     status=v['status'], out=v['body'][:500]))
        finally:
            logs = fab.image_remove(node, name)
        if not rows:
            rows.append(dict(head, case=f'a {other["method"]} node starts', error=f'no answer within {limit_s} s',
                             out=f'{r["out"]}\n{logs}'.strip()[-2000:]))
        return rows

    def execute(self, keep=False):
        self.out.mkdir(parents=True, exist_ok=True)
        fab = self.fab
        meta = dict(label=self.label, deployment=self.dep.name, provider=fab.kind, test=self.test,
                    scenario=self.scen, links=self.links, order=fab.order, namespace=self.ns, track=self.track,
                    draft=self.draft, pub_draft=self.pub_draft, sub_draft=self.sub_draft, options=self.opts,
                    adapter=fab.adapter.name, back_publisher=self.back, mesh=fab.spec.mesh,
                    cell=fab.spec.cell(fab.order), media_off=self.media_off(),
                    back_namespace=self.back_ns if self.back else None,
                    announce=self.announce_spec() if self.scen['mode'] == 'announce' else None,
                    adapters={n: fab.adapter_for(n).name for n in fab.order},
                    dialers={'-'.join(p): topology.dialer(*p, fab.order, fab.spec.dialers) for p in self.links},
                    metrics={f'{a}>{b}': m for (a, b), m in fab.spec.metrics.items()},
                    link_delays={'-'.join(p): ms for p, ms in link_delays(fab).items()},
                    peers=list(getattr(fab, 'peers', [])),
                    outside={n: dict(host=fab.nodes[n]['external'], address=ip) for n, ip in fab.outside.items()},
                    regions={n: r for n in fab.managed if (r := fab.nodes[n].get('region', self.dep.region))},
                    sub_targets={n: fab.sub_target(n) for n in fab.order},
                    tuples=self.tuple_spec() if self.scen['mode'] == 'tuples' else None,
                    named_subscribers=self.subs,
                    expect_path=self.paths,
                    peer_dials={n: fab.spec.peer_dials(n) for n in getattr(fab, 'peers', [])},
                    namespace_nodes=[n for n in fab.managed if 'state' in fab.adapter_for(n).poll_urls(n)],
                    addressing={'access': fab.addr['access'],
                                'links': [{'pair': list(k), **v} for k, v in fab.addr['links'].items()]})
        try:
            took = fab.up()
        except Exception:
            if not keep:
                fab.down()
            raise
        fab.ids()
        fab.reset(self.label)
        meta.update(links_up_s=took, started=fab.now(),
                    relay_image=fab.image_info(fab.spec.node_image(fab.managed[0])),
                    images={n: fab.image_info(fab.spec.node_image(n)) for n in fab.managed},
                    lab_image=fab.image_info(fab.spec.lab_image) if fab.kind == 'docker' else None)
        r = fab.exec(fab.client(), f'{fab.python} -m aiomoqt.versions 2>&1 | head -5', check=False)
        meta['client_versions'] = r.stdout.strip().splitlines()
        if self.video_ns:
            meta['video'] = dict(namespace=self.video_ns, watch=self.watch_links())
            for node, link in meta['video']['watch'].items():
                print(f'watch on {node}: {link}', flush=True)
        # Partial until collect() rewrites it, so a live view can follow the test.
        self.write_meta(dict(meta, partial=True))
        fab.clock(self.label, 'start')
        missing = []
        try:
            missing = {'setup': self.setup, 'media': self.media, 'fetch': self.fetch, 'tuples': self.tuples,
                       'announce': self.announce, 'sessions': self.sessions,
                       'config': self.config_check}.get(self.scen['mode'], self.stream)()
        finally:
            try:
                meta['unfinished'] = missing
                meta['t_zero'] = self.t_zero
                meta['ended'] = fab.now()
                fab.clock(self.label, 'end')
                self.collect(meta)
            finally:
                if not keep:
                    fab.down()
        return self.out

    def collect(self, meta):
        fab = self.fab
        for n in fab.managed:
            final = {}
            adapter = fab.adapter_for(n)
            for name, call in (('peering', adapter.peer_state), ('state', adapter.state)):
                try:
                    final[name] = call(fab, n)
                except (FabricError, ValueError) as exc:
                    final[name] = {'error': str(exc)}
            (self.out / f'final-{n}.json').write_text(json.dumps(final, indent=1) + '\n')
            (self.out / f'relay-{n}.log').write_text(fab.logs(n))
        meta['leftover_impairments'] = faults.check(fab)
        if meta['leftover_impairments']:
            faults.clear_all(fab)
        try:
            fab.collect(self.label, self.out)
        except FabricError as exc:
            meta['pull_error'] = str(exc)
        stack = fab.local_dir / 'stack'
        rendered = [stack / 'compose.yaml'] if fab.kind == 'docker' else []
        rendered += [f for n in fab.managed for f in sorted((stack / 'nodes' / n).glob('*')) if f.is_file()]
        for src in rendered:
            dst = self.out / 'stack' / src.relative_to(stack)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
        self.write_meta(meta)

    def write_meta(self, meta):
        tmp = self.out / 'meta.json.tmp'
        tmp.write_text(json.dumps(meta, indent=1, default=str) + '\n')
        tmp.replace(self.out / 'meta.json')
