"""The WAN emulator in the wan namespace: qdisc trees per direction, nft accounting and outages.

Accounting counters see every packet entering wan, before any qdisc, per direction. An outage adds
the direction's ingress interface to an nft set that one counted drop rule matches, so outage drops
are counted apart from netem's. Cross traffic is also counted on its own, so it can be told apart from
the lane's. The trees are built once per run; events change them in place.

VmEmulator builds the same trees on two VMs: the forward tree on dst's ifb, the reverse on src's.
Accounting counts what each node sends to the other on its egress; an outage adds the far sender's
address to the receiver's nft set, dropped on ingress after the tree.

The timeline runs outages on their own thread, so qdisc changes planned at the same time never delay
an outage's end, and an outage of up to HOLD_MAX_S runs as one command that sleeps between adding and
removing the block, so the round trip of each command does not stretch it either.

An anchored timeline (file sources) runs inside wan instead: one waiter process, started before the
anchor, gets the first source datagram's time from the source tap, sleeps until that + t on
CLOCK_MONOTONIC for each action and issues it itself, set changes as one nfnetlink batch each, so no
container exec or nft start sits between plan and action. A drop point adds the direction's ingress
interfaces to its arm set; its rule passes packets other than cross traffic through a one-packet token
bucket that refills once a day, so it drops exactly one datagram, counted in its named counter. A
packet socket on the ingress interfaces records the first datagrams after each arm, on a thread of its
own, so the collector names the dropped one by its counted size.
"""
import json
import shlex
import threading
import time

from contrib import topology
from contrib.profiles import CROSS_MAX, CROSS_PORT
from fabric import faults

TABLE = 'mbc'
CHAIN = 'mbc_forward'
ARM, DROP = 'arm', 'drop'
# A token bucket of one packet that refills once a day: the rule matches exactly one packet.
DROP_MATCH = 'limit rate 1/day burst 1 packets'
QDISC_KINDS = ('netem', 'tbf', 'fq_codel')


CHANGE_SEED_STEP = 7919
HOLD_MAX_S = 1.0
OUTAGE_ACTIONS = ('outage_on', 'outage_off', 'outage')
WAN_ACTIONS = ('outage_on', 'outage_off', 'delay', 'rate', 'drop')
WAITER_FILES = '/tmp/mbc-anchor'
START_PORT = 5200    # wan UDP port the source tap sends the first source datagram's time to

# The anchored waiter, run as `python3 -c WAITER_PY PLAN` in wan. PLAN: {anchor (CLOCK_MONOTONIC s), table,
# start_port, cross: [first, last port], actions: [{t, action, args, set: {op, name, devs}, sh, sniff: [devs]}]}.
# Actions are timed from the first source datagram, whose CLOCK_MONOTONIC ns arrive on start_port; from the
# anchor when none do within START_MAX_S of it. Set elements are added and removed over nfnetlink, one
# acknowledged batch each (nft per call if that fails). One JSON record per line on stdout; times t0, t1 on
# CLOCK_REALTIME, t_s, arm_s and seen from the first source datagram.
WAITER_PY = r'''
import json, select, socket, struct, subprocess, sys, threading, time
plan = json.loads(sys.argv[1])
anchor, table, cross = plan['anchor'], plan['table'], plan['cross']
errors = []
SNIFF_MAX_S, SNIFF_PAST_S, CANDIDATES, START_MAX_S = 0.1, 0.01, 8, 1.0
lock = threading.Lock()

def wall_offset():
    # Read afresh each time: the wall clock may be stepped or slewed during a run.
    return time.time() - time.monotonic()

def emit(rec):
    with lock:
        sys.stdout.write(json.dumps(rec) + '\n')
        sys.stdout.flush()

def attr(t, data):
    n = 4 + len(data)
    return struct.pack('=HH', n, t) + data + b'\0' * (-n % 4)

class Nl:
    # nfnetlink: NFNL_SUBSYS_NFTABLES 10, NEWSETELEM 12, DELSETELEM 14, batch begin 16 and end 17
    def __init__(self):
        self.s = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 12)
        self.s.bind((0, 0))
        self.seq = int(time.time())

    def msg(self, mtype, flags, family, res, body):
        self.seq += 1
        payload = struct.pack('=BBH', family, 0, socket.htons(res)) + body
        return struct.pack('=IHHII', 16 + len(payload), mtype, flags, self.seq, 0) + payload

    def elems(self, op, name, devs):
        key = lambda d: attr(0x8001, attr(0x8001, attr(1, d.encode().ljust(16, b'\0'))))
        body = attr(1, table.encode() + b'\0') + attr(2, name.encode() + b'\0') + attr(0x8003, b''.join(map(key, devs)))
        batch = self.msg(16, 1, 0, 10, b'')
        batch += self.msg((10 << 8) | (12 if op == 'add' else 14), 1 | 4 | (0x400 if op == 'add' else 0), 1, 0, body)
        want = self.seq
        batch += self.msg(17, 1, 0, 10, b'')
        self.s.send(batch)
        while True:
            data, i = self.s.recv(65536), 0
            while i < len(data):
                n, t, _, seq, _ = struct.unpack_from('=IHHII', data, i)
                if t == 2 and seq == want:
                    return -struct.unpack_from('=i', data, i + 16)[0]
                i += (n + 3) & ~3

try:
    nl = Nl()
except OSError:
    nl = None

def elems(op, name, devs):
    global nl
    if nl:
        try:
            rc = nl.elems(op, name, devs)
            if rc == 0:
                return 0, 'netlink'
            errors.append(f'netlink {op} {name}: errno {rc}')
        except OSError as e:
            errors.append(f'netlink: {e}')
            nl = None
    line = '%s element inet %s %s { %s }' % (op, table, name, ', '.join('"%s"' % d for d in devs))
    r = subprocess.run(['nft', line], capture_output=True, text=True)
    if r.returncode:
        errors.append((r.stderr or r.stdout).strip()[-300:])
    return r.returncode, 'nft'

def sniffer():
    try:
        s = socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM, socket.htons(0x0800))
        s.setsockopt(socket.SOL_SOCKET, 35, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 21)
        return s
    except OSError:
        return None

def is_cross(d):
    i = (d[0] & 15) * 4
    return d[9] in (6, 17) and len(d) >= i + 4 and any(cross[0] <= p <= cross[1] for p in struct.unpack_from('!HH', d, i))

def sniff(s, devs, t0):
    # The first datagrams in from devs at or after t0, cross traffic apart, until one is SNIFF_PAST_S past t0
    # or SNIFF_MAX_S has gone.
    got, end = [], time.time() + SNIFF_MAX_S
    while time.time() < end:
        r, _, _ = select.select([s], [], [], max(0.0, end - time.time()))
        if not r:
            break
        data, anc, _, addr = s.recvmsg(65535, 64)
        if addr[0] not in devs or addr[2] == 4 or is_cross(data):
            continue
        ts = next((int.from_bytes(d[:8], 'little') + int.from_bytes(d[8:16], 'little') / 1e9
                   for _, typ, d in anc if typ == 35), time.time())
        if ts < t0:
            continue
        got.append([round(ts - wall_offset() - origin, 6), addr[0], len(data)])
        if len(got) >= CANDIDATES or ts >= t0 + SNIFF_PAST_S:
            break
    return got

def watch(s, devs, t0, rec):
    try:
        rec['seen'] = sniff(s, devs, t0)
    finally:
        emit(rec)
        s.close()

def first_datagram(s):
    # The first source datagram's time from the source tap, or None.
    while s and (left := anchor + START_MAX_S - time.monotonic()) > 0:
        s.settimeout(left)
        try:
            return int(s.recv(64)) / 1e9
        except socket.timeout:
            break
        except ValueError:
            continue
    return None

def wait_until(t):
    while True:
        left = t - time.monotonic()
        if left <= 0:
            return
        time.sleep(left - 0.002 if left > 0.003 else 0)

try:
    start = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    start.bind(('0.0.0.0', plan['start_port']))
except OSError as e:
    start = None
    errors.append(f'start port: {e}')
probe = sniffer()
emit(dict(action='anchor_ready', anchor=anchor, anchor_real=anchor + wall_offset(), lead_s=round(anchor - time.monotonic(), 6),
          netlink=nl is not None, sniffer=probe is not None))
if probe:
    probe.close()
first = first_datagram(start)
origin = anchor if first is None else first
if first is None:
    errors.append('no first source datagram: events timed from the anchor')
emit(dict(action='first_datagram', seen=first is not None, origin=origin, offset_ms=round((origin - anchor) * 1e3, 3)))
watchers = []
for a in plan['actions']:
    target = origin + a['t']
    sock = None
    if a.get('sniff'):
        wait_until(target - 0.02)
        sock = sniffer()
    wait_until(target)
    t0m, t0 = time.monotonic(), time.time()
    rc, via = 0, None
    if a.get('set'):
        rc, via = elems(a['set']['op'], a['set']['name'], a['set']['devs'])
    if a.get('sh'):
        rc = subprocess.run(['sh', '-c', a['sh']], capture_output=True).returncode or rc
    t1m, t1 = time.monotonic(), time.time()
    rec = dict(action=a['action'], **a['args'], at_s=a['t'], t_s=round(t0m - origin, 6),
               arm_s=[round(t0m - origin, 6), round(t1m - origin, 6)], t0=t0, t1=t1, rc=rc)
    if via:
        rec['via'] = via
    if sock is None:
        emit(rec)
        continue
    # Listening, and closing a packet socket (an RCU grace period), take longer than the next action may be away.
    watchers.append(threading.Thread(target=watch, args=(sock, a['sniff'], t0, rec)))
    watchers[-1].start()
for w in watchers:
    w.join()
emit(dict(action='anchor_end', errors=errors[:20]))
'''


def nft_script(paths, drops=0):
    """The wan table: accounting, the outage drop, and one armable one-shot drop rule per drop point, which
    cross traffic never reaches."""
    rules = []
    for ln in paths.links:
        rules.append(f'    iifname "{ln["wan_a"]}" oifname "{ln["wan_b"]}" counter comment "fwd{ln["k"]}"')
        rules.append(f'    iifname "{ln["wan_b"]}" oifname "{ln["wan_a"]}" counter comment "rev{ln["k"]}"')
    ports = f'{CROSS_PORT}-{CROSS_PORT + CROSS_MAX - 1}'
    for ln in paths.links:
        rules.append(f'    iifname "{ln["wan_a"]}" oifname "{ln["wan_b"]}" meta l4proto {{ tcp, udp }} th dport {ports} '
                     f'counter comment "cross-fwd{ln["k"]}"')
        rules.append(f'    iifname "{ln["wan_b"]}" oifname "{ln["wan_a"]}" meta l4proto {{ tcp, udp }} th sport {ports} '
                     f'counter comment "cross-rev{ln["k"]}"')
    rules.append('    iifname @blocked counter drop comment "outage"')
    for ln in paths.links if drops else ():
        for a, b, port in (('wan_a', 'wan_b', 'dport'), ('wan_b', 'wan_a', 'sport')):
            rules.append(f'    iifname "{ln[a]}" oifname "{ln[b]}" meta l4proto {{ tcp, udp }} th {port} {ports} accept')
    objs = []
    for k in range(drops):
        objs += [f'  set {ARM}{k} {{ type ifname; }}', f'  counter {DROP}{k} {{ }}']
        rules.append(f'    iifname @{ARM}{k} {DROP_MATCH} counter name "{DROP}{k}" drop comment "{DROP}{k}"')
    return '\n'.join([f'table inet {TABLE} {{', '  set blocked { type ifname; }', *objs,
                      f'  chain {CHAIN} {{ type filter hook forward priority -10; policy accept;',
                      *rules, '  }', '}']) + '\n'


def parse_counters(text):
    """{comment: {packets, bytes}} of every counted rule in `nft -j list` output, and {name: ...} of
    every named counter; a rule that counts into a named counter is left to that counter."""
    res = {}
    for item in json.loads(text).get('nftables', []):
        named = item.get('counter')
        if isinstance(named, dict) and 'name' in named:
            res[named['name']] = dict(packets=named['packets'], bytes=named['bytes'])
            continue
        rule = item.get('rule')
        if not rule:
            continue
        counter = next((e['counter'] for e in rule.get('expr', []) if 'counter' in e), None)
        if isinstance(counter, dict):
            res[rule.get('comment', '')] = dict(packets=counter['packets'], bytes=counter['bytes'])
    return res


def timed_records(out, rc, n):
    """The last n JSON records that faults.timed printed; missing ones stamped now with a failed rc."""
    recs = []
    for ln in out.strip().splitlines():
        try:
            recs.append(json.loads(ln))
        except ValueError:
            continue
    now = time.time()
    recs += [dict(rc=rc or -1, t0=now, t1=now)] * max(0, n - len(recs))
    return recs[-n:]


def held(on_cmd, off_cmd, hold_s):
    """One shell that blocks, sleeps hold_s and unblocks, printing a timed record for each end."""
    return f'{faults.timed(on_cmd)}; sleep {hold_s:.3f}; {faults.timed(off_cmd)}'


def split_lanes(actions):
    """(outage lane, other lane): an outage_on whose outage_off follows within HOLD_MAX_S becomes one
    ('outage', {on, off, hold_s}) action at the outage_on's time."""
    offs = {(a['name'], a.get('direction')): t for t, act, a in actions if act == 'outage_off'}
    held_names, outage, other = set(), [], []
    for t, act, a in actions:
        if act == 'outage_on':
            t_off = offs.get((a['name'], a.get('direction')))
            if t_off is not None and 0 <= t_off - t <= HOLD_MAX_S:
                held_names.add((a['name'], a.get('direction')))
                outage.append((t, 'outage', dict(on=a, off=dict(a), hold_s=t_off - t)))
                continue
        if act == 'outage_off' and (a['name'], a.get('direction')) in held_names:
            continue
        (outage if act in OUTAGE_ACTIONS else other).append((t, act, a))
    return outage, other


def drop_time(seen, counter):
    """The time of the datagram a drop rule took, from the first source datagram: the first seen from the
    start of the arm with the counted size; None unless exactly one packet was counted."""
    if counter.get('packets') != 1:
        return None
    return next((t for t, _, size in seen if size == counter.get('bytes')), None)


def parse_qdiscs(text):
    return [dict(dev=q.get('dev'), kind=q.get('kind'), handle=q.get('handle'), parent=q.get('parent'),
                 packets=q.get('packets'), bytes=q.get('bytes'), drops=q.get('drops'),
                 overlimits=q.get('overlimits'), backlog=q.get('backlog'), qlen=q.get('qlen'),
                 options=q.get('options'))
            for q in json.loads(text) if q.get('kind') in QDISC_KINDS]


class Emulator:
    """Impairment control through wan_exec(command) -> (rc, stdout)."""
    at = 'root'    # where each direction's tree sits on its device

    def __init__(self, paths, wan_exec, mux_bps):
        self.paths, self.exec, self.mux_bps = paths, wan_exec, mux_bps
        self.profile = None
        self.seeds = (None, None)
        self.changes = {}

    def sh(self, cmd):
        rc, out = self.exec(cmd)
        if rc:
            raise RuntimeError(f'wan: {cmd}: exit {rc}: {out[-500:]}')
        return out

    def build(self, profile, repeat=0):
        """Every direction's tree, and the nft table with zeroed counters and the profile's drop rules."""
        self.profile = profile
        self.seeds = profile.seeds(repeat)
        self.changes = {}
        cmds = [f'nft delete table inet {TABLE} 2>/dev/null; true']
        for k, (fdev, rdev) in enumerate(zip(self.paths.fwd_dev, self.paths.rev_dev)):
            fseed, rseed = (s + 500 * k for s in self.seeds)
            cmds += profile.forward.build(fdev, self.mux_bps, fseed, self.at)
            cmds += profile.reverse.build(rdev, self.mux_bps, rseed, self.at)
        for c in cmds:
            self.sh(c)
        script = nft_script(self.paths, len(profile.drop_points())).replace("'", "'\\''")
        self.sh(f"printf '%s' '{script}' | nft -f -")

    def side(self, dev):
        return self.profile.forward if dev in self.paths.fwd_dev else self.profile.reverse

    def seed_of(self, dev):
        """A fresh seed for each change of a device's netem: netem restarts its PRNG at the seed a
        change restates, so reusing one would replay the loss pattern after every event."""
        k = (self.paths.fwd_dev + self.paths.rev_dev).index(dev) % len(self.paths.links)
        n = self.changes[dev] = self.changes.get(dev, 0) + 1
        return (self.seeds[0] if dev in self.paths.fwd_dev else self.seeds[1]) + 500 * k + CHANGE_SEED_STEP * n

    def devs(self, direction):
        f, r = self.paths.fwd_dev[:1], self.paths.rev_dev[:1]
        return {'fwd': f, 'rev': r, 'both': f + r}[direction]

    def ingress(self, direction):
        ln = self.paths.links[0]
        return {'fwd': [ln['wan_a']], 'rev': [ln['wan_b']], 'both': [ln['wan_a'], ln['wan_b']]}[direction]

    def command(self, action, args):
        """The shell for one timeline action."""
        if action in ('outage_on', 'outage_off'):
            verb = 'add' if action == 'outage_on' else 'delete'
            elems = ', '.join(f'"{d}"' for d in self.ingress(args['direction']))
            return f'nft {verb} element inet {TABLE} blocked {{ {elems} }}'
        if action == 'delay':
            cmds = []
            for dev in self.devs(args['direction']):
                side = self.side(dev)
                cmds.append(side.change_delay(dev, side.delay_ms + args['delta_ms'], self.seed_of(dev), self.at))
            return ' && '.join(cmds)
        if action == 'rate':
            return self.profile.forward.change_rate(self.paths.fwd_dev[0], self.mux_bps, args['factor'])
        raise ValueError(f'unknown emulator action {action!r}')

    def hold_parts(self, on, off, hold_s):
        """[(on record, off record)] of each command an outage held for hold_s runs."""
        rc, out = self.exec(held(self.command('outage_on', on), self.command('outage_off', off), hold_s))
        return [tuple(timed_records(out, rc, 2))]

    def hold(self, on, off, hold_s):
        """Block, wait hold_s and unblock in one go; returns the outage_on and outage_off records."""
        parts = self.hold_parts(on, off, hold_s)
        recs = []
        for k, (action, args) in enumerate((('outage_on', on), ('outage_off', off))):
            ps = [p[k] for p in parts]
            recs.append(dict(action=action, **args, command=self.command(action, args), t0=min(p['t0'] for p in ps),
                             t1=max(p['t1'] for p in ps), rc=max(abs(p.get('rc') or 0) for p in ps)))
        recs[1]['drops'] = self.outage_drops()
        return recs

    def apply(self, action, args):
        """Run one action, timed on the host clock; returns the record logged to faults.jsonl."""
        cmd = self.command(action, args)
        rc, out = self.exec(faults.timed(cmd))
        rec = dict(action=action, **args, command=cmd)
        try:
            rec.update(json.loads(out.strip().splitlines()[-1]))
        except (ValueError, IndexError):
            rec.update(rc=rc, t0=time.time(), t1=time.time())
        if action == 'outage_off':
            rec['drops'] = self.outage_drops()
        return rec

    def run_timeline(self, actions, start, log_path, stop=lambda: False, handlers=None):
        """Apply (t_s, action, args) at start + t_s (time.monotonic); every record goes to log_path.
        handlers maps an action the emulator does not run itself (cross traffic) to fn(args) -> record.
        Outages and everything else run on two threads; records are returned in planned order."""
        handlers = handlers or {}
        done = []
        lock = threading.Lock()
        with open(log_path, 'a') as log:
            def record(rec, t_s):
                rec['at_s'] = t_s
                with lock:
                    done.append(rec)
                    log.write(json.dumps(rec) + '\n')
                    log.flush()

            def run(lane):
                for t_s, action, args in lane:
                    while time.monotonic() < start + t_s:
                        if stop():
                            return
                        time.sleep(max(0.0, min(0.01, start + t_s - time.monotonic())))
                    if action == 'outage':
                        on, off = self.hold(args['on'], args['off'], args['hold_s'])
                        record(on, t_s)
                        record(off, round(t_s + args['hold_s'], 6))
                    else:
                        record(handlers[action](args) if action in handlers else self.apply(action, args), t_s)

            threads = [threading.Thread(target=run, args=(lane,), daemon=True) for lane in split_lanes(actions) if lane]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
        return sorted(done, key=lambda r: r['at_s'])

    def counters(self):
        """{comment: {packets, bytes}} from the nft accounting chain, and the named drop counters."""
        rc, out = self.exec(f'nft -j list table inet {TABLE}')
        return parse_counters(out) if rc == 0 else {}

    anchored = True

    def plan(self, actions, anchor):
        """The waiter's plan for the wan actions of an anchored timeline: (t_s, action, args) at t_s after the
        first source datagram, which the source sends at or just after the anchor (CLOCK_MONOTONIC)."""
        out = []
        for t, action, args in actions:
            item = dict(t=t, action=action, args=args)
            if action in ('outage_on', 'outage_off'):
                item['set'] = dict(op='add' if action == 'outage_on' else 'delete', name='blocked',
                                   devs=self.ingress(args['direction']))
            elif action == 'drop':
                devs = self.ingress(args['direction'])
                item['set'] = dict(op='add', name=f'{ARM}{args["slot"]}', devs=devs)
                item['sniff'] = devs
            else:
                item['sh'] = self.command(action, args)
            out.append(item)
        return dict(anchor=anchor, table=TABLE, start_port=START_PORT, cross=[CROSS_PORT, CROSS_PORT + CROSS_MAX - 1],
                    actions=out)

    def start_anchored(self, actions, anchor):
        """Start the waiter in wan for the wan actions of a timeline; returns the plan."""
        plan = self.plan(actions, anchor)
        f = WAITER_FILES
        self.sh(f'rm -f {f}.*; nohup python3 -c {shlex.quote(WAITER_PY)} {shlex.quote(json.dumps(plan))} '
                f'>{f}.jsonl 2>{f}.err </dev/null & echo $! >{f}.pid')
        return plan

    def finish_anchored(self, log_path=None, wait_s=0.0):
        """Stop the waiter (after up to wait_s for it to end by itself) and return its records, each drop
        with what its counter took: dropped, size, and drop_s (from the first datagram seen after the arm
        with the counted size, relative to the first source datagram). Records are appended to log_path."""
        f = WAITER_FILES
        end = time.monotonic() + wait_s
        while time.monotonic() < end and self.exec(f'kill -0 $(cat {f}.pid) 2>/dev/null')[0] == 0:
            time.sleep(0.2)
        self.exec(f'kill $(cat {f}.pid) 2>/dev/null; true')
        _, out = self.exec(f'cat {f}.jsonl 2>/dev/null; true')
        recs = []
        for ln in out.splitlines():
            try:
                recs.append(json.loads(ln))
            except ValueError:
                continue
        head = [r for r in recs if r.get('action') in ('anchor_ready', 'first_datagram')]
        timed = sorted((r for r in recs if 'at_s' in r), key=lambda r: r['at_s'])
        recs = head + timed + [r for r in recs if r not in head and 'at_s' not in r]
        _, err = self.exec(f'cat {f}.err 2>/dev/null; true')
        if err.strip():
            recs.append(dict(action='anchor_stderr', text=err.strip()[-1000:]))
        counters = self.counters()
        for r in recs:
            if r.get('action') == 'drop':
                c = counters.get(f'{DROP}{r["slot"]}') or {}
                r.update(dropped_packets=c.get('packets'), size=c.get('bytes'))
                r['drop_s'] = drop_time(r.get('seen') or [], c)
        if log_path:
            with open(log_path, 'a') as log:
                for r in recs:
                    log.write(json.dumps(r) + '\n')
        return recs

    def outage_drops(self):
        return self.counters().get('outage', {}).get('packets')

    def qdisc_stats(self):
        """[{dev, kind, handle, packets, bytes, drops, overlimits, backlog, qlen}] for every qdisc in wan."""
        rc, out = self.exec('tc -s -j qdisc show')
        return parse_qdiscs(out) if rc == 0 else []

    def clear(self):
        cmds = [f'nft delete table inet {TABLE} 2>/dev/null']
        cmds += [f'tc qdisc del dev {d} {self.at} 2>/dev/null' for d in self.paths.fwd_dev + self.paths.rev_dev]
        self.exec('; '.join(cmds) + '; true')

    def leftovers(self):
        rc, out = self.exec(f"tc qdisc show | grep -E 'netem|tbf|fq_codel'; nft list table inet {TABLE} 2>/dev/null | head -1; true")
        return [ln for ln in out.splitlines() if ln.strip()]


def vm_nft_script(paths, ns):
    """A node's table: what it sends to its peer counted on egress (fwd0 from src, rev0 from dst, and
    cross traffic apart), and outage drops of what arrives from a blocked address."""
    ln = paths.links[0]
    way, far = ('fwd', ln['dst_ip']) if ns == 'src' else ('rev', ln['src_ip'])
    port = 'dport' if ns == 'src' else 'sport'
    ports = f'{CROSS_PORT}-{CROSS_PORT + CROSS_MAX - 1}'
    return '\n'.join([f'table inet {TABLE} {{', '  set blocked { type ipv4_addr; }',
                      '  chain mbc_out { type filter hook output priority -10; policy accept;',
                      f'    ip daddr {far} counter comment "{way}0"',
                      f'    ip daddr {far} meta l4proto {{ tcp, udp }} th {port} {ports} counter comment "cross-{way}0"',
                      '  }',
                      '  chain mbc_in { type filter hook prerouting priority -10; policy accept;',
                      '    ip saddr @blocked counter drop comment "outage"',
                      '  }', '}']) + '\n'


class RouterEmulator(Emulator):
    """The same trees on a router VM's legs, for the packets between src and dst only."""
    anchored = False
    at = f'parent {topology.LANE_BAND}'

    def build(self, profile, repeat=0):
        for dev in self.paths.fwd_dev + self.paths.rev_dev:
            self.sh(topology.mtu_cmd(dev))
        super().build(profile, repeat)

    def leftovers(self):
        rc, out = self.exec(f"tc qdisc show | grep -E 'netem|tbf|fq_codel 30:'; nft list table inet {TABLE} 2>/dev/null | head -1; true")
        return [ln for ln in out.splitlines() if ln.strip()]


class VmEmulator(Emulator):
    """Impairment control through node_exec(ns, command) -> (rc, stdout) on the src and dst VMs."""
    anchored = False

    def __init__(self, paths, node_exec, mux_bps):
        super().__init__(paths, None, mux_bps)
        self.node_exec = node_exec

    def on(self, ns, cmd):
        rc, out = self.node_exec(ns, cmd)
        if rc:
            raise RuntimeError(f'{ns}: {cmd}: exit {rc}: {out[-500:]}')
        return out

    def build(self, profile, repeat=0):
        self.profile = profile
        self.seeds = profile.seeds(repeat)
        self.changes = {}
        for ns, side, seed in (('dst', profile.forward, self.seeds[0]), ('src', profile.reverse, self.seeds[1])):
            self.on(ns, topology.mtu_cmd(self.paths.nic(ns)))     # a DHCP renewal may have raised it since up
            self.on(ns, f'nft delete table inet {TABLE} 2>/dev/null; true')
            for c in side.build(self.paths.ifb(ns), self.mux_bps, seed):
                self.on(ns, c)
            script = vm_nft_script(self.paths, ns).replace("'", "'\\''")
            self.on(ns, f"printf '%s' '{script}' | nft -f -")

    def commands(self, action, args):
        """[(node, shell)] for one timeline action."""
        if action in ('outage_on', 'outage_off'):
            verb = 'add' if action == 'outage_on' else 'delete'
            nodes = {'fwd': ['dst'], 'rev': ['src'], 'both': ['dst', 'src']}[args['direction']]
            return [(ns, f'nft {verb} element inet {TABLE} blocked {{ {self.paths.addr[self.paths.peer(ns)]} }}')
                    for ns in nodes]
        if action == 'delay':
            out = []
            for dev in self.devs(args['direction']):
                side = self.side(dev)
                out.append((self.paths.node_of(dev),
                            side.change_delay(dev, side.delay_ms + args['delta_ms'], self.seed_of(dev))))
            return out
        if action == 'rate':
            return [('dst', self.profile.forward.change_rate(self.paths.fwd_dev[0], self.mux_bps, args['factor']))]
        raise ValueError(f'unknown emulator action {action!r}')

    def command(self, action, args):
        return '; '.join(f'{ns}: {cmd}' for ns, cmd in self.commands(action, args))

    def hold_parts(self, on, off, hold_s):
        """Each node holds its own block, all nodes at once."""
        pairs = list(zip(self.commands('outage_on', on), self.commands('outage_off', off)))
        parts = [None] * len(pairs)

        def one(i):
            (ns, on_cmd), (_, off_cmd) = pairs[i]
            rc, out = self.node_exec(ns, held(on_cmd, off_cmd, hold_s))
            parts[i] = tuple(timed_records(out, rc, 2))
        threads = [threading.Thread(target=one, args=(i,)) for i in range(len(pairs))]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        return parts

    def apply(self, action, args):
        """Run one action on its nodes in turn; t0 and t1 span them, each on its node's clock."""
        rec = dict(action=action, **args, command=self.command(action, args))
        parts = []
        for ns, cmd in self.commands(action, args):
            rc, out = self.node_exec(ns, faults.timed(cmd))
            try:
                parts.append(json.loads(out.strip().splitlines()[-1]))
            except (ValueError, IndexError):
                parts.append(dict(rc=rc, t0=time.time(), t1=time.time()))
        rec.update(t0=min(p['t0'] for p in parts), t1=max(p['t1'] for p in parts),
                   rc=max(abs(p.get('rc') or 0) for p in parts))
        if action == 'outage_off':
            rec['drops'] = self.outage_drops()
        return rec

    def counters(self):
        """Both nodes' counters; outage drops summed."""
        res = {}
        for ns in ('src', 'dst'):
            rc, out = self.node_exec(ns, f'nft -j list table inet {TABLE}')
            if rc:
                continue
            for name, c in parse_counters(out).items():
                if name in res:
                    c = dict(packets=res[name]['packets'] + c['packets'], bytes=res[name]['bytes'] + c['bytes'])
                res[name] = c
        return res

    def qdisc_stats(self):
        out = []
        for ns in ('dst', 'src'):
            dev = self.paths.ifb(ns)
            rc, text = self.node_exec(ns, f'tc -s -j qdisc show dev {dev}')
            if rc == 0:
                out += [dict(q, dev=q.get('dev') or dev) for q in parse_qdiscs(text)]
        return out

    def clear(self):
        for ns in ('src', 'dst'):
            self.node_exec(ns, f'nft delete table inet {TABLE} 2>/dev/null; '
                               f'tc qdisc del dev {self.paths.ifb(ns)} root 2>/dev/null; true')

    def leftovers(self):
        out = []
        for ns in ('src', 'dst'):
            _, text = self.node_exec(ns, f"tc qdisc show dev {self.paths.ifb(ns)} 2>/dev/null | grep -E 'netem|tbf|fq_codel 30:'; "
                                         f'nft list table inet {TABLE} 2>/dev/null | head -1; true')
            out += [f'{ns}: {ln}' for ln in text.splitlines() if ln.strip()]
        return out
