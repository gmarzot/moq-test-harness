"""Contribution run analysis. Every time is host CLOCK_REALTIME in ns; all namespaces share it.

TS lanes are matched PCR by PCR (end-to-end delay of each PCR from the source group to an output) and
video PES by PTS (keyframes apart); the LOC lane is matched frame by frame on a hash of the slice
data. The measurement window opens join_s after the first source datagram. Output breaks are gaps of
break_ms or more at an output; late-or-lost at budget D counts units missing, or later than the first
live-edge delay plus D (what a playout locked at the live edge with buffer D would miss). The absolute
score counts units missing, or later than the one-way delay plus D after input, on arrival taps; SRT,
whose output sits after its TSBPD buffer, is scored that way from the captures. A picture is lossless
when it and every picture back to its keyframe arrived whole: on an arrival tap by that deadline, on a
playout output (SRT's included) no later than PLAYOUT_SLACK_MS behind that output's own live-edge delay.
Taps stamp CLOCK_MONOTONIC; a run matched against a wall-clock log (the LOC lane) whose clock probe saw a
wall-clock step above CLOCK_STEP_MS is marked clock_disturbed. On two VMs every tap stamps
CLOCK_REALTIME, and a run is also clock_disturbed when chrony put either node more than
SYNC_OFFSET_MS from NTP time at its start or end.

A joins run scores one viewer's joins (join_metrics) in place of outputs.
"""
import bisect
import calendar
import collections
import csv
import json
from pathlib import Path
import re
import statistics
import sys
import time

from contrib import capture, cpu, pktsize
from fabric.report import pct, r3
import router

SKMEM_DROPS = re.compile(r'skmem:\([^)]*\bd(\d+)\)')
NS = 1_000_000_000
PCR_HZ = 27_000_000
# Taps that stamp units on arrival, before any playout buffer: the absolute deadline applies to them.
ARRIVAL_TAPS = ('raw',)
VIEWER_LOG = re.compile(r'viewer\d+\.log')
# An extra viewer received the stream when it got this share of the window.
VIEWER_FLOOR = 0.9
# A join's output has settled once its delay, the median of SETTLED_PCRS (the source sends in bursts), stays this close
# to where it ends.
SETTLED_MS, SETTLED_PCRS = 20, 10
# The source repeats PAT and PMT this often; pictures before the first of them cannot be told from the output.
PSI_NS = NS // 10
# A run whose window holds fewer input units than this share of what its seconds imply is short.
SHORT_RUN = 0.9
# A playout output's picture is on time up to this far behind the output's own live-edge delay.
PLAYOUT_SLACK_MS = 50


def rows(path):
    p = Path(path)
    if not p.is_file():
        return []
    with p.open() as f:
        return list(csv.DictReader(line for line in f if not line.startswith('#')))


def jsonl(path):
    p = Path(path)
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(errors='replace').splitlines():
        i = line.find('{')
        if i < 0:
            continue
        try:
            out.append(json.loads(line[i:]))
        except ValueError:
            continue
    return out


def stats(values):
    if not values:
        return dict(n=0, min=None, p50=None, p99=None, p999=None, max=None)
    return dict(n=len(values), min=r3(min(values)), p50=r3(pct(values, 50)), p99=r3(pct(values, 99)),
                p999=r3(pct(values, 99.9)), max=r3(max(values)))


def pcrs(run, name, counts=None):
    """{(pid, pcr): first t_ns} of a tap; counts, when given, gets {(pid, pcr): non-null packets so far}."""
    out = {}
    for r in rows(run / f'{name}-pcr.csv'):
        k = (int(r['pid']), int(r['pcr']))
        if k not in out:
            out[k] = int(r['t_ns'])
            if counts is not None and r.get('n'):
                counts[k] = int(r['n'])
    return out


def frames(run, name, by):
    out = {}
    for r in rows(run / f'{name}-frames.csv'):
        k = r[by]
        if k and k not in out:
            out[k] = dict(key=int(r['key']), size=int(r['size']), t_first=int(r['t_first_ns']),
                          t_last=int(r['t_last_ns']), broken=int(r['broken']), hash=r.get('hash') or '')
    return out


def window_ns(meta, first, last=None):
    """[first source datagram + join_s, + seconds), on the source tap's clock; a file source's window reaches
    its last datagram, however the file was paced."""
    w0 = first + int(meta['join_s'] * NS)
    w1 = w0 + int(meta['seconds'] * NS)
    if last is not None and (meta.get('source') or {}).get('kind') == 'file':
        w1 = max(w1, last + 1)
    return w0, w1


def window(run, meta):
    """The measurement window and the source tap's summary."""
    s = json.loads((run / 'in-summary.json').read_text()) if (run / 'in-summary.json').is_file() else {}
    if s.get('first_ns') is None:
        return None, None, s
    return *window_ns(meta, s['first_ns'], s.get('last_ns')), s


def match_units(ins, outs, w0, w1):
    """[(t_in, t_out or None)] for input units in the window, in input order."""
    return sorted(((t, outs.get(k)) for k, t in ins.items() if w0 <= t < w1), key=lambda x: x[0])


SETTLE_NS = 3 * NS
# A wall-clock step larger than this makes a run's delay figures unreliable: units in flight across it
# carry the step.
CLOCK_STEP_MS = 20.0
SYNC_OFFSET_MS = 1.0


def live_anchor(units):
    """(t_in, t_out) of the least-delayed unit in the 2 s after a 3 s settle from the first arrival:
    the live-edge delay a receiver locks to once a join burst has played out (as playout.py does)."""
    arrived = [u for u in units if u[1] is not None]
    if not arrived:
        return None
    t0 = min(o for _, o in arrived) + SETTLE_NS
    near = [u for u in arrived if t0 <= u[1] < t0 + 2 * NS] or arrived
    return min(near, key=lambda u: u[1] - u[0])


def late_count(units, limit_ns):
    return sum(1 for t_in, t_out in units if t_out is None or t_out - t_in > limit_ns)


def late_or_lost(units, anchor_delay_ns, budgets_ms):
    out = {}
    total = len(units)
    for d in budgets_ms:
        bad = late_count(units, anchor_delay_ns + d * 1e6)
        out[str(d)] = r3(100 * bad / total) if total else None
    return out


def late_or_lost_n(units, anchor_delay_ns, budgets_ms):
    """Late-or-lost units at each D, as late_or_lost counts them."""
    return {str(d): late_count(units, anchor_delay_ns + d * 1e6) for d in budgets_ms}


def counted(bad, total):
    return dict(pct=r3(100 * bad / total) if total else None, late=bad, total=total)


def owd_ns(meta):
    """The one-way delay floor: half the profile's RTT, plus half the measured base RTT on VMs."""
    base = ((meta.get('path') or {}).get('start') or {}).get('base_rtt_ms') or {}
    return int((meta['rtt_ms'] + (base.get('min') or 0)) / 2 * 1e6)


def late_abs(units, owd, budgets_ms):
    """Units missing, or later than owd + D after input, at each D: a deadline no live edge can move."""
    return {str(d): counted(late_count(units, owd + d * 1e6), len(units)) for d in budgets_ms}


def anchor_fields(res, units, first, owd, budgets, arrival):
    """The anchor-relative score, the anchor's offset above the floor and, on an arrival tap, the absolute score."""
    anchor = first[1] - first[0]
    res['anchor_delay_ms'] = r3(anchor / 1e6)
    res['owd_ms'] = r3(owd / 1e6)
    res['anchor_offset_ms'] = r3((anchor - owd) / 1e6)
    res['late_or_lost_pct'] = late_or_lost(units, anchor, budgets)
    res['late_or_lost_n'] = late_or_lost_n(units, anchor, budgets)
    if arrival:
        res['late_or_lost_abs'] = late_abs(units, owd, budgets)


def playout_breaks(units, anchor, buffer_ms, break_ms):
    """Breaks of an in-order playout anchored at anchor=(t_in, t_out) with a fixed buffer: each unit
    leaves at its due time, or on arrival when late, never before the unit ahead of it; a missing
    unit leaves nothing."""
    t_in0, t_out0 = anchor
    times, last = [], None
    for t_in, t_out in units:
        if t_out is None:
            continue
        due = t_out0 + (t_in - t_in0) + buffer_ms * 1e6
        last = max(due, t_out, last if last is not None else due)
        times.append(last)
    return breaks_of(times, break_ms)


def breaks_of(times, break_ms):
    gaps = [(b - a) / 1e6 for a, b in zip(times, times[1:]) if (b - a) / 1e6 >= break_ms]
    return dict(count=len(gaps), longest_ms=r3(max(gaps)) if gaps else 0.0, total_s=r3(sum(gaps) / 1000))


def tap_breaks(run, name, w0, w1, break_ms):
    """Output gaps of break_ms or more in the window, and the longest stretch without one."""
    gaps = []
    for r in rows(run / f'{name}-gaps.csv'):
        a, b = int(r['t_before_ns']), int(r['t_after_ns'])
        if b >= w0 and a <= w1 and (b - a) / 1e6 >= break_ms:
            gaps.append((a, b))
    edges = [w0] + [x for g in gaps for x in g] + [w1]
    clear = max((edges[i + 1] - edges[i] for i in range(0, len(edges) - 1, 2)), default=w1 - w0)
    ms = [(b - a) / 1e6 for a, b in gaps]
    return dict(count=len(ms), longest_ms=r3(max(ms)) if ms else 0.0, total_s=r3(sum(ms) / 1000),
                break_free_s=r3(max(clear, 0) / 1e9))


def ts_counts(run, name, t0, t1):
    rs = [r for r in rows(run / f'{name}-sec.csv') if t0 <= int(r['t_s']) * NS < t1]
    return dict(packets=sum(int(r['packets']) for r in rs) - sum(int(r['nulls']) for r in rs),
                cc_errors=sum(int(r['cc_errors']) for r in rs), datagrams=sum(int(r['datagrams']) for r in rs),
                bytes=sum(int(r['bytes']) for r in rs))


def output_metrics(run, meta, name, ins, in_counts, in_frames, w0, w1, budgets):
    """Delay, loss, breaks and late-or-lost for one output tap."""
    break_ms = meta['break_ms']
    out_counts = {}
    outs = pcrs(run, name, out_counts)
    units = match_units(ins, outs, w0, w1)
    delays = [(o - i) / 1e6 for i, o in units if o is not None]
    missing = sum(1 for _, o in units if o is None)
    res = dict(pcrs=len(units), pcr_missing=missing, pcr_lost_pct=r3(100 * missing / len(units)) if units else None,
               delay_ms=stats(delays), breaks=tap_breaks(run, name, w0, w1, break_ms))
    period = statistics.median([(b - a) for (a, _), (b, _) in zip(units, units[1:])]) / 1e9 if len(units) > 2 else 0.02
    res['programme_lost_s'] = r3(missing * period)
    owd = owd_ns(meta)
    arrival = name in ARRIVAL_TAPS
    anchor = None
    if units:
        first = live_anchor(match_units(ins, outs, 0, w1))
        if first:
            anchor_fields(res, units, first, owd, budgets, arrival)
            anchor = first[1] - first[0]
    if in_frames:
        out_frames = frames(run, name, 'pts')
        res['frames'] = frame_metrics(in_frames, out_frames, w0, w1)
        if ready_at_start(meta):
            res['start'] = dict(output='arrival' if arrival else 'held', **start_times(in_frames, out_frames))
        if arrival:
            res['pictures'] = pictures(in_frames, out_frames, w0, w1, owd, budgets)
        else:
            res['pictures'] = pictures(in_frames, out_frames, w0, w1, owd, None,
                                       None if anchor is None else anchor + PLAYOUT_SLACK_MS * 1e6)
    res['ts'] = ts_residual(ins, in_counts, outs, out_counts, w0, w1)
    res['ts']['cc_errors'] = ts_counts(run, name, w0, w1 + 5 * NS)['cc_errors']
    return res, units


def ts_residual(ins, in_counts, outs, out_counts, w0, w1):
    """Non-null TS packets between the first and the last PCR of the window that both taps saw,
    counted at each tap: 1 - out/in is the residual loss (duplicates net off)."""
    both = sorted(k for k in ins if w0 <= ins[k] < w1 and k in outs and k in in_counts and k in out_counts)
    if len(both) < 2:
        return dict(in_packets=None, out_packets=None, residual_loss_pct=None)
    a, b = both[0], both[-1]
    if ins[a] > ins[b]:
        a, b = b, a
    n_in = in_counts[b] - in_counts[a]
    n_out = out_counts[b] - out_counts[a]
    return dict(in_packets=n_in, out_packets=n_out, residual_loss_pct=r3(100 * (1 - n_out / n_in)) if n_in else None)


def frame_metrics(in_frames, out_frames, w0, w1):
    """Per video frame: delay from the source's first byte to the output's first byte (key frames and
    others apart), and to the output's last byte."""
    key, other, whole, missing, broken, n = [], [], [], 0, 0, 0
    for k, f in in_frames.items():
        if not w0 <= f['t_first'] < w1:
            continue
        n += 1
        o = out_frames.get(k)
        if o is None:
            missing += 1
            continue
        if o['broken']:
            broken += 1
        (key if f['key'] else other).append((o['t_first'] - f['t_first']) / 1e6)
        whole.append((o['t_last'] - f['t_first']) / 1e6)
    return dict(frames=n, missing=missing, broken=broken, missing_pct=r3(100 * (missing + broken) / n) if n else None,
                key_delay_ms=stats(key), other_delay_ms=stats(other), complete_delay_ms=stats(whole))


def is_whole(f, o):
    """The output has the source's picture with the same size (and hash, when both taps hash), unbroken."""
    return (o is not None and o['size'] == f['size'] and not o['broken']
            and (not f['hash'] or not o['hash'] or f['hash'] == o['hash']))


def ready_at_start(meta):
    """The receiver was up before the source started: every lane but MoQT through a relay, which joins later.
    A MoQT publisher may still connect and announce its track after the source starts."""
    return not meta['lane'].startswith('moqt') or (meta.get('variant') or {}).get('relay') == 'none'


def start_times(in_frames, out_frames):
    """Time to the output's first video byte and to the end of its first whole keyframe, from the source's
    first video byte; and how many source pictures came before that keyframe."""
    order = sorted(in_frames.items(), key=lambda kv: kv[1]['t_first'])
    t0 = order[0][1]['t_first']
    got = [out_frames[k]['t_first'] for k, _ in order if k in out_frames]
    keys = [(out_frames[k]['t_last'], i) for i, (k, f) in enumerate(order) if f['key'] and is_whole(f, out_frames.get(k))]
    first, skipped = min(keys) if keys else (None, None)
    return dict(ttfb_ms=r3((min(got) - t0) / 1e6) if got else None,
                ttff_ms=r3((first - t0) / 1e6) if keys else None, skipped_pictures=skipped)


def pictures(in_frames, out_frames, w0, w1, owd, budgets, playout_limit=None):
    """Lossless picture delivery. A picture is whole when the output has it with the source's size (and hash,
    when both taps hash), unbroken; at D it must also end within owd + D of the source's last byte. With
    budgets None (a playout output, whose buffer sets its own deadline) it must end within playout_limit:
    the output's live-edge delay plus PLAYOUT_SLACK_MS, so a buffer that drifts later (SRT's TSBPD as a
    queue grows) does not count as on time; with no limit, arriving whole is enough. It is lossless when it
    and every picture back to the most recent keyframe are whole. The MPEG-2 sources have no B pictures, so
    each picture references only those before it: this is what an exact decode shows."""
    order = sorted(in_frames.items(), key=lambda kv: kv[1]['t_first'])
    if not any(w0 <= f['t_first'] < w1 for _, f in order):
        return None
    pts = [int(k) for k, _ in order]
    steps = [b - a for a, b in zip(pts, pts[1:]) if b > a]
    period = statistics.median(steps) / 90000 if steps else 0.04
    if budgets is not None:
        rules, rule = {str(d): owd + d * 1e6 for d in budgets}, 'owd+D'
    else:
        rules = {'playout': playout_limit}
        rule = 'arrived whole' if playout_limit is None else f'by own live edge + {PLAYOUT_SLACK_MS} ms'
    out = dict(rule=rule, frame_s=r3(period))
    if playout_limit is not None and budgets is None:
        out['limit_ms'] = r3(playout_limit / 1e6)
    for key, limit in rules.items():
        chain, gop, total, good = False, 0, 0, 0
        damaged, gop_len, run, longest = set(), {}, 0, 0
        for k, f in order:
            o = out_frames.get(k)
            whole = is_whole(f, o) and (limit is None or o['t_last'] - f['t_last'] <= limit)
            if f['key']:
                gop += 1
            chain = whole and (bool(f['key']) or chain)
            if not w0 <= f['t_first'] < w1:
                continue
            total += 1
            gop_len[gop] = gop_len.get(gop, 0) + 1
            if chain:
                good += 1
                run = 0
            else:
                damaged.add(gop)
                run += 1
                longest = max(longest, run)
        out[key] = dict(lossless_pct=r3(100 * good / total), lossless=good, total=total, damaged=total - good,
                        damaged_gops=len(damaged), gops=len(gop_len),
                        damaged_gop_s=r3(sum(gop_len[g] for g in damaged) * period),
                        longest_damaged_s=r3(longest * period))
    return out


def srt_pcap(run, meta, ins, w0, w1, budgets, owd, outs):
    """SRT scored from the captures, since its output tap sits after TSBPD. A data packet (packet-filter
    packets left out) is on time at D when its first copy reaches the dst capture within owd + D of its first
    send in the src capture. A PCR unit is timed from the input tap instead, moved onto the capture clock by
    the PCRs at the front of SRT payloads, so sender queueing counts as it does for MoQT. Its packet is found
    by interpolating sequence numbers on the PCR between those PCRs: SRT numbers packets in input order and
    the multiplex is constant-rate, so this lands within a few packets. A unit no copy of which reached dst
    but which SRT's output has was rebuilt by FEC and is on time; the packet score counts rebuilds lost."""
    src, dst, _, _ = capture.forward_packets(run, meta['topology']['links'])
    if not src or not dst:
        return None
    a = capture.anchor_pcr(src, ins)
    if a is None:
        return dict(error='no PCR at the front of an SRT payload in the src capture')
    off = a[0]
    isn, sent, got = None, {}, {}
    for t, _, _, _, _, _, pay in src:
        d = capture.srt_data(pay)
        if d:
            isn = d[0] if isn is None else isn
            sent.setdefault((d[0] - isn) % capture.SEQ_MOD, t)
    for t, _, _, _, _, _, pay in dst:
        d = capture.srt_data(pay)
        if d and isn is not None:
            got.setdefault((d[0] - isn) % capture.SEQ_MOD, t)
    by_pcr = {pcr: t for (_, pcr), t in ins.items()}
    knots = []
    for t, pcr, u in sorted({(by_pcr[pcr], pcr, (seq - isn) % capture.SEQ_MOD)
                             for _, seq, pcr in capture.srt_front_pcrs(src) if pcr in by_pcr}):
        if not knots or (t > knots[-1][0] and u > knots[-1][2]):
            knots.append((t, pcr, u))
    if len(knots) < 2:
        return dict(error='fewer than two PCRs at the front of SRT payloads')
    rate = (knots[-1][2] - knots[0][2]) / (knots[-1][0] - knots[0][0])
    segs = [(seg, [k[1] for k in seg]) for seg in pcr_segments(knots)]
    kt = [k[0] for k in knots]

    def seq_at(t, pcr=None):
        """On the PCR within a continuous stretch (input arrives in bursts, its PCR is regular), else on time."""
        for seg, ps in segs if pcr is not None else ():
            if seg[0][0] - NS <= t <= seg[-1][0] + NS and ps[0] - PCR_HZ <= pcr <= ps[-1] + PCR_HZ:
                if len(seg) == 1:
                    return round(seg[0][2] + (pcr - ps[0]) / PCR_HZ * NS * rate)
                i = min(max(bisect.bisect_right(ps, pcr), 1), len(seg) - 1)
                (_, pa, ua), (_, pb, ub) = seg[i - 1], seg[i]
                return round(ua + (ub - ua) * (pcr - pa) / (pb - pa))
        i = bisect.bisect_right(kt, t)
        if 0 < i < len(knots):
            (ta, _, ua), (tb, _, ub) = knots[i - 1], knots[i]
            return round(ua + (ub - ua) * (t - ta) / (tb - ta))
        ta, _, ua = knots[0] if i == 0 else knots[-1]
        return round(ua + (t - ta) * rate)

    units, rebuilt = [], 0
    for k, t in sorted(((k, t) for k, t in ins.items() if w0 <= t < w1), key=lambda x: x[1]):
        g = got.get(seq_at(t, k[1]))
        if g is None and k in outs:
            g, rebuilt = t + off, rebuilt + 1
        units.append((t + off, g))
    pkts = [(sent.get(u), got.get(u)) for u in range(seq_at(w0), seq_at(w1))]
    never = sum(1 for t, g in pkts if t is None or g is None)
    return dict(owd_ms=r3(owd / 1e6), clock_offset_ms=r3(off / 1e6), pcr_anchors=len(knots),
                pcr_units={str(d): counted(late_count(units, owd + d * 1e6), len(units)) for d in budgets},
                packets={str(d): counted(sum(1 for t, g in pkts if t is None or g is None or g - t > owd + d * 1e6),
                                         len(pkts)) for d in budgets},
                never_arrived=counted(never, len(pkts)), rebuilt_units=rebuilt)


def pcr_segments(knots):
    """(t, pcr, seq) knots split where the PCR steps back or drifts from the tap's clock by over a second."""
    segs = [[knots[0]]]
    for a, b in zip(knots, knots[1:]):
        if b[1] <= a[1] or abs((b[1] - a[1]) / PCR_HZ - (b[0] - a[0]) / NS) > 1:
            segs.append([])
        segs[-1].append(b)
    return segs


def unit_rate(ins, w0, w1, seconds):
    """Input units in the window against those the run's seconds imply at the source's PCR interval."""
    by_pid = {}
    for (pid, pcr), t in ins.items():
        by_pid.setdefault(pid, []).append((t, pcr))
    if not by_pid:
        return None
    seq = sorted(max(by_pid.values(), key=len))
    steps = [b - a for (_, a), (_, b) in zip(seq, seq[1:]) if b > a]
    if not steps:
        return None
    expected = int(seconds / (statistics.median(steps) / PCR_HZ))
    observed = sum(1 for t in ins.values() if w0 <= t < w1)
    return dict(observed=observed, expected=expected, ratio=r3(observed / expected) if expected else None)


def frame_log(run):
    """{sha1: frame} from the subscriber's frame logs, one per connection."""
    out = {}
    for p in sorted(run.glob('frames-*.jsonl')):
        for r in jsonl(p):
            if 'sha1' in r and 'arrival_ns' in r:
                t = int(r['arrival_ns'])
                out.setdefault(r['sha1'], dict(key=int(bool(r.get('key'))), size=r.get('size'), t_first=t,
                                               t_last=t, broken=0))
    return out


def loc_metrics(run, meta, w0, w1, budgets):
    """The LOC lane: frames matched on hash from the source tap to the subscriber's frame log (or, on
    an older subscriber, to an H.264 tap on its elementary-stream pipe)."""
    ins = frames(run, 'in', 'hash')
    logged = list(run.glob('frames-*.jsonl'))
    outs = frame_log(run) if logged else frames(run, 'raw', 'hash')
    res = frame_metrics(ins, outs, w0, w1)
    units = sorted(((f['t_first'], outs[k]['t_last'] if k in outs else None) for k, f in ins.items()
                    if w0 <= f['t_first'] < w1), key=lambda x: x[0])
    first = live_anchor(sorted(((f['t_first'], outs[k]['t_last'] if k in outs else None) for k, f in ins.items()
                                if f['t_first'] < w1), key=lambda x: x[0]))
    if first:
        anchor_fields(res, units, first, owd_ns(meta), budgets, True)
        res['playout'] = {str(b): playout_breaks(units, first, b, meta['break_ms']) for b in meta['playout_ms']}
    return res


def tap_drops(run, ns='dst'):
    """{port: datagrams its socket dropped} from the ss samples, which give a socket's counters on the line after it."""
    out = {}
    for s in jsonl(run / f'ss-{ns}.jsonl'):
        port = None
        for line in s.get('out', '').splitlines():
            m, at = SKMEM_DROPS.search(line), line.split()[3:4]
            if m and port:
                out[port] = max(out.get(port, 0), int(m[1]))
            elif at:
                port = int(p) if (p := at[0].rpartition(':')[2]).isdigit() else None
    return out


def spread(values):
    """{p50, worst} in ms; a join without the value ranks after all others, so either can be None."""
    vals = sorted(values, key=lambda v: (v is None, v))
    return dict(p50=vals[len(vals) // 2], worst=vals[-1]) if vals else None


def subscribe_ok(log, track):
    """(time ns, group, object) of the Largest Object in sub_media's SUBSCRIBE_OK for a track, or None."""
    ask = re.search(rf'send: Subscribe\(request_id=(\d+),.* track_name="{re.escape(track)}"', log)
    ok = ask and re.search(rf'^(\S+ [\d:]+)\.(\d+) .*(?:parsed|MOQT recv): SubscribeOk\(request_id={ask[1]},.*content_exists=1, '
                           r'largest_group_id=(\d+), largest_object_id=(\d+)', log, re.M)
    if not ok:
        return None
    return calendar.timegm(time.strptime(ok[1], '%Y-%m-%d %H:%M:%S')) * NS + int(ok[2]) * 10**6, int(ok[3]), int(ok[4])


def moqt_start(run, k, meta, keys):
    """Where a MoQT join entered the stream: dict(at: the source time live objects start from, group: when their group
    began, if the join was inside it, position: ns into the group the Largest Object of its SUBSCRIBE_OK was, start: the
    objects from the group's first to that one, output of sent, or None when live began in a later group), None without
    objects. The groups are placed by SUBSCRIBE_OK's time, which no queued media holds back, and counted from there."""
    path = capture.opener(run / f'join-{k}.jsonl')
    log = run / f'join-{k}.log'
    events = [json.loads(x) for x in capture.read_bytes(path).decode().splitlines() if '"event"' in x] if path else []
    live = next((e for e in events if e['event'] == 'received' and e['src'] == 'live'), None)
    if live is None:
        return None
    step = meta['joins']['packets'] * 188 * 8 * NS / meta['source']['mux_bps']    # one object of the constant-rate stream
    ok, group, obj = (subscribe_ok(log.read_text(errors='replace'), live['track']) if log.is_file() else None) or (
        live['rx_ns'], live['group'], live['object'] - 1)
    # The Largest Object's group: the newest whose object would have been sent by then, give or take the source's bursts.
    sent = ok - owd_ns(meta)
    i = max((i for i, t in enumerate(keys) if t + obj * step <= sent + PSI_NS), default=None)
    if i is None or not 0 <= i + live['group'] - group < len(keys):
        return None
    key = keys[i + live['group'] - group]
    out = dict(at=int(key + live['object'] * step), group=key, position=int((obj + 1) * step), start=None)
    if group == live['group']:
        got = {e['object'] for e in events if e['event'] == 'output' and e['group'] == group and e['object'] <= obj}
        out['start'] = dict(output=len(got), sent=obj + 1)
    else:
        # Live starts in a later group (the last object ended one, or the publisher was paused).
        out.update(group=None, position=sent - max((t for t in keys if t <= sent), default=sent))
    return out


def srt_start(packets, viewer, start, stop, owd, keys):
    """Where an SRT join entered the stream, as moqt_start: its first data packet's arrival less the one-way delay."""
    first = next((p[0] for p in packets if start <= p[0] < stop and p[2] == viewer and capture.srt_data(p[6])), None)
    at = None if first is None else first - owd
    if at is None or not keys or at < keys[0]:
        return None
    return dict(at=at, position=at - max(t for t in keys if t <= at), start=None)


def stopped(rec, run_s):
    """Why a viewer's end makes its join failed, or None: it exited by itself, failed, or ignored SIGTERM."""
    ended = rec.get('ended') or ('self' if rec['stop_ns'] - rec['start_ns'] < (run_s - 0.05) * NS else 'term')
    if ended == 'kill':
        return 'killed after SIGTERM'
    if ended == 'self':
        return f"exited early, rc {rec['rc']}"
    return None if rec['rc'] in (0, -15) else f"exited with rc {rec['rc']}"


def join(run, k, rec, meta, ins, pics, packets, drops):
    """One join, timed from the first datagram the viewer sent. `failed` says what it never got, or how its viewer ended;
    `tap_drops` that the output tap lost part of it, so it says nothing about the transport."""
    if rec is None:
        return dict(join=k, failed='not started')
    out = join_scores(run, k, rec, meta, ins, pics, packets, drops)
    why = stopped(rec, meta['joins']['run_s'])
    return dict(out, failed=why) if why and 'failed' not in out else out


def join_scores(run, k, rec, meta, ins, pics, packets, drops):
    out = dict(join=k)
    if drops:
        out['tap_drops'] = drops
    j, owd = meta['joins'], owd_ns(meta)
    dst = capture.ip4(meta['topology']['links'][0]['dst_ip'])
    t0 = next((p[0] for p in packets if rec['start_ns'] <= p[0] < rec['stop_ns'] and p[1] == dst), None)
    if t0 is None:
        return dict(out, failed='no datagram sent')
    out['t0_ns'], end = t0, min(rec['stop_ns'], t0 + int(j['view_s'] * NS))
    out['viewed_s'] = r3((end - t0) / NS)
    keys = [f['t_first'] for _, f in pics if f['key']]
    at = srt_start(packets, dst, t0, end, owd, keys) if meta['lane'] == 'srt' else moqt_start(run, k, meta, keys)
    if at:
        out.update(position_ms=r3(at['position'] / 1e6), start=at['start'])
        if meta['lane'] != 'srt' and at['group'] is None:
            out['later_group'] = True
    s = run / f'j{k}-summary.json'
    first = json.loads(s.read_text()).get('first_ns') if s.is_file() else None
    if first is None or first >= end:
        return dict(out, failed='no output')
    out['first_byte_ms'] = r3((first - t0) / 1e6)
    got = frames(run, f'j{k}', 'pts')
    whole = [got[p]['t_last'] for p, f in pics if f['key'] and is_whole(f, got.get(p)) and got[p]['t_last'] < end]
    if not whole:
        return dict(out, failed='no whole key frame')
    out['first_picture_ms'] = r3((min(whole) - t0) / 1e6)
    delays = sorted((t, t - ins[u]) for u, t in pcrs(run, f'j{k}').items() if u in ins and t < end)
    tail = [d for t, d in delays if t >= end - NS]
    if tail:
        steady = statistics.median(tail)
        runs = [statistics.median(d for _, d in delays[i:i + SETTLED_PCRS])
                for i in range(max(1, len(delays) - SETTLED_PCRS + 1))]
        off = [i for i, d in enumerate(runs) if abs(d - steady) > SETTLED_MS * 1e6]
        i = off[-1] + 1 if off else 0
        out['settled_ms'] = r3((delays[i][0] - t0) / 1e6) if i < len(runs) else None
        out['behind_ms'] = r3((steady - owd) / 1e6)
    if at:
        limit = owd + (meta['variant'].get('lat', meta['variant']['D']) + PLAYOUT_SLACK_MS) * 1e6
        live = [(f, got.get(p)) for p, f in pics if f['t_first'] >= at['at'] + PSI_NS and f['t_last'] + limit < end]
        there = [(f, o) for f, o in live if is_whole(f, o)]
        out['live'] = dict(pictures=len(live), lost=len(live) - len(there),
                           late=sum(1 for f, o in there if o['t_last'] - f['t_last'] > limit))
        if at['start'] and at['group'] is not None:
            head = [is_whole(f, got.get(p)) for p, f in pics if at['group'] <= f['t_first'] and f['t_last'] < at['at']]
            out['start_pictures'] = dict(whole=sum(head), pictures=len(head))
    return out


def join_metrics(run, meta, ins, w0, w1):
    """Every join the run planned, medians and worst cases over all of them and by quarter of the group, and the staying
    viewer's delay while one was watching and between them."""
    j = meta['joins']
    pics = sorted(frames(run, 'in', 'pts').items(), key=lambda kv: kv[1]['t_first'])
    path = capture.opener(run / 'joins.pcap')
    packets = list(capture.pcap(path)) if path else []
    recs, drops = {r['join']: r for r in jsonl(run / 'joins.jsonl')}, tap_drops(run)
    each = [join(run, k, recs.get(k), meta, ins, pics, packets, drops.get(j['port'] + k)) for k in range(1, j['n'] + 1)]
    burst = run / 'burst-summary.json'
    held = json.loads(burst.read_text()).get('packets') if burst.is_file() else 0
    scored = [x for x in each if 'tap_drops' not in x]

    def over(xs):
        res = dict(n=len(xs), failed=sum('failed' in x for x in xs))
        for f in ('first_byte_ms', 'first_picture_ms', 'settled_ms', 'behind_ms'):
            res[f] = spread([None if 'failed' in x else x.get(f) for x in xs])
        return res
    keys = [f['t_first'] for _, f in pics if f['key']]
    group = statistics.median(b - a for a, b in zip(keys, keys[1:])) / 1e6 if len(keys) > 1 else 0
    quarter = [None if 'position_ms' not in x or not group else min(3, int(4 * x['position_ms'] / group)) for x in scored]
    live = [x['live'] for x in scored if 'live' in x]
    starts = [x['start'] for x in scored if x.get('start')]
    later = sum(1 for x in scored if x.get('later_group'))
    out = dict(over(scored), planned=j['n'],
               tap=dict(burst_sent=j['burst'] * 7, burst_got=held, joins_dropped=len(each) - len(scored)),
               live={f: sum(x[f] for x in live) for f in ('pictures', 'lost', 'late')},
               start=dict(joins=len(starts), whole=sum(s['output'] == s['sent'] for s in starts),
                          none=sum(not s['output'] for s in starts), later_group=later) if starts or later else None,
               by_position=[dict(position_ms=[r3(group * q / 4), r3(group * (q + 1) / 4)] if q is not None else None,
                                 **over([x for x, y in zip(scored, quarter) if y == q]))
                            for q in (0, 1, 2, 3, None) if q in quarter], each=each)
    first = [(t, d - t) for t, d in match_units(ins, pcrs(run, 'viewer2'), w0, w1) if d is not None]
    if first:
        spans = [(x['t0_ns'], x['t0_ns'] + int(x['viewed_s'] * NS)) for x in each if 't0_ns' in x]
        during = [any(a <= t < b for a, b in spans) for t, _ in first]
        out['first_viewer_delay_ms'] = {name: stats([d / 1e6 for (_, d), x in zip(first, during) if x == want])
                                        for name, want in (('during', True), ('between', False))}
    return out


def joins_text(j, d):
    def two(f):
        return '/'.join('none' if v is None else str(v) for v in (j[f] or dict(p50=None, worst=None)).values())
    s, v, t = j['start'], j.get('first_viewer_delay_ms'), j['tap']
    text = (f"{j['n']} joins, {j['failed']} failed; p50/worst ms: first byte {two('first_byte_ms')}, first picture "
            f"{two('first_picture_ms')}, settled {two('settled_ms')} at {two('behind_ms')} behind live (D {d}); "
            f"live pictures lost {j['live']['lost']}, late {j['live']['late']} of {j['live']['pictures']}")
    if s:
        text += f"; group's start whole in {s['whole']}, none in {s['none']} of {s['joins']}"
        text += f", {s['later_group']} joined where live began in a later group" if s['later_group'] else ''
    if v:
        text += '; first viewer delay p50/max ' + ', '.join(f"{x['p50']}/{x['max']} ms {name} joins"
                                                            for name, x in v.items())
    if t['burst_got'] != t['burst_sent'] or t['joins_dropped']:
        text += (f"; OUTPUT TAP TOO SLOW: {t['burst_got']} of {t['burst_sent']} packets of the burst, "
                 f"{t['joins_dropped']} joins left unscored")
    return text


def impairment(meta, run):
    """What the emulator applied: per qdisc packets and drops, and outage drops."""
    final = meta.get('emulator_final') or {}
    devs = {ln['wan_b']: f'fwd{ln["k"]}' for ln in meta['topology']['links']}
    devs.update({ln['wan_a']: f'rev{ln["k"]}' for ln in meta['topology']['links']})
    out = {}
    by_dev = {}
    for q in final.get('qdisc', []):
        d = devs.get(q['dev'])
        if d:
            by_dev.setdefault(q['dev'], {})[q['handle']] = q
    for dev, qs in sorted(by_dev.items()):
        name = devs[dev]
        root, cap = qs.get('1:'), qs.get('20:')
        if not root:
            continue
        child = qs.get('10:') or cap or {}
        child_drops = child.get('drops') or 0
        loss_drops = (root['drops'] or 0) - child_drops
        offered = (root['packets'] or 0) + (root['drops'] or 0)
        out[name] = dict(offered=offered, netem_drops=loss_drops, cap_drops=(cap or {}).get('drops', 0),
                         netem_loss_pct=r3(100 * loss_drops / offered) if offered else 0.0,
                         cap_drop_pct=r3(100 * (cap or {}).get('drops', 0) / offered) if offered and cap else 0.0)
        if '30:' in qs:
            out[name]['aqm_drops'] = qs['30:'].get('drops', 0)
        cross = final.get('nft', {}).get(f'cross-{name}')
        if cross and cross.get('packets'):
            out[name]['cross_packets'] = cross['packets']
    nft = final.get('nft', {})
    out['nft'] = nft
    out['outage_drops'] = nft.get('outage', {}).get('packets')
    fill = queue_fill(run)
    if fill:
        out['queue_fill'] = fill
    out['events'] = jsonl(run / 'faults.jsonl')
    return out


def missed_events(meta, events):
    """The link events planned before the run's end that were not applied, or whose command failed. A change and
    its undo share action and name, so each record is matched to the plan by its planned time too."""
    done = collections.Counter((e['action'], e.get('name'), round(e['at_s'], 3)) for e in events
                               if 'at_s' in e and not e.get('rc'))
    end, missed = meta.get('join_s', 0) + meta['seconds'], []
    for e in meta.get('events_planned') or []:
        key = (e['action'], e.get('name'), round(e['t_s'], 3))
        if done[key]:
            done[key] -= 1
        elif e['t_s'] < end:
            missed.append(dict(t_s=e['t_s'], action=e['action'], name=e.get('name')))
    return missed


def interp(points, t):
    """The value at t of (t, value) points: linear between them, flat beyond them."""
    if t <= points[0][0]:
        return points[0][1]
    for (ta, va), (tb, vb) in zip(points, points[1:]):
        if t <= tb:
            return va + (vb - va) * (t - ta) / (tb - ta) if tb > ta else vb
    return points[-1][1]


def wire(meta, run, w0, w1, first_ns, scored):
    """Bytes the lane put on the WAN each way over the scored seconds, against the source's, and
    on-time source bytes per forward wire byte at each D. nft counts packets entering the WAN, before
    impairment drops; its samples, on the controller clock, are aligned to the source tap at the
    source's start."""
    samples = jsonl(run / 'emu-samples.jsonl')
    started = meta.get('source_started')
    if not samples or started is None or first_ns is None:
        return None
    a, b = -(-w0 // NS), -(-w1 // NS)
    src = ts_counts(run, 'in', a * NS, b * NS)['bytes']
    if not src:
        return None
    ks = [ln['k'] for ln in meta['topology']['links']] or [0]

    def over(way):
        pts = [(x['t'], sum((x['nft'].get(f'{way}{k}') or {}).get('bytes', 0)
                            - (x['nft'].get(f'cross-{way}{k}') or {}).get('bytes', 0) for k in ks))
               for x in samples if 'nft' in x]
        if not pts:
            return 0
        return int(interp(pts, started + (b * NS - first_ns) / NS) - interp(pts, started + (a * NS - first_ns) / NS))

    fwd, rev = over('fwd'), over('rev')
    llol = (scored or {}).get('late_or_lost_pct') or {}
    return dict(source_bytes=src, fwd_bytes=fwd, rev_bytes=rev, fwd_ratio=r3(fwd / src), rev_ratio=round(rev / src, 4),
                goodput_per_wire={d: r3(src * (1 - v / 100) / fwd) for d, v in llol.items() if fwd and v is not None})


def queue_fill(run):
    """Per sampled direction: the bottleneck FIFO's largest backlog, as queueing delay at the rate of the
    moment, and its depth at the rate it was built with. A rate dip makes the same bytes wait longer, so
    max_ms can pass depth_ms."""
    out = {}
    for rec in jsonl(run / 'qdisc-wan.jsonl') + jsonl(run / 'qdisc-rev.jsonl'):
        try:
            qs = json.loads(rec.get('out') or '[]')
        except ValueError:
            continue
        for q in qs:
            o = q.get('options') or {}
            if q.get('kind') != 'tbf' or not o.get('rate'):
                continue
            # tc's lat leaves the bucket out of the queue it limits.
            depth = (o['limit'] / o['rate'] if 'limit' in o else o.get('lat', 0) / 1e6 + o.get('burst', 0) / o['rate'])
            cur = out.setdefault(rec.get('name', 'fwd'), dict(max_ms=0.0, depth_ms=r3(1000 * depth)))
            cur['max_ms'] = max(cur['max_ms'], r3(1000 * (q.get('backlog') or 0) / o['rate']))
    return out


def restarts(path):
    return sum(1 for line in path.read_text(errors='replace').splitlines() if '[harness]' in line and 'reconnecting' in line)


def reconnections(run):
    """Receiver restarts the lane's reconnect loop logged, the extra viewers' apart."""
    return sum(restarts(p) for p in run.glob('*.log') if not VIEWER_LOG.fullmatch(p.name))


def viewer_received(run, name):
    """What a viewer received over its life: TS bytes, or a LOC viewer's video objects; None without a count."""
    f = run / f'{name}.bytes'
    if f.is_file():
        text = f.read_text().strip()
        return int(text) if text.isdigit() else None
    tap = run / f'{name}-summary.json'
    if tap.is_file():
        return json.loads(tap.read_text())['bytes']
    total = None
    for path in run.glob(f'{name}-analyze-*.csv'):
        video = [r for r in rows(path) if 'video' in (r.get('track') or '') and (r.get('objects') or '').isdigit()]
        final = [r for r in video if r['kind'] == 'summary']
        total = (total or 0) + sum(int(r['objects']) for r in final or video)
    return total


def viewer_stats(run, meta, w0, w1, frames):
    """The extra viewers: how many received the stream, which did not, and their restarts. Each must have received
    VIEWER_FLOOR of what the window held, or of what the measured subscriber got when an impaired publisher hop
    held both back: non-null TS bytes, or frames (`frames`, the LOC lane's metrics)."""
    v = meta['viewers']
    if frames is None:
        held, got = (ts_counts(run, name, w0, w1)['packets'] * 188 for name in ('in', 'in' if meta.get('joins') else 'raw'))
    else:
        held = frames['frames']
        got = held - frames['missing']
    floor = max(1, int(VIEWER_FLOOR * min(held, got)))
    received = {f'viewer{i}': viewer_received(run, f'viewer{i}') for i in range(2, v['n'] + 2)}
    short = [name for name, n in received.items() if n is None or n < floor]
    logs = [p for p in run.glob('*.log') if VIEWER_LOG.fullmatch(p.name)]
    return dict(n=v['n'], received=v['n'] - len(short), short=short, unit='TS bytes' if frames is None else 'video frames',
                floor=floor, least=min((n or 0 for n in received.values()), default=None),
                restarts=sum(map(restarts, logs)), up_s=v.get('up_s'), late=bool(v.get('late')))


def viewers_text(v):
    if not v:
        return ''
    text = f", {v['received']}/{v['n']} viewers received the stream, {v['restarts']} viewer restarts"
    return text + (f" (viewers up only {v['up_s']} s after the source)" if v['late'] else '')


def protocol_stats(run, lane):
    out = {}
    if lane == 'srt':
        for side in ('snd', 'rcv'):
            recs = jsonl(run / f'srt-{side}.json')
            tot = {}
            for r in recs:
                for sect in ('send', 'recv'):
                    for k, v in (r.get(sect) or {}).items():
                        if isinstance(v, (int, float)) and k.startswith(('packets', 'bytes')):
                            tot[f'{sect}.{k}'] = tot.get(f'{sect}.{k}', 0) + v
            rtts = [r['link']['rtt'] for r in recs if isinstance(r.get('link'), dict) and 'rtt' in r['link']]
            out[side] = dict(reports=len(recs), totals=tot, rtt_ms_p50=r3(pct(rtts, 50)) if rtts else None)
    elif lane == 'rist':
        for side, key in (('snd', 'sender-stats'), ('rcv', 'receiver-stats')):
            tot = {}
            for r in jsonl(run / f'rist-{side}.log'):
                body = r.get(key)
                if not body:
                    continue
                st = (body.get('flowinstant') or {}).get('stats') if side == 'rcv' else None
                if side == 'snd':
                    for peer in body.get('peers', []):
                        for k, v in (peer.get('stats') or {}).items():
                            if isinstance(v, (int, float)) and k in ('sent', 'retransmitted', 'sent_bytes', 'retransmitted_bytes'):
                                tot[k] = tot.get(k, 0) + v
                elif st:
                    for k, v in st.items():
                        if isinstance(v, (int, float)) and k in ('received', 'missing', 'reordered', 'recovered_total',
                                                                  'lost', 'dropped_late', 'dropped_full', 'duplicates', 'retries'):
                            tot[k] = tot.get(k, 0) + v
            out[side] = tot
    elif lane.startswith('moqt'):
        pub = (run / 'moq2ts-pub.log').read_text(errors='replace') if (run / 'moq2ts-pub.log').is_file() else ''
        srt = [ln for ln in pub.splitlines() if '[srt]' in ln]
        final = [ln for ln in pub.splitlines() if '[final]' in ln]
        out['moq2ts_ingest_last'] = srt[-1].split('[srt]', 1)[1].strip() if srt else None
        out['moq2ts_final'] = final[-1].split('[final]', 1)[1].strip() if final else None
        rx = run / 'moq2ts-receiver.json'
        if rx.is_file():
            try:
                out['moq2ts_receiver'] = json.loads(rx.read_text())
            except ValueError:
                out['moq2ts_receiver'] = rx.read_text()[:500]
        out['relay'] = relay_counters(run)
        out['playout'] = playout_stats(run)
        subs = [jsonl(p) for p in sorted(run.glob('sub-analyze-*.jsonl'))]
        if subs:
            out['sub_media'] = [next((r for r in reversed(s) if r.get('type') == 'summary'), s[-1]) for s in subs if s]
    return out


def relay_counters(run):
    """First-to-last change of the relay's admin counters that describe transport health."""
    samples = [s for s in jsonl(run / 'relay-admin.jsonl') if s.get('name') == 'metrics' and not s['out'].startswith('ERROR')]
    if not samples:
        return None
    want = re.compile(r'(sent|lost|loss|retrans|pto|cwnd|pacer|rtt|drop)', re.I)

    def parse(text):
        vals = {}
        for line in text.splitlines():
            if not line or line[0] == '#':
                continue
            name, _, value = line.rpartition(' ')
            metric = name.split('{', 1)[0]
            if want.search(metric):
                try:
                    vals[metric] = vals.get(metric, 0.0) + float(value)
                except ValueError:
                    pass
        return vals
    first, last = parse(samples[0]['out']), parse(samples[-1]['out'])
    return {k: r3(v - first.get(k, 0.0)) for k, v in sorted(last.items())}


def playout_stats(run):
    recs = jsonl(run / 'playout.jsonl')
    if not recs:
        return None
    out = {}
    for name in recs[-1].get('outs', {}):
        depths = [r['outs'][name]['depth_ms'] for r in recs if name in r.get('outs', {})]
        last = recs[-1]['outs'][name]
        out[name] = dict(late=last['late'], max_late_ms=last['max_late_ms'], sent=last['sent'],
                         depth_ms_p50=r3(pct(depths, 50)), depth_ms_min=r3(min(depths)) if depths else None)
    out['reanchors'] = recs[-1].get('reanchors')
    return out


def socket_drops(run):
    out = {}
    for ns in ('src', 'dst'):
        drops = {}
        for s in jsonl(run / f'ss-{ns}.jsonl'):
            for line in s.get('out', '').splitlines():
                m = SKMEM_DROPS.search(line)
                if m:
                    key = ' '.join(line.split()[3:5])
                    drops[key] = max(drops.get(key, 0), int(m[1]))
        out[ns] = sum(drops.values())
    return out


def clock_pauses(run):
    """Late 1 ms wake-ups (pauses) and wall-clock steps seen by each endpoint's clock probe."""
    out = {}
    for ns in ('src', 'dst'):
        rs = rows(run / f'clock-{ns}.csv')
        late = [float(r['ms']) for r in rs if r.get('kind') == 'late']
        steps = [float(r['ms']) for r in rs if r.get('kind') == 'step']
        out[ns] = dict(pauses=len(late), worst_pause_ms=r3(max(late)) if late else 0.0, clock_steps=len(steps),
                       largest_step_ms=r3(max(steps, key=abs)) if steps else 0.0)
    return out


def clock_sync(meta):
    """Each node's worst |offset| from NTP time over the run's chrony readings (None when a reading is
    missing), and whether one exceeds SYNC_OFFSET_MS; None for a one-host run."""
    readings = [r for r in (meta.get('path') or {}).values() if isinstance(r, dict)]
    if not readings:
        return None
    worst = {}
    for r in readings:
        for ns, c in (r.get('clock') or {}).items():
            off = (c or {}).get('offset_ms')
            prev = worst.get(ns, 0.0)
            worst[ns] = None if off is None or prev is None else max(prev, abs(off))
    disturbed = not worst or any(v is None or v > SYNC_OFFSET_MS for v in worst.values())
    return dict(worst_offset_ms={ns: r3(v) if v is not None else None for ns, v in worst.items()},
                disturbed=disturbed)


def router_use(meta):
    """What the router did over a run whose impairment sat on one: its busiest CPU, and what it dropped
    outside its qdiscs; limited when either could have shaped the result."""
    start, end = ((meta.get('path') or {}).get(k) or {} for k in ('start', 'end'))
    return router.usage(start['router'], end['router']) if start.get('router') and end.get('router') else None


def analyser(run):
    p = run / 'analyser.log'
    if not p.is_file():
        return None
    text = p.read_text(errors='replace')
    lines = [ln for ln in text.splitlines() if 'continuity' in ln.lower() or 'pcrverify' in ln.lower()]
    return dict(continuity_lines=sum(1 for ln in lines if 'continuity' in ln.lower()), tail=lines[-6:])


def analyze(run_dir):
    run = Path(run_dir)
    meta = json.loads((run / 'meta.json').read_text())
    w0, w1, insum = window(run, meta)
    budgets = meta.get('budgets_ms') or sorted({200, 300, *[int(m * max(meta['rtt_ms'], 20)) for m in (2, 3, 4, 6)]})
    out = dict(label=meta['label'], lane=meta['lane'], variant=meta['variant'], profile=meta['profile_id'],
               repeat=meta['repeat'], placement=meta['placement'], source=meta['source']['tier'],
               seconds=meta['seconds'], budgets_ms=budgets, exit=meta.get('exit'))
    c = cpu.compact(meta.get('cpu'))
    if c:
        out['cpu'] = c
    if w0 is None:
        out['error'] = 'the source tap saw nothing'
        out['verdict'] = 'FAIL'
        return out
    in_counts = {}
    ins = pcrs(run, 'in', in_counts)
    rate = unit_rate(ins, w0, w1, meta['seconds'])
    if rate:
        out['units'] = rate
        out['short_run'] = bool(rate['expected']) and rate['observed'] < SHORT_RUN * rate['expected']
    out['source'] = dict(out['source'] if isinstance(out['source'], dict) else {'tier': out['source']},
                         in_datagrams=insum.get('datagrams'), in_cc_errors=insum.get('cc_errors'))
    if meta['lane'] == 'moqt-aiomoqt-loc' and 'raw' not in meta.get('taps', []):
        out['frames'] = loc_metrics(run, meta, w0, w1, budgets)
        main = out['frames']
    elif meta.get('joins'):
        out['joins'] = join_metrics(run, meta, ins, w0, w1)
        main = {}
    else:
        in_frames = frames(run, 'in', 'pts')
        out['outputs'] = {}
        raw_units = None
        for name in meta.get('taps', []):
            res, units = output_metrics(run, meta, name, ins, in_counts, in_frames, w0, w1, budgets)
            out['outputs'][name] = res
            if name == 'raw':
                raw_units = units
        if raw_units:
            first = live_anchor(match_units(ins, pcrs(run, 'raw'), 0, w1))
            if first:
                out['outputs']['raw']['playout'] = {str(b): playout_breaks(raw_units, first, b, meta['break_ms'])
                                                    for b in meta['playout_ms']}
        main = next((out['outputs'][n] for n in meta.get('taps', []) if n != 'raw'), None) or {}
        if meta['lane'] == 'srt':
            sp = srt_pcap(run, meta, ins, w0, w1, budgets, owd_ns(meta), pcrs(run, 'out'))
            if sp:
                out['srt_pcap'] = sp
    out['impairment'] = impairment(meta, run)
    missed = missed_events(meta, out['impairment']['events'])
    if missed:
        out['missed_events'] = missed
    w = wire(meta, run, w0, w1, insum.get('first_ns'), (out.get('outputs') or {}).get('raw') or main)
    if w:
        out['wire'] = w
    sizes = pktsize.packet_sizes(run, meta)
    if sizes:
        out['packets'] = sizes
        out['packets_small'] = pktsize.small(meta, sizes)
    out['protocol'] = protocol_stats(run, meta['lane'])
    out['socket_drops'] = socket_drops(run)
    out['reconnections'] = reconnections(run)
    out['clock'] = clock_pauses(run)
    worst = max((abs(c['largest_step_ms']) for c in out['clock'].values()), default=0.0)
    out['clock_disturbed'] = bool(meta.get('wall_clock')) and worst > CLOCK_STEP_MS
    sync = clock_sync(meta)
    if sync:
        out['clock_sync'] = sync
        out['clock_disturbed'] = out['clock_disturbed'] or sync['disturbed']
    used = router_use(meta)
    if used:
        out['router'] = used
    out['analyser'] = analyser(run)
    if (meta.get('viewers') or {}).get('n'):
        out['viewers'] = viewer_stats(run, meta, w0, w1, out.get('frames'))
    out['verdict'] = verdict(out, main, meta)
    return out


def verdict(out, main, meta):
    """lan must read zero errors; other profiles only fail on no delivery, to the measured subscriber or to an
    extra viewer, on viewers that were not up when the window opened, on link events that did not happen, and on joins
    the output tap could not hold."""
    j = out.get('joins')
    if j:
        bad = j['tap']['joins_dropped'] or j['tap']['burst_got'] != j['tap']['burst_sent']
        main = dict(delay_ms=dict(n=0 if bad else j['n'] - j['failed']), missing=j['failed'])
    frames = main.get('frames')
    delivered = (main.get('delay_ms') or {}).get('n') or (isinstance(frames, int) and frames > (main.get('missing') or 0))
    v = out.get('viewers')
    if not delivered or out.get('missed_events') or v and (v['short'] or v['late']):
        return 'FAIL'
    if meta['profile_id'] == 'lan':
        clean = (main.get('pcr_missing', main.get('missing', 0)) == 0 and not (main.get('ts') or {}).get('cc_errors')
                 and not (main.get('breaks') or {}).get('count'))
        return 'PASS' if clean else 'FAIL'
    return 'OK'


def scored(pcts, late=None, total=None):
    """'D: pct% (late/total)' per D; counts left out when the summary has none."""
    if not pcts:
        return '-'
    parts = []
    for d, v in pcts.items():
        if isinstance(v, dict):
            v, n, total_d = v.get('pct'), v.get('late'), v.get('total')
        else:
            n, total_d = (late or {}).get(d), total
        parts.append(f'{d}: {v}%' + (f' ({n}/{total_d})' if n is not None and total_d else ''))
    return ' '.join(parts)


def lossless(p):
    if not p:
        return ''
    keys = [k for k in p if isinstance(p[k], dict)]
    return ', lossless ' + ' '.join(f"{k}: {p[k]['lossless_pct']}% ({p[k]['lossless']}/{p[k]['total']}, longest damaged "
                                   f"{p[k]['longest_damaged_s']} s)" for k in keys)


def started(outputs):
    """Every output's first byte and picture, marked as taken on arrival or after the receive buffer."""
    parts = []
    for name, o in outputs.items():
        st = o.get('start')
        if st:
            where = 'on arrival' if name in ARRIVAL_TAPS else 'after the receive buffer'
            skipped = f" after {st['skipped_pictures']} skipped" if st['skipped_pictures'] else ''
            parts.append(f"{name} ({where}) {st['ttfb_ms']}/{st['ttff_ms']} ms{skipped}")
    return ', first byte/picture ' + ', '.join(parts) if parts else ''


def line(s):
    """One text line per run."""
    v = s.get('variant') or {}
    head = f"{s['label']:<34} {s['lane']:<18} {s['profile']:<21} {json.dumps(v, separators=(',', ':')):<28}"
    if 'error' in s:
        return f"{head} {s['error']}"
    w = s.get('wire')
    wire_txt = f", wire fwd/rev {w['fwd_ratio']}/{w['rev_ratio']}x src" if w else ''
    flags = f"{'  CLOCK' if s.get('clock_disturbed') else ''}{'  SHORT' if s.get('short_run') else ''}"
    flags += '  EVENTS' if s.get('missed_events') else ''
    flags += '  ROUTER' if (s.get('router') or {}).get('limited') else ''
    flags += '  SMALLPKT' if s.get('packets_small') else ''
    wire_txt += pktsize.text(s.get('packets'))
    if 'joins' in s:
        d = v.get('lat', v.get('D'))
        return (f"{head} {joins_text(s['joins'], d)}{pktsize.text(s.get('packets'))}{viewers_text(s.get('viewers'))}"
                f"{cpu.text(s.get('cpu'))}  "
                f"{s['verdict']}{flags}")
    main = None
    if 'outputs' in s:
        name = next((n for n in s['outputs'] if n != 'raw'), None)
        main = s['outputs'].get(name) if name else None
    if main:
        d = main['delay_ms']
        # Late or lost comes from raw arrivals when there are any, so a playout buffer adds nothing to D.
        raw = s['outputs'].get('raw')
        sc = raw or main
        lost_n = f" ({main['pcr_missing']}/{main['pcrs']})" if 'pcrs' in main else ''
        text = (f"{head} {name}: delay p50/p99/max {d['p50']}/{d['p99']}/{d['max']} ms, PCR lost {main['pcr_lost_pct']}%{lost_n}, "
                f"breaks {main['breaks']['count']} (longest {main['breaks']['longest_ms']} ms), "
                f"cc {(main.get('ts') or {}).get('cc_errors')}, late|lost@D{' (raw)' if raw else ''} "
                f"{scored(sc.get('late_or_lost_pct'), sc.get('late_or_lost_n'), sc.get('pcrs'))}")
        if 'anchor_offset_ms' in sc:
            text += f", anchor {sc['anchor_offset_ms']:+} ms over owd"
        if sc.get('late_or_lost_abs'):
            text += f", owd+D {scored(sc['late_or_lost_abs'])}"
        sp = s.get('srt_pcap') or {}
        if sp.get('pcr_units'):
            text += f", pcap owd+D {scored(sp['pcr_units'])}"
        text += lossless(sc.get('pictures') or main.get('pictures'))
        text += started(s['outputs'])
        return f'{text}{wire_txt}{viewers_text(s.get("viewers"))}{cpu.text(s.get("cpu"))}  {s["verdict"]}{flags}'
    f = s.get('frames') or {}
    missing_n = f" ({f.get('missing', 0) + f.get('broken', 0)}/{f.get('frames')})" if f.get('frames') else ''
    abs_txt = f", owd+D {scored(f['late_or_lost_abs'])}" if f.get('late_or_lost_abs') else ''
    return (f"{head} frames {f.get('frames')} missing {f.get('missing_pct')}%{missing_n}, key p50/p99 "
            f"{(f.get('key_delay_ms') or {}).get('p50')}/{(f.get('key_delay_ms') or {}).get('p99')} ms, other "
            f"{(f.get('other_delay_ms') or {}).get('p50')}/{(f.get('other_delay_ms') or {}).get('p99')} ms, "
            f"late|lost@D {scored(f.get('late_or_lost_pct'), f.get('late_or_lost_n'), f.get('frames'))}{abs_txt}"
            f"{wire_txt}{viewers_text(s.get('viewers'))}{cpu.text(s.get('cpu'))}  {s['verdict']}{flags}")


def main(paths):
    status = 0
    for arg in paths:
        p = Path(arg)
        runs = [p] if (p / 'meta.json').is_file() else sorted(m.parent for m in p.glob('*/meta.json'))
        for run in runs:
            s = analyze(run)
            (run / 'summary.json').write_text(json.dumps(s, indent=1) + '\n')
            print(line(s))
            if s.get('short_run'):
                u = s['units']
                print(f"warning: {s['label']}: short run, {u['observed']} of {u['expected']} expected units",
                      file=sys.stderr)
            if s.get('missed_events'):
                print(f"warning: {s['label']}: link events that did not happen: "
                      + ', '.join(f"{e['action']} {e['name']} at {e['t_s']} s" for e in s['missed_events']), file=sys.stderr)
            if s['verdict'] == 'FAIL':
                status = 1
    return status


def table(summaries):
    """Runs side by side: delay, loss, breaks and late-or-lost at each budget, per profile."""
    out = []
    for s in sorted(summaries, key=lambda x: (x.get('profile', ''), x.get('lane', ''), x.get('label', ''))):
        if s.get('verdict') == 'PENDING':
            out.append(f"{s['profile']:<21} {s['lane']:<20} {'':<26} PENDING: {s.get('reason')}")
            continue
        out.append(line(s))
    return '\n'.join(out)
