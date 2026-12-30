"""Lanes: one transport each, as the processes a run starts in the src and dst namespaces.

Every lane reads the paced source from the src multicast group and delivers TS (or, for the LOC
fallback, H.264) to the dst output groups, where the common taps and the analyser read it. SRT and
RIST are one hop; MoQT lanes cross the emulated WAN between publisher and relay (first-mile),
between relay and subscriber (last-mile), or, with relay = "none", from the publisher straight to a
listening subscriber, and play their TS out on its PCR at fixed buffers.
"""
from dataclasses import dataclass, field
import itertools
import json
import math
import shlex

from contrib import sources, topology

GROUP_IN = f'{sources.GROUP_IN}:{sources.PORT_IN}'
OUT = topology.GROUP_OUT
SRT_PORT, RIST_PORT, MOQT_PORT, ADMIN_PORT, INGEST_PORT, LOCAL_TS = 9000, 8193, 4433, 4500, 23106, 6010
NAMESPACE = 'test/spts'
REPAIR_HISTORY_S = 30    # seconds of the stream a repairing publisher keeps for FETCH
MSFTS_PACKETS = 7        # pub_media's default TS packets per MSFTS object
SRT_PASSPHRASE = 'moqbench-contribution'
# SRT encryption per variant: URI options added on both ends.
SRT_CRYPTO = {'none': '', 'aes-ctr': f'&passphrase={SRT_PASSPHRASE}&pbkeylen=16',
              'aes-gcm': f'&passphrase={SRT_PASSPHRASE}&pbkeylen=16&cryptomode=2'}
# SRT FEC per variant (SRT's built-in packet filter), with ARQ for what it cannot repair.
SRT_FEC = {'none': '', 'fec-10x5': '&packetfilter=fec,cols:10,rows:5,layout:staircase,arq:onreq',
           'fec-row10': '&packetfilter=fec,cols:10,rows:1,arq:always'}
SRT_LATENCY_MS = (20, 10000)    # srt_latency_ms range, ms; "budget" sets it to each D
SRT_OHEADBW = (5, 100)          # srt_oheadbw range, %; "auto" is 50, or 100 with FEC
DRAFTS = (16, 18, 20, 22)
DRAFT = 18
MOQX_DRAFTS = (18, 16)
PY = 'python3 /contrib/bin'
PUB_MEDIA = 'python -m aiomoqt.tools.pub_media'
SUB_MEDIA = 'python -m aiomoqt.tools.sub_media'
VIEWERS = ('moq2ts', 'sub_media')
MOQ2TS_DRAFTS = (18,)    # drafts the moq2ts viewer runs
STAMP = '$(date +%s%N)'
# joins: one viewer joins every JOIN_EVERY_S, so each join falls 50 ms later in a 1 s group, and is stopped after
# JOIN_RUN_S with SIGTERM, and JOIN_TERM_S later with SIGKILL. JOIN_VIEW_S from its first datagram are scored; the
# rest is for its program to start.
JOIN_LANES = ('srt', 'moqt-aiomoqt-msfts')
JOIN_EVERY_S, JOIN_RUN_S, JOIN_TERM_S, JOIN_VIEW_S, JOIN_MAX = 6.05, 4.8, 1.2, 4, 100
JOIN_PORT = 6100         # the burst check's tap; join k's is JOIN_PORT + k
FIRST_TS = 6020          # the staying viewer's output, tapped in its own namespace
BURST_DATAGRAMS = 1900   # 2.5 MB: a 1 s group at 20 Mb/s, sent at once
JOIN_PAUSE_S = 0.5       # with no staying viewer, aiomoqt-relay pauses the publisher this long after one leaves
# argv: joins, command. Starts join k at (k - 1) x JOIN_EVERY_S ({k} and {port} filled in) and ends it with SIGTERM: a
# relay may go on sending to a viewer that was killed. One JSON line per join in joins.jsonl; `ended` is self (before
# JOIN_RUN_S), term or kill.
JOIN_PY = f'''
import json, subprocess, sys, time
n, cmd, t0 = int(sys.argv[1]), sys.argv[2], time.monotonic()
with open("/out/joins.jsonl", "w", buffering=1) as out:
    for k in range(1, n + 1):
        time.sleep(max(0, t0 + (k - 1) * {JOIN_EVERY_S} - time.monotonic()))
        start = time.time_ns()
        with open(f"/out/join-{{k}}.log", "wb") as log:
            run = cmd.replace("{{k}}", str(k)).replace("{{port}}", str({JOIN_PORT} + k))
            p = subprocess.Popen("exec " + run, shell=True, stdout=log, stderr=log)
            try:
                p.wait({JOIN_RUN_S})
                stop, ended = time.time_ns(), "self"
            except subprocess.TimeoutExpired:
                stop, ended = time.time_ns(), "term"
                p.terminate()
                try:
                    p.wait({JOIN_TERM_S})
                except subprocess.TimeoutExpired:
                    p.kill()
                    ended = "kill"
        out.write(json.dumps(dict(join=k, start_ns=start, stop_ns=stop, rc=p.wait(), ended=ended)) + "\\n")
'''


@dataclass
class Proc:
    name: str
    ns: str
    image: str
    cmd: str = ''
    stage: str = 'sender'
    env: dict = field(default_factory=dict)
    entrypoint: bool = True
    settle_s: float = 0.0
    root: bool = False
    cpus_node: str = ''    # deployment node whose cpus the container gets in place of its namespace's
    role: str = ''         # CPU role, when not the stage's
    includes: str = ''     # a CPU role that runs inside this container too


@dataclass
class Ctx:
    """What a lane needs to render one run."""
    paths: object
    placement: str
    tier: object
    rtt_ms: float
    variant: dict
    playout_ms: list
    slot_max_ms: float = 0.0
    ingest: str = 'srt'
    features: dict = field(default_factory=dict)
    relay: str = 'moqx'
    subscribers: int = 1
    viewer: str = 'moq2ts'
    viewer_node: str = ''
    joins: int = 0    # joins of one viewer, in place of the measured receiver


def outputs(playout_ms):
    """{tap name: (group, port, playout buffer or None)} of a MoQT lane: raw arrival, then each buffer."""
    out = {'raw': (OUT, topology.PORTS_OUT['raw'], None)}
    ports = [topology.PORTS_OUT['out'], topology.PORTS_OUT['second']] + [6003 + i for i in range(8)]
    for b, port in zip(playout_ms, ports):
        out[f'po{int(b)}'] = (OUT, port, int(b))
    return out


def srt_buffers(latency_ms, rtt_ms, mux_bps):
    """(fc packets, buffer bytes) holding (latency + RTT + 1 s) of input at 1.5x, doubled; never below
    libsrt's defaults."""
    rate = mux_bps / 8 * 1.5
    need = (latency_ms + rtt_ms + 1000) / 1000 * rate * 2
    fc = max(25600, math.ceil(need / 1316))
    return fc, fc * 1456


def rist_params(rtt_ms, slot_max_ms):
    return dict(rtt_min=max(5, int(rtt_ms / 2)), rtt_max=max(50, int(2 * rtt_ms + 40)),
                reorder=max(25, int(slot_max_ms + 5)))


def join_taps(ctx):
    """{tap name: (group, port, D)} on dst: the burst check's, then one per join, so none inherits another's state."""
    d = ctx.variant.get('lat', ctx.variant['D'])
    return {('burst' if k == 0 else f'j{k}'): (OUT, JOIN_PORT + k, d) for k in range(ctx.joins + 1)}


def join_count(seconds):
    return min(JOIN_MAX, 1 + int((seconds - JOIN_RUN_S) / JOIN_EVERY_S)) if seconds >= JOIN_RUN_S else 0


def joiner(ctx, image, cmd, env=None):
    return Proc('joiner', 'dst', image, f'python3 -c {shlex.quote(JOIN_PY)} {ctx.joins} {shlex.quote(cmd)}', 'subscriber',
                env=env or {})


def burst_cmd():
    """Send BURST_DATAGRAMS of null packets to the burst check's tap at once, when the tap has had time to start."""
    return (f"python3 -c 'import socket, time; time.sleep(3); s = socket.socket(2, 2); d = (bytes([71, 31, 255, 16]) + "
            f"bytes(184)) * 7; [s.sendto(d, (\"{OUT}\", {JOIN_PORT})) for _ in range({BURST_DATAGRAMS})]'")


def again(cmd, name):
    """A receiver that reconnects after it exits, one second apart, logging each exit; its stdout is
    one continuous stream for the next stage. On TERM or INT the loop passes TERM to the receiver and
    waits for it, so the receiver's end-of-run summary is written before the container stops."""
    return (f"trap 'kill -TERM $pid 2>/dev/null; wait $pid; exit 0' TERM INT; "
            f"while :; do {cmd} & pid=$!; wait $pid; "
            f"echo \"[harness] {name} exited rc=$?; reconnecting\" >&2; sleep 1; done")


def counted(cmd, name):
    """A receiver loop whose output is only counted: its bytes land in <name>.bytes when it stops. The counter
    ignores the stop signal, so it ends with the receiver."""
    return f"{{ {cmd}; }} | ( trap '' TERM INT; exec wc -c >/out/{name}.bytes )"


def playout_cmd(source, playout_ms):
    outs = outputs(playout_ms)
    args = ' '.join(f'--out {b}:{g}:{p}' for name, (g, p, b) in outs.items() if b is not None)
    return f'{PY}/playout.py {source} {args} --raw {OUT}:{outs["raw"][1]} --log /out/playout.jsonl'


def moq2ts_receiver(ctx, url, namespace):
    """moq2ts-receiver dialing `url`, its TS into the PCR-locked playout."""
    rx = again(f'moq2ts-receiver --url {url} --namespace {namespace} --draft 18 --insecure --out - '
               '--stats-json /out/moq2ts-receiver.json', 'moq2ts-receiver')
    return Proc('moq2ts-rcv', 'dst', 'moq2ts', f'{{ {rx}; }} | {playout_cmd("--stdin", ctx.playout_ms)}',
                'subscriber', settle_s=1, includes='playout')


def sub_media_ts(sub, repair_ms=None, deadline_ms=None):
    """sub_media (command `sub`) writing TS on arrival to the local playout port, reconnecting."""
    repair = f' --repair {repair_ms}' if repair_ms else ''
    repair += f' --delivery-timeout {deadline_ms}' if deadline_ms else ''
    return again(f'{sub} --ts-out udp://127.0.0.1:{LOCAL_TS}{repair} --analyze -i 5 '
                 f'--report /out/sub-analyze-{STAMP}.jsonl --arrival-log /out/arrival-{STAMP}.jsonl', 'sub_media')


def ts_playout(ctx):
    """The PCR-locked playout of what sub_media writes to the local playout port."""
    return Proc('playout', 'dst', 'tools', playout_cmd(f'--udp 127.0.0.1:{LOCAL_TS}', ctx.playout_ms), 'receiver',
                role='playout')


class Lane:
    name = ''
    codec = 'ts'
    relay = False
    # Run features the lane needs from an image, probed before a run: {feature: (image, command, text)}.
    needs = {}

    def variants(self, test, profile):
        return [{}]

    def cc_on_wan(self, placement):
        """The congestion-controller keys (pub_cc, relay_cc) this lane sweeps on the impaired hop."""
        return set()

    def taps(self, ctx):
        """{name: (group, port, playout buffer)} on dst."""
        return {'out': (OUT, topology.PORTS_OUT['out'], None)}

    def in_tap_hash(self, ctx):
        """The source tap's frame hash form ('vcl' or 'loc'), or None for no hashing."""
        return None

    def wall_clock(self, ctx):
        """True when the lane's output is a wall-clock log (sub_media's frame log), so the source tap
        stamps wall-clock time to match it instead of CLOCK_MONOTONIC."""
        return False

    def files(self, ctx):
        return {}

    def procs(self, ctx):
        raise NotImplementedError

    def pending(self, features, variant=None):
        """Why the lane cannot run this variant with these probed features, or None."""
        return None

    def joiner(self, ctx):
        """The process that joins and leaves ctx.joins times (JOIN_LANES)."""
        raise NotImplementedError

    def viewers(self, ctx):
        """Where and how the extra subscribers run: a dict for meta.json, or None with one subscriber."""
        if ctx.subscribers <= 1:
            return None
        return dict(n=0, why='the lane has no relay')

    def viewer_procs(self, ctx):
        """The extra subscribers' processes; none with one subscriber."""
        return []

    def label(self, variant):
        return '-'.join(f'{k}{v}' for k, v in variant.items())


class Srt(Lane):
    name = 'srt'
    needs = {'srt_aead': ('tools', 'cat /etc/contrib-tools-versions.txt', 'srt-aead: on')}

    def variants(self, test, profile):
        return [dict(D=d, **({} if lat == 'budget' else {'lat': lat}), **({} if oh == 'auto' else {'ohead': oh}),
                     **({} if c == 'none' else {'crypto': c}), **({} if f == 'none' else {'fec': f}))
                for d, lat, oh, c, f in itertools.product(test.budgets(profile.rtt_ms), test.srt_latency_ms,
                                                          test.srt_oheadbw, test.srt_crypto, test.srt_fec)]

    def pending(self, features, variant=None):
        if (variant or {}).get('crypto') == 'aes-gcm' and not features.get('srt_aead'):
            return 'the tools image has no SRT AES-GCM (rebuild contrib-tools)'
        return None

    def taps(self, ctx):
        return join_taps(ctx) if ctx.joins else super().taps(ctx)

    def commands(self, ctx):
        """(receiver, sender): the sender calls the listening receiver; with joins the viewer calls the sender."""
        d, t = ctx.variant.get('lat', ctx.variant['D']), ctx.tier
        fc, buf = srt_buffers(d, ctx.rtt_ms, t.mux_bps)
        pps = int(t.pps)
        fec = SRT_FEC[ctx.variant.get('fec', 'none')]
        crypto = SRT_CRYPTO[ctx.variant.get('crypto', 'none')] + fec
        ohead = ctx.variant.get('ohead', 100 if fec else 50)
        rx_url, tx_url = f'srt://:{SRT_PORT}?mode=listener', f'srt://{ctx.paths.dst_ip()}:{SRT_PORT}?mode=caller'
        stats, port = 'srt-rcv', topology.PORTS_OUT['out']
        if ctx.joins:
            rx_url, tx_url = f'srt://{ctx.paths.src_ip()}:{SRT_PORT}?mode=caller', rx_url
            stats, port = 'join-{k}', '{port}'
        rx = (f'srt-live-transmit -chunk:1316 -s:{pps} -pf:json -statsout:/out/{stats}.json '
              f'"{rx_url}&latency={d}&lossmaxttl=32&fc={fc}&rcvbuf={buf}{crypto}" "udp://{OUT}:{port}?ttl=1"')
        tx = (f'srt-live-transmit -chunk:1316 -s:{pps} -pf:json -statsout:/out/srt-snd.json "udp://{GROUP_IN}" '
              f'"{tx_url}&latency={d}&maxbw=0&inputbw={int(t.mux_bps) // 8}'
              f'&oheadbw={ohead}&lossmaxttl=32&fc={fc}&sndbuf={buf}&rcvbuf={buf}{crypto}"')
        return rx, tx

    def procs(self, ctx):
        rx, tx = self.commands(ctx)
        return ([] if ctx.joins else [Proc('srt-rcv', 'dst', 'tools', rx, 'receiver', settle_s=1)]) + [
            Proc('srt-snd', 'src', 'tools', tx, 'sender', settle_s=2)]

    def joiner(self, ctx):
        return joiner(ctx, 'tools', self.commands(ctx)[0])


class Rist(Lane):
    name = 'rist'

    def variants(self, test, profile):
        return [dict(D=d) for d in test.budgets(profile.rtt_ms)]

    def procs(self, ctx):
        d, t = ctx.variant['D'], ctx.tier
        r = rist_params(ctx.rtt_ms, ctx.slot_max_ms)
        q = f'buffer={d}&rtt-min={r["rtt_min"]}&rtt-max={r["rtt_max"]}&reorder-buffer={r["reorder"]}'
        rx = (f'ristreceiver -p 1 -S 1000 -i "rist://@0.0.0.0:{RIST_PORT}?{q}" '
              f'-o "udp://{OUT}:{topology.PORTS_OUT["out"]}"')
        tx = (f'ristsender -p 1 -S 1000 -i "udp://@{GROUP_IN}" -o "rist://{ctx.paths.dst_ip()}:{RIST_PORT}?{q}'
              f'&bandwidth={int(t.mux_bps * 1.5 / 1000)}&congestion-control=1&max-retries=10"')
        return [Proc('rist-rcv', 'dst', 'tools', rx, 'receiver', settle_s=1),
                Proc('rist-snd', 'src', 'tools', tx, 'sender', settle_s=2)]


def moqx_env(cc):
    """The relay as the setup runs it, through the image's environment."""
    return dict(MOQX_INSECURE='true', MOQX_PORT=str(MOQT_PORT), MOQX_ADMIN_PORT=str(ADMIN_PORT),
                MOQX_CC=cc, MOQX_SEND_PKTS='16', MOQX_RECV_PKTS='256', MOQX_UDP_BUFFER='33554432',
                MOQX_THREADS='8', MOQX_CACHE='true', MOQX_IGNORE_PATH_MTU='true',
                MOQX_MOQT_VERSIONS=json.dumps(list(MOQX_DRAFTS)), MOQX_JEMALLOC='auto', MALLOC_CONF='thp:always')


def aiomoqt_relay_proc(ns, cc=None):
    """aiomoqt-relay on a self-signed certificate; the clients dial it insecure."""
    cmd = (f'{self_signed_tls()}python -m aiomoqt.tools.moq_interop_relay --quic --port {MOQT_PORT} '
           '--cert /tmp/cert.pem --key /tmp/priv.key')
    return Proc('relay', ns, 'aiomoqt', f'{cmd} --cc-algo {cc}' if cc else cmd, 'relay',
                env=dict(AIOPQUIC_GSO='0'), settle_s=3)


def relay_variant(test):
    """The relay implementation as a variant key, left out for the default (moqx)."""
    return {} if test.relay == 'moqx' else {'relay': test.relay}


def relay_cc_variant(cc):
    """The relay controller as a variant key; none without a relay."""
    return {} if cc is None else {'relay_cc': cc}


def per_budget(key, values, test, profile):
    """Variant keys for a per-budget option: none, or each budget D ("budget") or D/2 ("half")."""
    out = []
    for v in values:
        if v == 'none':
            out.append({})
        else:
            out += [{key: b if v == 'budget' else b // 2} for b in test.budgets(profile.rtt_ms)]
    return out


def deadline_variants(test, profile):
    """Publisher delivery timeouts as variant keys."""
    return per_budget('deadline', test.pub_deadline, test, profile)


def repair_variants(test, profile):
    """sub_media FETCH repair budgets as variant keys."""
    return per_budget('repair', test.sub_repair, test, profile)


def packets_variants(test):
    """MSFTS TS packets per object as variant keys, left out for the default."""
    return [{} if n == MSFTS_PACKETS else {'pkts': n} for n in test.msfts_packets]


def cc_options_variants(test, profile):
    """pub_media --cc-options strings as variant keys, {D} filled with each budget; none left out."""
    out = []
    for o in test.pub_cc_options:
        if o == 'none':
            out.append({})
        elif '{D}' in o:
            out += [{'cco': o.replace('{D}', str(b))} for b in test.budgets(profile.rtt_ms)]
        else:
            out.append({'cco': o})
    return out


def sub_deadline_variants(test, profile):
    """sub_media delivery timeouts as variant keys."""
    return per_budget('sdl', test.sub_deadline, test, profile)


def draft_variants(test):
    """MoQT drafts of the aiomoqt MSFTS endpoints as variant keys, left out for the default."""
    return [{} if d == DRAFT else {'draft': d} for d in test.draft]


def slice_variants(test):
    """MSFTS subgroup spans in ms as variant keys, left out for 0 (one subgroup per group)."""
    return [{} if ms == 0 else {'slice': ms} for ms in test.msfts_subgroup_ms]


def with_draft(cmd, draft):
    """An aiomoqt command with --draft set to draft (default DRAFT)."""
    return cmd.replace(f' --draft {DRAFT} ', f' --draft {draft} ', 1) if draft else cmd


def self_signed_tls():
    """Shell that writes a self-signed certificate to /tmp/cert.pem and /tmp/priv.key, ahead of a
    listener's command."""
    return ('openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=relay -keyout /tmp/priv.key '
            '-out /tmp/cert.pem 2>/dev/null && ')


class Moqt(Lane):
    relay = True
    direct = False
    namespace = NAMESPACE

    def taps(self, ctx):
        return outputs(ctx.playout_ms)

    def cc_on_wan(self, placement):
        return {'pub_cc'} if placement == 'first-mile' else {'relay_cc'}

    def relay_impl(self, ctx):
        return ctx.relay

    def relay_ns(self, ctx):
        return ctx.paths.relay_addresses(ctx.placement)[0]

    def relay_proc(self, ctx):
        ns = self.relay_ns(ctx)
        if ctx.relay == 'none':
            return None
        if ctx.relay == 'aiomoqt':
            p = aiomoqt_relay_proc(ns, ctx.variant.get('relay_cc', 'bbr'))
            if ctx.joins and ctx.subscribers == 1:
                p.cmd += f' --pause-after {JOIN_PAUSE_S}'
            return p
        return Proc('relay', ns, 'moqx', '', 'relay', env=moqx_env(ctx.variant.get('relay_cc', 'bbr2')),
                    entrypoint=False, settle_s=3)

    def urls(self, ctx):
        """(the URL the publisher dials, the subscriber's URL or listener flags); with no relay the
        subscriber listens in dst and the publisher dials it across the WAN, as SRT's caller does."""
        if ctx.relay == 'none':
            return f'moqt://{ctx.paths.dst_ip()}:{MOQT_PORT}/', f'-Q -p {MOQT_PORT} --cert /tmp/cert.pem --key /tmp/priv.key'
        _, pub, sub = ctx.paths.relay_addresses(ctx.placement)
        return f'moqt://{pub}:{MOQT_PORT}/moq-relay', f'moqt://{sub}:{MOQT_PORT}/moq-relay'

    def viewer_kind(self, ctx):
        """(the viewer the extra subscribers run, why it is not ctx.viewer or None)."""
        if ctx.joins and ctx.viewer != 'sub_media':
            return 'sub_media', 'joins taps the first viewer\'s output'
        if ctx.viewer == 'moq2ts':
            if self.codec != 'ts':
                return 'sub_media', 'moq2ts-receiver reads TS tracks only'
            draft = ctx.variant.get('draft', DRAFT)
            if draft not in MOQ2TS_DRAFTS:
                return 'sub_media', f'the moq2ts viewer runs draft {" and ".join(map(str, MOQ2TS_DRAFTS))}'
        return ctx.viewer, None

    def viewers(self, ctx):
        """Extra subscribers run in the relay's namespace and dial it on loopback, so their traffic never
        crosses the impaired hop; on the deployment's viewers node's cpus when it has one."""
        if ctx.subscribers <= 1:
            return None
        if ctx.relay == 'none':
            return dict(n=0, why='the lane has no relay')
        kind, why = self.viewer_kind(ctx)
        ns = self.relay_ns(ctx)
        return dict(n=ctx.subscribers - 1, viewer=kind, asked=ctx.viewer, why=why, ns=ns,
                    cpus=ctx.viewer_node or ns, url=f'moqt://127.0.0.1:{MOQT_PORT}/moq-relay')

    def viewer_procs(self, ctx):
        v = self.viewers(ctx)
        if not v or not v['n']:
            return []
        draft = ctx.variant.get('draft', DRAFT)
        out = []
        for i in range(2, v['n'] + 2):
            name = f'viewer{i}'
            if v['viewer'] == 'moq2ts':
                cmd = counted(again(f'moq2ts-receiver --url {v["url"]} --namespace {self.namespace} --draft {draft} '
                                    f'--insecure --out - --stats-json /out/{name}.json', name), name)
                image, env = 'moq2ts', {}
            else:
                sub = f'{SUB_MEDIA} {v["url"]} -k --draft {draft} -N {self.namespace} -t 0'
                # A LOC track cannot go to --ts-out; --analyze counts its frames and writes no media.
                cmd = (again(f'{sub} --ts-out udp://127.0.0.1:{FIRST_TS}', name) if ctx.joins and i == 2
                       else counted(again(f'{sub} --ts-out -', name), name) if self.codec == 'ts'
                       else again(f'{sub} --analyze -i 5 --report /out/{name}-analyze-{STAMP}.csv', name))
                image, env = 'aiomoqt', dict(AIOPQUIC_GSO='0')
            out.append(Proc(name, v['ns'], image, cmd, 'subscriber', env=env, cpus_node=ctx.viewer_node,
                            role='viewers'))
        return out


class Moq2ts(Moqt):
    name = 'moqt-moq2ts'

    def variants(self, test, profile):
        return [dict(relay_variant(test), relay_cc=cc) for cc in test.relay_cc]

    def cc_on_wan(self, placement):
        return {'relay_cc'} if placement == 'last-mile' else set()

    def files(self, ctx):
        cfg = {'srt_callers': [{'id': 'src', 'srt': {'mode': 'listener', 'host': '0.0.0.0', 'port': INGEST_PORT,
                                                     'latency_ms': 100}}]}
        return {'srt.json': json.dumps(cfg) + '\n'}

    def procs(self, ctx):
        pub_url, sub_url = self.urls(ctx)
        return [self.relay_proc(ctx)] + self.pub_procs(ctx, pub_url) + self.receiver_procs(ctx, sub_url)

    def pub_procs(self, ctx, pub_url):
        pub = (f'moq2ts-cli --endpoint {pub_url} --namespace {NAMESPACE} --transparent --draft 18 '
               '--quic-idle-timeout 3000 --insecure')
        procs = []
        if ctx.ingest == 'srt':
            procs.append(Proc('moq2ts-pub', 'src', 'moq2ts', f'{pub} --srt-config /out/srt.json', 'sender', settle_s=1))
            procs.append(Proc('srt-ingest', 'src', 'tools',
                              f'tsp -I ip {GROUP_IN} -O srt --caller 127.0.0.1:{INGEST_PORT} --latency 100',
                              'sender', settle_s=1))
        else:
            procs.append(Proc('moq2ts-pub', 'src', 'moq2ts', f'{PY}/udp2pipe.py {GROUP_IN} | {pub} --video /dev/stdin',
                              'sender', settle_s=1))
        return procs

    def receiver_procs(self, ctx, url):
        return [moq2ts_receiver(ctx, url, NAMESPACE)]


class AiomoqtLoc(Moqt):
    """pub_media repackages the source's H.264 and AAC as LOC; sub_media logs every frame it receives
    with the sha1 of its payload, which the source tap computes the same way."""
    name = 'moqt-aiomoqt-loc'
    codec = 'h264'
    needs = {'ts_udp': ('aiomoqt', f'{PUB_MEDIA} -h', 'udp://'),
             'frame_log': ('aiomoqt', f'{SUB_MEDIA} -h', '--frame-log'),
             'delivery_timeout': ('aiomoqt', f'{PUB_MEDIA} -h', '--delivery-timeout')}
    namespace = 'test/loc'
    pub_extra = ''
    direct = True

    def variants(self, test, profile):
        return [dict(relay_variant(test), pub_cc=p, **relay_cc_variant(r), **dl)
                for p, r, dl in itertools.product(test.pub_cc, test.relay_cc, deadline_variants(test, profile))]

    def in_tap_hash(self, ctx):
        return 'vcl' if self.fallback(ctx) else 'loc'

    def wall_clock(self, ctx):
        return not self.fallback(ctx)

    def fallback(self, ctx):
        return not ctx.features.get('frame_log')

    def taps(self, ctx):
        return {}

    def pending(self, features, variant=None):
        if (variant or {}).get('deadline') and not features.get('delivery_timeout'):
            return 'aiomoqt lacks pub_media --delivery-timeout'
        return None

    def pub_cmd(self, ctx, url):
        src = f'--ts udp://@{GROUP_IN}' if ctx.features.get('ts_udp') else '--ts -'
        mode = ' --pub-ns' if ctx.relay == 'none' else ''
        cmd = (f'{PUB_MEDIA} {url} -k{mode} --draft {DRAFT} -N {self.namespace} {src}{self.pub_extra} '
               f'--cc-algo {ctx.variant["pub_cc"]} --keepalive 10 --reconnect -t 0 --stats-json')
        if ctx.variant.get('deadline'):
            cmd += f' --delivery-timeout {ctx.variant["deadline"]}'
        return cmd if ctx.features.get('ts_udp') else f'{PY}/udp2pipe.py {GROUP_IN} | {cmd}'

    def sub_cmd(self, url, ctx=None):
        """sub_media dialing `url`, or listening when `url` holds listener flags (relay = "none")."""
        insecure = '' if ctx is not None and ctx.relay == 'none' else ' -k'
        return f'{SUB_MEDIA} {url}{insecure} --draft {DRAFT} -N {self.namespace} -t 0'

    def tls(self, ctx):
        """The listener's certificate step ahead of a direct subscriber; nothing otherwise."""
        return self_signed_tls() if ctx.relay == 'none' else ''

    def sub_proc(self, ctx, cmd, env):
        """sub_media's process; a direct subscriber listens, so it starts ahead of the publisher."""
        if ctx.relay == 'none':
            return Proc('aiomoqt-sub', 'dst', 'aiomoqt', cmd, 'receiver', env=env, settle_s=3)
        return Proc('aiomoqt-sub', 'dst', 'aiomoqt', cmd, 'subscriber', env=env, settle_s=1)

    def procs(self, ctx):
        pub_url, sub_url = self.urls(ctx)
        env = dict(AIOPQUIC_GSO='0')
        procs = [self.relay_proc(ctx), Proc('aiomoqt-pub', 'src', 'aiomoqt', self.pub_cmd(ctx, pub_url), 'sender',
                                            env=env, settle_s=2)]
        procs += self.receiver_procs(ctx, sub_url, env)
        return [p for p in procs if p is not None]

    def receiver_procs(self, ctx, url, env):
        if self.fallback(ctx):
            rx = again(f'{self.sub_cmd(url, ctx)} --out /tmp/media --pipe video', 'sub_media')
            return [self.sub_proc(ctx, f'{self.tls(ctx)}{{ {rx}; }} | {PY}/tstap.py --stdin raw --annexb --out /out', env)]
        rx = (f'{self.sub_cmd(url, ctx)} --analyze -i 5 --report /out/sub-analyze-{STAMP}.jsonl '
              f'--frame-log /out/frames-{STAMP}.jsonl')
        return [self.sub_proc(ctx, self.tls(ctx) + again(rx, 'sub_media'), env)]


class AiomoqtMsfts(AiomoqtLoc):
    """pub_media carries the source's TS packets unmodified (MSFTS, 7 per object); sub_media writes
    them out on arrival to the common playout and taps."""
    name = 'moqt-aiomoqt-msfts'
    codec = 'ts'
    needs = {'ts_udp': AiomoqtLoc.needs['ts_udp'], 'ts_out': ('aiomoqt', f'{SUB_MEDIA} -h', '--ts-out'),
             'msfts': ('aiomoqt', f'{PUB_MEDIA} -h', '--msfts'),
             'delivery_timeout': AiomoqtLoc.needs['delivery_timeout'],
             'repair': ('aiomoqt', f'{SUB_MEDIA} -h', '--repair'),
             'msfts_subgroup': ('aiomoqt', f'{PUB_MEDIA} -h', '--msfts-subgroup-ms'),
             'cc_options': ('aiomoqt', f'{PUB_MEDIA} -h', '--cc-options'),
             'sub_delivery_timeout': ('aiomoqt', f'{SUB_MEDIA} -h', '--delivery-timeout'),
             'ts_playout': ('aiomoqt', f'{SUB_MEDIA} -h', '--ts-playout')}
    namespace = 'test/msfts'
    pub_extra = f' --msfts --msfts-packets {MSFTS_PACKETS}'

    def variants(self, test, profile):
        ds = [dict(D=d) for d in test.budgets(profile.rtt_ms)] if test.joins else [{}]
        return [dict(relay_variant(test), pub_cc=p, **relay_cc_variant(r), timing=t, **dl, **rp, **pk, **sl, **co, **sd, **dr,
                     **d)
                for p, r, t, dl, rp, pk, sl, co, sd, dr, d in itertools.product(
                    test.pub_cc, test.relay_cc, test.pub_timing, deadline_variants(test, profile),
                    repair_variants(test, profile), packets_variants(test), slice_variants(test),
                    cc_options_variants(test, profile), sub_deadline_variants(test, profile), draft_variants(test), ds)]

    def sub_cmd(self, url, ctx=None):
        cmd = super().sub_cmd(url, ctx)
        return with_draft(cmd, ctx.variant.get('draft')) if ctx is not None else cmd

    def pub_cmd(self, ctx, url):
        cmd = with_draft(super().pub_cmd(ctx, url), ctx.variant.get('draft'))
        if ctx.variant.get('timing') == 'mapping':
            cmd = cmd.replace(self.pub_extra, self.pub_extra + ' --timestamp-mapping')
        if ctx.variant.get('repair'):
            cmd = cmd.replace(self.pub_extra, f'{self.pub_extra} --fetch-history {REPAIR_HISTORY_S * ctx.tier.mux_bps // 8}')
        if ctx.variant.get('pkts'):
            cmd = cmd.replace(self.pub_extra, f' --msfts --msfts-packets {ctx.variant["pkts"]}')
        if ctx.variant.get('slice'):
            cmd += f' --msfts-subgroup-ms {ctx.variant["slice"]}'
        if ctx.variant.get('cco'):
            cmd = cmd.replace(f' --cc-algo {ctx.variant["pub_cc"]}',
                              f' --cc-algo {ctx.variant["pub_cc"]} --cc-options {ctx.variant["cco"]}')
        return cmd

    def in_tap_hash(self, ctx):
        return None

    def wall_clock(self, ctx):
        return False

    def taps(self, ctx):
        return join_taps(ctx) if ctx.joins else outputs(ctx.playout_ms)

    def pending(self, features, variant=None):
        missing = [f for f in ('ts_udp', 'msfts', 'ts_out') if not features.get(f)]
        if missing:
            return f'aiomoqt lacks {", ".join(missing)} (pub_media --ts udp:// and --msfts, sub_media --ts-out)'
        if (variant or {}).get('repair') and not features.get('repair'):
            return 'aiomoqt lacks sub_media --repair'
        if (variant or {}).get('slice') and not features.get('msfts_subgroup'):
            return 'aiomoqt lacks pub_media --msfts-subgroup-ms'
        if (variant or {}).get('cco') and not features.get('cc_options'):
            return 'aiomoqt lacks pub_media --cc-options'
        if (variant or {}).get('sdl') and not features.get('sub_delivery_timeout'):
            return 'aiomoqt lacks sub_media --delivery-timeout'
        if (variant or {}).get('D') and not features.get('ts_playout'):
            return 'aiomoqt lacks sub_media --ts-playout'
        if (variant or {}).get('draft') not in (None, *MOQX_DRAFTS) and self.on_moqx(variant):
            return f'moqx runs drafts {" and ".join(map(str, MOQX_DRAFTS))}'
        return super().pending(features, variant)

    def on_moqx(self, variant):
        return (variant or {}).get('relay', 'moqx') == 'moqx'

    def receiver_procs(self, ctx, url, env):
        if ctx.joins:
            return []
        rx = sub_media_ts(self.sub_cmd(url, ctx), ctx.variant.get('repair'), ctx.variant.get('sdl'))
        return [self.sub_proc(ctx, self.tls(ctx) + rx, env), ts_playout(ctx)]

    def joiner(self, ctx):
        """sub_media holds its output D behind live and drops what is late, as SRT does."""
        d = ctx.variant['D']
        cmd = (f'{self.sub_cmd(self.urls(ctx)[1], ctx)} --ts-out udp://{OUT}:{{port}} --ts-playout {d} --playout-deadline {d} '
               '--arrival-log /out/join-{k}.jsonl --log-level INFO --log control=debug')
        return joiner(ctx, 'aiomoqt', cmd, dict(AIOPQUIC_GSO='0'))


class AiomoqtDual(AiomoqtMsfts):
    """One aiomoqt-relay in dst reached over two independent paths; the relay merges the two
    publisher sessions by Location."""
    name = 'moqt-aiomoqt-dual'
    needs = dict(AiomoqtMsfts.needs, relay=('aiomoqt', 'python -m aiomoqt.tools.moq_interop_relay -h', '--port'))
    direct = False

    def cc_on_wan(self, placement):
        return {'pub_cc'}

    def relay_impl(self, ctx):
        return 'aiomoqt'

    def on_moqx(self, variant):
        return False

    def relay_ns(self, ctx):
        return 'dst'

    def relay_proc(self, ctx):
        return aiomoqt_relay_proc('dst')

    def pub_cmd(self, ctx, url):
        urls = ' '.join(f'moqt://{ctx.paths.dst_ip(k)}:{MOQT_PORT}/moq-relay' for k in range(len(ctx.paths.links)))
        return super().pub_cmd(ctx, urls)

    def urls(self, ctx):
        return None, f'moqt://127.0.0.1:{MOQT_PORT}/moq-relay'


class Moq2tsAiomoqt(Moq2ts):
    """moq2ts-cli publishes as in moqt-moq2ts; sub_media writes the TS out to the common playout."""
    name = 'moqt-moq2ts-aiomoqt'
    needs = {'ts_out': AiomoqtMsfts.needs['ts_out']}

    def pending(self, features, variant=None):
        return None if features.get('ts_out') else 'aiomoqt lacks sub_media --ts-out'

    def receiver_procs(self, ctx, url):
        rx = sub_media_ts(f'{SUB_MEDIA} {url} -k --draft 18 -N {NAMESPACE} -t 0')
        return [Proc('aiomoqt-sub', 'dst', 'aiomoqt', rx, 'subscriber', env=dict(AIOPQUIC_GSO='0'), settle_s=1),
                ts_playout(ctx)]


class AiomoqtMoq2ts(AiomoqtMsfts):
    """pub_media publishes MSFTS as in moqt-aiomoqt-msfts; moq2ts-receiver writes the TS out to the common
    playout. moq2ts-receiver only dials, so the lane needs a relay."""
    name = 'moqt-aiomoqt-moq2ts'
    needs = {k: AiomoqtMsfts.needs[k] for k in ('ts_udp', 'msfts', 'delivery_timeout', 'msfts_subgroup')}
    direct = False

    def variants(self, test, profile):
        return [dict(relay_variant(test), pub_cc=p, **relay_cc_variant(r), timing=t, **dl, **pk, **sl)
                for p, r, t, dl, pk, sl in itertools.product(test.pub_cc, test.relay_cc, test.pub_timing,
                                                             deadline_variants(test, profile),
                                                             packets_variants(test), slice_variants(test))]

    def pending(self, features, variant=None):
        missing = [f for f in ('ts_udp', 'msfts') if not features.get(f)]
        if missing:
            return f'aiomoqt lacks {", ".join(missing)} (pub_media --ts udp:// and --msfts)'
        if (variant or {}).get('slice') and not features.get('msfts_subgroup'):
            return 'aiomoqt lacks pub_media --msfts-subgroup-ms'
        if (variant or {}).get('cco') and not features.get('cc_options'):
            return 'aiomoqt lacks pub_media --cc-options'
        if (variant or {}).get('sdl') and not features.get('sub_delivery_timeout'):
            return 'aiomoqt lacks sub_media --delivery-timeout'
        return AiomoqtLoc.pending(self, features, variant)

    def receiver_procs(self, ctx, url, env):
        return [moq2ts_receiver(ctx, url, self.namespace)]


LANES = {cls.name: cls() for cls in (Srt, Rist, Moq2ts, AiomoqtLoc, AiomoqtMsfts, AiomoqtDual, Moq2tsAiomoqt,
                                     AiomoqtMoq2ts)}
