#!/usr/bin/env python3
"""The sender's source clock for the receiver: when the source's PCRs left the sender, and how far apart the
two hosts' wall clocks are.

  clock.py send --udp HOST:PORT --to HOST:PORT [--probe-s 2]   on the sender, reading a copy of the source
  clock.py serve --port PORT --out DIR                         on the receiver
  clock.py busy --cmd CMD --to HOST:PORT [--every-s 60]        on the sender: is its host busy with other work

send maps the source's PCR to the sender's wall clock as pub_media --timestamp-mapping does: a PCR's time is
the PCR plus the least arrival-minus-PCR offset of the last 5 to 10 s, and the window starts over when the
offset jumps by more than 1 s. Once a second it sends that offset; every --probe-s it sends a probe, which
serve answers at once, and then the probe's four timestamps. It also sends the source's frames for frames.py,
which serve keeps in DIR/frames. serve writes DIR/<UTC date>.jsonl:

  {"type": "pcr", "wall": s, "pid": PID, "pcr": last PCR (27 MHz), "off_us": sender wall µs - PCR µs}
  {"type": "offset", "wall": s, "theta_ms": receiver clock - sender clock, "rtt_ms": round trip less the
   receiver's turnaround}
  {"type": "busy", "wall": s, "busy": true while busy's CMD exits non-zero, "why": its first output line}

theta assumes a symmetric path; its error is at most half the round trip.
"""
import argparse
import json
import os
import select
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, '..', 'contrib')]   # deployed beside tslib, or in the repo
import frames  # noqa: E402
import tslib  # noqa: E402

TS = 188
SO_TIMESTAMPNS = 35
WINDOW_US = 5_000_000
RESET_US = 1_000_000
MAX_MSG = 1400


def addr(spec):
    host, _, port = spec.rpartition(':')
    return host, int(port)


def theta(t1, t2, t3, t4):
    """(receiver minus sender clock, round trip less turnaround), both in ms, from a probe's ns stamps."""
    return ((t2 - t1) + (t3 - t4)) / 2e6, ((t4 - t1) - (t3 - t2)) / 1e6


class SourceClock:
    """The least arrival-minus-PCR offset of the PCR PID, over this and the last WINDOW_US bucket."""

    def __init__(self):
        self.pid = self.pcr = None
        self.bucket, self.low, self.prev = -1, None, None

    def packet(self, pkt, at_us):
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        if self.pid is not None and pid != self.pid:
            return
        pcr = tslib.pcr_of(pkt)
        if pcr is None:
            return
        self.pid, self.pcr = pid, pcr
        off = at_us - pcr // 27
        bucket = at_us // WINDOW_US
        if bucket != self.bucket:
            self.prev = self.low if bucket == self.bucket + 1 else None
            self.bucket, self.low = bucket, off
        elif off < self.low:
            self.low = off
        low = self.low if self.prev is None else min(self.low, self.prev)
        if off - low > RESET_US:
            self.prev, self.low = None, off

    def offset(self):
        if self.low is None:
            return None
        return self.low if self.prev is None else min(self.low, self.prev)

    def feed(self, data, at_us):
        for i in range(0, len(data) - TS + 1, TS):
            if data[i] == 0x47 and data[i + 3] & 0x20:
                self.packet(data[i:i + TS], at_us)


def send(a):
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
    rx.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
    rx.bind(addr(a.udp))
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    tx.connect(addr(a.to))
    tx.setblocking(False)
    clock, source = SourceClock(), frames.Source(int(time.time()))
    video = tslib.Demux(on_frame=source.frame, frames=True, hashes=True)
    next_pcr = next_probe = time.monotonic()
    seq = 0
    while True:
        ready, _, _ = select.select([rx, tx], [], [], 0.2)
        if rx in ready:
            data, anc, _, _ = rx.recvmsg(65536, 64)
            t = tslib.timestamps_cmsg(anc) or time.time_ns()
            clock.feed(data, t // 1000)
            video.feed(data, t)
        if tx in ready:
            try:
                msg = tx.recv(MAX_MSG)
            except OSError:
                msg = b''
            t4 = time.time_ns()
            try:
                m = json.loads(msg)
            except ValueError:
                m = {}
            if m.get('k') == 'echo':
                out = dict(k='offset', **{n: m.get(n) for n in ('t1', 't2', 't3')}, t4=t4)
                tx.send(json.dumps(out).encode())
        now = time.monotonic()
        try:
            if now >= next_pcr:
                next_pcr += 1.0
                off = clock.offset()
                if off is not None:
                    tx.send(json.dumps(dict(k='pcr', pid=clock.pid, pcr=clock.pcr, off_us=off)).encode())
            if now >= next_probe:
                next_probe += a.probe_s
                seq += 1
                tx.send(json.dumps(dict(k='probe', id=seq, t1=time.time_ns())).encode())
            for m in source.due(now):
                tx.send(m)
        except OSError:
            pass  # the receiver is not up yet


def busy(a):
    """Run --cmd every --every-s seconds and send the result to --to, three times."""
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    while True:
        try:
            r = subprocess.run(a.cmd, shell=True, capture_output=True, text=True, timeout=a.every_s)
        except subprocess.TimeoutExpired:
            time.sleep(a.every_s)
            continue
        why = (r.stdout.strip().splitlines() or [''])[0][:120]
        msg = json.dumps(dict(k='busy', busy=r.returncode != 0, why=why)).encode()
        for _ in range(3):
            try:
                tx.sendto(msg, addr(a.to))
            except OSError:
                pass
            time.sleep(0.2)
        time.sleep(a.every_s)


class Log:
    """JSON lines in DIR/<UTC date>.jsonl, a new file each day."""

    def __init__(self, out):
        self.out, self.day, self.f = out, None, None
        os.makedirs(out, exist_ok=True)

    def write(self, row):
        day = time.strftime('%Y-%m-%d', time.gmtime(row['wall']))
        if day != self.day:
            if self.f:
                self.f.close()
            self.day, self.f = day, open(os.path.join(self.out, f'{day}.jsonl'), 'a', buffering=1)
        self.f.write(json.dumps(row, separators=(',', ':')) + '\n')


def handle(msg, t2, log, source=None):
    """The reply to send for one message, after logging what it carries; None when there is none."""
    try:
        m = json.loads(msg)
    except ValueError:
        return None
    if not isinstance(m, dict):
        return None
    k = m.get('k')
    if k == 'probe':
        return json.dumps(dict(k='echo', id=m.get('id'), t1=m.get('t1'), t2=t2, t3=time.time_ns())).encode()
    try:
        if k == 'offset':
            th, rtt = theta(int(m['t1']), int(m['t2']), int(m['t3']), int(m['t4']))
            log.write(dict(type='offset', wall=round(t2 / 1e9, 3), theta_ms=round(th, 3), rtt_ms=round(rtt, 3)))
        elif k == 'pcr':
            log.write(dict(type='pcr', wall=round(t2 / 1e9, 3), pid=int(m['pid']), pcr=int(m['pcr']),
                           off_us=int(m['off_us'])))
        elif k == 'frames' and source is not None:
            source.message(m, round(t2 / 1e9, 3))
        elif k == 'busy':
            log.write(dict(type='busy', wall=round(t2 / 1e9, 3), busy=bool(m['busy']), why=str(m.get('why', ''))[:120]))
    except (KeyError, TypeError, ValueError):
        pass
    return None


def serve(a):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
    s.bind(('0.0.0.0', a.port))
    log, source = Log(a.out), frames.SourceLog(Log(os.path.join(a.out, 'frames')))
    while True:
        msg, anc, _, peer = s.recvmsg(MAX_MSG, 64)
        reply = handle(msg, tslib.timestamps_cmsg(anc) or time.time_ns(), log, source)
        if reply:
            s.sendto(reply, peer)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='verb', required=True)
    s = sub.add_parser('send')
    s.add_argument('--udp', required=True, metavar='HOST:PORT')
    s.add_argument('--to', required=True, metavar='HOST:PORT')
    s.add_argument('--probe-s', type=float, default=2.0)
    v = sub.add_parser('serve')
    v.add_argument('--port', type=int, required=True)
    v.add_argument('--out', required=True)
    b = sub.add_parser('busy')
    b.add_argument('--cmd', required=True)
    b.add_argument('--to', required=True, metavar='HOST:PORT')
    b.add_argument('--every-s', type=float, default=60.0)
    a = p.parse_args(argv)
    return {'send': send, 'serve': serve, 'busy': busy}[a.verb](a)


if __name__ == '__main__':
    sys.exit(main())
