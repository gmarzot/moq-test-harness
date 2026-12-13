#!/usr/bin/env python3
"""TS tap: timestamps every datagram (kernel receive time, on CLOCK_MONOTONIC) on one or more UDP
ports, or every read of stdin, and logs PCRs, video frames, output gaps and per-second counts.
--clock real keeps wall-clock stamps, to match another process's wall-clock log.

  tstap.py --udp NAME=GROUP:PORT [...] --out DIR [--frames] [--hash] [--gap-ms 50] [--duration S] [--capture NAME ...]
           [--notify NAME=HOST:PORT] [--clock real --daily]
  tstap.py --stdin NAME --annexb --out DIR      (an H.264 elementary-stream pipe)

Files per NAME in DIR: NAME-pcr.csv (pid,pcr,t_ns, n = non-null packets so far), NAME-frames.csv, NAME-gaps.csv (t_before_ns,
t_after_ns), NAME-sec.csv and NAME-summary.json, written on SIGINT, SIGTERM or at --duration.
--capture NAME also keeps ts-NAME.ts, every byte received in order, and ts-NAME.times, one 12-byte
record per datagram or read: little-endian int64 receive time (ns, the tap's clock) and uint32 length.
--notify sends the receive time of NAME's first datagram (CLOCK_MONOTONIC ns, as text) to HOST:PORT.
--daily (with --clock real) goes on in a new DIR beside DIR, named for the UTC day (%Y%m%dT000000Z), at the
first datagram of each day, with the files closed and the summary written in the old one.
"""
import argparse
import json
import os
import select
import signal
import socket
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tslib  # noqa: E402

SO_TIMESTAMPNS = 35
CAPTURE_RECORD = struct.Struct('<qI')


class Sink:
    def __init__(self, name, out, frames, hashes, gap_ms, annexb=False, form='vcl', capture=False,
                 on_first=None, daily=False):
        self.name = name
        self.on_first, self.capture, self.daily = on_first, capture, daily
        self.open(out)
        self.gap_ns = int(gap_ms * 1e6)
        on_frame = self.frame if (frames or annexb) else None
        self.dmx = None if annexb else tslib.Demux(on_pcr=self.pcr, on_frame=on_frame, frames=frames, hashes=hashes,
                                                     form=form)
        self.annexb = tslib.AnnexB(self.frame) if annexb else None
        self.first = self.last = None
        self.datagrams = self.bytes = 0
        self.max_gap_ns = 0
        self.sec, self.sec_counts = None, [0, 0, 0, 0, 0]

    def open(self, out):
        name, self.out = self.name, out
        os.makedirs(out, exist_ok=True)
        self.f_ts = self.f_tm = None
        if self.capture:
            self.f_ts = open(os.path.join(out, f'ts-{name}.ts'), 'wb', buffering=1 << 20)
            self.f_tm = open(os.path.join(out, f'ts-{name}.times'), 'wb', buffering=1 << 16)
        self.f_pcr = open(os.path.join(out, f'{name}-pcr.csv'), 'w', buffering=1 << 16)
        self.f_pcr.write('pid,pcr,t_ns,n\n')
        self.f_fr = open(os.path.join(out, f'{name}-frames.csv'), 'w', buffering=1 << 16)
        self.f_fr.write('pts,key,size,t_first_ns,t_last_ns,broken,hash\n')
        self.f_gap = open(os.path.join(out, f'{name}-gaps.csv'), 'w', buffering=1)
        self.f_gap.write('t_before_ns,t_after_ns\n')
        self.f_sec = open(os.path.join(out, f'{name}-sec.csv'), 'w', buffering=1)
        self.f_sec.write('t_s,datagrams,bytes,packets,nulls,cc_errors\n')

    def pcr(self, pid, pcr, t):
        d = self.dmx
        self.f_pcr.write(f'{pid},{pcr},{t},{d.packets - d.nulls}\n')

    def frame(self, r):
        self.f_fr.write(f"{r['pts']},{r['key']},{r['size']},{r['t_first']},{r['t_last']},{r['broken']},{r['hash']}\n")

    def psi_only(self, data):
        """True for a datagram of only PAT, PMT or null packets."""
        pids = {((data[i + 1] & 0x1F) << 8) | data[i + 2] for i in range(0, len(data) - 187, 188) if data[i] == 0x47}
        return bool(pids) and pids <= {0, 0x1FFF, self.dmx.pmt_pid}

    def take(self, data, t):
        dmx = self.dmx
        before = (dmx.packets, dmx.nulls, sum(dmx.cc_errors.values())) if dmx is not None else None
        fed = False
        if self.first is None and dmx is not None:
            # A PSI-only datagram ahead of the stream (a publisher's warm-up) is captured, not its start.
            dmx.feed(data, t)
            fed = True
            if self.psi_only(data):
                if self.f_ts is not None:
                    self.f_ts.write(data)
                    self.f_tm.write(CAPTURE_RECORD.pack(t, len(data)))
                return
        if self.last is not None:
            gap = t - self.last
            if gap >= self.gap_ns:
                self.f_gap.write(f'{self.last},{t}\n')
            self.max_gap_ns = max(self.max_gap_ns, gap)
        else:
            self.first = t
            if self.on_first is not None:
                self.on_first(t)
        self.last = t
        self.datagrams += 1
        self.bytes += len(data)
        if self.f_ts is not None:
            self.f_ts.write(data)
            self.f_tm.write(CAPTURE_RECORD.pack(t, len(data)))
        sec = t // 1_000_000_000
        if sec != self.sec:
            self.flush_sec()
            if self.daily and self.sec is not None and sec // 86400 != self.sec // 86400:
                self.close_files()
                self.open(os.path.join(os.path.dirname(os.path.abspath(self.out)),
                                       time.strftime('%Y%m%dT000000Z', time.gmtime(sec))))
            self.sec = sec
        if self.annexb is not None:
            self.annexb.feed(data, t)
            self.sec_counts[0] += 1
            self.sec_counts[1] += len(data)
            return
        if not fed:
            dmx.feed(data, t)
        c = self.sec_counts
        c[0] += 1
        c[1] += len(data)
        c[2] += dmx.packets - before[0]
        c[3] += dmx.nulls - before[1]
        c[4] += sum(dmx.cc_errors.values()) - before[2]

    def flush_sec(self):
        if self.sec is not None:
            self.f_sec.write(f'{self.sec},' + ','.join(map(str, self.sec_counts)) + '\n')
        self.sec_counts = [0, 0, 0, 0, 0]

    def close(self):
        self.flush_sec()
        if self.dmx is not None:
            self.dmx.flush()
        if self.annexb is not None:
            self.annexb.close()
        self.close_files()

    def close_files(self):
        summary = dict(name=self.name, first_ns=self.first, last_ns=self.last, datagrams=self.datagrams,
                       bytes=self.bytes, max_gap_ms=round(self.max_gap_ns / 1e6, 3))
        if self.dmx is not None:
            d = self.dmx
            summary.update(packets=d.packets, nulls=d.nulls, tei=d.tei, sync_losses=d.sync_losses,
                           cc_errors={str(k): v for k, v in d.cc_errors.items()},
                           pid_counts={str(k): v for k, v in d.counts.items()},
                           video_pid=d.video_pid, video_codec=d.video_codec, pcr_pid=d.pcr_pid,
                           streams={str(k): v for k, v in d.streams.items()})
        if self.f_ts is not None:
            summary['capture'] = dict(ts=f'ts-{self.name}.ts', times=f'ts-{self.name}.times')
        for f in (self.f_pcr, self.f_fr, self.f_gap, self.f_sec, self.f_ts, self.f_tm):
            if f is not None:
                f.close()
        with open(os.path.join(self.out, f'{self.name}-summary.json'), 'w') as f:
            json.dump(summary, f, indent=1)


def notifier(dest, real):
    """Sends a receive time (real: on CLOCK_REALTIME) to HOST:PORT as CLOCK_MONOTONIC ns."""
    host, _, port = dest.rpartition(':')
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def send(t):
        mono = t - (time.time_ns() - time.monotonic_ns()) if real else t
        try:
            sock.sendto(str(mono).encode(), (host, int(port)))
        except OSError as e:
            print(f'notify {dest}: {e}', file=sys.stderr)
    return send


def udp_socket(spec):
    host, _, port = spec.rpartition(':')
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
    s.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
    first = int(host.split('.')[0]) if host and host[0].isdigit() else 0
    if 224 <= first <= 239:
        s.bind((host, int(port)))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                     struct.pack('4s4s', socket.inet_aton(host), socket.inet_aton('0.0.0.0')))
    else:
        s.bind((host or '0.0.0.0', int(port)))
    return s


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--udp', action='append', default=[], metavar='NAME=HOST:PORT')
    p.add_argument('--stdin', metavar='NAME')
    p.add_argument('--annexb', action='store_true', help='stdin carries H.264 Annex B, not TS')
    p.add_argument('--out', required=True)
    p.add_argument('--frames', action='store_true', help='log video PES records')
    p.add_argument('--hash', action='store_true', help='hash each video frame (frame matching)')
    p.add_argument('--hash-form', choices=('vcl', 'loc'), default='vcl',
                   help='vcl: slice data only; loc: the LOC object payload an aiomoqt publisher sends')
    p.add_argument('--gap-ms', type=float, default=50.0)
    p.add_argument('--duration', type=float, default=0)
    p.add_argument('--clock', choices=('mono', 'real'), default='mono')
    p.add_argument('--daily', action='store_true', help='a new DIR beside --out each UTC day (needs --clock real)')
    p.add_argument('--capture', action='append', default=[], metavar='NAME',
                   help='keep the bytes and receive times of this tap (ts-NAME.ts, ts-NAME.times)')
    p.add_argument('--notify', default='', metavar='NAME=HOST:PORT',
                   help="send the time of this tap's first datagram there")
    a = p.parse_args(argv)
    real = a.clock == 'real'
    if a.daily and not real:
        p.error('--daily needs --clock real')
    notify, _, dest = a.notify.partition('=')
    os.makedirs(a.out, exist_ok=True)
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))
    end = time.monotonic() + a.duration if a.duration else None
    sinks = []
    if a.stdin:
        sink = Sink(a.stdin, a.out, a.frames, a.hash, a.gap_ms, annexb=a.annexb, capture=a.stdin in a.capture,
                    daily=a.daily)
        sinks.append(sink)
        fd = sys.stdin.buffer.fileno()
        os.set_blocking(fd, False)
        while not stop and (end is None or time.monotonic() < end):
            r, _, _ = select.select([fd], [], [], 0.2)
            if r:
                try:
                    data = os.read(fd, 1 << 16)
                except BlockingIOError:
                    continue
                if not data:
                    break
                sink.take(data, time.time_ns() if real else time.monotonic_ns())
    else:
        socks = {}
        for spec in a.udp:
            name, _, addr = spec.partition('=')
            s = udp_socket(addr)
            socks[s] = Sink(name, a.out, a.frames, a.hash, a.gap_ms, form=a.hash_form, capture=name in a.capture,
                            on_first=notifier(dest, real) if name == notify else None, daily=a.daily)
        sinks = list(socks.values())
        while not stop and (end is None or time.monotonic() < end):
            r, _, _ = select.select(list(socks), [], [], 0.2)
            for s in r:
                while True:
                    try:
                        data, anc, _, _ = s.recvmsg(65536, 64, socket.MSG_DONTWAIT)
                    except BlockingIOError:
                        break
                    t = (tslib.timestamps_cmsg(anc) or time.time_ns()) if real else tslib.monotonic_of(anc)
                    socks[s].take(data, t)
    for sink in sinks:
        sink.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
