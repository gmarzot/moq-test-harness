"""CPU time each container of a run used over the measurement window, from its cgroup v2 cpu.stat.

One host-side shell reads every container's cpu.stat at the window's start and again at its end: the
systemd driver's system.slice/docker-<id>.scope, else the cgroupfs driver's docker/<id>, else
`docker exec <container> cat /sys/fs/cgroup/cpu.stat` (which runs on the container's own cores).
Cores used = CPU seconds / window seconds, the window timed on the host's clock.
"""
import shlex

FIELDS = ('usage_usec', 'user_usec', 'system_usec')
CGROUP_PATHS = ('/sys/fs/cgroup/system.slice/docker-{id}.scope/cpu.stat', '/sys/fs/cgroup/docker/{id}/cpu.stat')
# Roles in report order; the run line prints the first three and the viewers.
ROLES = ('publisher', 'relay', 'subscriber', 'viewers', 'source', 'probes', 'cross')
STAGE_ROLE = {'sender': 'publisher', 'relay': 'relay', 'receiver': 'subscriber', 'subscriber': 'subscriber',
              'source': 'source'}


def ids_cmd(names):
    """Shell that prints "<name> <id>" for each running container."""
    return "docker inspect -f '{{.Name}} {{.Id}}' " + ' '.join(shlex.quote(n) for n in names) + ' 2>/dev/null'


def parse_ids(text):
    out = {}
    for ln in text.splitlines():
        parts = ln.split()
        if len(parts) == 2:
            out[parts[0].lstrip('/')] = parts[1]
    return out


def sample_cmd(ids):
    """Shell that prints "T <host ns>", then per container "C <name>", its cpu.stat lines and
    "M host" or "M exec" for where they came from."""
    paths = ' '.join(CGROUP_PATHS)
    lines = ['echo "T $(date +%s%N)"']
    for name, cid in ids.items():
        files = paths.format(id=cid)
        lines.append(f'echo "C {name}"; f=; for p in {files}; do [ -r "$p" ] && f=$p && break; done; '
                     f'if [ -n "$f" ]; then cat "$f"; echo "M host"; '
                     f'elif docker exec {shlex.quote(name)} cat /sys/fs/cgroup/cpu.stat 2>/dev/null; then echo "M exec"; fi')
    return '\n'.join(lines)


def parse_sample(text):
    """{'t_ns': host time, 'procs': {name: {usage_usec, user_usec, system_usec, method}}}; a container
    whose cpu.stat could not be read is left out."""
    t_ns, procs, cur = None, {}, None
    for ln in text.splitlines():
        parts = ln.split()
        if len(parts) != 2:
            continue
        key, value = parts
        if key == 'T':
            t_ns = int(value)
        elif key == 'C':
            cur = procs.setdefault(value, {})
        elif cur is not None and key == 'M':
            cur['method'] = value
        elif cur is not None and key in FIELDS:
            cur[key] = int(value)
    return dict(t_ns=t_ns, procs={n: p for n, p in procs.items() if 'method' in p and 'usage_usec' in p})


def window(start, end, roles):
    """meta.json's cpu record from two samples and {container: (short name, role)}.

    A container first seen at the end started inside the window: its whole usage counts and it is
    marked late. One read at the start but not at the end is marked missing and left out of the totals."""
    span = (end['t_ns'] - start['t_ns']) / 1e9
    if span <= 0:
        return unavailable('the window has no length')
    procs, totals = {}, {}
    for container, (short, role) in roles.items():
        a, b = start['procs'].get(container), end['procs'].get(container)
        if b is None:
            if a is not None:
                procs[short] = dict(role=role, missing=True)
            continue
        a = a or {}
        rec = dict(role=role, method=b['method'])
        for f in FIELDS:
            if f in b:
                rec[f.replace('_usec', '_s')] = round((b[f] - a.get(f, 0)) / 1e6, 3)
        rec['cores'] = round(rec['usage_s'] / span, 3)
        if not a:
            rec['late'] = True
        procs[short] = rec
        t = totals.setdefault(role, dict(usage_s=0.0, n=0))
        t['usage_s'] += rec['usage_s']
        t['n'] += 1
    if not any('usage_s' in r for r in procs.values()):
        return unavailable('no container cpu.stat was readable (cgroup v2 needed)')
    out_roles = {r: dict(usage_s=round(totals[r]['usage_s'], 3), cores=round(totals[r]['usage_s'] / span, 3),
                         n=totals[r]['n']) for r in ROLES if r in totals}
    return dict(available=True, window_s=round(span, 3), methods=sorted({r['method'] for r in procs.values() if 'method' in r}),
                procs=procs, roles=out_roles)


def unavailable(reason):
    return dict(available=False, reason=reason)


def compact(rec):
    """summary.json's cpu: cores per role, the viewers' count and busiest viewer; None without a record."""
    if not rec:
        return None
    if not rec.get('available'):
        return dict(available=False, reason=rec.get('reason'))
    out = dict(window_s=rec['window_s'], cores={r: v['cores'] for r, v in rec['roles'].items()})
    viewers = [p['cores'] for p in rec['procs'].values() if p.get('role') == 'viewers' and 'cores' in p]
    if viewers:
        out['viewers'] = dict(n=len(viewers), max=max(viewers))
    return out


def text(c):
    """The run line's CPU part: ", cpu pub/relay/sub X/Y/Z cores[, N viewers T (max M)]"; '' without one."""
    if not c or 'cores' not in c:
        return ''
    cores = c['cores']
    out = ', cpu pub/relay/sub ' + '/'.join(str(cores.get(r, '-')) for r in ('publisher', 'relay', 'subscriber'))
    if c.get('viewers'):
        out += f", {c['viewers']['n']} viewers {cores.get('viewers')} (max {c['viewers']['max']})"
    return out + ' cores'
