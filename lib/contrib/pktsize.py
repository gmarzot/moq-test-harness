"""Datagram sizes the sender put on the WAN, from the src captures, and when the largest size in use changed.

Seconds count from the sender's first captured datagram, its handshake."""
from collections import Counter
from pathlib import Path
import statistics

from contrib import capture

NS = capture.NS
# A size is in use when at least IN_USE_MIN datagrams and this share of them have exactly that size; path-MTU
# probes are single datagrams, each of its own size.
IN_USE_MIN = 3
SHARE_SECOND = 0.05
SHARE_RUN = 0.005
# A second with fewer datagrams (a handshake, an outage) has no size in use.
SECOND_MIN = 20
# Moves of the size in use smaller than this are not a change.
STEP_B = 8
# A change counts once the new size holds this many consecutive seconds.
HOLD_S = 2
# QUIC's starting datagram size in picoquic; a lane that never sends larger never left it.
QUIC_START_B = 1252
CHANGES_KEPT = 20


def sender_datagrams(run, link):
    """(t_ns, UDP payload bytes) of each datagram the link's src endpoint sent to its dst, from the src capture; None
    without a readable capture."""
    p = capture.opener(Path(run) / f'src{link["k"]}.pcap')
    if not p:
        return None
    src, dst = capture.ip4(link['src_ip']), capture.ip4(link['dst_ip'])
    try:
        return [(t, ulen - 8) for t, s, d, _, _, ulen, _ in capture.pcap(p) if s == src and d == dst]
    except (EOFError, OSError):
        return None


def in_use(sizes, share):
    """The largest size that at least IN_USE_MIN of these datagrams, and `share` of them, have exactly."""
    need = max(IN_USE_MIN, share * len(sizes))
    return max((b for b, n in Counter(sizes).items() if n >= need), default=None)


def timeline(dgrams):
    """Per second from the first datagram: the size in use, None in a second of under SECOND_MIN datagrams."""
    t0 = dgrams[0][0]
    per = {}
    for t, b in dgrams:
        per.setdefault((t - t0) // NS, []).append(b)
    return [in_use(b, SHARE_SECOND) if len(b := per.get(s, [])) >= SECOND_MIN else None
            for s in range(int(max(per)) + 1)]


def changes(line):
    """(second, from, to) where the size in use moved by STEP_B or more and held HOLD_S seconds."""
    out, cur = [], None
    for s, v in enumerate(line):
        if v is None:
            continue
        if cur is None:
            cur = v
            continue
        held = line[s:s + HOLD_S]
        if abs(v - cur) >= STEP_B and len(held) == HOLD_S and all(x is not None and abs(x - v) < STEP_B for x in held):
            out.append((s, cur, v))
            cur = v
    return out


def link_sizes(dgrams):
    sizes = [b for _, b in dgrams]
    line = timeline(dgrams)
    known = [v for v in line if v is not None]
    largest = in_use(sizes, SHARE_RUN)
    at = sizes.count(largest) if largest is not None else 0
    seconds = max(1, (dgrams[-1][0] - dgrams[0][0]) / NS)
    ch = changes(line)
    return dict(datagrams=len(sizes), per_s=round(len(sizes) / seconds), mean_b=round(statistics.fmean(sizes)),
                p50_b=int(statistics.median(sizes)), largest_b=largest,
                at_largest_pct=round(100 * at / len(sizes), 1),
                first_b=known[0] if known else None, last_b=known[-1] if known else None,
                largest_from_s=next((s for s, v in enumerate(line) if v is not None and v == largest), None),
                changes=[list(c) for c in ch[:CHANGES_KEPT]], changes_n=len(ch))


def packet_sizes(run, meta):
    """Per link the src endpoint's datagram sizes; None without src captures."""
    out = {}
    for ln in meta['topology']['links']:
        d = sender_datagrams(run, ln)
        if d:
            out[str(ln['k'])] = link_sizes(d)
    return out or None


def small(meta, sizes):
    """A QUIC lane whose sender never sent larger than QUIC's starting size."""
    if not sizes or meta['lane'] in ('srt', 'rist'):
        return False
    return all((v.get('largest_b') or 0) <= QUIC_START_B for v in sizes.values())


def text(sizes):
    """The run line's part: datagrams a second, mean and largest size, and when the largest was reached."""
    if not sizes:
        return ''
    parts = []
    for v in sizes.values():
        when = f" from {v['largest_from_s']} s" if v.get('largest_from_s') is not None else ''
        parts.append(f"{v['per_s']}/s, mean/largest {v['mean_b']}/{v['largest_b'] or '-'} B{when}")
    return ', datagrams ' + '; '.join(parts)
