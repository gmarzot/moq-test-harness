"""A monitor's spec: the receiver host, the sender for point-to-point lanes, and the lanes.

monitors/<name>.local.toml (or any path):

  name = "artemis"                       # default: the file's stem
  path = "sender → receiver, 60 ms RTT"  # optional: the path, for the dashboard's run line
  budgets = [150, 200, 300, 500]         # scored budgets: ms from the source to playout (default shown)
  [receiver]
  ssh = "user@host"                      # address = what senders dial (default: the ssh host)
  dir = "moqmon"                         # remote paths are relative to the remote home unless absolute
  python = "moqmon/venv/bin/python"      # a Python with aiomoqt
  srt = "moqmon/srt/bin/srt-live-transmit"
  web_port = 8088                        # the dashboard, on 127.0.0.1
  clock_port = 4441                      # optional UDP port: the sender's source clock and offset probe
  [sender]                               # needed by moqt and srt lanes
  ssh = "host"
  dir = "p2p"
  python = "p2p/venv/bin/python"
  srt = "p2p/srt/bin/srt-live-transmit"
  cpus = "6-7"                           # optional CPU affinity for every sender process
  source = "..."                         # a command writing the TS to udp 127.0.0.1:{port}
  source_stop = "docker rm -f src"       # optional: run after the source unit stops (a container outlives it)
  source_port = 5000
  mux_bps = 20000000
  busy = "~/busy.sh"                     # optional: run every minute; while it exits non-zero, the dashboard notes
                                         # the sender host as busy with other work, with its first output line
  [[publisher]]                          # the sender's source through relays: one pub_media, the same objects to each
  name = "pub"; url = ["moqt://a:4433", "moqt://b:4433"]; draft = 18; msfts_packets = 348; cc = "bbr"
  subgroup_ms = 100                      # optional: pub_media --msfts-subgroup-ms (default: one subgroup per group)
  log_level = "warning"                  # optional, publishers and moqt and relay lanes: --log-level
  [[lane]]                               # kind = relay: sub_media through a relay
  name = "relay-a"; kind = "relay"; url = "moqt://relay:4433"; namespace = "a/b"; draft = 18
  [[lane]]                               # a relay lane of a [[publisher]]: its namespace, through one of its relays
  name = "relay-b"; kind = "relay"; url = "moqt://a:4433"; publisher = "pub"
  [[lane]]                               # several relays: sub_media --ha merges them or fails over
  name = "ha"; kind = "relay"; url = ["moqt://a:4433", "moqt://b:4433"]; ha = "failover"; namespace = "a/b"
  [[lane]]                               # kind = moqt: pub_media dials sub_media on the receiver
  name = "moqt"; kind = "moqt"; port = 4440; repair_ms = 0; msfts_packets = 348; cc = "bbr"
  subgroup_ms = 100                      # moqt lanes, optional: as [[publisher]]; repair_ms also keeps FETCH history
  deadline_ms = 500                      # moqt and relay lanes, optional: sub_media --playout-deadline
  delivery_timeout_ms = 500              # moqt and relay lanes, optional: sub_media --delivery-timeout
  arrival_log = true                     # moqt and relay lanes, optional: sub_media --arrival-log under arrival/
  [[lane]]                               # kind = srt: an SRT caller to a listener on the receiver
  name = "srt-500"; kind = "srt"; port = 4442; latency_ms = 450; rtt_ms = 60
  budget_ms = 500                        # any lane, optional: scored at this budget only (default: every budget);
                                         # SRT plays latency_ms after the sender, so leave room for the path
  label = "SRT, direct"                  # any lane, optional: the dashboard's name for it (default: name)
  detail = "latency 450 ms"              # any lane, optional: a one-line subtitle
  paused = true                          # any lane, optional: not deployed or scored; the dashboard shows its place
  baseline = "moqt-tuned"                # any lane, optional: a reference for that lane; the dashboard shows it
                                         # there and apart, not in the main rows
"""
from dataclasses import dataclass, field
from pathlib import Path
import re
import tomllib

KINDS = ('relay', 'moqt', 'srt')
HA_MODES = ('merge', 'failover')
LOG_LEVELS = ('trace', 'debug', 'info', 'warning', 'error')
RELAY_BUFFERS = (100, 200, 300, 500, 1000)   # sub_media --analyze's playout buffers
BUDGETS = (150, 200, 300, 500)
RESERVED = ('source', 'fan', 'clock', 'busy', 'rollup', 'web')   # unit names
NAME = re.compile(r'^[a-z0-9][a-z0-9-]*$')
TEXT_MAX = {'label': 48, 'detail': 120, 'path': 120}


class SpecError(ValueError):
    pass


@dataclass
class Host:
    ssh: str
    dir: str
    python: str
    srt: str = ''
    address: str = ''
    cpus: str = ''
    web_port: int = 8088
    source: str = ''
    source_stop: str = ''
    source_port: int = 5000
    mux_bps: int = 20_000_000
    clock_port: int = 0
    busy: str = ''


@dataclass
class Publisher:
    name: str
    url: str | list = ''
    draft: int = 18
    msfts_packets: int = 348
    cc: str = 'bbr'
    subgroup_ms: int = 0
    log_level: str = 'warning'


@dataclass
class Lane:
    name: str
    kind: str
    url: str | list = ''
    ha: str = ''
    namespace: str = ''
    draft: int = 18
    port: int = 0
    buffers: list = field(default_factory=list)
    repair_ms: int = 0
    msfts_packets: int = 348
    cc: str = 'bbr'
    latency_ms: int = 0
    rtt_ms: int = 0
    budget_ms: int = 0
    label: str = ''
    detail: str = ''
    publisher: str = ''
    paused: bool = False
    baseline: str = ''
    subgroup_ms: int = 0
    deadline_ms: int = 0
    delivery_timeout_ms: int = 0
    log_level: str = 'warning'
    arrival_log: bool = False


@dataclass
class Monitor:
    name: str
    receiver: Host
    sender: Host | None
    lanes: list
    path: str = ''
    budgets: list = field(default_factory=lambda: list(BUDGETS))
    publishers: list = field(default_factory=list)
    paused: list = field(default_factory=list)
    order: list = field(default_factory=list)   # every lane's name, paused ones included, in the spec's order

    def p2p(self):
        return [lane for lane in self.lanes if lane.kind != 'relay']

    def needs_sender(self):
        return bool(self.p2p() or self.publishers)

    def clock(self):
        """True when the sender stamps its source for the receiver."""
        return bool(self.receiver.clock_port and self.needs_sender())


def host(d, role):
    for key in ('ssh', 'dir', 'python'):
        if not d.get(key):
            raise SpecError(f'[{role}] needs {key}')
    known = set(Host.__dataclass_fields__)
    extra = set(d) - known
    if extra:
        raise SpecError(f'[{role}]: unknown keys {sorted(extra)}')
    h = Host(**d)
    if not h.address:
        h.address = h.ssh.rpartition('@')[2]
    return h


def ms(where, key, v):
    if not isinstance(v, int) or v < 0:
        raise SpecError(f'{where}: {key} is ms, 0 or more')


def log_level(where, v):
    if v not in LOG_LEVELS:
        raise SpecError(f'{where}: log_level is one of {", ".join(LOG_LEVELS)}')


def text(where, key, v):
    """A one-line display string of at most TEXT_MAX[key] characters."""
    if not isinstance(v, str) or '\n' in v or len(v) > TEXT_MAX[key]:
        raise SpecError(f'{where}: {key} is one line of at most {TEXT_MAX[key]} characters')
    return v.strip()


def lane(d):
    name, kind = d.get('name', ''), d.get('kind', '')
    if not NAME.match(name):
        raise SpecError(f'lane name {name!r}: lower case letters, digits and -')
    if kind not in KINDS:
        raise SpecError(f'lane {name}: kind is one of {", ".join(KINDS)}')
    extra = set(d) - set(Lane.__dataclass_fields__)
    if extra:
        raise SpecError(f'lane {name}: unknown keys {sorted(extra)}')
    ln = Lane(**d)
    ln.label, ln.detail = text(f'lane {name}', 'label', ln.label), text(f'lane {name}', 'detail', ln.detail)
    if kind == 'relay':
        if not ln.url or bool(ln.namespace) == bool(ln.publisher):
            raise SpecError(f'lane {name}: a relay lane needs url, and namespace or publisher')
        several = isinstance(ln.url, list) and len(ln.url) > 1
        if several != bool(ln.ha) or (ln.ha and ln.ha not in HA_MODES):
            raise SpecError(f'lane {name}: several urls need ha = "merge" or "failover", and ha needs several urls')
        ln.buffers = list(RELAY_BUFFERS)
    else:
        if not 0 < ln.port < 65536:
            raise SpecError(f'lane {name}: needs the receiver UDP port')
    if kind == 'moqt' and ln.buffers:
        raise SpecError(f'lane {name}: a moqt lane takes no buffers; it is scored at the budgets')
    if kind == 'srt':
        if ln.latency_ms <= 0:
            raise SpecError(f'lane {name}: an srt lane needs latency_ms')
        ln.buffers = [ln.latency_ms]
        if ln.budget_ms and ln.latency_ms >= ln.budget_ms:
            raise SpecError(f'lane {name}: latency_ms must be below budget_ms, which also covers the path')
    if ln.budget_ms < 0:
        raise SpecError(f'lane {name}: budget_ms is positive ms')
    if not isinstance(ln.paused, bool):
        raise SpecError(f'lane {name}: paused is true or false')
    for key in ('subgroup_ms', 'deadline_ms', 'delivery_timeout_ms', 'repair_ms'):
        ms(f'lane {name}', key, getattr(ln, key))
    log_level(f'lane {name}', ln.log_level)
    if kind == 'srt' and (ln.deadline_ms or ln.delivery_timeout_ms or ln.repair_ms or ln.arrival_log
                          or ln.log_level != 'warning'):
        raise SpecError(f'lane {name}: deadline_ms, delivery_timeout_ms, repair_ms, arrival_log and log_level '
                        'are sub_media options, for moqt and relay lanes')
    if ln.subgroup_ms and kind != 'moqt':
        raise SpecError(f'lane {name}: subgroup_ms is a sender option: on a moqt lane or a [[publisher]]')
    return ln


def urls(u):
    return u if isinstance(u, list) else [u]


def publisher(d):
    name = d.get('name', '')
    if not NAME.match(name):
        raise SpecError(f'publisher name {name!r}: lower case letters, digits and -')
    extra = set(d) - set(Publisher.__dataclass_fields__)
    if extra:
        raise SpecError(f'publisher {name}: unknown keys {sorted(extra)}')
    pub = Publisher(**d)
    if not pub.url:
        raise SpecError(f'publisher {name}: needs url')
    ms(f'publisher {name}', 'subgroup_ms', pub.subgroup_ms)
    log_level(f'publisher {name}', pub.log_level)
    pub.url = urls(pub.url)
    return pub


def budgets(v):
    if not isinstance(v, list) or not v or not all(isinstance(x, int) and x > 0 for x in v):
        raise SpecError('budgets: a list of positive ms')
    return sorted(set(v))


def load(path):
    path = Path(path)
    d = tomllib.loads(path.read_text())
    lanes = [lane(x) for x in d.get('lane', [])]
    pubs = [publisher(x) for x in d.get('publisher', [])]
    if not any(not x.paused for x in lanes):
        raise SpecError(f'{path}: no [[lane]] that is not paused')
    names = [x.name for x in lanes]
    if len(set(names)) != len(names):
        raise SpecError(f'{path}: lane names repeat')
    taken = set(names) & set(RESERVED) or {x.name for x in pubs} & (set(names) | set(RESERVED))
    if taken:
        raise SpecError(f'{path}: names {sorted(taken)} are taken (by a unit or a lane)')
    ports = [x.port for x in lanes if x.port]
    if len(set(ports)) != len(ports):
        raise SpecError(f'{path}: lane ports repeat')
    if len({x.name for x in pubs}) != len(pubs):
        raise SpecError(f'{path}: publisher names repeat')
    by_name = {x.name: x for x in pubs}
    for x in lanes:
        if x.baseline and (x.baseline == x.name or x.baseline not in names):
            raise SpecError(f'lane {x.name}: baseline names another lane')
        if x.publisher and (x.publisher not in by_name or not set(urls(x.url)) <= set(by_name[x.publisher].url)):
            raise SpecError(f'lane {x.name}: publisher {x.publisher!r} is not a [[publisher]] with its url')
    sender = host(d['sender'], 'sender') if 'sender' in d else None
    p2p = [x for x in lanes if x.kind != 'relay']
    if (p2p or pubs) and sender is None:
        raise SpecError(f'{path}: moqt and srt lanes and publishers need [sender]')
    if (p2p or pubs) and not sender.source:
        raise SpecError(f'{path}: [sender] needs source')
    if any(x.kind == 'srt' for x in lanes) and not (sender.srt and d['receiver'].get('srt')):
        raise SpecError(f'{path}: srt lanes need srt on [receiver] and [sender]')
    name = d.get('name') or path.name.split('.')[0]
    if not NAME.match(name):
        raise SpecError(f'monitor name {name!r}: lower case letters, digits and -')
    rx = host(d['receiver'], 'receiver')
    if rx.clock_port and (rx.clock_port in ports or not 0 < rx.clock_port < 65536):
        raise SpecError(f'{path}: clock_port is a UDP port no lane uses')
    if sender is not None and sender.busy and not rx.clock_port:
        raise SpecError(f'{path}: [sender] busy reports over the clock link: it needs [receiver] clock_port')
    scored = budgets(d.get('budgets', list(BUDGETS)))
    for x in lanes:
        if x.budget_ms and x.budget_ms not in scored:
            raise SpecError(f'lane {x.name}: budget_ms {x.budget_ms} is not one of budgets')
    return Monitor(name, rx, sender, [x for x in lanes if not x.paused], text(str(path), 'path', d.get('path', '')),
                   scored, pubs, [x for x in lanes if x.paused], names)
