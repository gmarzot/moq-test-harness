"""Short synthetic video suites and delivery checks; no host lifecycle actions."""
import csv
import json
import math
from pathlib import Path
import statistics


def prepare(output, rates=(2, 4, 10), aggregates=(3600, 7200), clients=2, duration=65):
    if clients < 1 or duration < 55 or duration > 190:
        raise ValueError('Use at least one client and a duration of 55..190 seconds')
    if any(not math.isfinite(x) or x <= 0 for x in (*rates, *aggregates)):
        raise ValueError('Rates must be positive and finite')
    cases = []
    scenarios = {}
    for rate in rates:
        for aggregate in aggregates:
            per_client = int(aggregate / rate / clients)
            if per_client < 1:
                raise ValueError('Requested aggregate is too small for the client count')
            total = per_client * clients
            name = f'video-{rate:g}mbps-{total}'
            if name in scenarios:
                raise ValueError('Duplicate case after population rounding')
            scenarios[name] = {
                'publishers': [dict(namespace='bench', track='video',
                                    bitrate_kbps=round(rate * 1000), fps=30,
                                    gop_s=2, duration=duration, streams=1)],
                'subscribers': [dict(namespace='bench', track='video', subs=per_client,
                                     join_rate=max(1, math.ceil(per_client / 15)),
                                     join_delay=0, churn_rate=0, leave_early=0, leave_rate=0)]}
            cases.append(dict(name=name, scenario=name, duration=duration,
                              client_count=clients, total_sessions=total,
                              tracks_per_session=1, steady_from=30, min_steady_samples=5,
                              min_delivery_ratio=.95, max_p90_ms=500, max_p99_ms=500,
                              description=f'{rate:g} Mbps synthetic video, 30 objects/s, 2-second groups'))
    output = Path(output)
    # Never overwrite an earlier experiment, even if its files look similar.
    if output.exists() and any(output.iterdir()):
        raise ValueError('Output directory must be new or empty')
    output.mkdir(parents=True, exist_ok=True)
    spec = dict(name='short-video-scale', client_count=clients,
                scope='Synthetic single-track fanout; short indicators, not a soak or maximum-capacity proof.',
                cases=cases)
    for name, scenario in scenarios.items():
        (output / (name + '.json')).write_text(json.dumps(scenario, indent=2) + '\n')
    (output / 'suite.json').write_text(json.dumps(spec, indent=2) + '\n')
    return spec


def expected_mbps(case, scenario_dir):
    scenario = json.loads((Path(scenario_dir) / (case['scenario'] + '.json')).read_text())
    bps = 0
    for publisher in scenario['publishers']:
        rate = publisher.get('rate', publisher.get('fps', 30))
        size = publisher.get('object_size')
        if size is None:
            size = round(publisher['bitrate_kbps'] * 1000 / 8 / rate)
        bps += size * rate * 8
    return bps * case['total_sessions'] / 1e6


def assess(case, folders, scenario_dir):
    """Combine reports from distinct hosts, preserving failure and worst tails.

    Each client directory contains finished.json, output.log and report.csv.
    A directory named relay is publisher evidence, not a subscriber report.
    All hosts must have used the same start epoch. Percentiles are NOT pooled.
    """
    sets, reasons, verdicts = [], [], []
    for name, folder in folders.items():
        if name == 'relay':
            continue
        folder = Path(folder)
        try:
            finish = json.loads((folder / 'finished.json').read_text())
            log = (folder / 'output.log').read_text()
            verdict = log.split('RESULT: ')[-1].splitlines()[0] if 'RESULT: ' in log else 'MISSING'
            verdicts.append(verdict)
            if finish['runner_exit'] != 0 or verdict != 'OK':
                reasons.append(f'{name}: runner={finish["runner_exit"]}, tool={verdict}')
            rows = {}
            for row in csv.DictReader((folder / 'report.csv').read_text().splitlines()):
                t = int(float(row['t']))
                values = [float(row[k]) for k in ('live', 'rx_mbps', 'p90_ms', 'p99_ms')]
                if any(not math.isfinite(v) or v < 0 for v in values):
                    raise ValueError('Invalid report value')
                sample = rows.setdefault(t, dict(sessions=0, mbps=0, p90=0, p99=0))
                sample['sessions'] += int(values[0])
                sample['mbps'] += values[1]
                sample['p90'] = max(sample['p90'], values[2])
                sample['p99'] = max(sample['p99'], values[3])
            sets.append(rows)
        except (OSError, ValueError, KeyError, IndexError) as exc:
            reasons.append(f'{name}: incomplete or invalid artifacts ({type(exc).__name__})')
    required = case.get('client_count', 2)
    if len(sets) != required:
        reasons.append(f'Expected {required} complete client reports, received {len(sets)}')
    times = sorted(set.intersection(*(set(s) for s in sets))) if sets else []
    samples = [dict(t=t, sessions=sum(s[t]['sessions'] for s in sets),
                    mbps=sum(s[t]['mbps'] for s in sets),
                    p90=max(s[t]['p90'] for s in sets),
                    p99=max(s[t]['p99'] for s in sets)) for t in times]
    steady = [s for s in samples if case['steady_from'] <= s['t'] <= case['duration'] - 5]
    expected = expected_mbps(case, scenario_dir)
    if len(steady) < case['min_steady_samples']:
        reasons.append('Insufficient steady samples')
    for sample in steady:
        t = sample['t']
        if sample['sessions'] != case['total_sessions']:
            reasons.append(f'T+{t}: population {sample["sessions"]} != {case["total_sessions"]}')
        if sample['mbps'] < expected * case['min_delivery_ratio']:
            reasons.append(f'T+{t}: delivery below floor')
        if sample['p90'] > case['max_p90_ms'] or sample['p99'] > case['max_p99_ms']:
            reasons.append(f'T+{t}: latency SLO exceeded')
    return dict(case=case['name'], passed=not reasons, reasons=reasons, tool_verdicts=verdicts,
                total_sessions=case['total_sessions'],
                track_subscriptions=case['total_sessions'] * case['tracks_per_session'],
                expected_mbps=expected, steady_samples=len(steady),
                mean_received_mbps=statistics.mean(s['mbps'] for s in steady) if steady else None,
                worst_reported_p90_ms=max((s['p90'] for s in steady), default=None),
                worst_reported_p99_ms=max((s['p99'] for s in steady), default=None), samples=samples)
