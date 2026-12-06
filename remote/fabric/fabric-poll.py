#!/usr/bin/env python3
"""Sample control URLs and interface counters beside a relay, as JSONL.

  fabric-poll.py [--url NAME=URL ...] [--events URL] [--netdev] [--cgroup NAME=ID ...]
                 --interval S --duration S --out PATH

A URL is http://... or http+unix://<quoted socket path>/path. Its body is
written only when it changed since its last sample. --events follows an
aiomoqt-relay's event log, one row per event. --netdev writes this
namespace's interface addresses once, then every interface's rx/tx bytes and
packets each interval. --cgroup samples a Docker container's cgroup (v2, run on
the host): CPU microseconds and anonymous memory bytes, null while it is not running.
"""
import argparse
import json
import subprocess
import time

from unixhttp import request


def fetch(url):
    status, body = request(url, timeout=2)
    return status, body if status < 400 else ''


class EventLog:
    """An aiomoqt-relay's paged event log (GET .../events?since=N), read once from its first event and again
    from the first when the relay behind it restarted."""

    def __init__(self, url):
        self.url, self.since, self.start = url, 0, None
        self.served = True

    def read(self):
        """The events since the last read; [] while the relay does not answer."""
        out = []
        while self.served:
            status, body = fetch(f'{self.url}?since={self.since}')
            if status != 200:
                # An older relay has no event log.
                self.served = status != 404
                break
            page = json.loads(body)
            if page['start_unix_ns'] != self.start:
                self.start = page['start_unix_ns']
                if self.since:
                    self.since = 0
                    continue
            out += [dict(start=self.start, event=e) for e in page['events']]
            self.since = page['next']
            if not page['events'] or self.since >= page['latest']:
                break
        return out


def netdev():
    out = {}
    with open('/proc/net/dev') as f:
        for line in f.readlines()[2:]:
            name, rest = line.split(':', 1)
            v = rest.split()
            out[name.strip()] = [int(v[0]), int(v[1]), int(v[8]), int(v[9])]
    return out


# A container's cgroup under the systemd and the cgroupfs drivers.
CGROUP_DIRS = ('/sys/fs/cgroup/system.slice/docker-{}.scope', '/sys/fs/cgroup/docker/{}')


def stat_field(path, key):
    with open(path) as f:
        return int(next(line.split()[1] for line in f if line.split()[0] == key))


def cgroup(cid):
    """[CPU microseconds, anonymous memory bytes] of a container, None while it is not running."""
    for d in CGROUP_DIRS:
        d = d.format(cid)
        try:
            return [stat_field(f'{d}/cpu.stat', 'usage_usec'), stat_field(f'{d}/memory.stat', 'anon')]
        except (OSError, StopIteration, IndexError, ValueError):
            continue
    return None


def addresses():
    text = subprocess.run(['ip', '-o', '-4', 'addr', 'show'], capture_output=True, text=True).stdout
    return {f[1]: f[3].split('/')[0] for f in (line.split() for line in text.splitlines()) if len(f) > 3}


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--url', action='append', default=[])
    p.add_argument('--events')
    p.add_argument('--netdev', action='store_true')
    p.add_argument('--cgroup', action='append', default=[])
    p.add_argument('--interval', type=float, default=1.0)
    p.add_argument('--duration', type=float, required=True)
    p.add_argument('--out', required=True)
    a = p.parse_args()
    urls = dict(u.split('=', 1) for u in a.url)
    groups = dict(c.split('=', 1) for c in a.cgroup)
    log = EventLog(a.events) if a.events else None
    last = {}
    end = time.time() + a.duration
    with open(a.out, 'a', buffering=1) as out:
        if a.netdev:
            out.write(json.dumps({'t': time.time(), 'name': 'ifaddr', 'body': addresses()}) + '\n')
        while time.time() < end:
            tick = time.time()
            for name, url in urls.items():
                t0 = time.time()
                status, body = fetch(url)
                row = {'t': t0, 'dt': time.time() - t0, 'name': name, 'status': status}
                if body != last.get(name):
                    row['body'] = body
                    last[name] = body
                out.write(json.dumps(row) + '\n')
            for row in log.read() if log else ():
                out.write(json.dumps({'t': time.time(), 'name': 'event', **row}) + '\n')
            if a.netdev:
                out.write(json.dumps({'t': time.time(), 'name': 'netdev', 'dev': netdev()}) + '\n')
            if groups:
                out.write(json.dumps({'t': time.time(), 'name': 'cgroup',
                                      'cg': {n: cgroup(cid) for n, cid in groups.items()}}) + '\n')
            time.sleep(max(0.0, a.interval - (time.time() - tick)))


if __name__ == '__main__':
    main()
