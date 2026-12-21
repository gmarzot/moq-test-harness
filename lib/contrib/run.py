"""One contribution run (a cell): a lane and variant on a profile, from emulator build to collected files.

Order: emulator tree and counters; taps, analyser and probes; the lane's relay, receivers and senders;
the paced source; subscribers; extra viewers, side by side. The measurement window opens join_s after
the first source datagram, or later, once every viewer is up; profile events are timed from it, cross-traffic
flows included (iperf3 from src to a server in dst). With joins, one viewer joins and leaves through the window in
place of a measured receiver. At the end the source stops, the lane drains, everything stops, and logs, counters and
the summary land in the run folder.

With capture set, tcpdump records each endpoint's WAN-facing interface (headers: 96 bytes per packet;
full: whole packets, and the aiomoqt endpoints' TLS keys), every aiomoqt endpoint writes picoquic
qlog, and the bottleneck's qdiscs are sampled every 100 ms. Captures and qlogs are gzipped on
collection.

On a VM deployment every tap stamps CLOCK_REALTIME, and each run's meta records both nodes' chrony
tracking and the unimpaired RTT before and after the run.

With capture_ts set, the source tap and the lane's own output (raw, out; not the playout buffers) keep
their TS bytes and per-datagram receive times for `contrib regrade`.

A file source plays once from an anchor ANCHOR_LEAD_S ahead on the src host's CLOCK_MONOTONIC. On
docker the wan actions run in a waiter inside wan, timed on the same clock from the first source
datagram, which the source tap reports to it; other events are timed from the anchor. The run lasts
the file plus drain_s.
"""
import dataclasses
import gzip
import json
import math
from pathlib import Path
import re
import shlex
import shutil
import threading
import time

import config
from contrib import cpu, emu as emulator, lanes, profiles, report, sources, spec
from contrib.lanes import Proc

STAGES = ('relay', 'receiver', 'sender', 'source', 'subscriber')
SNAPLEN = {'headers': 96, 'full': 0}
ANCHOR_LEAD_S = 3.0
VIEWER_SETTLE_S = 3      # from the last viewer's start to the window: its connection and subscription
VIEWER_START_S = 60      # source kept back for viewers to start in
CLOCK_CMD = "python3 -c 'import time; print(time.monotonic(), time.time())'"


def source_seconds(scenario, profile, test, tier=None):
    """(measured seconds, synthetic fixture length or None). A file source is measured from join_s to its
    end; seconds and run_s do not apply to it."""
    if isinstance(tier, sources.FileSource):
        seconds = tier.duration_s - scenario['join_s']
        if seconds <= 0:
            raise config.ConfigError(f'file source {tier.name}: {tier.duration_s:.3f} s is not longer than join_s')
        return seconds, None
    if scenario['join_s'] < 1:
        raise config.ConfigError(f'scenario {scenario.get("name")}: join_s = 0 needs a file source')
    seconds = max(test.seconds or scenario['seconds'], profile.run_s)
    return seconds, int(scenario['join_s'] + seconds + scenario['drain_s'] + 10)


def resolve_file_source(prov, src):
    """The FileSource with its size, mux_bps (measured from the PCRs when the suite leaves it out) and
    duration, after checking the file is in the sources folder with its sha256. Never encodes."""
    folder = f'{prov.work}/sources'
    path = shlex.quote(f'{folder}/{src.filename}')
    if prov.sh(f'test -s {path}', check=False).returncode:
        raise RuntimeError(f'file source {src.name}: {folder}/{src.filename} is missing; copy the recording '
                           'there (a file source is never encoded)')
    r = prov.sh(f'sha256sum {path}', check=False)
    digest = r.stdout.split()[0] if r.returncode == 0 and r.stdout.split() else ''
    if digest != src.sha256:
        raise RuntimeError(f'file source {src.name}: {folder}/{src.filename} has sha256 {digest or "?"}, '
                           f'not {src.sha256}')
    size = int(prov.sh(f'stat -c %s {path}').stdout.strip())
    mux, origin = src.mux_bps, 'config'
    if not mux:
        r = prov.sh(sources.scan_cmd(prov.image('tools'), folder, src.filename), check=False, timeout=900)
        try:
            mux = sources.mux_from_scan(sources.scan_text(r.stdout))
        except (ValueError, IndexError) as exc:
            raise RuntimeError(f'file source {src.name}: cannot measure mux_bps from its PCRs ({exc}); '
                               f'set mux_bps: {(r.stdout + r.stderr)[-300:]}') from None
        origin = 'pcr'
    return dataclasses.replace(src, mux_bps=mux, mux_from=origin, size=size, duration_s=size * 8 / mux)


def cell_source(prov, test, lane, cache):
    """(source tier or resolved FileSource, why the cell cannot run or None); file sources resolve once
    per run through cache."""
    src = test.file_source()
    if src is None:
        return (sources.TIERS['h264-20m'] if lane.codec == 'h264' else sources.TIERS[test.source]), None
    if src.name not in cache:
        cache[src.name] = resolve_file_source(prov, src)
    src = cache[src.name]
    if lane.codec == 'h264' and src.codec != 'h264':
        return src, f'{lane.name} needs an H.264 source; file source {src.name} is {src.codec}'
    return src, None


def anchor_pending(prov, profile, tier):
    """Why a profile's anchored events cannot run with this source and provider, or None."""
    if not profile.drop_points():
        return None
    if not isinstance(tier, sources.FileSource):
        return 'drop events need a file source'
    if not getattr(prov.emulator(tier.mux_bps), 'anchored', False):
        return 'drop events need the docker provider'
    return None


def ensure_source(prov, tier, length_s):
    """The fixture for a tier and length under the provider's work folder; encoded once."""
    folder = f'{prov.work}/sources'
    name = tier.file(length_s)
    prov.sh(f'mkdir -p {shlex.quote(folder)}')
    if prov.sh(f'test -s {shlex.quote(folder)}/{name}', check=False).returncode == 0:
        return folder, name
    args = ' '.join(shlex.quote(a) for a in tier.ffmpeg_args(length_s))
    prov.sh(f'docker run --rm --network none --user {prov.user or prov.ids()} -v {shlex.quote(folder)}:/sources '
            f'{shlex.quote(prov.image("ffmpeg"))} {args} -y /sources/{name}.part && '
            f'mv {shlex.quote(folder)}/{name}.part {shlex.quote(folder)}/{name}', timeout=3600)
    return folder, name


def viewer_node(prov):
    """The deployment node that hosts extra viewers, or '' to run them on their namespace's cpus."""
    dep = getattr(prov, 'dep', None)
    return spec.VIEWER_NODE if spec.VIEWER_NODE in getattr(dep, 'nodes', {}) else ''


def probe_features(prov, lane, cache):
    out = {}
    for feature, (image, cmd, text) in lane.needs.items():
        key = (image, cmd)
        if key not in cache:
            cache[key] = prov.probe(image, cmd)
        out[feature] = text in cache[key]
    return out


class Cell:
    def __init__(self, prov, test, scenario, lane, profile, variant, repeat, label, out_root, features=None,
                 source=None):
        self.prov, self.test, self.scen = prov, test, scenario
        self.lane, self.profile, self.variant, self.repeat = lane, profile, variant, repeat
        self.label = label
        self.out = Path(out_root) / label
        self.tier = source or (sources.TIERS['h264-20m'] if lane.codec == 'h264' else sources.TIERS[test.source])
        self.file_source = isinstance(self.tier, sources.FileSource)
        self.waiter = False    # wan events run in a waiter in wan
        self.seconds, self.length = source_seconds(scenario, profile, test, self.tier)
        slot = profile.forward.slot_ms
        self.ctx = lanes.Ctx(paths=prov.paths, placement=test.placement, tier=self.tier, rtt_ms=profile.rtt_ms,
                             variant=variant, playout_ms=list(test.playout_ms),
                             slot_max_ms=slot[1] if slot else 0.0, ingest=test.ingest, features=features or {},
                             relay=test.relay, subscribers=test.subscribers, viewer=test.viewer,
                             viewer_node=viewer_node(prov),
                             joins=lanes.join_count(self.seconds) if test.joins else 0)
        if test.joins and not self.ctx.joins:
            raise config.ConfigError(f'joins needs a run of {lanes.JOIN_RUN_S} s or more')
        self.viewers = lane.viewers(self.ctx)
        if self.length and (self.viewers or {}).get('n'):
            self.length += VIEWER_START_S
        # Joins are timed from a capture, which has wall-clock stamps.
        self.wall = lane.wall_clock(self.ctx) or prov.paths.wall_clock or bool(self.ctx.joins)
        self.names = []
        self.roles = {}
        self.includes = {}
        self.viewer_names = []
        self.samples = []
        self.cross = {}

    def helpers(self):
        """Taps, analyser and probes for this lane."""
        bin_ = 'python3 /contrib/bin'
        form = self.lane.in_tap_hash(self.ctx)
        frames = f'--frames --hash --hash-form {form}' if form else '--frames'
        if self.wall:
            frames += ' --clock real'
        gap = self.scen['gap_ms']
        cap_in = ' --capture in' if self.test.capture_ts else ''
        if self.waiter:
            cap_in += f' --notify in={self.prov.paths.links[0]["wan_a_ip"]}:{emulator.START_PORT}'
        if self.ctx.joins and (self.viewers or {}).get('n'):
            cap_in += f' --udp viewer2=127.0.0.1:{lanes.FIRST_TS}'
        ports = f'{profiles.CROSS_PORT}-{profiles.CROSS_PORT + profiles.CROSS_MAX - 1}'
        procs = [Proc('tap-in', 'src', 'tools',
                      f'{bin_}/tstap.py --udp in={sources.GROUP_IN}:{sources.PORT_IN} {frames} --gap-ms {gap}{cap_in} --out /out'),
                 Proc('clock-src', 'src', 'tools', f'{bin_}/clockprobe.py --out /out/clock-src.csv'),
                 Proc('clock-dst', 'dst', 'tools', f'{bin_}/clockprobe.py --out /out/clock-dst.csv'),
                 Proc('ss-dst', 'dst', 'tools', f'{bin_}/sampler.py --cmd ss="ss -uamn" --interval 1 --out /out/ss-dst.jsonl'),
                 Proc('ss-src', 'src', 'tools', f'{bin_}/sampler.py --cmd ss="ss -uamn" --interval 1 --out /out/ss-src.jsonl')]
        taps = self.lane.taps(self.ctx)
        if taps:
            specs = ' '.join(f'--udp {name}={g}:{p}' for name, (g, p, _) in taps.items())
            specs += ''.join(f' --capture {name}' for name in self.ts_captures())
            procs.append(Proc('tap-out', 'dst', 'tools', f'{bin_}/tstap.py {specs} {frames} --gap-ms {gap} --out /out'))
        if self.ctx.joins:
            ln = self.prov.paths.links[0]
            # Every datagram the viewer sends; SRT's data too, whose first packet is where its stream starts.
            side = '' if self.lane.name == 'srt' else f'and src host {ln["dst_ip"]} '
            procs += [Proc('tap-burst', 'dst', 'tools', lanes.burst_cmd()),
                      Proc('pcap-joins', 'dst', 'tools', f'tcpdump -i {ln["dst_if"]} -p -n -s {SNAPLEN["headers"]} -U '
                           f'-w /out/joins.pcap udp {side}and not portrange {ports}', root=True)]
        elif taps:
            main = next(name for name in taps if name != 'raw')
            g, p, _ = taps[main]
            procs.append(Proc('analyser', 'dst', 'tools', f'tsp -I ip {g}:{p} -P continuity -P pcrverify -O drop'))
        if self.test.capture != 'none':
            snap = SNAPLEN[self.test.capture]
            for ln in self.prov.paths.links:
                for ns, dev in (('src', ln['src_if']), ('dst', ln['dst_if'])):
                    procs.append(Proc(f'pcap-{ns}{ln["k"]}', ns, 'tools',
                                      f'tcpdump -i {dev} -p -n -s {snap} -U -w /out/{ns}{ln["k"]}.pcap '
                                      f'not portrange {ports}', root=True))
            for ns, name, devs in self.prov.paths.qdisc_samplers():
                sides = ' '.join(f'--cmd {d}="tc -s -j qdisc show dev {dev}"' for d, dev in devs)
                procs.append(Proc(name, ns, 'tools', f'{bin_}/sampler.py {sides} --interval 0.1 --out /out/{name}.jsonl'))
        for k, _ in enumerate(self.profile.cross_events()):
            procs.append(Proc(f'cross-srv{k + 1}', 'dst', 'tools',
                              f'iperf3 -s -p {profiles.CROSS_PORT + k} -J --logfile /out/cross-srv{k + 1}.json'))
        if self.lane.relay and self.lane.relay_impl(self.ctx) == 'moqx':
            procs.append(Proc('relay-admin', self.lane.relay_ns(self.ctx), 'tools',
                              f'{bin_}/sampler.py --url metrics=http://127.0.0.1:{lanes.ADMIN_PORT}/metrics '
                              f'--interval 1 --out /out/relay-admin.jsonl'))
        return procs

    def start_viewers(self, viewer_procs, t_source, run_dir, bin_dir):
        """Start the extra viewers together; returns the window's join_s, put off until they are up. A file source's
        window cannot move: viewers later than join_s, or than the source allows, are marked late and fail the run."""
        for p in viewer_procs:
            n = self.prov.container(p, self.cid(p))
            self.viewer_names.append(n)
            self.names.append((n, p.name))
            self.roles[n] = (p.name, cpu.role_of(p))
        self.prov.start_many([(p, self.cid(p)) for p in viewer_procs], run_dir, bin_dir)
        up = time.monotonic() - t_source
        ready, join = math.ceil(up + VIEWER_SETTLE_S), self.scen['join_s']
        latest = join if self.file_source else self.length - self.seconds - self.scen['drain_s']
        self.viewers.update(up_s=round(up, 3), late=ready > latest)
        return join if self.file_source else max(join, ready)

    def ts_captures(self):
        """Output taps whose TS bytes are kept: the lane's own output, not the playout buffers."""
        if not self.test.capture_ts:
            return []
        return [name for name, (_, _, buf) in self.lane.taps(self.ctx).items() if buf is None]

    def cross_handlers(self, run_dir, bin_dir):
        """Timeline handlers that start a cross flow's iperf3 client in src and stop it."""
        def on(args):
            name = 'cross-' + re.sub(r'[^A-Za-z0-9]+', '-', args['name']).strip('-')
            cmd = (f"iperf3 -c {self.prov.paths.dst_ip()} -p {args['port']} -t {profiles.fmt(args['for_s'])} -i 1 -J "
                   f"--connect-timeout 3000 --logfile /out/{name}.json")
            if args['proto'] == 'udp':
                cmd += f" -u -l 1200 -b {int(args['load'] * profiles.l2_bps(self.tier.mux_bps))}"
            else:
                # 1500-byte packets on a jumbo path too: the bottleneck's bucket holds no larger frame.
                cmd += ' -M 1460' + (f" -P {args['streams']}" if args['streams'] > 1 else '') + (f" -C {args['cc']}" if args['cc'] else '')
            proc = Proc(name, 'src', 'tools', cmd)
            t0 = time.time()
            n = self.prov.start(proc, run_dir, bin_dir, self.cid(proc))
            self.names.append((n, name))
            self.roles[n] = (name, 'cross')
            self.cross[args['name']] = n
            return dict(action='cross_on', **args, command=cmd, t0=t0, t1=time.time())

        def off(args):
            n = self.cross.pop(args['name'], None)
            t0 = time.time()
            if n:
                self.prov.stop([n], signal='INT', grace_s=2)
            return dict(action='cross_off', **args, t0=t0, t1=time.time())
        return {'cross_on': on, 'cross_off': off}

    def capture_env(self, procs, run_dir):
        """qlog (and with full capture, TLS keys) for every aiomoqt endpoint; returns the qlog folders."""
        if self.test.capture == 'none':
            return []
        dirs = []
        for p in procs:
            if p.image != 'aiomoqt':
                continue
            dirs.append(f'qlog-{p.name}')
            self.prov.sh(f'mkdir -p -m 777 {shlex.quote(run_dir)}/{dirs[-1]}')
            # A text log raises picoquic's log level, so qlog keeps every packet rather than the first 100.
            p.env = dict(p.env, AIOPQUIC_QLOG_DIR=f'/out/{dirs[-1]}', AIOPQUIC_TEXTLOG_FILE='/dev/null')
            if self.test.capture == 'full':
                p.env['SSLKEYLOGFILE'] = f'/out/keys-{p.name}.log'
        return dirs

    def compress_captures(self):
        """gzip the run's pcaps, qlogs and joins' arrival logs in place."""
        for f in [*self.out.glob('*.pcap'), *self.out.glob('qlog-*/*'), *self.out.glob('join-*.jsonl')]:
            if f.is_file() and f.suffix != '.gz':
                with open(f, 'rb') as src, gzip.open(f'{f}.gz', 'wb', compresslevel=1) as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                f.unlink()

    def sample_emulator(self, emu, stop):
        while not stop.wait(1.0):
            try:
                self.samples.append(dict(t=time.time(), nft=emu.counters(), qdisc=emu.qdisc_stats()))
            except (RuntimeError, ValueError):
                pass

    def anchor(self):
        """(anchor on the src host's CLOCK_MONOTONIC, the same on CLOCK_REALTIME, the same on this
        process's monotonic clock to within one exec), ANCHOR_LEAD_S from now."""
        c0 = time.monotonic()
        rc, out = self.prov.exec('src', CLOCK_CMD)
        c1 = time.monotonic()
        try:
            mono, real = map(float, out.split()[-2:])
        except ValueError:
            raise RuntimeError(f'src: cannot read the clock: {out[-300:]}') from None
        return dict(mono=mono + ANCHOR_LEAD_S, real=real + ANCHOR_LEAD_S, local=c1 + ANCHOR_LEAD_S,
                    lead_s=ANCHOR_LEAD_S, exec_ms=round((c1 - c0) * 1e3, 3))

    def first_datagram(self, anchor):
        """The input tap's first datagram against the anchor, on the tap's clock."""
        f = self.out / 'in-summary.json'
        try:
            first = json.loads(f.read_text()).get('first_ns')
        except (OSError, ValueError):
            return None
        if not first:
            return None
        ref = anchor['real'] if self.wall else anchor['mono']
        return dict(ns=first, clock='realtime' if self.wall else 'monotonic',
                    offset_ms=round((first / 1e9 - ref) * 1e3, 3))

    def execute(self):
        prov = self.prov
        self.out.mkdir(parents=True, exist_ok=True)
        run_dir = prov.run_dir(self.label, self.out)
        bin_dir = prov.bin_dir()
        live = self.scen['source_mode'] == 'live' and not self.file_source
        if live:
            folder, name = None, 'live'
            prov.sh(f'mkfifo {shlex.quote(run_dir)}/source.fifo')
        elif self.file_source:
            folder, name = f'{prov.work}/sources', self.tier.filename
        else:
            folder, name = ensure_source(prov, self.tier, self.length)
        for fname, text in self.lane.files(self.ctx).items():
            prov.write(run_dir, fname, text)
        emu = prov.emulator(self.tier.mux_bps)
        self.waiter = self.file_source and emu.anchored
        meta = dict(label=self.label, lane=self.lane.name, variant=self.variant, repeat=self.repeat,
                    profile=self.profile.summary(self.tier.mux_bps), profile_id=self.profile.id,
                    rtt_ms=self.profile.rtt_ms, placement=self.test.placement, ingest=self.test.ingest,
                    source=self.source_meta(name),
                    seconds=self.seconds, join_s=self.scen['join_s'], break_ms=self.scen['break_ms'],
                    budgets_ms=self.test.budgets(self.profile.rtt_ms),
                    playout_ms=self.ctx.playout_ms, features=self.ctx.features, taps=list(self.lane.taps(self.ctx)),
                    wall_clock=self.wall,
                    seeds=self.profile.seeds(self.repeat), topology=dict(links=prov.paths.links))
        if self.ctx.joins:
            meta['joins'] = dict(n=self.ctx.joins, every_s=lanes.JOIN_EVERY_S, run_s=lanes.JOIN_RUN_S,
                                 view_s=lanes.JOIN_VIEW_S, packets=self.variant.get('pkts', lanes.MSFTS_PACKETS),
                                 port=lanes.JOIN_PORT, burst=lanes.BURST_DATAGRAMS)
        path_meta = getattr(prov, 'cell_meta', None)
        if path_meta:
            meta['path'] = dict(start=path_meta())
        emu.build(self.profile, self.repeat)
        meta['emulator_build'] = emu.qdisc_stats()
        stop = threading.Event()
        sampler = threading.Thread(target=self.sample_emulator, args=(emu, stop), daemon=True)
        procs = []
        timeline = None
        anchored = False
        cpu_samples = []    # at the window's start and end
        try:
            sampler.start()
            helpers = self.helpers()
            for p in helpers:
                n = prov.start(p, run_dir, bin_dir, self.cid(p), sources_dir=folder)
                self.names.append((n, p.name))
                self.roles[n] = (p.name, 'cross' if p.name.startswith('cross') else 'probes')
            time.sleep(1.0)
            lane_procs = self.lane.procs(self.ctx)
            viewer_procs = self.lane.viewer_procs(self.ctx)
            if self.viewers is not None:
                meta['viewers'] = self.viewers
            joiner = [self.lane.joiner(self.ctx)] if self.ctx.joins else []
            meta['capture'] = dict(mode=self.test.capture, qlog=self.capture_env(lane_procs + joiner, run_dir),
                                   ts=['in', *self.ts_captures()] if self.test.capture_ts else [])
            source = [Proc('source', 'src', 'tools',
                           sources.tsp_cmd('/out/source.fifo' if live else f'/sources/{name}'), 'source')]
            if live:
                args = ' '.join(shlex.quote(a) for a in self.tier.ffmpeg_args(self.length))
                source.insert(0, Proc('encoder', 'src', 'ffmpeg', f'ffmpeg {args} -y /out/source.fifo', 'source'))
            ordered = sorted(lane_procs + source, key=lambda p: STAGES.index(p.stage))
            meta['commands'] = {p.name: dict(ns=p.ns, image=prov.image(p.image), cmd=p.cmd, env=p.env)
                                for p in helpers + ordered + viewer_procs + joiner}
            t_source = None
            actions = local = None
            for p in ordered:
                if p.stage == 'subscriber' and t_source is not None:
                    while time.monotonic() < t_source + 3:
                        time.sleep(0.1)
                if p.stage == 'source' and self.file_source:
                    anchor = meta['anchor'] = self.anchor()
                    actions = self.profile.timeline(self.tier.duration_s)
                    local = actions
                    if self.waiter:
                        local = [a for a in actions if a[1] not in emulator.WAN_ACTIONS]
                        emu.start_anchored([a for a in actions if a[1] in emulator.WAN_ACTIONS], anchor['mono'])
                        anchored = True
                    p.cmd = sources.play_cmd(name, anchor['mono'], self.tier.mux_bps, self.tier.warmup_s)
                    meta['commands']['source']['cmd'] = p.cmd
                n = prov.start(p, run_dir, bin_dir, self.cid(p), sources_dir=folder)
                procs.append((p, n))
                self.names.append((n, p.name))
                self.roles[n] = (p.name, cpu.role_of(p))
                if p.includes:
                    self.includes[p.name] = p.includes
                if p.stage == 'source':
                    if self.file_source:
                        t_source = anchor['local']
                        meta['source_started'] = anchor['real']
                    else:
                        t_source = time.monotonic()
                        meta['source_started'] = time.time()
                time.sleep(p.settle_s)
            if viewer_procs:
                meta['join_s'] = self.start_viewers(viewer_procs, t_source, run_dir, bin_dir)
            if actions is None:
                actions = local = self.profile.timeline(self.seconds, start_s=meta['join_s'])
            meta['events_planned'] = [dict(t_s=t, action=a, **args) for t, a, args in actions]
            timeline = threading.Thread(target=emu.run_timeline,
                                        args=(local, t_source, str(self.out / 'faults.jsonl'), stop.is_set,
                                              self.cross_handlers(run_dir, bin_dir)),
                                        daemon=True)
            timeline.start()
            w0 = t_source + meta['join_s']
            w1 = w0 + self.seconds
            src_name = dict((p.name, n) for p, n in procs)['source']
            while time.monotonic() < w1 + 2:
                now = time.monotonic()
                if len(cpu_samples) < 2 and now >= (w0, w1)[len(cpu_samples)]:
                    cpu_samples.append(self.cpu_sample())
                if joiner and now >= w0:
                    p = joiner.pop()
                    n = prov.start(p, run_dir, bin_dir, self.cid(p))
                    self.viewer_names.insert(0, n)
                    self.names.append((n, p.name))
                    self.roles[n] = (p.name, cpu.role_of(p))
                if not prov.state(src_name).get('Running', True):
                    break
                due = (w0, w1, now + 1.0)[len(cpu_samples)]
                time.sleep(min(1.0, max(0.05, due - now)))
            if len(cpu_samples) == 1:
                cpu_samples.append(self.cpu_sample())
            time.sleep(self.scen['drain_s'])
        finally:
            stop.set()
            if timeline:
                timeline.join(timeout=10)
            if anchored:
                emu.finish_anchored(str(self.out / 'faults.jsonl'), wait_s=1.0)
            meta['ended'] = time.time()
            meta['cpu'] = self.cpu_record(*(cpu_samples + [None, None])[:2])
            # Viewers first: one that outlives the relay would count a restart.
            lane_names = self.viewer_names + [n for _, n in reversed(procs)]
            prov.stop(lane_names)
            prov.stop([n for n, _ in self.names if n not in lane_names], signal='TERM')
            meta['emulator_final'] = dict(nft=emu.counters(), qdisc=emu.qdisc_stats())
            emu.clear()
            meta['leftover_impairments'] = emu.leftovers()
            if path_meta:
                meta['path']['end'] = path_meta()
            meta['exit'] = {}
            for n, short in self.names:
                st = prov.state(n)
                meta['exit'][short] = dict(code=st.get('ExitCode'), oom=st.get('OOMKilled'), error=st.get('Error'))
                (self.out / f'{short}.log').write_text(prov.logs(n))
            prov.remove([n for n, _ in self.names])
            prov.collect(run_dir, self.out)
            if self.test.capture != 'none' or self.ctx.joins:
                self.compress_captures()
            (self.out / 'emu-samples.jsonl').write_text(''.join(json.dumps(s) + '\n' for s in self.samples))
            if 'anchor' in meta:
                feed = self.out / 'source-feed.json'
                if feed.is_file():
                    meta['anchor']['feed'] = json.loads(feed.read_text())
                meta['first_datagram'] = self.first_datagram(meta['anchor'])
            (self.out / 'meta.json').write_text(json.dumps(meta, indent=1, default=str) + '\n')
        summary = report.analyze(self.out)
        (self.out / 'summary.json').write_text(json.dumps(summary, indent=1) + '\n')
        return summary

    def cpu_sample(self):
        """Every container's cpu.stat now (cpu.parse_sample), {'error': ...} if the read failed, or None
        when the provider cannot read them."""
        read = getattr(self.prov, 'cpu_stat', None)
        if read is None:
            return None
        try:
            return cpu.parse_sample(read([n for n, _ in self.names]))
        except Exception as exc:    # CPU accounting never fails a run
            return {'error': f'{type(exc).__name__}: {exc}'}

    def cpu_record(self, start, end):
        """meta.json's cpu record from the window's two samples."""
        if not hasattr(self.prov, 'cpu_stat'):
            return cpu.unavailable(f'not available on the {getattr(self.prov, "kind", "?")} provider')
        for s in (start, end):
            if s is None:
                return cpu.unavailable('the measurement window did not open')
            if 'error' in s:
                return cpu.unavailable(s['error'])
            if s.get('t_ns') is None:
                return cpu.unavailable('the host clock read failed')
        return cpu.window(start, end, self.roles, self.includes)

    def source_meta(self, name):
        t = self.tier
        out = dict(tier=t.name, mux_bps=t.mux_bps, file=name, codec=t.codec)
        if self.file_source:
            out.update(kind='file', sha256=t.sha256, size=t.size, duration_s=round(t.duration_s, 6), mux_from=t.mux_from)
        return out

    def cid(self, proc):
        return f'{self.label.split("-", 1)[0]}-{proc.name}'
