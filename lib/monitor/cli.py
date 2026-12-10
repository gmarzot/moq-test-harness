"""moqbench monitor: long-running delivery measurements, scored per second, with a dashboard.

  moqbench monitor deploy <spec> [--receiver | --sender] [--dry-run]   install and (re)start everything
  moqbench monitor status <spec>                                       units and the newest scores
  moqbench monitor stop <spec> [--sender] | start <spec>               stop (and mark paused) or start units
  moqbench monitor remove <spec>                                       stop and delete the units; data stays
  moqbench monitor event <spec> START END LANES LABEL [--planned]      record a source event, or a planned
                                                                       restart (END - = open)
  moqbench monitor tunnel <spec>                                       the ssh command for the dashboard

<spec> is a path or a name under monitors/ (monitors/<name>.local.toml). MONITOR.md has the details.
"""
import argparse
import json
from pathlib import Path
import sys
import time

from monitor import deploy, spec

ROOT = Path(__file__).resolve().parents[2]


def find(name):
    p = Path(name)
    if p.exists():
        return p
    for cand in (ROOT / 'monitors' / f'{name}.local.toml', ROOT / 'monitors' / f'{name}.toml'):
        if cand.exists():
            return cand
    sys.exit(f'monitor spec {name}: not found (a path, or monitors/{name}.local.toml)')


def hosts(mon, builds=False):
    """[(role, host, dir, files, units)] with remote paths resolved; with builds, monitor.json records the
    package versions found on each host."""
    out = []
    rx_home, rx_user = deploy.remote_home(mon.receiver.ssh)
    tx_home, tx_user = deploy.remote_home(mon.sender.ssh) if mon.needs_sender() else (None, None)
    found = None
    if builds:
        found = {'receiver': deploy.builds(mon.receiver.ssh, rx_home, mon.receiver)}
        if tx_home:
            found['sender'] = deploy.builds(mon.sender.ssh, tx_home, mon.sender)
    files, units = deploy.receiver_files(mon, rx_home, rx_user, found)
    out.append(('receiver', mon.receiver.ssh, deploy.path(rx_home, mon.receiver.dir), files, units))
    if tx_home:
        files, units = deploy.sender_files(mon, tx_home, tx_user)
        out.append(('sender', mon.sender.ssh, deploy.path(tx_home, mon.sender.dir), files, units))
    return out


def systemctl(mon, verb, roles=('receiver', 'sender')):
    for role, host, d, files, units in hosts(mon):
        if role in roles:
            print(deploy.ssh(host, f'sudo -n systemctl {verb} ' + ' '.join(units) + ' 2>&1; true', check=False), end='')
            print(f'{host}: {verb} {len(units)} units')


def events_path(mon):
    home, _ = deploy.remote_home(mon.receiver.ssh)
    return f'{deploy.path(home, mon.receiver.dir)}/events.tsv'


def add_event(mon, start, end, lanes, label, planned=False):
    line = '\t'.join((str(start), str(end), lanes, label, *(['planned'] if planned else [])))
    deploy.ssh(mon.receiver.ssh, f'cat >> {events_path(mon)}', (line + '\n').encode())
    print(line)


def main(argv):
    p = argparse.ArgumentParser(prog='moqbench monitor', description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='verb', required=True)
    d = sub.add_parser('deploy')
    d.add_argument('spec')
    g = d.add_mutually_exclusive_group()
    g.add_argument('--receiver', action='store_true')
    g.add_argument('--sender', action='store_true')
    d.add_argument('--dry-run', action='store_true')
    for verb in ('status', 'start', 'remove', 'tunnel'):
        sub.add_parser(verb).add_argument('spec')
    st = sub.add_parser('stop')
    st.add_argument('spec')
    st.add_argument('--sender', action='store_true', help='stop the sender only (the point-to-point lanes)')
    e = sub.add_parser('event')
    e.add_argument('spec')
    e.add_argument('start')
    e.add_argument('end')
    e.add_argument('lanes', help='* or a comma list')
    e.add_argument('label')
    e.add_argument('--planned', action='store_true',
                   help='a restart of what is measured: stays in availability, left out of the second figure')
    a = p.parse_args(argv)
    try:
        mon = spec.load(find(a.spec))
    except spec.SpecError as err:
        sys.exit(str(err))
    if a.verb == 'tunnel':
        print(f'ssh -N -L {mon.receiver.web_port}:127.0.0.1:{mon.receiver.web_port} {mon.receiver.ssh}\n'
              f'then open http://127.0.0.1:{mon.receiver.web_port}/')
        return 0
    if a.verb == 'deploy':
        for role, host, rdir, files, units in hosts(mon, builds=True):
            if (a.receiver and role != 'receiver') or (a.sender and role != 'sender'):
                continue
            if role == 'receiver' and not a.dry_run:
                deploy.open_ports(host, [x.port for x in mon.p2p()] + ([mon.receiver.clock_port] if mon.clock() else []))
            deploy.install(host, rdir, files, units, f'moqmon-{mon.name}-{"rx" if role == "receiver" else "tx"}-',
                           dry=a.dry_run)
            print(f'{host}: {len(units)} units running' if not a.dry_run else '')
        return 0
    if a.verb == 'stop':
        lanes = mon.p2p() if a.sender else mon.lanes
        add_event(mon, int(time.time()), '-', ','.join(x.name for x in lanes), 'paused')
        systemctl(mon, 'stop', ('sender',) if a.sender else ('receiver', 'sender'))
        return 0
    if a.verb == 'start':
        systemctl(mon, 'start', ('sender', 'receiver'))
        path = events_path(mon)
        lines = deploy.ssh(mon.receiver.ssh, f'cat {path} 2>/dev/null; true', check=False).splitlines()
        now = str(int(time.time()))
        closed = ['\t'.join(p[:1] + [now] + p[2:]) if len(p) == 4 and p[1] == '-' and p[3] == 'paused'
                  else '\t'.join(p) for p in (x.split('\t') for x in lines)]
        if closed != lines:
            deploy.ssh(mon.receiver.ssh, f'cat > {path}', ('\n'.join(closed) + '\n').encode())
        return 0
    if a.verb == 'remove':
        for role, host, rdir, files, units in hosts(mon):
            names = ' '.join(units)
            deploy.ssh(host, f'sudo -n systemctl disable -q --now {names}; cd /etc/systemd/system && '
                             f'sudo -n rm -f {names} && sudo -n systemctl daemon-reload', check=False)
            print(f'{host}: removed {len(units)} units; {rdir} left in place')
        return 0
    if a.verb == 'event':
        add_event(mon, a.start, a.end, a.lanes, a.label, a.planned)
        return 0
    for role, host, rdir, files, units in hosts(mon):
        state = deploy.ssh(host, 'systemctl is-active ' + ' '.join(units) + '; true', check=False).split()
        for name, st in zip(units, state):
            print(f'{role:9} {st:9} {name}')
        if role == 'receiver':
            raw = deploy.ssh(host, f'cat {rdir}/www/data/status.json 2>/dev/null', check=False)
            if raw:
                for v in json.loads(raw)['views']:
                    w = v['windows'].get('24h') or {}
                    print(f"  {v['view']:24} 24h observed {w.get('observed', 0):6} s  errored {w.get('errored', 0):5}"
                          f"  nines {w.get('nines') if w.get('nines') is not None else '-'}"
                          f" (95 % bound {w.get('nines95') if w.get('nines95') is not None else '-'})")
    return 0
