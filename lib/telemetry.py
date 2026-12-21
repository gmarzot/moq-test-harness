"""Rates from monitor samples, and the load tools' per-interval log lines."""
import calendar
import re


def cpu(text):
    result = {}
    for line in text.splitlines():
        key, *fields = line.split()
        if key.startswith('cpu'):
            v = list(map(int, fields))[:8]  # guest time is already included in user/nice
            result[key] = (sum(v), v[3] + v[4])
    return result


def busy_pct(idle, wall):
    """Percent of wall ticks a CPU was not idle. Counted this way, and not from the user, system and softirq
    columns, because most kernels fill those on clock ticks and miss interrupts shorter than one: on a mostly
    idle host that is nearly all packet work. The idle column stops at every interrupt."""
    return min(100.0, max(0.0, 100 * (1 - idle / wall))) if wall > 0 else 0.0


def busy_seconds(sample, hz):
    """Host CPU seconds used, up to a constant: the difference between two samples of a host counts."""
    c = cpu(sample['cpu'])
    return sample['monotonic'] * (len(c) - 1) - c['cpu'][1] / hz


def snapshot(path):
    """A CPUSNAP file (lib/run.sh): {total, idle, proc: ticks, ncpu, uptime: s, or None in older files,
    per: (total, idle) of each CPU}; None when it cannot be read."""
    try:
        with open(path) as f:
            first, *rest = f.read().strip().splitlines()
        total, idle, proc, ncpu, *up = first.split()
        per = [tuple(map(float, x.split())) for x in rest]
        # nproc counts only the CPUs its session may use.
        return dict(total=float(total), idle=float(idle), proc=float(proc), ncpu=len(per) or int(ncpu),
                    uptime=float(up[0]) if up else None, per=per)
    except (OSError, ValueError):
        return None


def snapshot_seconds(a, b, hz=100):
    """Wall time between two snapshots. Without an uptime, every CPU's ticks over the CPU count, which falls
    short by the interrupt time the ticks missed."""
    if not a or not b or not a['ncpu']:
        return None
    if a['uptime'] is not None and b['uptime'] is not None:
        return b['uptime'] - a['uptime']
    return (b['total'] - a['total']) / hz / a['ncpu']


def snapshot_busy(a, b, hz=100):
    """(percent of the host, percent of its hottest CPU) not idle between two snapshots; None each when unknown."""
    wall = snapshot_seconds(a, b, hz)
    if not wall or wall < 0:
        return None, None
    hot = ([busy_pct(y[1] - x[1], wall * hz) for x, y in zip(a['per'], b['per'])]
           if len(a['per']) == len(b['per']) else [])
    return busy_pct(b['idle'] - a['idle'], wall * hz * a['ncpu']), max(hot, default=None)


def net(text):
    return {line.split(':')[0].strip(): list(map(int, line.split(':')[1].split()))
            for line in text.splitlines() if ':' in line}


def udp(text):
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith('Udp:'):
            return dict(zip(line.split()[1:], map(int, lines[i+1].split()[1:])))
    return {}


def rates(a, b, hz):
    dt = b['monotonic'] - a['monotonic']
    ac, bc = cpu(a['cpu']), cpu(b['cpu'])
    cpus = len(bc) - 1
    busy = {k: busy_pct(bc[k][1] - ac[k][1], dt * hz * (cpus if k == 'cpu' else 1)) for k in ac.keys() & bc.keys()}
    an, bn = net(a['netdev']), net(b['netdev'])
    interfaces = (an.keys() & bn.keys()) - {'lo'}
    au, bu = udp(a['snmp']), udp(b['snmp'])
    ap, bp = a.get('process'), b.get('process')
    same = bool(ap and bp and ap['pid'] == bp['pid'] and ap['start_ticks'] == bp['start_ticks']
                and bp.get('state') != 'Z')
    row = dict(t_wall=b['t_wall'], interval_s=dt, host_busy_pct=busy['cpu'],
               hottest_cpu_pct=max(v for k, v in busy.items() if k != 'cpu'),
               cpus_over_90_pct=sum(v >= 90 for k, v in busy.items() if k != 'cpu'),
               process_cores=(bp['ticks']-ap['ticks'])/hz/dt if same else '',
               process_rss_bytes=bp['rss_bytes'] if bp else '',
               net_tx_mbps=sum(bn[k][8]-an[k][8] for k in interfaces)*8/dt/1e6,
               net_rx_mbps=sum(bn[k][0]-an[k][0] for k in interfaces)*8/dt/1e6,
               net_tx_kpps=sum(bn[k][9]-an[k][9] for k in interfaces)/dt/1e3,
               net_rx_kpps=sum(bn[k][1]-an[k][1] for k in interfaces)/dt/1e3)
    for key in ('InErrors', 'RcvbufErrors', 'SndbufErrors', 'InDatagrams', 'OutDatagrams'):
        row['udp_' + key + '_delta'] = bu.get(key, 0) - au.get(key, 0)
    row['nic_allowance_exceeded_delta'] = (sum(b.get('nic_allowance', {}).values())
                                           - sum(a.get('nic_allowance', {}).values()))
    return row


def allowance_deltas(samples):
    """Whole-run growth of each NIC allowance counter; {} when none were recorded."""
    seen = [s['nic_allowance'] for s in samples if s.get('nic_allowance')]
    return {k: seen[-1].get(k, 0) - seen[0][k] for k in seen[0]} if seen else {}


def steal_pct(a, b):
    """Host CPU stolen by the hypervisor between two samples, percent."""
    fa, fb = (list(map(int, s['cpu'].splitlines()[0].split()[1:9])) for s in (a, b))
    return 100 * (fb[7] - fa[7]) / max(1, sum(fb) - sum(fa))


def hottest_thread_pct(a, b, hz):
    """The busiest thread of the monitored process, percent of one CPU."""
    ta, tb = a.get('threads') or {}, b.get('threads') or {}
    dt = b['monotonic'] - a['monotonic']
    deltas = [tb[k]['ticks'] - ta[k]['ticks'] for k in tb.keys() & ta.keys()]
    return 100 * max(deltas) / hz / dt if deltas and dt > 0 else None


UNIT = {'us': 1e-3, 'ms': 1.0, 's': 1e3}
BW = {'Kbps': 1e-6, 'Mbps': 1e-3, 'Gbps': 1.0}
ROW = re.compile(r'^\s*(\d+)s\s+([\d.]+)(Kbps|Mbps|Gbps)\s+(\d+)\s+│\s+([\d.]+)(Kbps|Mbps|Gbps)\s+([\d.]+)(Kbps|Mbps|Gbps)'
                 r'\s+(\d+)\s+│\s+(n/a|[\d.]+(?:us|ms|s))\s+(n/a|[\d.]+(?:us|ms|s))\s+(n/a|[\d.]+(?:us|ms|s))\s+│'
                 r'\s+([\d.]+)%\s+(.*)$')
AGG = re.compile(r'^I(\d\d)(\d\d) (\d\d):(\d\d):(\d\d)\.\d+ .*\[AGGREGATE\] \[(\d+)s\] Subs: (\d+) \| Obj/s: (\d+) '
                 r'\| Mbps: ([\d.]+) .*Latency\(interval min/avg/max\): ([\d.]+)/([\d.]+)/([\d.]+) ms '
                 r'\| Resets: (\d+)/s, (\d+) total \| Failures: (\d+)/s, (\d+) total')


def ms(v):
    if v == 'n/a':
        return None
    m = re.match(r'([\d.]+)(us|ms|s)$', v)
    return float(m.group(1)) * UNIT[m.group(2)]


def calendar_seconds(year, stamp):
    """Seconds since the epoch of a glog stamp's month, day, hour, minute and second, UTC."""
    return calendar.timegm((year, *map(int, stamp)))
