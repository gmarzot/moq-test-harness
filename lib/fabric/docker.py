"""Docker provider: every relay, a network-namespace holder per relay, and the clients, on one host.

Each relay runs in its own container inside a holder's network namespace, as a
pod does. The holder owns the relay's addresses, and its networks and qdiscs
survive the relay's kill and restart. Relays share an access network with the
clients and have one bridge network per wired relay pair, so impairing a link's
interface impairs exactly that link. The host is "local" or an ssh target; every
command runs there.
"""
import json
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import time

from fabric import adapter as adapters
from fabric import certs, faults, topology
from fabric.adapter import Unsupported

ROOT = Path(__file__).resolve().parents[2]
REMOTE_BIN = ROOT / 'remote' / 'fabric'
LAB_DOCKERFILE = ROOT / 'build' / 'lab-node.Dockerfile'
PEER_DOCKERFILE = ROOT / 'build' / 'fabric-peer.Dockerfile'
CLIP = 'clip.mp4'


def timed_out(script):
    """Wrap a host shell command so it prints "t0 t1 rc" on one line, then its output."""
    return (f't0=$(date +%s.%N); out=$( {{ {script}; }} 2>/dev/null ); rc=$?; t1=$(date +%s.%N); '
            'echo "$t0 $t1 $rc"; printf "%s\n" "$out"')


def parse_timed(text):
    head, _, out = text.partition('\n')
    t0, t1, rc = head.split()
    return {'t0': float(t0), 't1': float(t1), 'rc': int(rc), 'out': out.rstrip('\n')}


class FabricError(RuntimeError):
    """A fabric command that failed, with what it printed."""


def outside_addresses(spec, strict=True):
    """{outside relay: its IPv4 address, resolved from its host on this machine}. Not strict: None for a host that
    does not resolve, so the harness can still take its own relays down."""
    out = {}
    for n, host in spec.outside.items():
        try:
            out[n] = socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0]
        except OSError as exc:
            if strict:
                raise FabricError(f'{n}: cannot resolve {host}: {exc}') from exc
            out[n] = None
    return out


def check_outside(fab):
    """Refuse to start relays that would dial an outside relay whose host did not resolve."""
    lost = [f'{n} ({fab.spec.outside[n]})' for n, ip in fab.outside.items() if ip is None]
    if lost:
        raise FabricError(f'cannot resolve the host of {", ".join(lost)}')


def outside_url(node, adapter):
    """An outside relay's client URL: its client_url, else its adapter's port and path at its host."""
    return node.get('client_url') or f'moqt://{node["external"]}:{adapter.client_port}{adapter.client_path}'


def outside_links(order, outside):
    """{(relay, outside relay): link entry} with the outside end's address; the harness's end has none."""
    return {(a, b): {'name': None, 'outside': True, a: outside.get(a), b: outside.get(b)}
            for a, b in topology.links('full', order) if len({a, b} & set(outside)) == 1}


def runtime_metrics(fab):
    """Give each dialer that takes its session metric only at runtime the deployment's metric."""
    for (a, b), metric in fab.spec.runtime_metrics().items():
        r = fab.adapter_for(a).peer_metric(fab, a, b, metric)
        if not 200 <= r['status'] < 300:
            raise FabricError(f'{a}: session metric {metric} toward {b}: status {r["status"]} {r["body"][:200]}')


def link_delays(fab):
    """{(a, b): ms} for every relay pair with a link that has a static delay."""
    out = {}
    for a, b in fab.addr['links']:
        ms = fab.spec.link_delay(a, b)
        if ms:
            out[(a, b)] = ms
    return out


def apply_link_delays(fab):
    """Set each pair's static delay on both ends' sending side."""
    for (a, b), ms in link_delays(fab).items():
        for s, o in ((a, b), (b, a)):
            r = fab.link_action('link.impair', s, o, faults.delay_spec(ms))
            if r['rc']:
                raise FabricError(f'{s}: static delay {ms} ms toward {o}: exit {r["rc"]}')


class Host:
    def __init__(self, target, key=None):
        self.target = target
        self.key = key

    @property
    def local(self):
        return self.target == 'local'

    def argv(self, script):
        if self.local:
            return ['bash', '-c', script]
        # One multiplexed connection: a run issues hundreds of short commands.
        key = ['-i', self.key, '-o', 'StrictHostKeyChecking=accept-new'] if self.key else []
        return ['ssh', *key, '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', '-o', 'ControlMaster=auto',
                '-o', 'ControlPath=~/.ssh/mb-%C', '-o', 'ControlPersist=300', self.target,
                'bash -c ' + shlex.quote(script)]

    def sh(self, script, check=True, timeout=300, input=None):
        for attempt in range(3):
            r = subprocess.run(self.argv(script), capture_output=True, text=True, timeout=timeout, input=input)
            if self.local or r.returncode != 255:
                break
            time.sleep(2 * (attempt + 1))
        if check and r.returncode:
            raise FabricError(f'{self.target}: exit {r.returncode}: {script[:200]}\n{r.stderr.strip()[-2000:]}')
        return r

    def push(self, local_dir, remote_dir):
        """Copy local_dir's contents into remote_dir, replacing files of the same name."""
        if self.local and Path(local_dir).resolve() == Path(remote_dir).resolve():
            return
        tar = subprocess.Popen(['tar', '-C', str(local_dir), '-cf', '-', '.'], stdout=subprocess.PIPE)
        r = subprocess.run(self.argv(f'mkdir -p {shlex.quote(remote_dir)} && tar -C {shlex.quote(remote_dir)} -xf -'),
                           stdin=tar.stdout, capture_output=True, text=True, timeout=300)
        tar.wait()
        if r.returncode or tar.returncode:
            raise FabricError(f'copy to {self.target}:{remote_dir} failed: {r.stderr.strip()}')

    def pull(self, remote_dir, local_dir):
        Path(local_dir).mkdir(parents=True, exist_ok=True)
        src = subprocess.Popen(self.argv(f'tar -C {shlex.quote(remote_dir)} -cf - .'), stdout=subprocess.PIPE)
        r = subprocess.run(['tar', '-C', str(local_dir), '-xf', '-'], stdin=src.stdout, capture_output=True, text=True)
        src.wait()
        if r.returncode or src.returncode:
            raise FabricError(f'copy from {self.target}:{remote_dir} failed: {r.stderr.strip()}')


class DockerFabric:
    kind = 'docker'
    bin_dir = '/fabric/bin'
    python = 'python3'

    def __init__(self, deployment, link_list=None, host=None):
        self.dep = deployment
        self.spec = deployment.fabric
        self.adapter = adapters.get(self.spec.adapter)
        self.order = self.spec.order
        self.adapters = {n: adapters.get(self.spec.node_adapter(n)) for n in self.order}
        self.links = topology.normalize(link_list if link_list is not None else self.spec.links, self.order)
        self.peers = list(self.spec.peers)
        self.clients = [n['name'] for n in deployment.nodes if 'relay' not in n['roles'] and n['name'] not in self.peers]
        self.nodes = {n['name']: n for n in [*deployment.nodes, *deployment.external]}
        self.outside = outside_addresses(self.spec, strict=False)
        self.managed = [n for n in self.order if n not in self.outside]
        wired = [p for p in self.spec.wired(self.links) if not set(p) & set(self.outside)]
        self.addr = topology.addressing(self.managed, self.clients + self.peers, self.spec.subnet, wired,
                                        self.spec.link_prefix)
        self.addr['access']['hosts'].update({n: ip for n, ip in self.outside.items() if ip})
        self.addr['links'].update(outside_links(self.order, self.outside))
        self.project = f'mb-{deployment.name}'.lower()
        self.host = host or Host(deployment.host)
        self.local_dir = ROOT / '.testbed' / 'fabric' / deployment.name
        self.user = None
        self.stack = (str(self.local_dir / 'stack') if self.host.local
                      else f'{self.spec.stack_dir}/{deployment.name}')

    def holder(self, node):
        return f'{self.project}-{node}'

    def relay(self, node):
        return f'{self.project}-{node}-relay'

    def client(self, name=None):
        return f'{self.project}-{name or self.clients[0]}'

    def adapter_for(self, node):
        return self.adapters.get(node, self.adapter)

    def own(self, node):
        """Refuse an action on an outside relay."""
        if node in self.outside:
            raise Unsupported(f'{node} is an outside relay, which the harness does not run')

    def sidecar(self, node):
        return f'{self.project}-{node}-admin'

    def peer_target(self, name):
        return f'{self.project}-{name}'

    def load_targets(self):
        """Where subscriber populations run: every client container."""
        return [self.client(c) for c in self.clients]

    def results_dir(self, label):
        return f'/fabric/results/{label}'

    def access(self, node):
        return self.addr['access']['hosts'][node]

    def link_address(self, node, peer):
        """The address node dials to reach peer: peer's end of their link network, or an outside relay's own."""
        if peer in self.outside:
            check_outside(self)
        return topology.link_address(self.addr, node, peer, peer)

    def names_by_address(self):
        out = {ip: n for n, ip in self.addr['access']['hosts'].items() if ip}
        for pair, link in self.addr['links'].items():
            for n in pair:
                if link[n]:
                    out[link[n]] = n
        return out

    def client_url(self, node, where=None):
        a = self.adapter_for(node)
        if node in self.outside:
            return outside_url(self.nodes[node], a)
        return f'moqt://{self.access(node)}:{a.client_port}{a.client_path}'

    def sub_target(self, node):
        """Where node's reference subscriber runs."""
        return self.client()

    def viewers(self):
        """{relay: its WebTransport URL from the Docker host} for the relays with a viewer_port, and outside
        relays' viewer_url."""
        own = {n: f'https://{self.spec.viewer_address}:{self.nodes[n]["viewer_port"]}'
                  f'{self.adapter_for(n).client_path or "/"}'
               for n in self.managed if 'viewer_port' in self.nodes[n]}
        return {**own, **{n: self.nodes[n]['viewer_url'] for n in self.outside if 'viewer_url' in self.nodes[n]}}

    def certificate(self, node):
        return self.local_dir / 'certs' / f'{node}.pem'

    def ctx(self):
        roles = {n: self.nodes[n].get('fabric_role', 'edge') for n in self.order}
        return dict(fabric=self.spec, addressing=self.addr, links=self.links, roles=roles,
                    dialers=self.spec.dialers, metrics=self.spec.metrics,
                    images={n: self.spec.node_image(n) for n in self.order},
                    admin_images={n: self.spec.node_admin_image(n) for n in self.order},
                    relay_args={n: self.nodes[n].get('relay_args', []) for n in self.order})

    def compose(self, uid, gid):
        a = self.addr
        nets = {'access': {'internal': True, 'ipam': {'config': [{'subnet': a['access']['subnet']}]}}}
        for link in a['links'].values():
            if not link.get('outside'):
                nets[link['name']] = {'internal': True, 'ipam': {'config': [{'subnet': link['subnet']}]}}
        # Docker gives the host no route into internal networks; a browser on it reaches a relay through this one.
        if any(n in self.managed for n in self.viewers()):
            nets['viewer'] = {}
        # Relays linked to an outside relay, and the clients, reach beyond the host through this one.
        if self.outside:
            nets['outside'] = {}
        common = {'image': self.spec.lab_image, 'command': ['sleep', 'infinity'], 'init': True,
                  'volumes': ['./bin:/fabric/bin:ro', './results:/fabric/results']}
        services = {}
        ctx = self.ctx()
        for n in self.managed:
            attach = {'access': {'ipv4_address': a['access']['hosts'][n]}}
            for pair, link in a['links'].items():
                if n in pair and not link.get('outside'):
                    attach[link['name']] = {'ipv4_address': link[n]}
            if any(n in p and set(p) & set(self.outside) for p in self.links):
                attach['outside'] = {}
            adapter = self.adapter_for(n)
            shared = [f'./nodes/{n}/{sub}:{path}' for sub, path in adapter.shared_dirs(n).items()]
            services[n] = {**common, 'container_name': self.holder(n), 'hostname': n, 'cap_add': ['NET_ADMIN'],
                           'networks': attach, 'volumes': common['volumes'] + shared}
            if 'viewer_port' in self.nodes[n]:
                attach['viewer'] = {}
                services[n]['ports'] = [f'{self.spec.viewer_address}:{self.nodes[n]["viewer_port"]}:'
                                        f'{adapter.client_port}/udp']
            relay = adapter.service(n, ctx)
            relay['volumes'] = relay.get('volumes', []) + shared
            relay.update({'container_name': self.relay(n), 'network_mode': f'service:{n}', 'depends_on': [n],
                          'user': f'{uid}:{gid}', 'restart': 'no',
                          'ulimits': {'nofile': {'soft': 1048576, 'hard': 1048576}}})
            if self.nodes[n].get('cpus'):
                relay['cpuset'] = str(self.nodes[n]['cpus'])
            services[f'{n}-relay'] = relay
            side = adapter.sidecar(n, ctx)
            if side:
                side.update({'container_name': self.sidecar(n), 'network_mode': f'service:{n}', 'depends_on': [n],
                             'restart': 'no'})
                services[f'{n}-admin'] = side
        for c in self.clients + self.peers:
            svc = {**common, 'container_name': self.client(c), 'hostname': c,
                   'networks': {'access': {'ipv4_address': a['access']['hosts'][c]},
                                **({'outside': {}} if self.outside and c in self.clients else {})}}
            if c in self.peers:
                svc['image'] = self.spec.peer_node_image(c)
            if self.nodes[c].get('cpus'):
                svc['cpuset'] = str(self.nodes[c]['cpus'])
            services[c] = svc
        return {'name': self.project, 'services': services, 'networks': nets}

    def render(self, uid=1000, gid=1000):
        """Write the stack to .testbed/fabric/<deployment>/stack; returns that folder."""
        check_outside(self)
        stack = self.local_dir / 'stack'
        shutil.rmtree(stack / 'nodes', ignore_errors=True)
        if (stack / 'nodes').exists():
            raise FabricError(f'cannot clear {stack / "nodes"}: files there belong to another user '
                              '(Docker creates a missing bind-mount source as root); remove it and retry')
        (stack / 'bin').mkdir(parents=True, exist_ok=True)
        (stack / 'build').mkdir(exist_ok=True)
        (stack / 'results').mkdir(exist_ok=True)
        (stack / 'compose.yaml').write_text(json.dumps(self.compose(uid, gid), indent=2) + '\n')
        ctx = self.ctx()
        for n in self.managed:
            folder = stack / 'nodes' / n
            (folder / 'certs').mkdir(parents=True, exist_ok=True)
            for sub in self.adapter_for(n).shared_dirs(n):
                (folder / sub).mkdir(exist_ok=True)
            for rel, text in self.adapter_for(n).render(n, ctx).items():
                (folder / rel).write_text(text)
            addrs = [link[n] for pair, link in self.addr['links'].items() if n in pair and not link.get('outside')]
            pem, key = certs.ensure_leaf(self.local_dir / 'certs', n, [self.access(n), *addrs])
            for src, dst in ((pem, 'relay.pem'), (key, 'relay.key')):
                (folder / 'certs' / dst).write_bytes(src.read_bytes())
            (folder / 'certs' / 'relay.key').chmod(0o600)
        for script in REMOTE_BIN.glob('*.py'):
            (stack / 'bin' / script.name).write_bytes(script.read_bytes())
        if self.spec.clip and self.spec.clip.is_file():
            shutil.copyfile(self.spec.clip, stack / 'bin' / CLIP)
        for dockerfile in (LAB_DOCKERFILE, PEER_DOCKERFILE):
            (stack / 'build' / dockerfile.name).write_bytes(dockerfile.read_bytes())
        return stack

    def ids(self):
        out = self.host.sh('id -u; id -g').stdout.split()
        self.user = f'{out[0]}:{out[1]}'
        return int(out[0]), int(out[1])

    def compose_cmd(self, args):
        return f'cd {shlex.quote(self.stack)} && docker compose -p {self.project} -f compose.yaml {args}'

    def ensure_lab_image(self):
        if self.host.sh(f'docker image inspect {self.spec.lab_image} >/dev/null 2>&1', check=False).returncode:
            self.host.sh(f'cd {shlex.quote(self.stack)} && docker build -q -t {self.spec.lab_image} '
                         f'--build-arg AIOMOQT={self.spec.aiomoqt} --build-arg AIOPQUIC={self.spec.aiopquic} '
                         f'-f build/{LAB_DOCKERFILE.name} build', timeout=1800)
        wanted = (any(not self.nodes[n].get('image') for n in self.peers)
                  or any(self.spec.node_image(n) == self.spec.peer_image for n in self.managed))
        if (wanted
                and self.host.sh(f'docker image inspect {self.spec.peer_image} >/dev/null 2>&1',
                                 check=False).returncode):
            self.host.sh(f'cd {shlex.quote(self.stack)} && docker build -q -t {self.spec.peer_image} '
                         f'--build-arg BASE={self.spec.lab_image} --build-arg SPEC={shlex.quote(self.spec.peer_pip)} '
                         f'--label org.moqbench.peer_pip={shlex.quote(self.spec.peer_pip)} '
                         f'-f build/{PEER_DOCKERFILE.name} build', timeout=1800)

    def up(self, wait_s=90):
        uid, gid = self.ids()
        stack = self.render(uid, gid)
        self.host.sh(self.compose_cmd('down -t 2 --remove-orphans') + ' >/dev/null 2>&1 || true', check=False)
        if not self.host.local:
            self.host.sh(f'mkdir -p {shlex.quote(self.stack)} && rm -rf {shlex.quote(self.stack)}/nodes')
            self.host.push(stack, self.stack)
        self.ensure_lab_image()
        self.host.sh(self.compose_cmd('up -d --force-recreate --remove-orphans'), timeout=300)
        apply_link_delays(self)
        self.wait_ready(wait_s)
        took = self.wait_links(wait_s)
        runtime_metrics(self)
        return took

    def down(self):
        self.host.sh(self.compose_cmd('down -t 5 --remove-orphans'), check=False)

    def wait_ready(self, limit_s):
        end = time.time() + limit_s
        pending = list(self.managed)
        while pending:
            pending = [n for n in pending if not self.safe(lambda n=n: self.adapter_for(n).ready(self, n))]
            if pending and time.time() > end:
                logs = {n: self.logs(n, tail=30) for n in pending}
                raise FabricError(f'relays not ready after {limit_s} s: {", ".join(pending)}\n' +
                                  '\n'.join(f'--- {n}\n{t}' for n, t in logs.items()))
            if pending:
                time.sleep(1)

    def observer(self, a, b):
        """(end, other) to check the link a-b from: the harness's end of a link to an outside relay, else an end
        with cheap peer state, else the dialer."""
        if a in self.outside or b in self.outside:
            return (b, a) if a in self.outside else (a, b)
        for end, other in ((a, b), (b, a)):
            if self.adapter_for(end).cheap_state:
                return end, other
        d = topology.dialer(a, b, self.order, self.spec.dialers)
        return d, (b if d == a else a)

    def link_up(self, a, b):
        rows = self.adapter_for(a).peer_state(self, a) or []
        return any(r['peer'] == b and r['status'] in ('connected', 'kConnected') for r in rows)

    def wait_links(self, limit_s, link_list=None):
        """Wait until every link the harness can see reports its peer connected; returns seconds taken. A link
        between two outside relays is theirs."""
        start = time.time()
        pending = [self.observer(a, b) for a, b in (link_list if link_list is not None else self.links)
                   if not {a, b} <= set(self.outside)]
        while pending:
            pending = [p for p in pending if not self.safe(lambda p=p: self.link_up(*p))]
            if pending and time.time() - start > limit_s:
                raise FabricError(f'links not connected after {limit_s} s: {pending}')
            if pending:
                time.sleep(0.5 if all(self.adapter_for(e).cheap_state for e, _ in pending) else 2)
        return time.time() - start

    @staticmethod
    def safe(fn):
        try:
            return fn()
        except (FabricError, ValueError, KeyError):
            return False

    def exec(self, container, command, user=None, detach=False, check=True, timeout=120):
        flags = ['-d'] if detach else []
        if user:
            flags += ['-u', user, '-e', 'HOME=/tmp']
        script = f'docker exec {" ".join(flags)} {container} sh -c {shlex.quote(command)}'
        return self.host.sh(script, check=check, timeout=timeout)

    def shared_dir(self, node, sub, path):
        """Where the holder sees a relay's shared folder: the same path."""
        return path

    def admin(self, node, method, path, body=None, base='http://127.0.0.1:8000'):
        """One call to a relay's control API from its holder (base: an http:// or http+unix:// URL),
        timed on the host clock inside its namespace."""
        self.own(node)
        url = f'{base}{path}'
        arg = f' {shlex.quote(json.dumps(body))}' if body is not None else ''
        r = self.exec(self.holder(node), f'python3 /fabric/bin/fabric-admin.py {method} {shlex.quote(url)}{arg}')
        return json.loads(r.stdout)

    def reset(self, label):
        """An empty results folder for the run."""
        d = shlex.quote(f'{self.stack}/results/{label}')
        self.host.sh(f'rm -rf {d} && mkdir -p {d}')

    def done(self, label, target=None):
        """Names whose <name>.rc exists in the run's results."""
        r = self.host.sh(f'cd {shlex.quote(self.stack)}/results/{label} && ls *.rc 2>/dev/null || true')
        return {Path(x).stem for x in r.stdout.split()}

    def telemetry(self, label, seconds, peering_s=5, netdev_s=0.25, state_ms=None, state_s=None, events_s=None):
        """Pollers beside each relay: /peering every peering_s, interface counters every netdev_s,
        and when given, /state every state_ms for state_s seconds and the relay's event log every events_s.
        On the host, each relay's and client's container CPU and memory every second."""
        self.cgroups(label, seconds)
        out = self.results_dir(label)
        for n in self.managed:
            urls = self.adapter_for(n).poll_urls(n, self)
            jobs = [(f'--url peering={urls["peering"]}', peering_s, seconds, '')] if 'peering' in urls else []
            jobs.append(('--netdev', netdev_s, seconds, '-net'))
            if state_ms and 'state' in urls:
                jobs.append((f'--url state={urls["state"]}', state_ms / 1000, state_s or seconds, '-state'))
            if events_s and 'events' in urls:
                jobs.append((f'--events {urls["events"]}', events_s, seconds, '-events'))
            for args, interval, secs, suffix in jobs:
                self.exec(self.holder(n), f'python3 {self.bin_dir}/fabric-poll.py {args} --interval {interval} '
                          f'--duration {secs} --out {out}/poll{suffix}-{n}.jsonl', user=self.user, detach=True)

    def cgroups(self, label, seconds):
        """fabric-poll --cgroup on the host for every relay and client container, into cgroup.jsonl."""
        names = {**{n: self.relay(n) for n in self.managed}, **{c: self.client(c) for c in self.clients}}
        r = self.host.sh(f"docker inspect -f {shlex.quote('{{.Name}} {{.Id}}')} {' '.join(names.values())} "
                         '2>/dev/null', check=False)
        ids = dict(line.lstrip('/').split() for line in r.stdout.splitlines() if len(line.split()) == 2)
        groups = ' '.join(f'--cgroup {n}={ids[c]}' for n, c in names.items() if c in ids)
        if not groups:
            return
        d = f'results/{label}'
        self.host.sh(f'cd {shlex.quote(self.stack)} && mkdir -p {d} && (setsid python3 bin/fabric-poll.py {groups} '
                     f'--interval 1 --duration {int(seconds)} --out {d}/cgroup.jsonl '
                     f'</dev/null >/dev/null 2>{d}/cgroup.err &)')

    def clock(self, label, tag):
        """One host, one clock: nothing to record."""

    def link_action(self, verb, sender, peer, spec=None, side='send'):
        """netem on sender's interface on its link to peer; returns that end's host times."""
        if side != 'send':
            raise faults.FaultError('a docker fabric impairs the sending side only')
        if {sender, peer} & set(self.outside):
            raise Unsupported('a docker fabric impairs links between its own relays only')
        ip = topology.link_address(self.addr, sender, peer, sender)
        ms = self.spec.link_delay(sender, peer)
        cmd = {'link.impair': lambda: faults.netem_cmd(ip, faults.with_delay(spec, ms)),
               'link.down': lambda: faults.netem_cmd(ip, 'loss 100%'),
               'link.clear': lambda: (faults.netem_cmd(ip, faults.delay_spec(ms)) if ms
                                      else faults.clear_cmd(ip))}[verb]()
        r = self.exec(self.holder(sender), faults.timed(cmd))
        return {'node': sender, **json.loads(r.stdout)}

    def node_action(self, verb, node, signal='KILL', grace_s=5):
        self.own(node)
        r = self.host.sh(faults.timed(faults.node_cmd('docker', verb, self.relay(node), signal, grace_s)))
        return json.loads(r.stdout)

    def leftovers(self):
        """{node: lines} of impairments beyond the static link delays."""
        delays = link_delays(self)
        left = {}
        for n in self.managed:
            r = self.exec(self.holder(n), faults.CHECK_CMD, check=False)
            lines = faults.residual(r.stdout.strip().splitlines(), {ms for p, ms in delays.items() if n in p})
            if lines:
                left[n] = lines
        return left

    def clear_impairments(self, keep_delays=True):
        for (a, b), link in self.addr['links'].items():
            if link.get('outside'):
                continue
            for n in (a, b):
                self.exec(self.holder(n), faults.clear_cmd(link[n]), check=False)
        if keep_delays:
            apply_link_delays(self)
        return self.leftovers()

    def collect(self, label, out_dir):
        self.host.pull(f'{self.stack}/results/{label}', out_dir)

    def image_run(self, node, image, folder, argv, mount, name=None, timeout=120):
        """argv (its entrypoint first) in a container of image, in node's network namespace as the stack's user,
        with the local folder read-only at mount: until it exits, or left running as name. Returns {rc, out}."""
        self.own(node)
        q = shlex.quote
        if self.host.local:
            src = q(str(Path(folder).resolve()))
        else:
            remote = f'{self.stack}/check/{node}'
            self.host.sh(f'rm -rf {q(remote)}')
            self.host.push(folder, remote)
            src = q(remote) if remote.startswith('/') else f'"$HOME"/{q(remote)}'
        how = f'-d --name {q(name)}' if name else '--rm'
        r = self.host.sh(f'docker run {how} --network container:{self.holder(node)} --user {self.user} '
                         f'-v {src}:{mount}:ro --entrypoint {q(argv[0])} {q(image)} '
                         f'{" ".join(q(str(a)) for a in argv[1:])} 2>&1', check=False, timeout=timeout)
        return {'rc': r.returncode, 'out': r.stdout.strip()[-4000:]}

    def image_remove(self, node, name):
        """Remove a container image_run left running; returns the end of its log."""
        q = shlex.quote(name)
        r = self.host.sh(f'docker logs --tail 40 {q} 2>&1; docker rm -f {q} >/dev/null 2>&1', check=False)
        return r.stdout.strip()

    def sidecar_exec(self, node, command, timeout=60):
        """Run command in the node's control sidecar, timed on the host: {t0, t1, rc, out}."""
        self.own(node)
        r = self.host.sh(timed_out(f'docker exec {self.sidecar(node)} sh -c {shlex.quote(command)}'),
                         check=False, timeout=timeout)
        return parse_timed(r.stdout)

    def listening(self, node, port):
        """True once something listens on UDP port in the relay's namespace."""
        self.own(node)
        r = self.exec(self.holder(node), f"ss -Hlun 'sport = :{int(port)}' | grep -q .", check=False)
        return r.returncode == 0

    def logs(self, node, tail=None):
        self.own(node)
        t = f' --tail {int(tail)}' if tail else ''
        r = self.host.sh(f'docker logs{t} {self.relay(node)} 2>&1', check=False)
        return r.stdout

    def now(self):
        return float(self.host.sh('date +%s.%N').stdout)

    def image_info(self, image):
        r = self.host.sh(f"docker image inspect {shlex.quote(image)} --format '{{{{json .}}}}'", check=False)
        if r.returncode:
            return None
        doc = json.loads(r.stdout)
        return {'id': doc.get('Id'), 'tags': doc.get('RepoTags'), 'labels': (doc.get('Config') or {}).get('Labels')}
