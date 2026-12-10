"""VM provider: each relay on its own VM, clients on the reference and load VMs.

Hosts come from the selected testbed's inventory (.testbed/inventory.json): its
relays in order are the fabric's relay nodes in deployment order, the first
probe is the reference host (one clock for every reference client), and the
clients are the load hosts. Relays run the adapter's image with host
networking; fabric links are the relays' private addresses, or in a fabric
across regions their public ones.

A relay node with the subscriber role runs its own reference subscriber, so a
viewer's delay is that of one in the relay's region. Those hosts have their own
clocks; chronyc's record of each is in the results.

An impairment never touches the NIC's tuned qdiscs: a flower filter on the
peer's address, on the NIC's clsact egress hook (sending side) or ingress hook
(receiving side), redirects that peer's packets through an ifb device whose
root is netem. An nft table counts bytes per peer in each direction, so link
rates are exact.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import time

from fabric import adapter as adapters
from fabric import certs, faults, topology
from fabric.adapter import Unsupported
from fabric.docker import (CLIP, ROOT, REMOTE_BIN, FabricError, Host, apply_link_delays, check_outside, link_delays,
                           outside_addresses, outside_links, outside_url, parse_timed, runtime_metrics, timed_out)

NFT_TABLE = 'moqbench_fabric'
DOCKER = 'sudo docker'
HOSTOS = (ROOT / 'lib' / 'hostos.sh').read_text()


def load_inventory(deployment):
    path = ROOT / '.testbed' / 'inventory.json'
    if not path.is_file():
        raise FabricError(f'no hosts selected: ./bin/testbed.sh {deployment.name} use')
    inv = json.loads(path.read_text())
    if inv.get('deployment') != deployment.name:
        raise FabricError(f'the selected hosts are {inv.get("deployment")!r}, not {deployment.name}: '
                          f'./bin/testbed.sh {deployment.name} use')
    return inv


def nft_rules(peers):
    """An nft script that (re)creates the per-peer counter table; peers is {name: address}."""
    out = [f'add table inet {NFT_TABLE}', f'delete table inet {NFT_TABLE}', f'table inet {NFT_TABLE} {{']
    for chain, hook, field in (('out', 'output', 'daddr'), ('in', 'input', 'saddr')):
        out.append(f'  chain {chain} {{ type filter hook {hook} priority 0; policy accept;')
        out += [f'    ip {field} {ip} counter comment "{name}"' for name, ip in sorted(peers.items())]
        out.append('  }')
    out.append('}')
    return '\n'.join(out) + '\n'


def run_args(service, root):
    """docker run options for a compose-style service, with ./ paths under root; the image and its
    command follow them."""
    args = []
    for vol in service.get('volumes', []):
        args += ['-v', vol.replace('./', f'"$HOME/{root}/"', 1) if vol.startswith('./') else vol]
    for k, v in sorted((service.get('environment') or {}).items()):
        args += ['-e', f'{k}={v}']
    entry = service.get('entrypoint')
    if entry:
        args += ['--entrypoint', shlex.quote(entry[0])]
    if service.get('init'):
        args.append('--init')
    if service.get('stop_signal'):
        args += ['--stop-signal', service['stop_signal']]
    if service.get('stop_grace_period'):
        args += ['--stop-timeout', str(int(str(service['stop_grace_period']).rstrip('s')))]
    tail = [*(entry[1:] if entry else []), *service.get('command', [])]
    return args + [service['image']] + [shlex.quote(str(a)) for a in tail]


class VMFabric:
    kind = 'vm'

    def __init__(self, deployment, link_list=None, inventory=None):
        self.dep = deployment
        self.spec = deployment.fabric
        self.adapter = adapters.get(self.spec.adapter)
        self.order = self.spec.order
        self.adapters = {n: adapters.get(self.spec.node_adapter(n)) for n in self.order}
        if self.spec.peers:
            raise FabricError(f'{deployment.name}: peer nodes run on docker fabrics only')
        self.links = topology.normalize(link_list if link_list is not None else self.spec.links, self.order)
        inv = inventory if inventory is not None else load_inventory(deployment)
        relays = inv.get('relays') or [inv['relay']]
        relay_nodes = [n['name'] for n in deployment.nodes if 'relay' in n['roles']]
        if len(relays) != len(relay_nodes):
            raise FabricError(f'{deployment.name} has {len(relay_nodes)} relay nodes; the inventory has {len(relays)} relays')
        self.hosts = dict(zip(relay_nodes, relays))
        ref = (inv.get('probes') or inv.get('clients') or [None])[0]
        if ref is None:
            raise FabricError(f'{deployment.name}: no probe or client host for the reference clients')
        self.hosts['ref'] = ref
        self.loads = []
        for i, c in enumerate(inv.get('clients') or [], 1):
            self.hosts[f'load-{i}'] = c
            self.loads.append(f'load-{i}')
        self.clients = ['ref']
        self.nodes = {n['name']: n for n in [*deployment.nodes, *deployment.external]}
        self.outside = outside_addresses(self.spec, strict=False)
        self.managed = [n for n in self.order if n not in self.outside]
        for n in self.managed:
            port = self.adapter_for(n).client_port
            if self.nodes[n].get('viewer_port', port) != port:
                raise FabricError(f'{deployment.name}: node {n}: on a VM, viewer_port is the relay\'s own client port, {port}')
        self.user_name = inv.get('user') or 'ubuntu'
        self.key = inv.get('ssh_key_file')
        self.project = f'mb-{deployment.name}'.lower()
        self.root = f'{self.spec.stack_dir}/{deployment.name}'
        self.bin_dir = f'{self.root}/bin'
        self.python = self.spec.client_python
        self.local_dir = ROOT / '.testbed' / 'fabric' / deployment.name
        self.across = len({self.hosts[n].get('region') for n in self.managed}) > 1
        hosts = [*self.hosts, *self.outside]
        self.addr = {'access': {'subnet': None, 'hosts': {t: self.address(t, 'ref') for t in hosts}},
                     'links': {(a, b): {'name': f'{a}-{b}', a: self.address(a, b), b: self.address(b, a)}
                               for a, b in topology.links('full', self.order)}}
        for pair, link in outside_links(self.order, self.outside).items():
            self.addr['links'][pair]['outside'] = True
        self.host = self.hostfor('ref')
        self.user = None

    def hostfor(self, token):
        if token in self.outside:
            raise Unsupported(f'{token} is an outside relay, which the harness does not run')
        return Host(f'{self.user_name}@{self.hosts[token]["public"]}', key=self.key)

    def holder(self, node):
        return node

    def adapter_for(self, node):
        return self.adapters.get(node, self.adapter)

    def sidecar(self, node):
        return f'{self.project}-{node}-admin'

    def relay(self, node):
        return f'{self.project}-{node}-relay'

    def client(self, name=None):
        return name or 'ref'

    def load_targets(self):
        return list(self.loads) or ['ref']

    def results_dir(self, label):
        return f'{self.root}/results/{label}'

    def address(self, node, seen_from):
        """node's address for another host: private within a region (regions' private ranges overlap), public to
        an outside relay; an outside relay's own."""
        if node in self.outside:
            return self.outside[node]
        a = self.hosts[node]
        if seen_from in self.outside:
            return a['public']
        b = self.hosts[seen_from]
        return a['private'] if not self.across or a.get('region') == b.get('region') else a['public']

    def access(self, node):
        return self.address(node, 'ref')

    def link_address(self, node, peer):
        if peer in self.outside:
            check_outside(self)
        return self.address(peer, node)

    def names_by_address(self):
        own = {h['public' if self.across else 'private']: t for t, h in self.hosts.items()}
        return {**own, **{ip: n for n, ip in self.outside.items() if ip}}

    def client_url(self, node, where=None):
        a = self.adapter_for(node)
        if node in self.outside:
            return outside_url(self.nodes[node], a)
        return f'moqt://{self.address(node, where or "ref")}:{a.client_port}{a.client_path}'

    def sub_target(self, node):
        """Where node's reference subscriber runs: on the relay's own host if it has the subscriber role."""
        return node if 'subscriber' in self.nodes[node]['roles'] and node not in self.outside else self.client()

    def viewers(self):
        """{relay: its WebTransport URL at its public address} for the relays with a viewer_port, and outside
        relays' viewer_url."""
        own = {n: f'https://{self.hosts[n]["public"]}:{self.nodes[n]["viewer_port"]}'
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

    def exec(self, target, command, user=None, detach=False, check=True, timeout=120):
        script = command
        if detach:
            script = f'nohup setsid bash -c {shlex.quote(command)} >/dev/null 2>&1 </dev/null &'
        return self.hostfor(target).sh(script, check=check, timeout=timeout)

    def each(self, targets, fn):
        with ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
            return dict(zip(targets, pool.map(fn, targets)))

    def render(self, uid=1000, gid=1000):
        """Each relay's config and certificate, and the helper scripts, under .testbed/fabric/<deployment>/stack."""
        check_outside(self)
        stack = self.local_dir / 'stack'
        (stack / 'bin').mkdir(parents=True, exist_ok=True)
        ctx = self.ctx()
        for n in self.managed:
            folder = stack / 'nodes' / n
            (folder / 'certs').mkdir(parents=True, exist_ok=True)
            for sub in self.adapter_for(n).shared_dirs(n):
                (folder / sub).mkdir(exist_ok=True)
            for rel, text in self.adapter_for(n).render(n, ctx).items():
                (folder / rel).write_text(text)
            pem, key = certs.ensure_leaf(self.local_dir / 'certs', n,
                                         [self.hosts[n]['private'], self.hosts[n]['public']])
            for src, dst in ((pem, 'relay.pem'), (key, 'relay.key')):
                (folder / 'certs' / dst).write_bytes(src.read_bytes())
            (folder / 'certs' / 'relay.key').chmod(0o600)
        for script in [*REMOTE_BIN.glob('*.py'), ROOT / 'remote' / 'load-monitor.py']:
            (stack / 'bin' / script.name).write_bytes(script.read_bytes())
        return stack

    def ids(self):
        out = self.hostfor(self.managed[0]).sh('id -u; id -g').stdout.split()
        self.user = f'{out[0]}:{out[1]}'
        return int(out[0]), int(out[1])

    def start_cmd(self, node):
        ctx = self.ctx()
        adapter = self.adapter_for(node)
        svc = adapter.service(node, ctx)
        svc['volumes'] = svc.get('volumes', []) + [f'./nodes/{node}/{sub}:{path}'
                                                   for sub, path in adapter.shared_dirs(node).items()]
        cpus = self.nodes[node].get('cpus')
        # label=disable: SELinux hosts would otherwise deny the bind mounts; a no-op elsewhere.
        args = ['-d', '--name', self.relay(node), '--network', 'host', '--security-opt', 'label=disable',
                '--user', self.user, '--restart', 'no',
                '--ulimit', 'nofile=1048576:1048576', *(['--cpuset-cpus', str(cpus)] if cpus else []),
                *run_args(svc, self.root)]
        cmd = f'{DOCKER} rm -f {self.relay(node)} >/dev/null 2>&1; {DOCKER} run {" ".join(args)}'
        side = adapter.sidecar(node, ctx)
        if side:
            cmd += (f' && {DOCKER} rm -f {self.sidecar(node)} >/dev/null 2>&1; {DOCKER} run -d --name '
                    f'{self.sidecar(node)} --network host --security-opt label=disable --restart no '
                    f'{" ".join(run_args(side, self.root))}')
        return cmd

    def images(self, node):
        """Images a relay node needs: its relay image, and its sidecar's when it has one."""
        side = self.adapter_for(node).sidecar(node, self.ctx())
        return [self.spec.node_image(node), *([side['image']] if side else [])]

    def prepare(self, node):
        """Docker on the relay host, and the relay image already there."""
        host = self.hostfor(node)
        host.sh(HOSTOS + '\ncommand -v docker >/dev/null || pkg_install docker; '
                'command -v nft >/dev/null || pkg_install nftables', timeout=900)
        for image in self.images(node):
            if host.sh(f'{DOCKER} image inspect {shlex.quote(image)} >/dev/null 2>&1', check=False).returncode:
                raise FabricError(f'{node}: no image {image}; moqbench fabric deploy {self.dep.name}')

    def counters(self, node):
        peers = {p: self.link_address(node, p) for p in self.order if p != node}
        self.hostfor(node).sh(f'printf %s {shlex.quote(nft_rules(peers))} | sudo nft -f -')

    def up(self, wait_s=90):
        uid, gid = self.ids()
        stack = self.render(uid, gid)

        def relay_up(n):
            self.prepare(n)
            host = self.hostfor(n)
            host.sh(f'mkdir -p {self.root} && rm -rf {self.root}/nodes/{n}')
            tmp = stack.parent / f'push-{n}'
            subprocess.run(['rm', '-rf', str(tmp)], check=True)
            (tmp / 'nodes').mkdir(parents=True)
            subprocess.run(['cp', '-a', str(stack / 'nodes' / n), str(tmp / 'nodes' / n)], check=True)
            subprocess.run(['cp', '-a', str(stack / 'bin'), str(tmp / 'bin')], check=True)
            host.push(tmp, self.root)
            host.sh(self.start_cmd(n))
            self.counters(n)

        def client_up(t):
            host = self.hostfor(t)
            host.sh(f'mkdir -p {self.root}')
            tmp = stack.parent / f'push-{t}'
            subprocess.run(['rm', '-rf', str(tmp)], check=True)
            tmp.mkdir(parents=True)
            subprocess.run(['cp', '-a', str(stack / 'bin'), str(tmp / 'bin')], check=True)
            if t == self.client() and self.spec.clip and self.spec.clip.is_file():
                shutil.copyfile(self.spec.clip, tmp / 'bin' / CLIP)
            host.push(tmp, self.root)

        self.each(self.managed, relay_up)
        self.each(['ref', *self.loads], client_up)
        apply_link_delays(self)
        self.wait_ready(wait_s)
        took = self.wait_links(wait_s)
        runtime_metrics(self)
        return took

    def down(self):
        def relay_down(n):
            self.hostfor(n).sh(f'{DOCKER} rm -f {self.relay(n)} {self.sidecar(n)} >/dev/null 2>&1; '
                               f'sudo nft delete table inet {NFT_TABLE} 2>/dev/null; true', check=False)
        self.each(self.managed, relay_down)
        self.clear_impairments(keep_delays=False)

    def deploy(self, source=None):
        """Copy each relay node's images to its host when it lacks them, from source (an ssh target) or
        the first relay host that has each. Returns (node, image) pairs copied."""
        docker_src = 'docker' if source else DOCKER
        copied = []
        for image in sorted({i for n in self.managed for i in self.images(n)}):
            q = shlex.quote(image)
            needs = [n for n in self.managed if image in self.images(n)]
            have = self.each(self.managed, lambda n: self.hostfor(n).sh(
                f'{DOCKER} image inspect {q} --format "{{{{.Id}}}}" 2>/dev/null', check=False).stdout.strip())
            src = Host(source, key=self.key) if source else next(
                (self.hostfor(n) for n in self.managed if have[n]), None)
            if src is None:
                raise FabricError(f'no relay host has {image}: build it on one (bin/*-build.sh), '
                                  'or name a Docker host with --from')
            want = src.sh(f'{docker_src} image inspect {q} --format "{{{{.Id}}}}"').stdout.strip()
            for n in needs:
                if have[n] == want:
                    continue
                self.prepare_docker(n)
                save = subprocess.Popen(src.argv(f'{docker_src} save {q} | gzip -1'), stdout=subprocess.PIPE)
                load = subprocess.run(self.hostfor(n).argv(f'gunzip | {DOCKER} load >/dev/null'), stdin=save.stdout,
                                      capture_output=True, text=True, timeout=3600)
                save.wait()
                if load.returncode or save.returncode:
                    raise FabricError(f'{n}: copying {image} failed: {load.stderr.strip()[-500:]}')
                copied.append((n, image))
        return copied

    def prepare_docker(self, node):
        self.hostfor(node).sh(HOSTOS + '\ncommand -v docker >/dev/null || pkg_install docker', timeout=900)

    def wait_ready(self, limit_s):
        end = time.time() + limit_s
        pending = list(self.managed)
        while pending:
            pending = [n for n in pending if not self.safe(lambda n=n: self.adapter_for(n).ready(self, n))]
            if pending and time.time() > end:
                raise FabricError(f'relays not ready after {limit_s} s: {", ".join(pending)}\n' +
                                  '\n'.join(f'--- {n}\n{self.logs(n, tail=30)}' for n in pending))
            if pending:
                time.sleep(1)

    def observer(self, a, b):
        if a in self.outside or b in self.outside:
            return (b, a) if a in self.outside else (a, b)
        for end, other in ((a, b), (b, a)):
            if self.adapter_for(end).cheap_state:
                return end, other
        d = topology.dialer(a, b, self.order, self.spec.dialers)
        return d, (b if d == a else a)

    def link_up(self, a, b):
        rows = self.adapter_for(a).peer_state(self, a) or []
        return any(r['peer'] == b and r['status'] == 'connected' for r in rows)

    def wait_links(self, limit_s, link_list=None):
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

    def shared_dir(self, node, sub, path):
        """Where the relay's VM sees its shared folder: under the stack, relative to the login's home."""
        return f'{self.root}/nodes/{node}/{sub}'

    def admin(self, node, method, path, body=None, base='http://127.0.0.1:8000'):
        url = f'{base}{path}'
        arg = f' {shlex.quote(json.dumps(body))}' if body is not None else ''
        r = self.exec(node, f'python3 {self.bin_dir}/fabric-admin.py {method} {shlex.quote(url)}{arg}')
        return json.loads(r.stdout)

    def image_run(self, node, image, folder, argv, mount, name=None, timeout=120):
        """argv (its entrypoint first) in a container of image on node's VM with host networking, as the stack's
        user, with the local folder read-only at mount: until it exits, or left running as name. Returns {rc, out}."""
        q = shlex.quote
        host = self.hostfor(node)
        remote = f'{self.root}/check/{node}'
        host.sh(f'rm -rf {remote}')
        host.push(folder, remote)
        how = f'-d --name {q(name)}' if name else '--rm'
        r = host.sh(f'{DOCKER} run {how} --network host --security-opt label=disable --user {self.user} '
                    f'-v "$HOME/{remote}":{mount}:ro --entrypoint {q(argv[0])} {q(image)} '
                    f'{" ".join(q(str(a)) for a in argv[1:])} 2>&1', check=False, timeout=timeout)
        return {'rc': r.returncode, 'out': r.stdout.strip()[-4000:]}

    def image_remove(self, node, name):
        """Remove a container image_run left running; returns the end of its log."""
        r = self.hostfor(node).sh(f'{DOCKER} logs --tail 40 {shlex.quote(name)} 2>&1; '
                                  f'{DOCKER} rm -f {shlex.quote(name)} >/dev/null 2>&1', check=False)
        return r.stdout.strip()

    def sidecar_exec(self, node, command, timeout=60):
        r = self.hostfor(node).sh(timed_out(f'{DOCKER} exec {self.sidecar(node)} sh -c {shlex.quote(command)}'),
                                  check=False, timeout=timeout)
        return parse_timed(r.stdout)

    def listening(self, node, port):
        return self.exec(node, f"ss -Hlun 'sport = :{int(port)}' | grep -q .", check=False).returncode == 0

    def logs(self, node, tail=None):
        t = f' --tail {int(tail)}' if tail else ''
        return self.hostfor(node).sh(f'{DOCKER} logs{t} {self.relay(node)} 2>&1', check=False).stdout

    def now(self):
        return float(self.host.sh('date +%s.%N').stdout)

    def image_info(self, image):
        r = self.hostfor(self.managed[0]).sh(f"{DOCKER} image inspect {shlex.quote(image)} --format '{{{{json .}}}}'",
                                           check=False)
        if r.returncode:
            return None
        doc = json.loads(r.stdout)
        return {'id': doc.get('Id'), 'tags': doc.get('RepoTags'), 'labels': (doc.get('Config') or {}).get('Labels')}

    def targets(self):
        return [*self.managed, 'ref', *self.loads]

    def reset(self, label):
        d = self.results_dir(label)
        self.each(self.targets(), lambda t: self.exec(t, f'rm -rf {d} && mkdir -p {d}'))

    def done(self, label, target):
        r = self.exec(target, f'cd {self.results_dir(label)} 2>/dev/null && ls *.rc 2>/dev/null || true')
        return {Path(x).stem for x in r.stdout.split()}

    def telemetry(self, label, seconds, peering_s=5, netdev_s=0.25, state_ms=None, state_s=None, events_s=None):
        """load-monitor on every host (relays add their process's CPU and memory and the nft counters every
        sample, /peering every peering_s), and beside each relay, fast /state polling when state_ms is given
        and its event log when events_s is."""
        out = self.results_dir(label)
        interval = max(0.25, netdev_s)

        def start(t):
            extra = ''
            if t in self.order:
                adapter = self.adapter_for(t)
                urls = adapter.poll_urls(t, self)
                extra = ((f'--comm {shlex.quote(adapter.process)} ' if adapter.process else '')
                         + f'--nft {NFT_TABLE} --json-interval {peering_s} '
                         + ' '.join(f'--json-url {k}={u}' for k, u in urls.items() if k == 'peering'))
            self.exec(t, f'mkdir -p {out} && rm -f {out}/monitor.stop && python3 -u {self.bin_dir}/load-monitor.py '
                      f'--duration {int(seconds)} --interval {interval} --stop-file {out}/monitor.stop {extra} '
                      f'> {out}/monitor-{t}.jsonl 2> {out}/monitor-{t}.err', detach=True)
            if state_ms and t in self.order and 'state' in self.adapter_for(t).poll_urls(t, self):
                self.exec(t, f'python3 {self.bin_dir}/fabric-poll.py --url state={self.adapter_for(t).poll_urls(t, self)["state"]} '
                          f'--interval {state_ms / 1000} --duration {state_s or seconds} '
                          f'--out {out}/poll-state-{t}.jsonl', detach=True)
            if events_s and t in self.order and 'events' in self.adapter_for(t).poll_urls(t, self):
                self.exec(t, f'python3 {self.bin_dir}/fabric-poll.py '
                          f'--events {self.adapter_for(t).poll_urls(t, self)["events"]} --interval {events_s} '
                          f'--duration {int(seconds)} --out {out}/poll-events-{t}.jsonl', detach=True)
        self.each(self.targets(), start)

    def clock(self, label, tag):
        """chronyc tracking on every host, into the run's results."""
        out = self.results_dir(label)
        self.each(self.targets(), lambda t: self.exec(
            t, f'mkdir -p {out} && chronyc -n tracking > {out}/clock-{t}-{tag}.txt 2>&1', check=False))

    def link_action(self, verb, sender, peer, spec=None, side='send'):
        """Impair the traffic sender sends to peer: on sender's egress (send) or peer's ingress (receive). An end at
        an outside relay is done at the other end instead."""
        at, other = (sender, peer) if side == 'send' else (peer, sender)
        if at in self.outside:
            at, other, side = other, at, 'receive' if side == 'send' else 'send'
        if at in self.outside:
            raise Unsupported(f'{sender}-{peer} joins two outside relays')
        index = self.order.index(other) + 1
        own, far = self.hosts[at]['private'], self.link_address(at, other)
        # The static delay shares the sending side's ifb: an event there keeps it, a clear restores it.
        ms = self.spec.link_delay(sender, peer) if side == 'send' else 0
        if verb == 'link.clear':
            cmd = (faults.ifb_impair_cmd(own, far, index, side, faults.delay_spec(ms)) if ms
                   else faults.ifb_clear_cmd(own, index, side))
        else:
            cmd = faults.ifb_impair_cmd(own, far, index, side,
                                        faults.with_delay(spec, ms) if verb == 'link.impair' else 'loss 100%')
        r = self.exec(at, faults.timed(cmd))
        return {'node': at, 'side': side, **json.loads(r.stdout)}

    def node_action(self, verb, node, signal='KILL', grace_s=5):
        r = self.hostfor(node).sh(faults.timed(faults.node_cmd(DOCKER, verb, self.relay(node), signal, grace_s)))
        return json.loads(r.stdout)

    def delay_ifbs(self, node):
        """{ifb device: ms} holding node's static delays toward its peers."""
        return {faults.ifb_name('send', self.order.index(o) + 1): ms
                for p, ms in link_delays(self).items() if node in p for o in p if o != node}

    def leftovers(self):
        """{node: lines} of impairments beyond the static link delays."""
        found = self.each(self.managed, lambda n: self.exec(n, faults.IFB_CHECK_CMD, check=False).stdout.strip())
        left = {n: faults.residual(text.splitlines(), (), self.delay_ifbs(n)) for n, text in found.items() if text}
        return {n: lines for n, lines in left.items() if lines}

    def clear_impairments(self, keep_delays=True):
        def clear(n):
            own = self.hosts[n]['private']
            for i in range(1, len(self.order) + 1):
                for side in ('send', 'receive'):
                    self.exec(n, faults.ifb_clear_cmd(own, i, side), check=False)
        self.each(self.managed, clear)
        if keep_delays:
            apply_link_delays(self)
        return self.leftovers()

    def collect(self, label, out_dir):
        def stop(t):
            self.exec(t, f'touch {self.results_dir(label)}/monitor.stop', check=False)
        self.each(self.targets(), stop)
        time.sleep(2)
        for t in self.targets():
            try:
                self.hostfor(t).pull(self.results_dir(label), out_dir)
            except FabricError:
                pass
