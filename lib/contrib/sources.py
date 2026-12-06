"""Source fixtures: synthetic CBR transport streams, encoded once and paced on their PCR by TSDuck.

The primary tier is 1080p25 MPEG-2 at 17 Mb/s with MPEG-1 Layer II audio in a 20 Mb/s null-padded
multiplex: 1 s closed GOP, PAT/PMT every 100 ms, PCR every 20 ms. The H.264 tier has the same
structure for lanes that repackage H.264 (LOC).

A file source is a recorded TS a suite declares by name, file and sha256. It is never encoded: it
must already be in the sources folder with that digest. It plays once on a fixed cadence: datagram k
(7 TS) leaves at anchor + k x 1316 B / mux_bps on CLOCK_MONOTONIC. PRELUDE_LEAD_S before the anchor
one datagram of the file's first PAT and PMT plus nulls lets a publisher that probes its input
connect before the stream starts; taps do not count it as the stream's start.
"""
from dataclasses import dataclass
import json
import re
import shlex

import config

GROUP_IN = '239.79.0.1'
PORT_IN = 5000


@dataclass(frozen=True)
class Tier:
    name: str
    codec: str
    size: str
    video_k: int
    mux_bps: int
    audio: str = 'mp2'

    def ffmpeg_args(self, seconds):
        """FFmpeg arguments that write the tier for `seconds` to stdout as MPEG-TS."""
        v = (['-c:v', 'mpeg2video'] if self.codec == 'mpeg2v'
             else ['-c:v', 'libx264', '-preset', 'veryfast', '-x264-params', 'nal-hrd=cbr:force-cfr=1',
                   '-keyint_min', '25', '-sc_threshold', '0'])
        a = ['-c:a', 'mp2', '-b:a', '192k'] if self.audio == 'mp2' else ['-c:a', 'aac', '-b:a', '192k']
        return ['-hide_banner', '-nostdin', '-f', 'lavfi', '-i', f'testsrc2=size={self.size}:rate=25',
                '-f', 'lavfi', '-i', 'sine=f=1000:sample_rate=48000', '-t', str(int(seconds)), *v,
                '-b:v', f'{self.video_k}k', '-maxrate', f'{self.video_k}k', '-minrate', f'{self.video_k}k',
                '-bufsize', '6000k', '-g', '25', '-bf', '0', *a, '-muxrate', str(self.mux_bps),
                '-mpegts_service_id', '1', '-pat_period', '0.1', '-pcr_period', '20', '-f', 'mpegts']

    @property
    def pps(self):
        """1316-byte datagrams per second."""
        return self.mux_bps / (1316 * 8)

    def file(self, seconds):
        return f'{self.name}-{int(seconds)}s.ts'


TIERS = {t.name: t for t in (
    Tier('mpeg2-20m', 'mpeg2v', '1920x1080', 17000, 20_000_000),
    Tier('mpeg2-8m', 'mpeg2v', '1280x720', 6500, 8_000_000),
    Tier('mpeg2-40m', 'mpeg2v', '1920x1080', 36000, 40_000_000),
    Tier('h264-20m', 'h264', '1920x1080', 17000, 20_000_000, audio='aac'),
)}


CODECS = ('mpeg2v', 'h264', 'hevc')
FILE_SOURCE_KEYS = {'file', 'sha256', 'codec', 'mux_bps'}
PCR_WRAP = (1 << 33) * 300


@dataclass(frozen=True)
class FileSource:
    """A recorded TS; mux_bps from the suite or, when left out, measured from its PCRs on resolve."""
    name: str
    filename: str
    sha256: str
    codec: str = 'mpeg2v'
    mux_bps: int = None
    mux_from: str = 'config'
    size: int = None
    duration_s: float = None

    @property
    def pps(self):
        return self.mux_bps / (1316 * 8)

    def file(self, seconds=None):
        return self.filename


def parse_file_sources(where, table):
    """{name: FileSource} from a suite's [file_source.<name>] tables."""
    out = {}
    for name, data in (table or {}).items():
        at = f'{where}.{name}'
        if not isinstance(data, dict):
            raise config.ConfigError(f'{at}: a file source is a table')
        config.only_keys(at, data, FILE_SOURCE_KEYS)
        if name in TIERS:
            raise config.ConfigError(f'{at}: {name} is a synthetic tier')
        f = data.get('file')
        if not (isinstance(f, str) and re.fullmatch(r'[A-Za-z0-9._-]+', f) and not f.startswith('.')):
            raise config.ConfigError(f'{at}: file is a file name in the sources folder')
        digest = data.get('sha256')
        if not (isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest)):
            raise config.ConfigError(f'{at}: sha256 is the file\'s SHA-256, 64 lowercase hex digits')
        codec = data.get('codec', 'mpeg2v')
        if codec not in CODECS:
            raise config.ConfigError(f'{at}: codec is one of {", ".join(CODECS)}')
        mux = data.get('mux_bps')
        if mux is not None and not (isinstance(mux, int) and not isinstance(mux, bool) and 100_000 <= mux <= 1_000_000_000):
            raise config.ConfigError(f'{at}: mux_bps is the multiplex rate in bit/s; leave it out to measure it from the PCRs')
        out[name] = FileSource(name, f, digest, codec, mux)
    return out


# Prints {packets, pcr_pid, first_pcr, last_pcr, first_pkt, last_pkt} of the TS file argv[1]: the first PID
# that carries a PCR, and its first and last PCRs (27 MHz) with their packet indices.
SCAN_PY = r'''
import json, sys
pid = first = last = None
n = first_pkt = last_pkt = 0
with open(sys.argv[1], 'rb') as f:
    while True:
        p = f.read(188)
        if len(p) < 188:
            break
        if p[0] == 0x47 and p[3] & 0x20 and p[4] >= 7 and p[5] & 0x10:
            this = ((p[1] & 0x1f) << 8) | p[2]
            if pid is None:
                pid = this
            if this == pid:
                b = p[6:12]
                pcr = ((b[0] << 25) | (b[1] << 17) | (b[2] << 9) | (b[3] << 1) | (b[4] >> 7)) * 300 + (((b[4] & 1) << 8) | b[5])
                if first is None:
                    first, first_pkt = pcr, n
                last, last_pkt = pcr, n
        n += 1
print(json.dumps(dict(packets=n, pcr_pid=pid, first_pcr=first, last_pcr=last, first_pkt=first_pkt, last_pkt=last_pkt)))
'''


def scan_cmd(image, folder, name):
    """Shell that runs SCAN_PY over a file in the sources folder, in the tools image."""
    return (f'docker run --rm --network none -v {shlex.quote(folder)}:/sources:ro --entrypoint python3 '
            f'{shlex.quote(image)} -c {shlex.quote(SCAN_PY)} /sources/{shlex.quote(name)}')


def mux_from_scan(scan):
    """The multiplex rate in bit/s between a scan's first and last PCR."""
    span = ((scan.get('last_pcr') or 0) - (scan.get('first_pcr') or 0)) % PCR_WRAP
    pkts = (scan.get('last_pkt') or 0) - (scan.get('first_pkt') or 0)
    if scan.get('pcr_pid') is None or span <= 0 or pkts <= 0:
        raise ValueError('no PCR span to measure the multiplex rate from')
    return int(round(pkts * 188 * 8 * 27_000_000 / span))


# The pacer: argv = anchor (CLOCK_MONOTONIC s), file, group, port, mux_bps, prelude lead s, log JSON.
# Null datagrams follow the file on the same cadence, so a packager holding a partial object completes it.
PACE_PY = r'''
import json, socket, sys, time
anchor, path, host, port, bps, lead, log = sys.argv[1:8]
anchor, port, bps, lead = float(anchor), int(port), int(bps), float(lead)
TRAILER = 50
data = open(path, 'rb').read()
data = data[:len(data) // 188 * 188]


def pid(i):
    return ((data[i + 1] & 0x1F) << 8) | data[i + 2]


def first(want):
    return next((i for i in range(0, len(data), 188) if pid(i) == want), None)


prelude = None
pat = first(0)
if pat is not None:
    o = pat + 5 + data[pat + 4]
    end = o + 3 + (((data[o + 1] & 0x0F) << 8) | data[o + 2]) - 4
    progs = [((data[i + 2] & 0x1F) << 8) | data[i + 3] for i in range(o + 8, end, 4) if data[i] << 8 | data[i + 1]]
    pmt = first(progs[0]) if progs else None
    if pmt is not None:
        prelude = data[pat:pat + 188] + data[pmt:pmt + 188] + (b'\x47\x1f\xff\x10' + b'\xff' * 184) * 5
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
step = 7 * 188 * 8 / bps


def until(t):
    while (left := t - time.monotonic()) > 0:
        time.sleep(left)


if lead > 0 and prelude:
    until(anchor - lead)
    sock.sendto(prelude, (host, port))
until(anchor)
t0, r0 = time.monotonic(), time.time()
late = []
for k, i in enumerate(range(0, len(data), 7 * 188)):
    due = anchor + k * step
    now = time.monotonic()
    if due > now:
        time.sleep(due - now)
        now = time.monotonic()
    sock.sendto(data[i:i + 7 * 188], (host, port))
    late.append(now - due)
null = b'\x47\x1f\xff\x10' + b'\xff' * 184
for j in range(TRAILER):
    until(anchor + (k + 1 + j) * step)
    sock.sendto(null * 7, (host, port))
late.sort()
q = lambda f: round(late[min(len(late) - 1, int(f * len(late)))] * 1e3, 3)
with open(log, 'w') as f:
    json.dump(dict(anchor=anchor, start_mono=t0, start_real=r0, late_ms=round((t0 - anchor) * 1e3, 3), bytes=len(data),
                   datagrams=len(late), trailer_datagrams=TRAILER, step_us=round(step * 1e6, 3), prelude_lead_s=lead if prelude else 0,
                   send_late_ms=dict(p50=q(0.5), p99=q(0.99), max=q(1.0)), end_mono=time.monotonic()), f)
'''
PRELUDE_LEAD_S = 2.0


def play_cmd(name, anchor, mux_bps, dest=(GROUP_IN, PORT_IN)):
    """Play /sources/<name> once on a fixed cadence from the anchor, with the PAT/PMT prelude ahead of it."""
    args = ' '.join(shlex.quote(str(a)) for a in (repr(anchor), f'/sources/{name}', dest[0], dest[1], int(mux_bps),
                                                    PRELUDE_LEAD_S, '/out/source-feed.json'))
    return f'python3 -c {shlex.quote(PACE_PY)} {args}'


def scan_text(text):
    """The scan's JSON from a command's output (its last line)."""
    return json.loads(text.strip().splitlines()[-1])


def tsp_cmd(path, dest=f'{GROUP_IN}:{PORT_IN}'):
    """Pace a TS file or FIFO on its PCR to the source group in 7-packet datagrams."""
    return (f'tsp --buffer-size-mb 1 -I file {path} -P regulate --pcr-synchronous '
            f'-O ip --packet-burst 7 --ttl 1 {dest}')
