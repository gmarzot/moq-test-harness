"""Scripts and systemd units of a monitor, and putting them on its hosts over ssh."""
import hashlib
import io
import json
from pathlib import Path
import shlex
import subprocess
import tarfile
import time

from contrib.lanes import REPAIR_HISTORY_S, srt_buffers

ROOT = Path(__file__).resolve().parents[2]
RX_HELPERS = ('remote/monitor/stamp.py', 'remote/monitor/rollup.py', 'remote/monitor/clock.py',
              'remote/monitor/frames.py', 'remote/contrib/tslib.py', 'remote/contrib/tstap.py')
TX_HELPERS = ('remote/monitor/udpfan.py', 'remote/monitor/clock.py', 'remote/monitor/frames.py',
              'remote/contrib/tslib.py')
TAP_PORT0 = 6000      # receiver: lane i uses 127.0.0.1 ports TAP_PORT0 + 10 i ...
GAP_MS = 200          # an output gap this long is errored
WATCHDOG_S = 30      # a relay listener this long without media in time resubscribes
RETRY_S = 10         # a relay listener that ends sooner than WATCHDOG_S (no track yet) retries after this
# Receivers run ahead of everything else. Taps read kernel receive timestamps into 8 MB socket buffers, so
# a late read costs nothing until a buffer overflows.
LANE_NICE, TAP_NICE, BACKGROUND_NICE = -10, 10, 10
# cgroup CPU weights (systemd default 100): a lane with a subscriber and a tap gets two shares; rollup and
# web yield to every lane.
TAP_WEIGHT, BACKGROUND_WEIGHT = 200, 10


def path(home, p):
    return p if p.startswith('/') else f'{home}/{p}'


def unit_name(mon, role, name):
    return f'moqmon-{mon.name}-{role}-{name}.service'


def again(cmd):
    """Run cmd again a second after each exit, writing an exit row for stamp.py."""
    return (f'while :; do {cmd}; echo "{{\\"type\\": \\"exit\\", \\"rc\\": $?}}"; sleep 1; done')


def tap_ports(i, lane):
    base = TAP_PORT0 + 10 * i
    return base, {d: base + 1 + k for k, d in enumerate(lane.buffers)}


def namespace(mon, lane):
    """The track namespace a moqt lane or a [[publisher]] sends on."""
    return f'moqmon/{mon.name}/{lane.name}'


def relay_namespace(mon, lane):
    if not lane.publisher:
        return lane.namespace
    return namespace(mon, next(p for p in mon.publishers if p.name == lane.publisher))


def fan_outputs(mon):
    """[(name, kind, item)] the sender's fan-out feeds, in port order after source_port: the p2p lanes, the
    publishers, then the source clock."""
    out = [(x.name, x.kind, x) for x in mon.p2p()] + [(p.name, 'publisher', p) for p in mon.publishers]
    return out + ([('clock', 'clock', None)] if mon.clock() else [])


def checks_frames(mon, lane):
    """True when the lane carries the monitor's source and the clock's link lists its frames."""
    return mon.clock() and (lane.kind != 'relay' or bool(lane.publisher))


def sub_options(lane):
    """sub_media's repair, playout and logging options for a moqt or relay lane."""
    out = ''.join(f' --{flag} {v}' for flag, v in (('repair', lane.repair_ms), ('playout-deadline', lane.deadline_ms),
                                                    ('delivery-timeout', lane.delivery_timeout_ms)) if v)
    if lane.arrival_log:
        out += ' --arrival-log arrival/$(date -u +%Y%m%dT%H%M%SZ).jsonl'
    return out + f' --log-level {lane.log_level}'


def rx_lane_script(mon, i, lane, home):
    rx = mon.receiver
    d, py = path(home, rx.dir), path(home, rx.python)
    tap = (f'{py} {d}/bin/frames.py --source {d}/clock/frames --log frames' if checks_frames(mon, lane)
           else f'{py} {d}/bin/tstap.py')
    tap = f'nice -n {TAP_NICE - LANE_NICE} {tap}'
    opts = f'--clock real --daily --gap-ms {GAP_MS} --out tap/$run'
    run = 'run=$(date -u +%Y%m%dT%H%M%SZ); mkdir -p tap/$run\n'
    head = f'#!/bin/bash\nset -u\ncd {d}/lanes/{lane.name}\n'
    if lane.arrival_log:
        head += 'mkdir -p arrival\n'
    if lane.kind == 'relay':
        urls = ' '.join(lane.url) if isinstance(lane.url, list) else lane.url
        ha = f' --ha {lane.ha}' if lane.ha else ''
        p0, _ = tap_ports(i, lane)
        ts = f' --ts-out udp://127.0.0.1:{p0}' if checks_frames(mon, lane) else ''
        sub = (f'{py} -m aiomoqt.tools.sub_media {urls} -N {shlex.quote(relay_namespace(mon, lane))} '
               f'--draft {lane.draft}{ha}{ts} --analyze -i 1 --report - -t 0{sub_options(lane)}')
        loop = (f'while :; do s=$SECONDS; {py} {d}/bin/stamp.py data --watchdog {WATCHDOG_S} -- {sub}; '
                f'[ $((SECONDS - s)) -ge {WATCHDOG_S} ] && sleep 1 || sleep {RETRY_S}; done')
        if not ts:
            return head + loop + '\n'
        return head + run + (f'{tap} --udp out=127.0.0.1:{p0} {opts} &\n'
                             f'( {loop} ) &\nwait -n\nexit 1\n')
    if lane.kind == 'moqt':
        p0, _ = tap_ports(i, lane)
        sub = (f'{py} -m aiomoqt.tools.sub_media -Q -p {lane.port} --cert tls/cert.pem --key tls/key.pem '
               f'-N {namespace(mon, lane)} --draft {lane.draft} --ts-out udp://127.0.0.1:{p0} '
               f'--analyze -i 1 --report - -t 0{sub_options(lane)}')
        return head + (
            '[ -s tls/cert.pem ] || { mkdir -p tls && openssl req -x509 -newkey rsa:2048 -nodes -days 3650 '
            '-subj /CN=moqmon -keyout tls/key.pem -out tls/cert.pem 2>/dev/null; }\n' + run +
            f'{tap} --udp out=127.0.0.1:{p0} {opts} &\n'
            f'( {again(sub)} | {py} {d}/bin/stamp.py data ) &\n'
            'wait -n\nexit 1\n')
    p0, _ = tap_ports(i, lane)
    fc, buf = srt_buffers(lane.latency_ms, lane.rtt_ms, mon.sender.mux_bps)
    srt = path(home, rx.srt)
    pps = int(mon.sender.mux_bps / 8 / 1316)
    listen = (f'{srt} -chunk:1316 -s:{pps} -pf:json -statsout:tap/$run/srt-rcv.json '
              f'"srt://:{lane.port}?mode=listener&latency={lane.latency_ms}&lossmaxttl=32&fc={fc}&rcvbuf={buf}" '
              f'"udp://127.0.0.1:{p0}"')
    return head + run + (
        f'{tap} --udp out=127.0.0.1:{p0} {opts} &\n'
        f'( while :; do {listen}; sleep 1; done ) &\n'
        'wait -n\nexit 1\n')


def tx_scripts(mon, home):
    """{unit suffix: script} on the sender: the source, the fan-out to each lane, and the senders."""
    tx, rx = mon.sender, mon.receiver
    d, py = path(home, tx.dir), path(home, tx.python)
    head = f'#!/bin/bash\nset -u\ncd {d}\n'
    feeds = fan_outputs(mon)
    out = {'source': head + tx.source.replace('{port}', str(tx.source_port)) + '\n',
           'fan': head + f'exec {py} {d}/bin/udpfan.py 127.0.0.1:{tx.source_port} ' +
                  ' '.join(f'127.0.0.1:{tx.source_port + 1 + k}' for k in range(len(feeds))) + '\n'}
    history = f'--fetch-history {REPAIR_HISTORY_S * tx.mux_bps // 8}'
    if tx.busy:
        out['busy'] = head + (f'exec {py} {d}/bin/clock.py busy --cmd {shlex.quote(tx.busy)} '
                              f'--to {rx.address}:{rx.clock_port}\n')
    for k, (name, kind, lane) in enumerate(feeds):
        src = tx.source_port + 1 + k
        sub = f' --msfts-subgroup-ms {lane.subgroup_ms}' if kind in ('publisher', 'moqt') and lane.subgroup_ms else ''
        if kind == 'clock':
            cmd = (f'exec {py} {d}/bin/clock.py send --udp 127.0.0.1:{src} '
                   f'--to {rx.address}:{rx.clock_port}')
        elif kind == 'publisher':
            cmd = (f'exec {py} -m aiomoqt.tools.pub_media {" ".join(lane.url)} --pub-both --draft {lane.draft} '
                   f'-N {namespace(mon, lane)} --ts udp://@127.0.0.1:{src} --msfts --msfts-packets '
                   f'{lane.msfts_packets}{sub} --timestamp-mapping {history} --cc-algo {lane.cc} --keepalive 10 '
                   f'--reconnect -t 0 --log-level {lane.log_level}')
        elif kind == 'moqt':
            hist = f' {history}' if lane.repair_ms else ''
            cmd = (f'exec {py} -m aiomoqt.tools.pub_media moqt://{rx.address}:{lane.port} -k --pub-ns '
                   f'--draft {lane.draft} -N {namespace(mon, lane)} --ts udp://@127.0.0.1:{src} --msfts '
                   f'--msfts-packets {lane.msfts_packets}{sub} --timestamp-mapping{hist} --cc-algo {lane.cc} '
                   f'--keepalive 10 --reconnect -t 0 --log-level {lane.log_level}')
        else:
            fc, buf = srt_buffers(lane.latency_ms, lane.rtt_ms, tx.mux_bps)
            pps = int(tx.mux_bps / 8 / 1316)
            cmd = (f'while :; do {path(home, tx.srt)} -chunk:1316 -s:{pps * 10} "udp://127.0.0.1:{src}" '
                   f'"srt://{rx.address}:{lane.port}?mode=caller&latency={lane.latency_ms}&maxbw=0'
                   f'&inputbw={tx.mux_bps // 8}&oheadbw=50&lossmaxttl=32&fc={fc}&sndbuf={buf}&rcvbuf={buf}"; '
                   'sleep 1; done')
        out[name] = head + cmd + '\n'
    return out


def unit(desc, user, workdir, script, cpus='', deps='', stop='', nice=0, weight=0):
    """A unit file; its moqmon-hash line covers the unit and what it runs, so install() restarts only
    changed units. `stop` runs before the main process is signalled, and again after it exits."""
    aff = f'CPUAffinity={cpus.replace(",", " ")}\n' if cpus else ''
    if stop:
        aff += (f'ExecStop=-/bin/bash -c {shlex.quote(stop)}\nExecStopPost=-/bin/bash -c {shlex.quote(stop)}\n'
                'SuccessExitStatus=137 143\n')
    if nice:
        aff += f'Nice={nice}\n'
    if weight:
        aff += f'CPUWeight={weight}\n'
    body = (f'[Unit]\nDescription={desc}\nAfter=network-online.target\nWants=network-online.target\n\n'
            f'[Service]\nUser={user}\nWorkingDirectory={workdir}\nExecStart=/bin/bash {script}\n'
            f'Restart=always\nRestartSec=5\nLimitNOFILE=65536\n{aff}\n[Install]\nWantedBy=multi-user.target\n')
    h = hashlib.sha256((body + script + deps).encode()).hexdigest()[:16]
    return f'# moqmon-hash {h}\n' + body


def run_info(mon, builds=None):
    """What the dashboard's run line shows: the source, the path and the builds on each host."""
    rtt = next((x.rtt_ms for x in mon.lanes if x.rtt_ms), 0)
    path = mon.path or (f'sender → receiver, {rtt} ms RTT' if rtt and mon.sender else '')
    source = f'MPEG-TS, {mon.sender.mux_bps / 1e6:g} Mb/s mux' if mon.p2p() else ''
    return dict(source=source, path=path, builds=builds or {})


def monitor_json(mon, builds=None):
    """The rollup's spec: a lane is scored at its budget_ms, else at every budget; `tap` names the receiver
    tap of a moqt or srt lane, or of a relay lane fed by the monitor's publisher. Paused lanes are listed apart
    and `order` keeps the spec's order of all lanes."""
    def lane(x):
        d = dict(name=x.name, kind=x.kind, buffers=[x.budget_ms] if x.budget_ms else list(mon.budgets))
        if x.kind != 'relay' or checks_frames(mon, x):
            d['tap'] = 'out'
        d.update({k: v for k, v in (('label', x.label), ('detail', x.detail), ('baseline', x.baseline)) if v})
        return d
    return json.dumps(dict(name=mon.name, gap_ms=GAP_MS, budgets=list(mon.budgets), clock=mon.clock(),
                           run=run_info(mon, builds), lanes=[lane(x) for x in mon.lanes],
                           paused=[lane(x) for x in mon.paused], order=mon.order), indent=1)


BUILDS_PY = ("import importlib.metadata as m\n"
             "for n in ('aiomoqt', 'aiopquic'):\n"
             "    try:\n        print(n, m.version(n))\n"
             "    except m.PackageNotFoundError:\n        pass\n")


def builds(host, home, h):
    """{package: version} of the Python packages and srt-live-transmit that host h runs."""
    cmd = f'{path(home, h.python)} -c {shlex.quote(BUILDS_PY)} 2>/dev/null'
    if h.srt:
        cmd += (f'; echo srt $({path(home, h.srt)} -version 2>&1 | '
                "grep -o '[0-9][0-9]*\\.[0-9][0-9]*\\.[0-9][0-9]*' | head -1)")
    out = ssh(host, cmd + '; true', check=False)
    return {k: v.strip() for k, _, v in (line.partition(' ') for line in out.splitlines()) if v.strip()}


def receiver_files(mon, home, user, builds=None):
    """({relative path: text}, {unit: text}) for the receiver; builds = {host role: {package: version}}."""
    rx = mon.receiver
    d, py = path(home, rx.dir), path(home, rx.python)
    files = {f'bin/{Path(h).name}': (ROOT / h).read_text() for h in RX_HELPERS}
    files['www/index.html'] = (ROOT / 'remote/monitor/www/index.html').read_text()
    files['monitor.json'] = monitor_json(mon, builds)
    uses = {'relay': ('stamp.py',), 'moqt': ('stamp.py', 'tstap.py', 'tslib.py'),
            'srt': ('tstap.py', 'tslib.py')}
    check = ('frames.py', 'clock.py', 'tstap.py', 'tslib.py')
    units = {}
    for i, lane in enumerate(mon.lanes):
        script = files[f'run/rx-{lane.name}.sh'] = rx_lane_script(mon, i, lane, home)
        files[f'lanes/{lane.name}/.keep'] = ''
        helpers = sorted({*uses[lane.kind], *(check if checks_frames(mon, lane) else ())})
        deps = script + ''.join(files[f'bin/{h}'] for h in helpers)
        weights = {'moqt': TAP_WEIGHT, 'relay': TAP_WEIGHT if checks_frames(mon, lane) else 0}
        units[unit_name(mon, 'rx', lane.name)] = unit(f'moqbench monitor {mon.name}: {lane.name}', user,
                                                      f'{d}/lanes/{lane.name}', f'{d}/run/rx-{lane.name}.sh',
                                                      deps=deps, nice=LANE_NICE,
                                                      weight=weights.get(lane.kind, 0))
    if mon.clock():
        files['run/rx-clock.sh'] = f'#!/bin/bash\nexec {py} {d}/bin/clock.py serve --port {rx.clock_port} --out {d}/clock\n'
        units[unit_name(mon, 'rx', 'clock')] = unit(f'moqbench monitor {mon.name}: source clock', user, d,
                                                    f'{d}/run/rx-clock.sh',
                                                    deps=files['run/rx-clock.sh'] + files['bin/clock.py'] +
                                                    files['bin/frames.py'],
                                                    nice=LANE_NICE)
    files['run/rollup.sh'] = f'#!/bin/bash\nexec {py} {d}/bin/rollup.py {d} --loop 30 --live 5\n'
    files['run/web.sh'] = (f'#!/bin/bash\nexec {py} -m http.server {rx.web_port} --bind 127.0.0.1 '
                           f'--directory {d}/www\n')
    units[unit_name(mon, 'rx', 'rollup')] = unit(f'moqbench monitor {mon.name}: rollup', user, d,
                                                 f'{d}/run/rollup.sh',
                                                 deps=files['run/rollup.sh'] + files['bin/rollup.py'] + files['monitor.json'],
                                                 nice=BACKGROUND_NICE, weight=BACKGROUND_WEIGHT)
    units[unit_name(mon, 'rx', 'web')] = unit(f'moqbench monitor {mon.name}: dashboard', user, d,
                                              f'{d}/run/web.sh', deps=files['run/web.sh'], nice=BACKGROUND_NICE,
                                              weight=BACKGROUND_WEIGHT)
    return files, units


def sender_files(mon, home, user):
    tx = mon.sender
    d = path(home, tx.dir)
    files = {f'bin/{Path(h).name}': (ROOT / h).read_text() for h in TX_HELPERS}
    units = {}
    for name, text in tx_scripts(mon, home).items():
        files[f'run/tx-{name}.sh'] = text
        clock = files['bin/clock.py'] + files['bin/frames.py'] + files['bin/tslib.py']
        deps = text + {'fan': files['bin/udpfan.py'], 'clock': clock, 'busy': clock}.get(name, '')
        units[unit_name(mon, 'tx', name)] = unit(f'moqbench monitor {mon.name}: send {name}', user, d,
                                                 f'{d}/run/tx-{name}.sh', tx.cpus, deps=deps,
                                                 stop=tx.source_stop if name == 'source' else '')
    return files, units


def tar_of(files):
    buf, now = io.BytesIO(), int(time.time())
    with tarfile.open(fileobj=buf, mode='w') as t:
        for name, text in sorted(files.items()):
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name.endswith(('.sh', '.py')) else 0o644
            info.mtime = now   # the dashboard's server answers 304 to a browser whose copy is no older
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def ssh(host, cmd, data=None, check=True):
    r = subprocess.run(['ssh', '-o', 'BatchMode=yes', host, cmd], input=data,
                       capture_output=True)
    if check and r.returncode:
        raise RuntimeError(f'{host}: {cmd[:80]}: {r.stderr.decode().strip()}')
    return r.stdout.decode()


def remote_home(host):
    home, user = ssh(host, 'echo $HOME; id -un').split()
    return home, user


def install(host, d, files, units, prefix, dry=False):
    """Copy files under d, install, enable and (re)start units, and remove units under prefix that are no
    longer in the set."""
    if dry:
        for name in sorted(files):
            print(f'{host}:{d}/{name}')
        for name, text in units.items():
            print(f'--- /etc/systemd/system/{name}\n{text}')
        return
    ssh(host, f'mkdir -p {d} && tar -C {d} -xf -', tar_of(files))
    names = ' '.join(units)
    old = ssh(host, f'cd /etc/systemd/system && head -qn1 {names} 2>/dev/null; true', check=False).split('\n')
    active = ssh(host, f'systemctl is-active {names}; true', check=False).split()
    changed = [n for n, t, st in zip(units, units.values(), active)
               if st != 'active' or t.split('\n', 1)[0] not in old]
    for name in changed:
        ssh(host, f'sudo -n tee /etc/systemd/system/{name} >/dev/null', units[name].encode())
    ssh(host, f'sudo -n systemctl daemon-reload && sudo -n systemctl enable -q {names}')
    if changed:
        ssh(host, 'sudo -n systemctl restart ' + ' '.join(changed))
    print(f'{host}: restarted {", ".join(changed) or "nothing"}')
    stale = [n for n in ssh(host, f'cd /etc/systemd/system && ls {prefix}*.service 2>/dev/null; true',
                            check=False).split() if n not in units]
    if stale:
        ssh(host, f'sudo -n systemctl disable -q --now {" ".join(stale)}; cd /etc/systemd/system && '
                  f'sudo -n rm -f {" ".join(stale)} && sudo -n systemctl daemon-reload')
        print(f'{host}: removed {", ".join(stale)}')


def open_ports(host, ports):
    """Allow the lanes' UDP ports through ufw where ufw is active."""
    if ports and 'Status: active' in ssh(host, 'sudo -n ufw status 2>/dev/null || true', check=False):
        for p in ports:
            ssh(host, f'sudo -n ufw allow {p}/udp >/dev/null')
        print(f'{host}: ufw allows udp {", ".join(map(str, ports))}')
