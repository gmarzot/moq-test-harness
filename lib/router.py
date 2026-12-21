"""moqbench router: the node that carries an oci testbed's impairment, so no measured host pays for it.

  moqbench router setup                          interfaces, routes and forwarding on every host; after each boot
  moqbench router path router|direct             whether clients reach the relays through the router
  moqbench router impair [--delay MS] [--rate MBIT --queue-ms MS]
  moqbench router clear                          remove the impairment
  moqbench router check                          the path both ways, settings, impairment
  moqbench router capacity [--need GBPS]         what the router forwards, both directions at once

The router has two legs: near, in a subnet of its own, and far, in the subnet of the clients' second
interfaces. The VCN sends traffic between the relays' subnet and the far subnet through it. On the router path
a client reaches the relays from its far address, so the tools dial the addresses they always do.

--delay is one way, on both legs. --rate shapes the relays-to-clients direction, into a FIFO of --queue-ms.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

import config
from fabric.docker import FabricError, Host

ROOT = config.ROOT
TABLE = 142
MTU = 1500
HEADROOM = 1.5
BUSY_PCT = 70.0
LOSS_PCT, LOST_MIN = 0.01, 10     # a loss counts past both: a stray packet, or an unknown frame, does not
LINE = 1400 + 42
NETEM_LIMIT = 1000000

# {name: address} of the interfaces, from the metadata service: the guest sees a second VNIC without an address.
FIND_DEV = r'''mac=$(curl -sf -H "Authorization: Bearer Oracle" http://169.254.169.254/opc/v2/vnics/ | python3 -c '
import json, sys
print(next(v["macAddr"].lower() for v in json.load(sys.stdin) if v["privateIp"] == sys.argv[1]))' {ip})
far=$(grep -lix "$mac" /sys/class/net/*/address | cut -d/ -f5 | head -1); [ -n "$far" ]
'''
NEAR_DEV = "near=$(ip -o -4 route show to default | awk '{print $5}' | head -1)\n"


def far_leg(ip):
    """Shell that brings up the interface holding a far address and names it $far."""
    return FIND_DEV.replace('{ip}', ip) + f'''sudo ip link set "$far" mtu {MTU} up
sudo ip addr replace {ip}/24 dev "$far"
'''


def router_setup(far_ip):
    return 'set -e\n' + NEAR_DEV + far_leg(far_ip) + f'''sudo ip link set "$near" mtu {MTU}
sudo sysctl -qw net.ipv4.ip_forward=1 net.ipv4.conf.all.send_redirects=0 net.ipv4.conf.all.rp_filter=0
for i in "$near" "$far"; do
  sudo sysctl -qw "net.ipv4.conf.$i.send_redirects=0" "net.ipv4.conf.$i.rp_filter=0"
  for q in /sys/class/net/$i/queues/rx-*; do echo 0 | sudo tee $q/rps_cpus >/dev/null; done
  sudo ethtool -G "$i" $(ethtool -g "$i" | awk '/^RX:/ && !r {{r=$2}} /^TX:/ && !t {{t=$2}} END {{print "rx", r, "tx", t}}') 2>/dev/null || true
  sudo ethtool -K "$i" gro off lro off rx-udp-gro-forwarding off 2>/dev/null || true
done
for c in PREROUTING OUTPUT; do sudo iptables -t raw -C $c -j NOTRACK 2>/dev/null || sudo iptables -t raw -I $c -j NOTRACK; done
sudo iptables -P FORWARD ACCEPT; sudo iptables -F FORWARD
echo "$near $far"
'''


def client_setup(far_ip):
    gw = far_ip.rpartition('.')[0] + '.1'
    return 'set -e\n' + far_leg(far_ip) + f'''sudo sysctl -qw net.ipv4.conf.all.rp_filter=0 "net.ipv4.conf.$far.rp_filter=0"
sudo ip route replace default via {gw} dev "$far" src {far_ip} table {TABLE}
sudo ip rule del pref {TABLE} 2>/dev/null || true
sudo ip rule add from {far_ip} lookup {TABLE} pref {TABLE}
echo "$far"
'''


def client_path(relays, via, primary):
    """Rules that take a client's traffic to the relays through the router, or the lack of them. What leaves from
    its primary address stays on that interface: the VCN drops a source address that is not the interface's."""
    out = ''.join(f'while sudo ip rule del pref {p} 2>/dev/null; do :; done\n' for p in (TABLE - 1, TABLE + 1))
    if via == 'router':
        out += ''.join(f'sudo ip rule add from {primary} to {ip}/32 lookup main pref {TABLE - 1}\n'
                       f'sudo ip rule add to {ip}/32 lookup {TABLE} pref {TABLE + 1}\n' for ip in relays)
    return out


def fifo_bytes(mbit, queue_ms):
    return max(2 * 1514, int(mbit * 1e6 / 8 * queue_ms / 1000))


def impair_cmds(delay_ms=0, rate_mbit=None, queue_ms=None):
    """The router's qdiscs. A delay alone sits under each transmit queue; a rate needs one qdisc for the leg."""
    netem = f'netem delay {delay_ms:g}ms limit {NETEM_LIMIT}'
    out = ''
    for dev, rate in (('$near', None), ('$far', rate_mbit)):
        out += f'sudo tc qdisc del dev "{dev}" root 2>/dev/null || true\n'
        if rate:
            burst = max(2 * 1514, int(rate * 1e6 / 8000))
            fifo = f'handle 20: tbf rate {int(rate * 1e6)}bit burst {burst} limit {fifo_bytes(rate, queue_ms)}'
            if delay_ms:
                out += f'sudo tc qdisc add dev "{dev}" root handle 1: {netem}\nsudo tc qdisc add dev "{dev}" parent 1:1 {fifo}\n'
            else:
                out += f'sudo tc qdisc add dev "{dev}" root {fifo}\n'
        elif delay_ms:
            out += (f'n=$(ls /sys/class/net/{dev}/queues | grep -c ^tx-)\n'
                    f'if [ "$n" -gt 1 ]; then sudo tc qdisc add dev "{dev}" root handle 1: mq\n'
                    f'for q in $(seq 1 $n); do sudo tc qdisc add dev "{dev}" parent 1:$(printf %x $q) {netem}; done\n'
                    f'else sudo tc qdisc add dev "{dev}" root handle 1: {netem}; fi\n')
    return out


def impairment(lines):
    """The netem and tbf settings in `tc qdisc show` output, each once however many queues have it."""
    found = (re.match(r'qdisc (netem|tbf) \S+ (?:root|parent \S+)(?: refcnt \d+)? (.*)', ln) for ln in lines)
    return list(dict.fromkeys(f'{m[1]} ' + re.sub(r' seed \d+', '', m[2]).strip() for m in found if m))


SAMPLE = '''python3 - {devs} <<'PY'
import json, os, sys, time
def read(p): return open(p).read()
t = time.monotonic() * os.sysconf('SC_CLK_TCK')
stat = [list(map(int, l.split()[1:9])) for l in read('/proc/stat').splitlines() if l[:3] == 'cpu' and l[3:4].isdigit()]
soft = [int(l.split()[1], 16) for l in read('/proc/net/softnet_stat').splitlines()]
links = {}
for dev in sys.argv[1:]:
    base = f'/sys/class/net/{dev}/statistics/'
    links[dev] = {k: int(read(base + k)) for k in ('rx_packets', 'rx_bytes', 'tx_packets', 'tx_bytes', 'rx_dropped',
                                                   'tx_dropped', 'rx_missed_errors', 'rx_errors', 'tx_errors')}
print(json.dumps(dict(t=t, stat=stat, softnet_dropped=sum(soft), links=links)))
PY'''


def sample_cmd(devs):
    """Shell that prints the router's CPU, backlog and interface counters as JSON."""
    return SAMPLE.replace('{devs}', ' '.join(shlex.quote(d) for d in devs))


def usage(before, after):
    """What the router did between two samples: busy share per CPU, and what it dropped outside its qdiscs.
    Busy is the wall time a CPU was not idle: forwarding is short interrupts, which the kernel's per-state
    ticks mostly miss."""
    wall = after['t'] - before['t']
    busy = [min(100.0, max(0.0, 100.0 * (1 - (b[3] + b[4] - a[3] - a[4]) / wall))) if wall > 0 else 0.0
            for a, b in zip(before['stat'], after['stat'])]
    drops, seen = after['softnet_dropped'] - before['softnet_dropped'], 0
    for dev, now in after['links'].items():
        was = before['links'].get(dev, {})
        seen += now['rx_packets'] - was.get('rx_packets', 0)
        drops += sum(now[k] - was.get(k, 0) for k in ('rx_dropped', 'tx_dropped', 'rx_missed_errors', 'rx_errors', 'tx_errors'))
    out = dict(cpus=len(busy), busiest_cpu_pct=round(max(busy, default=0.0), 1),
               cpu_pct=round(sum(busy) / len(busy), 1) if busy else 0.0, dropped=drops)
    out['limited'] = out['busiest_cpu_pct'] > BUSY_PCT or counts(drops, seen)
    return out


def counts(lost, of):
    """Whether a loss is more than a stray packet."""
    return lost > LOST_MIN and lost > LOSS_PCT / 100 * of


def iperf_result(doc, overflows=(0, 0)):
    """{direction: (Gb/s on the wire that crossed the router, loss percent on the way, packets lost)} of an iperf3
    --bidir -u run. overflows: datagrams the client's and the relay's own sockets dropped, which did cross it."""
    end = doc.get('end') or {}
    out = {}
    for (name, key), late in zip((('to clients', 'sum_received'), ('to relays', 'sum_received_bidir_reverse')), overflows):
        s = end.get(key) or {}
        if not s.get('packets'):
            raise FabricError(f'iperf3 reported nothing received {name}: {doc.get("error", "no error text")}')
        lost = max(0, s.get('lost_packets', 0) - late)
        out[name] = ((s['packets'] - lost) * LINE * 8 / s['seconds'] / 1e9, 100.0 * lost / s['packets'], lost)
    return out


OVERFLOWS = "awk '/^Udp:/ && !n {for (i = 1; i <= NF; i++) if ($i == \"RcvbufErrors\") n = i; next} /^Udp:/ {print $n}' /proc/net/snmp"


def judge(need_gbps, flows, use):
    """Why the router does not carry HEADROOM x need both ways, or None."""
    want = need_gbps * HEADROOM
    if use['limited']:
        return 'the router loses packets or runs out of CPU'
    lossy = [k for k, (_, pct, lost) in flows.items() if lost > LOST_MIN and pct > LOSS_PCT]
    if lossy:
        return f'packets were lost {" and ".join(lossy)} that the router did not count: a host or the network between'
    short = [k for k, (g, _, _) in flows.items() if g < 0.99 * want]
    if short:
        return f'only {min(flows[k][0] for k in short):.2f} of {want:.2f} Gb/s was offered {" and ".join(short)}: a measured host is the limit'
    return None


class Router:
    """The selected testbed's router, relays and clients."""

    def __init__(self, inv):
        if not inv or not inv.get('router'):
            raise config.ConfigError('the selected testbed has no router: give a node of an oci deployment the router role')
        user, key = inv.get('user') or 'ubuntu', inv.get('ssh_key_file')
        self.host = lambda h: Host(f'{user}@{h["public"]}', key)
        self.inv, self.router = inv, self.host(inv['router'])
        self.relays, self.clients = inv['relays'], inv['clients']
        self._devs = None

    @property
    def devs(self):
        if self._devs is None:
            self._devs = self.router.sh(NEAR_DEV + FIND_DEV.replace('{ip}', self.inv['router']['far']) + 'echo $near $far').stdout.split()
        return self._devs

    def on_router(self, script, **kw):
        near, far = self.devs
        return self.router.sh(f'near={near} far={far}\n{script}', **kw)

    def tune(self, node, dev=None):
        """testbed-tune on one interface; the MTU it pins survives a DHCP renewal."""
        env = dict(os.environ, RUSER=self.inv.get('user') or 'ubuntu', **({'KEY': self.inv['ssh_key_file']} if self.inv.get('ssh_key_file') else {}))
        cmd = [str(ROOT / 'bin/testbed-tune.sh'), '--host', node['public'], *(['--if', dev] if dev else [])]
        r = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if r.returncode:
            raise FabricError(f'{node["name"]}: tuning failed: {(r.stderr or r.stdout)[-600:]}')

    def setup(self):
        self.tune(self.inv['router'])
        self._devs = self.router.sh(router_setup(self.inv['router']['far'])).stdout.split()[-2:]
        for c in self.clients:
            self.tune(c, self.host(c).sh(client_setup(c['far'])).stdout.split()[-1])
        self.path('router')

    def path(self, via):
        for c in self.clients:
            self.host(c).sh(client_path([r['private'] for r in self.relays], via, c['private']))

    def passes(self, host, address):
        """Whether the router is among the first hops from a host to an address."""
        r = host.sh(f'for t in 1 2 3; do ping -c 1 -W 1 -t $t {address}; done', check=False)
        return any(f'From {ip} ' in r.stdout for ip in (self.inv['router']['private'], self.inv['router']['far']))

    def check(self):
        out = dict(paths={}, router={})
        for c in self.clients:
            for r in self.relays:
                there, back = self.passes(self.host(c), r['private']), self.passes(self.host(r), c['far'])
                rtt = self.host(c).sh(f'ping -c 5 -i 0.2 -q {r["private"]} | tail -1', check=False).stdout.strip()
                out['paths'][f'{c["name"]} - {r["name"]}'] = dict(
                    to_relay='router' if there else 'direct', to_client='router' if back else 'direct', rtt=rtt)
        for name, dev in zip(('near', 'far'), self.devs):
            text = self.on_router(f'cat /sys/class/net/{dev}/mtu; tc qdisc show dev {dev}').stdout.splitlines()
            out['router'][name] = dict(dev=dev, mtu=int(text[0]), impairment=impairment(text[1:]))
        out['router']['forwarding'] = self.on_router('sysctl -n net.ipv4.ip_forward').stdout.strip() == '1'
        return out

    def impair(self, **kw):
        self.on_router('set -e\n' + impair_cmds(**kw))

    def capacity(self, need_gbps, seconds, streams):
        """Both directions at once between the first relay and the first client, offered HEADROOM x need."""
        relay, client = self.host(self.relays[0]), self.host(self.clients[0])
        if impairment(self.on_router('tc qdisc show dev $near; tc qdisc show dev $far').stdout.splitlines()):
            raise FabricError('the router is impairing: moqbench router clear first')
        client.sh('pkill -x iperf3; sleep 0.3; iperf3 -s -1 -D -p 5201', check=False)
        rate = need_gbps * HEADROOM * 1400 / LINE / streams
        spilt = [int(h.sh(OVERFLOWS).stdout) for h in (client, relay)]
        before = json.loads(self.on_router(sample_cmd(self.devs)).stdout)
        r = relay.sh(f'iperf3 -c {self.clients[0]["far"]} -p 5201 -u -l 1400 -b {rate * 1e9:.0f} -P {streams} -t {seconds} '
                     '--bidir -J', check=False, timeout=seconds + 60)
        after = json.loads(self.on_router(sample_cmd(self.devs)).stdout)
        spilt = [int(h.sh(OVERFLOWS).stdout) - n for h, n in zip((client, relay), spilt)]
        try:
            flows = iperf_result(json.loads(r.stdout), spilt)
        except ValueError:
            raise FabricError(f'iperf3 gave no result: {(r.stderr or r.stdout)[-400:]}') from None
        use = usage(before, after)
        why = judge(need_gbps, flows, use)
        return dict(asked_gbps=round(need_gbps * HEADROOM, 2), router=use, ok=not why, why=why,
                    flows={k: dict(gbps=round(g, 2), loss_pct=round(x, 4)) for k, (g, x, _) in flows.items()})


def inventory(root=ROOT):
    path = Path(root) / '.testbed/inventory.json'
    return json.loads(path.read_text()) if path.exists() else None


def main(argv):
    p = argparse.ArgumentParser(prog='moqbench router', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='verb', required=True)
    for verb in ('setup', 'clear', 'check'):
        sub.add_parser(verb)
    sub.add_parser('path').add_argument('via', choices=('router', 'direct'))
    c = sub.add_parser('impair')
    c.add_argument('--delay', type=float, default=0.0, metavar='MS', help='one way, both directions')
    c.add_argument('--rate', type=float, metavar='MBIT', help='relays to clients')
    c.add_argument('--queue-ms', type=float, metavar='MS', help='depth of the queue in front of --rate')
    c = sub.add_parser('capacity')
    c.add_argument('--need', type=float, metavar='GBPS', default=1.0,
                   help=f'the largest load a test will offer, each way; the router has to carry {HEADROOM}x that (default 1)')
    c.add_argument('--seconds', type=int, default=8)
    c.add_argument('--streams', type=int, default=8)
    a = p.parse_args(argv)
    try:
        r = Router(inventory())
        if a.verb == 'setup':
            r.setup()
            time.sleep(1)
        elif a.verb == 'path':
            r.path(a.via)
        elif a.verb == 'impair':
            if bool(a.rate) != bool(a.queue_ms) or not (a.rate or a.delay):
                p.error('impair takes --delay, or --rate with --queue-ms, or both')
            r.impair(delay_ms=a.delay, rate_mbit=a.rate, queue_ms=a.queue_ms)
        elif a.verb == 'clear':
            r.impair()
        elif a.verb == 'capacity':
            out = r.capacity(a.need, a.seconds, a.streams)
            print(json.dumps(out, indent=1))
            if not out['ok']:
                print(f'moqbench: {HEADROOM}x {a.need:g} Gb/s both ways not shown: {out["why"]}', file=sys.stderr)
            return 0 if out['ok'] else 1
        out = r.check()
        print(json.dumps(out, indent=1))
        if a.verb == 'setup' and any('direct' in (v['to_relay'], v['to_client']) for v in out['paths'].values()):
            print('moqbench: a path does not pass the router', file=sys.stderr)
            return 1
        return 0
    except FabricError as exc:
        print(f'moqbench: {exc}', file=sys.stderr)
        return 1
