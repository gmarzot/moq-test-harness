"""Fault verbs and the timeline that applies them during a run.

Verbs are relay-neutral: link.impair / link.down / link.clear act on the
interfaces of one link network (both ends unless `direction` names one sender),
link.flap repeats link.down and link.clear, link.close / link.open end and
redial the session through the dialing end's adapter, node.isolate / partition
cut every run link around a node or a set of nodes (node.rejoin / heal restore
them), node.* act on a relay's container, peer.* go through the adapter, and
sub.* start, stop (SIGINT, so it prints its summary) or kill (SIGKILL) a
subscriber the scenario names. Every applied event records the host-clock times
bracketing it, so it can be laid over the clients' timelines; `phase` holds an
event until the publisher reaches that point of its group.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import math
import re
import shlex
import time

from fabric import topology
from fabric.adapter import Unsupported

NETEM_LIMIT = 200000
SAFE_SPEC = re.compile(r'^[A-Za-z0-9.% ]+$')
SUB_VERBS = {'sub.start', 'sub.stop', 'sub.kill'}
# Verbs that apply a link verb to every run link around a node or across a partition.
CUT_VERBS = {'node.isolate': 'link.down', 'node.rejoin': 'link.clear', 'partition': 'link.down', 'heal': 'link.clear'}
VERBS = {'link.impair', 'link.down', 'link.clear', 'node.kill', 'node.stop', 'node.start', 'node.freeze',
         'node.thaw', 'peer.add', 'peer.remove', 'peer.restart', 'peer.metric', 'link.close', 'link.open',
         'link.flap', *CUT_VERBS, *SUB_VERBS}
# Static link profiles a link.impair names instead of a netem spec.
PROFILES = {'regional-clean': 'delay 10ms 1ms', 'transcontinental': 'delay 40ms 3ms loss 0.1%',
            'longhaul-lossy': 'delay 80ms 8ms loss 1%'}
FLAP_KEYS = ('down_s', 'up_s', 'count')
# Per-event verdicts; bounded-gap needs max_gap_ms.
EXPECTS = {'hitless', 'group-loss', 'no-gap', 'bounded-gap', 'recovers'}


class FaultError(ValueError):
    """An event that cannot be applied as written."""


def iface(ip):
    """Shell that prints the interface holding ip in this namespace."""
    return f"ip -o -4 addr show | awk -v ip={shlex.quote(ip)} '{{split($4, a, \"/\"); if (a[1] == ip) print $2}}'"


def netem_cmd(ip, spec):
    if not SAFE_SPEC.match(spec):
        raise FaultError(f'netem spec has characters it does not need: {spec!r}')
    return (f'dev=$({iface(ip)}); [ -n "$dev" ] || {{ echo "no interface holds {ip}" >&2; exit 3; }}; '
            f'tc qdisc replace dev "$dev" root netem {spec} limit {NETEM_LIMIT}')


def clear_cmd(ip):
    return f'dev=$({iface(ip)}); [ -n "$dev" ] || exit 3; tc qdisc del dev "$dev" root 2>/dev/null; true'


CHECK_CMD = "tc qdisc show | grep -E 'netem|tbf' || true"


def node_cmd(docker, verb, container, signal='KILL', grace_s=5):
    """The docker command for a node verb on a relay container."""
    if not re.fullmatch(r'[A-Z0-9]+', str(signal)):
        raise FaultError(f'signal must be a name such as KILL or TERM, not {signal!r}')
    return {'node.kill': f'{docker} kill -s {signal} {container}',
            'node.stop': f'{docker} stop -t {int(grace_s)} {container}',
            'node.start': f'{docker} start {container}',
            'node.freeze': f'{docker} pause {container}',
            'node.thaw': f'{docker} unpause {container}'}[verb]


def ifb_name(direction, index):
    """The ifb device that holds one peer's impairment: mbo<k> sending, mbi<k> receiving."""
    return f'mb{"o" if direction == "send" else "i"}{index}'


def nic(ip):
    """Shell that prints the interface holding ip (the host's private address)."""
    return iface(ip)


def ifb_impair_cmd(own_ip, peer_ip, index, side, spec):
    """Redirect packets to (send) or from (receive) peer_ip through an ifb with netem; the NIC's
    own qdiscs stay as tuned."""
    if not SAFE_SPEC.match(spec):
        raise FaultError(f'netem spec has characters it does not need: {spec!r}')
    dev = ifb_name(side, index)
    hook, match, pref = (('egress', 'dst_ip', 100 + index) if side == 'send' else ('ingress', 'src_ip', 200 + index))
    return (f'IF=$({nic(own_ip)}); [ -n "$IF" ] || {{ echo "no interface holds {own_ip}" >&2; exit 3; }}; '
            f'sudo modprobe ifb numifbs=0 2>/dev/null; sudo ip link add {dev} type ifb 2>/dev/null; '
            f'sudo ip link set {dev} up && sudo tc qdisc replace dev {dev} root netem {spec} limit {NETEM_LIMIT} && '
            f'{{ sudo tc qdisc add dev "$IF" clsact 2>/dev/null; true; }} && '
            f'{{ sudo tc filter del dev "$IF" {hook} pref {pref} 2>/dev/null; true; }} && '
            f'sudo tc filter add dev "$IF" {hook} pref {pref} protocol ip flower {match} {peer_ip} '
            f'action mirred egress redirect dev {dev}')


def ifb_clear_cmd(own_ip, index, side):
    dev = ifb_name(side, index)
    hook, pref = ('egress', 100 + index) if side == 'send' else ('ingress', 200 + index)
    return (f'IF=$({nic(own_ip)}); [ -n "$IF" ] || exit 3; sudo tc filter del dev "$IF" {hook} pref {pref} 2>/dev/null; '
            f'sudo ip link del {dev} 2>/dev/null; true')


IFB_CHECK_CMD = ("ip -o link show type ifb 2>/dev/null | awk -F': ' '$2 ~ /^mb[oi][0-9]+/ {print \"ifb \" $2}'; "
                 "for d in $(ip -o link show | awk -F': ' '{print $2}' | cut -d@ -f1); do "
                 "sudo tc filter show dev $d egress 2>/dev/null | grep -q mirred && echo \"egress filter on $d\"; "
                 "sudo tc filter show dev $d ingress 2>/dev/null | grep -q mirred && echo \"ingress filter on $d\"; "
                 "done; sudo tc qdisc show | grep -E 'netem|tbf' || true")


def delay_spec(ms):
    """The netem spec of a static link delay."""
    return f'delay {ms:g}ms'


def with_delay(spec, ms):
    """An event's netem spec on a link with a static delay: the delay first, unless the spec sets its own."""
    if not ms or re.search(r'\bdelay\b', spec):
        return spec
    return f'{delay_spec(ms)} {spec}'


NETEM_DELAY = re.compile(r'qdisc netem \S+ dev (\S+) .*\blimit \d+ delay ([\d.]+)(us|ms|s)(?: seed \d+)?\s*$')
UNIT_MS = {'us': 0.001, 'ms': 1.0, 's': 1000.0}


def is_delay(line, ms, dev=None):
    """True when a tc qdisc line is a netem whose only parameter is a delay of ms (on dev, when given)."""
    m = NETEM_DELAY.search(line)
    return bool(m and (dev is None or m.group(1) == dev) and abs(float(m.group(2)) * UNIT_MS[m.group(3)] - ms) < 1e-3)


def residual(lines, delays, ifbs=None):
    """Check lines that are not a static link delay. delays: the delays (ms) expected on this namespace's
    link interfaces; ifbs: {ifb device: ms} on a VM, whose devices and redirect filters then also pass."""
    out = []
    for line in lines:
        if ifbs is not None:
            parts = line.split()
            if (parts[:1] == ['ifb'] and parts[-1] in ifbs) or (ifbs and line.startswith('egress filter on ')):
                continue
            m = NETEM_DELAY.search(line)
            if m and m.group(1) in ifbs and is_delay(line, ifbs[m.group(1)], m.group(1)):
                continue
        elif any(is_delay(line, ms) for ms in delays):
            continue
        out.append(line)
    return out


def timed(script):
    """Wrap a host shell command so it prints its start, end and exit status as JSON."""
    return (f't0=$(date +%s.%N); {{ {script}; }} >/dev/null 2>&1; rc=$?; t1=$(date +%s.%N); '
            'printf \'{"t0": %s, "t1": %s, "rc": %s}\\n\' "$t0" "$t1" "$rc"')


def ends(fab, ev):
    """The link's nodes and the senders of the impaired traffic: both, or only on's or peer's."""
    a = topology.resolve(ev['on'], fab.order)
    b = topology.resolve(ev['peer'], fab.order)
    direction = ev.get('direction', 'both')
    senders = {'both': [a, b], 'on': [a], 'peer': [b]}.get(direction)
    if senders is None:
        raise FaultError(f'direction must be both, on or peer, not {direction!r}')
    if ev.get('side', 'send') not in ('send', 'receive'):
        raise FaultError(f'side must be send or receive, not {ev.get("side")!r}')
    return a, b, senders


def side_nodes(side, order):
    """The relays a partition's side names: "half" (the first half of order) or a list of nodes or roles."""
    if side == 'half':
        return order[:len(order) // 2]
    return sorted({topology.resolve(n, order) for n in side}, key=order.index)


def cut_links(fab, ev):
    """The relays on the cut side and the run links with exactly one end among them."""
    side = ([topology.resolve(ev['on'], fab.order)] if ev['verb'].startswith('node.')
            else side_nodes(ev['side'], fab.order))
    return side, [[a, b] for a, b in fab.links if (a in side) != (b in side)]


def both_ways(fab, verb, link_list):
    """verb on both directions of every link, run together so the cut lands at once; one record per end,
    with the end's reason when the fabric cannot impair it."""
    def end(pair):
        s, o = pair
        try:
            return dict(fab.link_action(verb, s, o, None, 'send'), link=[s, o])
        except Unsupported as exc:
            return {'node': s, 'link': [s, o], 'rc': None, 'skipped': str(exc)}
    jobs = [(s, o) for a, b in link_list for s, o in ((a, b), (b, a))]
    with ThreadPoolExecutor(max_workers=min(16, len(jobs))) as pool:
        return list(pool.map(end, jobs))


def expand(events):
    """The events with each link.flap replaced by count link.down / link.clear pairs: down at at_s + i × (down_s +
    up_s), clear down_s later, each labelled with its place in the flap."""
    out = []
    for ev in events:
        if ev.get('verb') != 'link.flap':
            out.append(ev)
            continue
        base = {k: v for k, v in ev.items() if k not in FLAP_KEYS}
        label, count, period = ev.get('label') or 'link.flap', ev['count'], ev['down_s'] + ev['up_s']
        for i in range(count):
            t = ev['at_s'] + i * period
            for verb, at, word in (('link.down', t, 'down'), ('link.clear', t + ev['down_s'], 'up')):
                out.append(dict(base, verb=verb, at_s=at, flap=[i + 1, count],
                                label=f'{label} (flap {i + 1}/{count} {word})'))
    return out


def apply(fab, ev, subs=None):
    """Apply one event; returns the event with its resolved nodes, host times and outcome. subs(verb, name)
    performs a sub.* verb and returns {on, t0, t1, rc}."""
    verb = ev['verb']
    if verb not in VERBS:
        raise FaultError(f'unknown verb {verb!r} (verbs: {", ".join(sorted(VERBS))})')
    out = dict(ev)
    try:
        if verb in SUB_VERBS:
            if subs is None:
                raise FaultError(f'{verb} needs a run with named subscribers')
            out.update(subs(verb, ev['sub']))
            out['ok'] = out['rc'] == 0
        elif verb == 'link.flap':
            raise FaultError('link.flap runs as the link.down and link.clear events faults.expand makes of it')
        elif verb in ('link.close', 'link.open'):
            a = topology.resolve(ev['on'], fab.order)
            b = topology.resolve(ev['peer'], fab.order)
            d = topology.dialer(a, b, fab.order, fab.spec.dialers)
            far = b if d == a else a
            ad = fab.adapter_for(d)
            r = (ad.peer_remove(fab, d, far) if verb == 'link.close'
                 else ad.peer_add(fab, d, far, fab.spec.metrics.get((d, far))))
            out.update(on=a, peer=b, dialer=d, t0=r['t0'], t1=r['t1'], status=r['status'], response=r['body'][:500],
                       ok=200 <= r['status'] < 300)
        elif verb in CUT_VERBS:
            side, link_list = cut_links(fab, ev)
            if verb.startswith('node.'):
                out['on'] = side[0]
            else:
                out['side'] = side
            out.update(links=link_list, ends=[])
            if not link_list:
                raise Unsupported(f'no link of the run joins {", ".join(side)} to the other relays')
            out['ends'] = both_ways(fab, CUT_VERBS[verb], link_list)
            done = [e for e in out['ends'] if 'skipped' not in e]
            if not done:
                raise Unsupported(out['ends'][0]['skipped'])
            out.update(t0=min(e['t0'] for e in done), t1=max(e['t1'] for e in done),
                       ok=len(done) == len(out['ends']) and all(e['rc'] == 0 for e in done))
        elif verb.startswith('link.'):
            a, b, senders = ends(fab, ev)
            if verb == 'link.impair' and 'profile' in ev:
                if ev['profile'] not in PROFILES:
                    raise FaultError(f'profile must be one of {", ".join(sorted(PROFILES))}, not {ev["profile"]!r}')
                out['netem'] = PROFILES[ev['profile']]
            out.update(on=a, peer=b, ends=[])
            for s in senders:
                other = b if s == a else a
                out['ends'].append(fab.link_action(verb, s, other, out.get('netem'), ev.get('side', 'send')))
            out.update(t0=out['ends'][0]['t0'], t1=out['ends'][-1]['t1'],
                       ok=all(e['rc'] == 0 for e in out['ends']))
        elif verb.startswith('node.'):
            n = topology.resolve(ev['on'], fab.order)
            out.update(on=n, **fab.node_action(verb, n, ev.get('signal', 'KILL'), ev.get('grace_s', 5)))
            out['ok'] = out['rc'] == 0
        else:
            a = topology.resolve(ev['on'], fab.order)
            b = topology.resolve(ev['peer'], fab.order)
            ad = fab.adapter_for(a)
            call = {'peer.add': lambda: ad.peer_add(fab, a, b, ev.get('metric'), host=ev.get('host')),
                    'peer.remove': lambda: ad.peer_remove(fab, a, b),
                    'peer.restart': lambda: ad.peer_restart(fab, a, b),
                    'peer.metric': lambda: ad.peer_metric(fab, a, b, ev['metric'])}[verb]
            r = call()
            out.update(on=a, peer=b, t0=r['t0'], t1=r['t1'], status=r['status'], response=r['body'][:500],
                       ok=200 <= r['status'] < 300)
    except Unsupported as exc:
        out.update(ok=None, skipped=str(exc))
    return out


def check(fab):
    """{node: leftover lines} for every relay that still has an impairment."""
    return fab.leftovers()


def clear_all(fab):
    return fab.clear_impairments()


def validate(events, order, subscribers=()):
    """Check events against the relays in order and the scenario's named subscribers: each named
    subscriber starts once, and stops or is killed at most once, after its start."""
    life = {}
    for ev in sorted(events, key=lambda e: e['at_s'] if isinstance(e.get('at_s'), (int, float)) else 0):
        at = f'event {ev.get("verb")} at {ev.get("at_s")} s'
        if ev.get('verb') not in VERBS:
            raise FaultError(f'{at}: verb must be one of {", ".join(sorted(VERBS))}')
        if not isinstance(ev.get('at_s'), (int, float)) or ev['at_s'] < 0:
            raise FaultError(f'{at}: at_s must be seconds from the run start')
        if ev.get('expect') is not None and ev['expect'] not in EXPECTS:
            raise FaultError(f'{at}: expect must be one of {", ".join(sorted(EXPECTS))}')
        if ev.get('expect') == 'bounded-gap' and not isinstance(ev.get('max_gap_ms'), (int, float)):
            raise FaultError(f'{at}: bounded-gap needs max_gap_ms')
        if 'accept' in ev and (not ev['verb'].startswith('peer.') or not isinstance(ev['accept'], bool)):
            raise FaultError(f'{at}: accept is true or false, on a peer.* event')
        if 'host' in ev and (ev['verb'] != 'peer.add' or not isinstance(ev['host'], str) or not ev['host']):
            raise FaultError(f'{at}: host is the address a peer.add dials instead of the peer\'s')
        if 'phase' in ev and (not number(ev['phase']) or not 0 <= ev['phase'] < 1):
            raise FaultError(f'{at}: phase is a point in the publisher\'s group, from 0 up to but not including 1')
        if 'profile' in ev and (ev['verb'] != 'link.impair' or not isinstance(ev['profile'], str)
                                or ev['profile'] not in PROFILES):
            raise FaultError(f'{at}: profile names a link.impair profile: {", ".join(sorted(PROFILES))}')
        for name in ev.get('subs', []):
            if name not in subscribers:
                raise FaultError(f'{at}: subs names {name!r}, which is no named subscriber')
        if ev['verb'] in SUB_VERBS:
            name = ev.get('sub')
            if name not in subscribers:
                raise FaultError(f'{at}: sub must name a subscriber the scenario declares, not {name!r}')
            state = life.get(name)
            if ev['verb'] == 'sub.start' and state is not None:
                raise FaultError(f'{at}: subscriber {name} starts more than once')
            if ev['verb'] != 'sub.start' and state != 'running':
                raise FaultError(f'{at}: subscriber {name} is not running')
            life[name] = 'running' if ev['verb'] == 'sub.start' else 'ended'
            continue
        if ev['verb'] in ('partition', 'heal'):
            side = ev.get('side')
            if side != 'half' and (not isinstance(side, list) or not side or not all(isinstance(n, str) for n in side)):
                raise FaultError(f'{at}: side is "half" or a list of the relays or roles on one side')
            if len(side_nodes(side, order)) == len(order):
                raise FaultError(f'{at}: side must leave at least one relay on the other side')
            continue
        topology.resolve(ev.get('on', ''), order)
        if ev['verb'].startswith(('link.', 'peer.')):
            topology.resolve(ev.get('peer', ''), order)
        if ev['verb'] == 'link.impair' and 'profile' in ev:
            if 'netem' in ev:
                raise FaultError(f'{at}: link.impair takes a netem spec or a profile, not both')
        elif ev['verb'] == 'link.impair' and not SAFE_SPEC.match(ev.get('netem', '') or '-'):
            raise FaultError(f'{at}: link.impair needs a netem spec such as "delay 20ms loss 1%", or a profile')
        if ev['verb'] == 'link.flap':
            if (not all(number(ev.get(k)) and ev[k] > 0 for k in ('down_s', 'up_s'))
                    or not isinstance(ev.get('count'), int) or isinstance(ev['count'], bool) or ev['count'] < 1):
                raise FaultError(f'{at}: link.flap needs down_s and up_s above 0 seconds and a count of at least 1')
            if 'phase' in ev:
                raise FaultError(f'{at}: link.flap takes no phase: its downs and ups follow at_s, down_s and up_s')
        if ev['verb'] == 'peer.metric' and not isinstance(ev.get('metric'), int):
            raise FaultError(f'{at}: peer.metric needs an integer metric')
    idle = [n for n in subscribers if n not in life]
    if idle:
        raise FaultError(f'no sub.start event for {", ".join(idle)}')


def number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def wait(until, stop):
    """Sleep until the controller's monotonic clock reaches until; False when stop() ends the wait first."""
    while time.monotonic() < until:
        if stop():
            return False
        time.sleep(max(0.0, min(0.05, until - time.monotonic())))
    return True


def aim(fab, phase, t_first, group_s, lead=0.0):
    """(monotonic time to release, host minus monotonic) for an action that lands lead seconds after its release at
    the next host time the publisher, which started a group at t_first, is at phase of its group_s-long group."""
    host = fab.now()
    # fab.now() starts a command before it reads the clock, so the reading belongs to the call's end.
    offset = host - time.monotonic()
    land = t_first + (math.ceil((host + lead - t_first) / group_s - phase) + phase) * group_s
    return land - lead - offset, offset


class Timeline:
    """Apply events at their offsets from start (controller monotonic), logging each to a JSONL file. A link.flap
    is expanded here into its downs and ups."""

    def __init__(self, events, log_path):
        self.events = sorted(expand(events), key=lambda e: e['at_s'])
        self.log_path = log_path

    def run(self, fab, start, stop=lambda: False, subs=None, group_clock=None):
        """group_clock() returns (host time a publisher group started, seconds per group), or None. An event
        with a phase waits past its at_s so that its action lands at that point of a group, released early by the
        median lag from release to action start of the phased events before it. Its record carries aimed_phase,
        the phase at the action's start, and aim_lead_s; without a group clock it runs at at_s and records
        phase_unaimed."""
        done, lags = [], []
        with open(self.log_path, 'a') as log:
            for ev in self.events:
                if not wait(start + ev['at_s'], stop):
                    return done
                clock = released = None
                lead = sorted(lags)[len(lags) // 2] if lags else 0.0
                if 'phase' in ev:
                    clock = group_clock() if group_clock else None
                    if clock and clock[1] > 0:
                        when, offset = aim(fab, ev['phase'], *clock, lead=lead)
                        if not wait(when, stop):
                            return done
                        released = time.monotonic() + offset
                    else:
                        clock = None
                rec = apply(fab, ev, subs)
                if 'phase' in ev and clock and rec.get('t0'):
                    lags.append(max(0.0, rec['t0'] - released))
                    rec.update(aimed_phase=round((rec['t0'] - clock[0]) / clock[1] % 1, 4) % 1,
                               aim_lead_s=round(lead, 4))
                elif 'phase' in ev:
                    rec['phase_unaimed'] = True
                done.append(rec)
                log.write(json.dumps(rec) + '\n')
                log.flush()
        return done
