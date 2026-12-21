"""VM provider for contribution runs: src and dst are two VMs reached over ssh, and the real path
between them is the WAN. A third VM, wan, may route between them and carry the impairment.

Each node runs the same images as the Docker provider with host networking, pinned to the node's
cpus, under its own work folder. A holder container per node (host network, NET_ADMIN) runs the
network commands: the ifb that impairs what arrives from the peer, the dummy interface that loops the
multicast groups back, and the emulator's trees and nft table. A run folder has the same path under
each node's work folder; collect() merges both into the local results folder. Every container carries
the label org.moqbench.contrib=<deployment>.
"""
import json
import re
import shlex
import time

from fabric.docker import Host, FabricError
import router
from contrib import emu, topology
from contrib.docker import BIN, LABEL, run_argv, run_parallel, stack_work

PING_RE = re.compile(r'= ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+) ms')


def chrony(text):
    """{offset_ms, last_offset_ms, rms_offset_ms, stratum, leap, synced} from `chronyc tracking`;
    offset_ms is signed, positive when the system clock is ahead of NTP time."""
    out = dict(offset_ms=None, last_offset_ms=None, rms_offset_ms=None, stratum=None, leap=None, synced=False)
    m = re.search(r'System time\s*:\s*([\d.]+) seconds (fast|slow)', text)
    if m:
        out['offset_ms'] = round(float(m[1]) * 1e3 * (1 if m[2] == 'fast' else -1), 6)
    for key, label in (('last_offset_ms', 'Last offset'), ('rms_offset_ms', 'RMS offset')):
        m = re.search(label + r'\s*:\s*([-+\d.]+) seconds', text)
        if m:
            out[key] = round(float(m[1]) * 1e3, 6)
    m = re.search(r'Stratum\s*:\s*(\d+)', text)
    if m:
        out['stratum'] = int(m[1])
    m = re.search(r'Leap status\s*:\s*(.+)', text)
    if m:
        out['leap'] = m[1].strip()
    out['synced'] = out['offset_ms'] is not None and out['leap'] not in (None, 'Not synchronised')
    return out


def ping_stats(text):
    m = PING_RE.search(text)
    return dict(zip(('min', 'avg', 'max', 'mdev'), map(float, m.groups()))) if m else None


class Node:
    """One VM: its ssh host, work folder, uid:gid and holder container."""

    def __init__(self, ns, spec, dep, prefix):
        self.ns, self.dep = ns, dep
        self.host = Host(spec['host'])
        self.address = spec.get('address')
        self.cpus = spec.get('cpus')
        self.holder = f'{prefix}-{ns}'
        self._work = None
        self._nics = {}
        self.user = None

    def sh(self, script, check=True, timeout=300, input=None):
        return self.host.sh(script, check=check, timeout=timeout, input=input)

    @property
    def work(self):
        if self._work is None:
            self._work = stack_work(self.sh, self.dep.stack_dir, self.dep.name, self.host.target)
        return self._work

    def interface_file(self, nic):
        """The interface's state before up changed it: one per node, whichever deployment is up."""
        return f'{self.work.rpartition("/")[0]}/interface-{nic}.json'

    def ids(self):
        if self.dep.uid is not None:
            self.user = f'{self.dep.uid}:{self.dep.gid if self.dep.gid is not None else self.dep.uid}'
        else:
            out = self.sh('id -u; id -g').stdout.split()
            self.user = f'{out[0]}:{out[1]}'
        return self.user

    def nic(self, peer_address):
        """The interface this node reaches an address on."""
        if peer_address not in self._nics:
            out = self.sh(f'ip -o route get {shlex.quote(peer_address)}').stdout
            m = re.search(r'\bdev (\S+)', out)
            if not m:
                raise FabricError(f'{self.ns}: no route to {peer_address}: {out.strip()}')
            self._nics[peer_address] = m[1]
        return self._nics[peer_address]

    def mtu(self, nic):
        text = self.sh(f'cat /sys/class/net/{shlex.quote(nic)}/mtu', check=False).stdout.strip()
        return int(text) if text.isdigit() else None

    def exec(self, cmd, check=False, timeout=120):
        r = self.sh(f'docker exec {self.holder} sh -c {shlex.quote(cmd)}', check=check, timeout=timeout)
        return r.returncode, r.stdout + r.stderr

    def chrony(self):
        r = self.sh('chronyc -n tracking', check=False, timeout=30)
        return chrony(r.stdout) if r.returncode == 0 else dict(chrony(''), error=(r.stderr or r.stdout).strip()[-300:])


class VmContrib:
    kind = 'vm'

    def __init__(self, dep, dual=False):
        self.dep = dep
        self.prefix = f'mbc-{dep.name}'.lower()
        self.nodes = {ns: Node(ns, dep.nodes[ns], dep, self.prefix) for ns in ('src', 'wan', 'dst') if ns in dep.nodes}
        ends = self.nodes['src'].address, self.nodes['dst'].address
        self.paths = topology.RouterPaths(*ends, self.nic, self.leg) if self.routed else topology.VmPaths(*ends, self.nic)
        self.where = {}
        self.user = None

    @property
    def routed(self):
        return 'wan' in self.nodes

    def nic(self, ns):
        return self.nodes[ns].nic(self.nodes[topology.VmPaths.peer(ns)].address)

    def leg(self, ns):
        """The router's interface toward an endpoint."""
        dev, other = (self.nodes['wan'].nic(self.nodes[n].address) for n in (ns, topology.VmPaths.peer(ns)))
        if dev == other:
            raise FabricError(f'wan reaches src and dst on one interface, {dev}: a router needs one toward each')
        return dev

    @property
    def work(self):
        """The src node's work folder: sources and run folders are addressed by their src path."""
        return self.nodes['src'].work

    def on(self, ns, path):
        """A path under src's work folder, as the same path under ns's."""
        src = self.nodes['src'].work
        if ns == 'src' or not (path == src or path.startswith(src + '/')):
            return path
        return self.nodes[ns].work + path[len(src):]

    def holder(self, ns):
        return self.nodes[ns].holder

    def image(self, key):
        return self.dep.images[key]

    def sh(self, script, check=True, timeout=300):
        """A shell on src, which holds the sources and the source FIFO."""
        return self.nodes['src'].sh(script, check=check, timeout=timeout)

    def ids(self):
        for node in self.nodes.values():
            node.ids()
        self.user = self.nodes['src'].user
        return self.user

    def bin_dir(self):
        for node in self.nodes.values():
            node.sh(f'mkdir -p {shlex.quote(node.work)}/bin')
            node.host.push(BIN, f'{node.work}/bin')
        return f'{self.work}/bin'

    def exec(self, ns, cmd, check=False, timeout=120):
        return self.nodes[ns].exec(cmd, check=check, timeout=timeout)

    def wan_exec(self, cmd):
        if not self.routed:
            raise FabricError('this VM deployment has no wan node')
        return self.exec('wan', cmd)

    def emulator(self, mux_bps):
        return (emu.RouterEmulator(self.paths, self.wan_exec, mux_bps) if self.routed
                else emu.VmEmulator(self.paths, self.exec, mux_bps))

    def pending(self, lane, test, features):
        """Why a lane cannot run on two VMs, or None."""
        if lane.name == 'moqt-aiomoqt-dual' or test.dual_path:
            return 'dual_path needs the docker provider'
        if lane.name == 'moqt-aiomoqt-loc' and not features.get('frame_log'):
            return 'the LOC fallback tap is on CLOCK_MONOTONIC; VM runs need sub_media --frame-log'
        return None

    def holder_argv(self, node):
        return ['docker', 'run', '-d', '--name', node.holder, '--label', f'{LABEL}={self.dep.name}',
                '--network', 'host', '--cap-add', 'NET_ADMIN', '--cap-add', 'NET_RAW',
                *(['--cpuset-cpus', str(node.cpus)] if node.cpus else []), '--init', self.image('tools'),
                'sleep', 'infinity']

    def preflight(self, node):
        """Docker, every image and a synchronised chrony on a node; raises listing what is missing."""
        problems = []
        r = node.sh("docker version --format '{{.Server.Version}}'", check=False, timeout=60)
        if r.returncode:
            problems.append(f'docker: {(r.stderr or r.stdout).strip()[-200:]}')
        else:
            needed = [self.image('tools')] if node.ns == 'wan' else self.dep.images.values()
            images = ' '.join(shlex.quote(i) for i in sorted(set(needed)))
            r = node.sh(f'for i in {images}; do docker image inspect "$i" >/dev/null 2>&1 || echo "$i"; done',
                        check=False, timeout=120)
            problems += [f'image {i}' for i in r.stdout.split()]
        c = node.chrony()
        if not c['synced']:
            problems.append(f"chrony not synchronised ({c.get('leap') or c.get('error') or 'no tracking'})")
        if problems:
            raise FabricError(f'{node.ns} ({node.host.target}): ' + '; '.join(problems))

    def up(self):
        """Holders, multicast loopback, and the ifb on both nodes or the lane's classes on the router;
        idempotent (rebuilds from scratch)."""
        self.down()
        other = self.other_lane()
        if other:
            raise FabricError(f'wan carries another deployment\'s lane, between {" and ".join(other)}: bring that down first')
        for ns, node in self.nodes.items():
            self.preflight(node)
            for nic in self.paths.nics(ns):
                held = router.impairment(node.sh(f'tc qdisc show dev {nic}', check=False).stdout.splitlines())
                if ns == 'wan' and held:
                    raise FabricError(f'wan: {nic} already holds {"; ".join(held)}: moqbench router clear')
                path = shlex.quote(node.interface_file(nic))
                node.sh(f'mkdir -p "$(dirname {path})" && cat > {path}', input=json.dumps(self.interface(node, nic)) + '\n')
            if not self.routed:
                node.sh('sudo -n modprobe ifb numifbs=0', check=False)
            node.sh(' '.join(shlex.quote(a) for a in self.holder_argv(node)))
            rc, out = node.exec('set -e; ' + '; '.join(self.paths.setup_cmds(ns)))
            if rc:
                raise FabricError(f'{ns}: network setup failed: {out[-800:]}')
        return self.check()

    def check(self):
        """Ping each way, offloads, clock sync and the deployment's network state on every node (what
        up made, or what down left); raises when a node cannot reach the other, or reaches it around the
        router. Runs without up."""
        out = dict(nodes={})
        for ns, node in self.nodes.items():
            if ns == 'wan':
                out['nodes'][ns] = dict(host=node.host.target, chrony=node.chrony(), legs=[dict(
                    nic=nic, mtu=node.mtu(nic), offloads=' '.join(f'{k} {v}' for k, v in self.interface(node, nic)['offloads'].items()),
                    state=self.oneshot(node, self.paths.leftover_cmd(nic)).splitlines()) for nic in self.paths.nics(ns)])
                continue
            peer = self.nodes[topology.VmPaths.peer(ns)].address
            nic = self.nic(ns)
            text = self.oneshot(node, f'ping -c 3 -i 0.2 -W 1 {peer} && echo PING-OK')
            if 'PING-OK' not in text:
                raise FabricError(f'{ns} cannot reach {peer}:\n{text[-800:]}')
            if self.routed and not self.passes_router(node, peer):
                raise FabricError(f'{ns} reaches {peer} around the router (wan): moqbench router setup')
            off = topology.offload_state(self.oneshot(node, f'ethtool -k {nic}'))
            state = self.oneshot(node, self.paths.leftover_cmd(nic))
            out['nodes'][ns] = dict(host=node.host.target, nic=nic, mtu=node.mtu(nic), ping=ping_stats(text),
                                    offloads=' '.join(f'{k} {v}' for k, v in off.items()),
                                    chrony=node.chrony(), state=[ln.strip() for ln in state.splitlines() if ln.strip()])
        return out

    def other_lane(self):
        """The addresses of another deployment's lane on the router, or None."""
        if not self.routed:
            return None
        ours = set(self.paths.addr.values())
        for nic in self.paths.nics('wan'):
            held = set(self.oneshot(self.nodes['wan'], self.paths.lane_cmd(nic)).split())
            if held and held != ours:
                return sorted(held)
        return None

    def passes_router(self, node, address):
        """Whether the router is among the first hops from a node to an address."""
        legs = self.nodes['wan'].sh('; '.join(f'ip -o -4 addr show dev {d}' for d in self.paths.nics('wan'))).stdout
        text = self.oneshot(node, f'for t in 1 2 3; do ping -c 1 -W 1 -t $t {address}; done')
        return any(f'From {ip} ' in text for ip in re.findall(r'inet ([0-9.]+)/', legs))

    def router_sample(self):
        return json.loads(self.nodes['wan'].sh(router.sample_cmd(self.paths.nics('wan'))).stdout)

    def capacity(self, need_bps, seconds=3):
        """Both directions at once through the router, unimpaired, at router.HEADROOM x need_bps each; raises
        when it loses any."""
        rate = need_bps * router.HEADROOM * 1400 / router.LINE
        self.nodes['dst'].sh(f'docker exec -d {self.nodes["dst"].holder} iperf3 -s -1 -p 5201')
        time.sleep(1)
        ends = self.nodes['dst'], self.nodes['src']
        spilt = [int(n.sh(router.OVERFLOWS).stdout) for n in ends]
        before = self.router_sample()
        rc, text = self.nodes['src'].exec(f'iperf3 -c {self.paths.dst_ip()} -p 5201 -u -l 1400 -b {rate:.0f} -t {seconds} --bidir -J')
        after = self.router_sample()
        spilt = [int(n.sh(router.OVERFLOWS).stdout) - was for n, was in zip(ends, spilt)]
        try:
            flows = router.iperf_result(json.loads(text), spilt)
        except ValueError:
            raise FabricError(f'wan: iperf3 gave no result: {text[-400:]}') from None
        use = router.usage(before, after)
        out = dict(offered_mbit=round(need_bps * router.HEADROOM / 1e6, 1), router=use, flows={
            k: dict(mbit=round(1000 * g, 1), loss_pct=round(x, 4)) for k, (g, x, _) in flows.items()})
        why = router.judge(need_bps / 1e9, flows, use)
        if why:
            raise FabricError(f"{router.HEADROOM}x the suite's largest load both ways not shown: {why}: {json.dumps(out)}")
        return out

    def interface(self, node, nic):
        """What setup_cmds changes on an interface: {offloads, mtu}."""
        state = dict(offloads=topology.offload_state(self.oneshot(node, f'ethtool -k {nic}')), mtu=node.mtu(nic))
        if not state['offloads'] or not state['mtu']:
            raise FabricError(f'{node.ns}: cannot read the offloads and MTU of {nic}')
        return state

    def restore(self, node, nic):
        """Set the interface back to its record and drop the record once it reads back the same."""
        path = shlex.quote(node.interface_file(nic))
        text = node.sh(f'cat {path} 2>/dev/null', check=False).stdout.strip()
        if not text:
            return
        saved = json.loads(text)
        self.oneshot(node, '; '.join(topology.interface_cmds(nic, saved)))
        now = self.interface(node, nic)
        # A record from an earlier version may know fewer offloads.
        now['offloads'] = {k: v for k, v in now['offloads'].items() if k in saved['offloads']}
        if now != saved:
            raise FabricError(f'{node.ns}: {nic} is at {now}, not back at {saved}; the record stays in {path}')
        node.sh(f'rm -f {path}')

    def oneshot(self, node, script):
        """A shell in a throwaway tools container on a node's host network."""
        r = node.sh(f'docker run --rm --network host --cap-add NET_ADMIN --cap-add NET_RAW '
                    f'--label {LABEL}={self.dep.name} {shlex.quote(self.image("tools"))} sh -c {shlex.quote(script)}',
                    check=False, timeout=120)
        return r.stdout + r.stderr

    def down(self):
        """Every container of the deployment, then the ifb, filter, dummy and nft table; offloads and MTU as
        up found them. A router that carries another deployment's lane is left alone. Raises, every node
        done, when an interface could not be set back."""
        failed = []
        for ns, node in self.nodes.items():
            r = node.sh(f'docker ps -aq --filter label={LABEL}={self.dep.name}', check=False)
            ids = r.stdout.split()
            if ids:
                node.sh(f'docker rm -f {" ".join(ids)} >/dev/null', check=False)
            try:
                nics = [] if ns == 'wan' and self.other_lane() else self.paths.nics(ns)
            except FabricError as e:
                failed.append(str(e))
                continue
            for nic in nics:
                self.oneshot(node, '; '.join(self.paths.teardown_cmds(nic)) + '; true')
                try:
                    self.restore(node, nic)
                except FabricError as e:
                    failed.append(str(e))
        if failed:
            raise FabricError('\n'.join(failed))

    def run_dir(self, label, local_out):
        d = f'{self.work}/runs/{label}'
        for ns, node in self.nodes.items():
            n = shlex.quote(self.on(ns, d))
            node.sh(f'rm -rf {n} && mkdir -p {n} && chmod 777 {n}')
        return d

    def write(self, run_dir, name, text):
        for ns, node in self.nodes.items():
            r = node.sh(f'cat > {shlex.quote(self.on(ns, run_dir))}/{shlex.quote(name)}', check=False, input=text)
            if r.returncode:
                raise FabricError(f'{ns}: cannot write {name}: {r.stderr}')

    def container(self, proc, cell):
        """The container's name, its node noted for logs, stop and removal."""
        name = f'{self.prefix}-{cell}'
        self.where[name] = proc.ns
        return name

    def run_cmd(self, proc, run_dir, bin_dir, cell, sources_dir=None):
        """(container name, docker run command) of one process, host networking."""
        if proc.ns not in self.nodes:
            raise FabricError(f'{proc.name}: a VM deployment has no {proc.ns} namespace')
        node = self.nodes[proc.ns]
        name = self.container(proc, cell)
        rd = self.on(proc.ns, run_dir)
        qlog = proc.env.get('AIOPQUIC_QLOG_DIR', '')
        if qlog.startswith('/out/'):
            node.sh(f'mkdir -p -m 777 {shlex.quote(rd + qlog[4:])}')
        user = None if proc.image == 'moqx' or proc.root else node.user or node.ids()
        # Sources exist on src only.
        args = run_argv(proc, self.image(proc.image), name, f'{LABEL}={self.dep.name}', 'host', rd,
                        self.on(proc.ns, bin_dir), user, node.cpus, sources_dir if proc.ns == 'src' else None)
        return name, ' '.join(shlex.quote(a) for a in args)

    def start(self, proc, run_dir, bin_dir, cell, sources_dir=None):
        """Start one process on its node; returns the container name."""
        name, cmd = self.run_cmd(proc, run_dir, bin_dir, cell, sources_dir)
        self.nodes[proc.ns].sh(cmd)
        return name

    def start_many(self, procs, run_dir, bin_dir):
        """Start (process, cell) pairs side by side on their nodes; returns when every container runs."""
        by_node = {}
        for p, cell in procs:
            by_node.setdefault(p.ns, []).append(self.run_cmd(p, run_dir, bin_dir, cell)[1])
        for ns, cmds in by_node.items():
            run_parallel(self.nodes[ns].sh, cmds)

    def by_node(self, names):
        out = {}
        for n in names:
            out.setdefault(self.where.get(n, 'src'), []).append(n)
        return out

    def stop(self, names, signal='TERM', grace_s=5):
        groups = self.by_node(names)
        for ns, group in groups.items():
            self.nodes[ns].sh(f'docker kill -s {signal} {" ".join(group)} >/dev/null 2>&1; true', check=False)
        end = time.time() + grace_s
        while groups and time.time() < end:
            for ns in list(groups):
                running = self.nodes[ns].sh('docker inspect -f "{{.State.Running}}" ' + ' '.join(groups[ns]) +
                                            ' 2>/dev/null', check=False).stdout.split()
                if 'true' not in running:
                    del groups[ns]
            if groups:
                time.sleep(0.5)

    def logs(self, name):
        return self.nodes[self.where.get(name, 'src')].sh(f'docker logs -t {name} 2>&1', check=False, timeout=120).stdout

    def state(self, name):
        r = self.nodes[self.where.get(name, 'src')].sh(f"docker inspect -f '{{{{json .State}}}}' {name}", check=False)
        try:
            return json.loads(r.stdout)
        except ValueError:
            return {}

    def remove(self, names):
        for ns, group in self.by_node(names).items():
            self.nodes[ns].sh(f'docker rm -f {" ".join(group)} >/dev/null 2>&1; true', check=False)
            for n in group:
                self.where.pop(n, None)

    def collect(self, run_dir, out_dir):
        """Both nodes' run folders into one local folder; their file names do not overlap."""
        for ns, node in self.nodes.items():
            node.host.pull(self.on(ns, run_dir), str(out_dir))

    def image_info(self, key):
        """The image on src, with each node's image id."""
        ids = {}
        doc = None
        for ns, node in self.nodes.items():
            r = node.sh(f"docker image inspect {shlex.quote(self.image(key))} --format '{{{{json .}}}}'", check=False)
            if r.returncode:
                ids[ns] = None
                continue
            d = json.loads(r.stdout)
            ids[ns] = d.get('Id')
            if ns == 'src':
                doc = d
        if doc is None:
            return None
        return {'id': doc.get('Id'), 'tags': doc.get('RepoTags'), 'digests': doc.get('RepoDigests'),
                'labels': (doc.get('Config') or {}).get('Labels'), 'node_ids': ids}

    def probe(self, image_key, cmd):
        r = self.sh(f'docker run --rm --network none --entrypoint sh {shlex.quote(self.image(image_key))} '
                    f'-c {shlex.quote(cmd)}', check=False, timeout=120)
        return r.stdout + r.stderr

    def cell_meta(self):
        """Each node's chrony tracking and MTU, the unimpaired RTT src to dst, and the router's counters, for a
        run's meta."""
        rc, text = self.nodes['src'].exec(f'ping -c 5 -i 0.2 -W 1 {self.paths.dst_ip()}')
        return dict(clock={ns: node.chrony() for ns, node in self.nodes.items()},
                    mtu={ns: min(node.mtu(nic) or 0 for nic in self.paths.nics(ns)) for ns, node in self.nodes.items()},
                    **({'router': self.router_sample()} if self.routed else {}),
                    base_rtt_ms=ping_stats(text) if rc == 0 else None, t=time.time())
