"""Source fixtures: synthetic CBR transport streams, encoded once and paced on their PCR by TSDuck.

The primary tier is 1080p25 MPEG-2 at 17 Mb/s with MPEG-1 Layer II audio in a 20 Mb/s null-padded
multiplex: 1 s closed GOP, PAT/PMT every 100 ms, PCR every 20 ms. The H.264 tier has the same
structure for lanes that repackage H.264 (LOC). The 30 fps H.264 tiers have a 2 s GOP at the bitrates
of 720p and 1080p distribution video.

A file source is a recorded TS a suite declares by name, file and sha256. It is never encoded: it
must already be in the sources folder with that digest. It plays once from a scheduled anchor on
CLOCK_MONOTONIC: tsp starts first on a FIFO, regulating at the file's constant mux_bps rather than on
its PCRs, and a feeder writes the file into it at the anchor, then null packets as a CBR mux would
keep sending. With warmup_s set, the feeder also sends one datagram of the file's first PAT and PMT
plus nulls that long before the anchor, for publishers that wait for their input's program before
connecting; taps do not count a PAT/PMT/null-only datagram as the stream's start.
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
    fps: int = 25
    gop: int = 25

    def ffmpeg_args(self, seconds):
        """FFmpeg arguments that write the tier for `seconds` to stdout as MPEG-TS."""
        v = (['-c:v', 'mpeg2video'] if self.codec == 'mpeg2v'
             else ['-c:v', 'libx264', '-preset', 'veryfast', '-x264-params', 'nal-hrd=cbr:force-cfr=1',
                   '-keyint_min', str(self.gop), '-sc_threshold', '0'])
        a = ['-c:a', 'mp2', '-b:a', '192k'] if self.audio == 'mp2' else ['-c:a', 'aac', '-b:a', '192k']
        return ['-hide_banner', '-nostdin', '-f', 'lavfi', '-i', f'testsrc2=size={self.size}:rate={self.fps}',
                '-f', 'lavfi', '-i', 'sine=f=1000:sample_rate=48000', '-t', str(int(seconds)), *v,
                '-b:v', f'{self.video_k}k', '-maxrate', f'{self.video_k}k', '-minrate', f'{self.video_k}k',
                '-bufsize', '6000k', '-g', str(self.gop), '-bf', '0', *a, '-muxrate', str(self.mux_bps),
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
    Tier('h264-720p30', 'h264', '1280x720', 1800, 2_200_000, audio='aac', fps=30, gop=60),
    Tier('h264-1080p30', 'h264', '1920x1080', 3700, 4_300_000, audio='aac', fps=30, gop=60),
)}


CODECS = ('mpeg2v', 'h264', 'hevc')
FILE_SOURCE_KEYS = {'file', 'sha256', 'codec', 'mux_bps', 'warmup_s'}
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
    warmup_s: float = 0.0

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
        warm = data.get('warmup_s', 0)
        if not (isinstance(warm, (int, float)) and not isinstance(warm, bool) and 0 <= warm <= 2.5):
            raise config.ConfigError(f'{at}: warmup_s is 0 (off) to 2.5 s')
        out[name] = FileSource(name, f, digest, codec, mux, warmup_s=float(warm))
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


# The feeder: argv = anchor (CLOCK_MONOTONIC s), file, FIFO, log JSON, group, port, warm-up s. It opens the
# FIFO as tsp opens it; with a warm-up it sends the PAT/PMT datagram to the group that long before the
# anchor; at the anchor it writes the file, then TAIL_NULLS null packets, into the FIFO.
FEED_PY = r'''
import json, os, socket, sys, time
anchor, path, fifo, log, host, port, warm = sys.argv[1:8]
anchor, port, warm = float(anchor), int(port), float(warm)
TAIL_NULLS = 350
NULL = b'\x47\x1f\xff\x10' + b'\xff' * 184
src = open(path, 'rb')
head = src.read(1 << 20)


def until(t):
    while (left := t - time.monotonic()) > 0:
        time.sleep(left)


def psi(data):
    """The first PAT and its first program's PMT, or None."""
    pkts = [data[i:i + 188] for i in range(0, len(data) - 187, 188)]
    pid = lambda p: ((p[1] & 0x1F) << 8) | p[2]
    pat = next((p for p in pkts if pid(p) == 0), None)
    if pat is None:
        return None
    o = 5 + pat[4]
    end = o + 3 + (((pat[o + 1] & 0x0F) << 8) | pat[o + 2]) - 4
    progs = [((pat[i + 2] & 0x1F) << 8) | pat[i + 3] for i in range(o + 8, end, 4) if pat[i] << 8 | pat[i + 1]]
    pmt = next((p for p in pkts if progs and pid(p) == progs[0]), None)
    return pat + pmt if pmt else None


out = os.open(fifo, os.O_WRONLY)
sent_warm = None
if warm > 0 and (p := psi(head)):
    until(anchor - warm)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
    sock.sendto(p + NULL * 5, (host, port))
    sent_warm = time.monotonic() - anchor
until(anchor)
t, r, n = time.monotonic(), time.time(), 0


def write(buf):
    view = memoryview(buf)
    while view:
        view = view[os.write(out, view):]


buf = head
while buf:
    write(buf)
    n += len(buf)
    buf = src.read(1 << 16)
write(NULL * TAIL_NULLS)
os.close(out)
with open(log, 'w') as f:
    json.dump(dict(anchor=anchor, start_mono=t, start_real=r, late_ms=round((t - anchor) * 1e3, 3), bytes=n,
                   tail_nulls=TAIL_NULLS, warmup_s=round(sent_warm, 6) if sent_warm is not None else None,
                   end_mono=time.monotonic()), f)
'''
FIFO = '/tmp/source.ts'


def play_cmd(name, anchor, mux_bps, warmup_s=0.0, dest=(GROUP_IN, PORT_IN)):
    """Play /sources/<name> once from the anchor: tsp on a FIFO at the constant mux rate, the feeder writing it."""
    args = ' '.join(shlex.quote(str(a)) for a in (repr(anchor), f'/sources/{name}', FIFO, '/out/source-feed.json',
                                                    dest[0], dest[1], warmup_s))
    return (f'mkfifo {FIFO} && {{ {tsp_cmd(FIFO, f"{dest[0]}:{dest[1]}", bitrate=mux_bps)} & '
            f'python3 -c {shlex.quote(FEED_PY)} {args}; wait; }}')


def scan_text(text):
    """The scan's JSON from a command's output (its last line)."""
    return json.loads(text.strip().splitlines()[-1])


def tsp_cmd(path, dest=f'{GROUP_IN}:{PORT_IN}', bitrate=None):
    """Pace a TS file or FIFO to the source group in 7-packet datagrams: on its PCRs, or at a constant bitrate."""
    pace = f'--bitrate {int(bitrate)} --packet-burst 7' if bitrate else '--pcr-synchronous'
    return (f'tsp --buffer-size-mb 1 -I file {path} -P regulate {pace} '
            f'-O ip --packet-burst 7 --ttl 1 {dest}')
