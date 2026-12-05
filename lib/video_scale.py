"""Short synthetic video suites and delivery checks; no host lifecycle actions."""
import csv
import json
import math
from pathlib import Path
import statistics


def prepare(output, rates=(2, 4, 10), aggregates=(3600, 7200), clients=2, duration=65,
            model='video'):
    if model not in ('video', 'av-stream', 'av-mixed'):
        raise ValueError('Model must be video, av-stream or av-mixed')
    if clients < 1 or duration < 55 or duration > 190:
        raise ValueError('Use at least one client and a duration of 55..190 seconds')
    if any(not math.isfinite(x) or x <= 0 for x in (*rates, *aggregates)):
        raise ValueError('Rates must be positive and finite')
    cases = []
    scenarios = {}
    for rate in rates:
        for aggregate in aggregates:
            # Count viewers, each with all requested tracks on one connection.
            # A/V scenarios keep 30 fps and account for byte-sized video objects.
            # Legacy video scenarios omit object_size: PubSpec derives it from
            # the serialized integer-kbps bitrate, with its 64-byte minimum.
            # A/V scenarios specify object_size explicitly at fixed 30 fps.
            video_size = (max(64, round(round(rate * 1000) * 1000 / 8 / 30))
                          if model == 'video' else round(rate * 1e6 / 8 / 30))
            viewer_mbps = (video_size * 8 * 30 / 1e6 + .128 + .004096
                           if model != 'video' else rate)
            per_client = int(aggregate / viewer_mbps / clients)
            if per_client < 1:
                raise ValueError('Requested aggregate is too small for the client count')
            total = per_client * clients
            name = f'{model}-{rate:g}mbps-{total}'
            if name in scenarios:
                raise ValueError('Duplicate case after population rounding')
            scenarios[name] = {
                'publishers': [dict(namespace='bench', track='video',
                                    bitrate_kbps=round(rate * 1000), fps=30,
                                    gop_s=2, duration=duration, streams=1)],
                'subscribers': [dict(namespace='bench', track='video', subs=per_client,
                                     join_rate=max(1, math.ceil(per_client / 15)),
                                     join_delay=0, churn_rate=0, leave_early=0, leave_rate=0)]}
            track_manifest = [dict(name='video', object_bytes=video_size,
                                   objects_per_second=30, objects_per_group=60,
                                   delivery='subgroup')]
            if model != 'video':
                scenarios[name]['publishers'][0]['object_size'] = video_size
                scenarios[name]['publishers'].extend([
                    dict(namespace='bench', track='audio', bitrate_kbps=128,
                         object_size=320, fps=50, gop_s=.02, duration=duration,
                         delivery='datagram' if model == 'av-mixed' else 'subgroup'),
                    dict(namespace='bench', track='catalog', bitrate_kbps=4.096,
                         object_size=512, fps=1, gop_s=1, duration=duration,
                         delivery='subgroup')])
                audience = scenarios[name]['subscribers'][0]
                audience.pop('track')
                audience['tracks'] = ['catalog', 'video', 'audio']
                track_manifest.extend([
                    dict(name='audio', object_bytes=320, objects_per_second=50,
                         objects_per_group=1,
                         delivery='datagram' if model == 'av-mixed' else 'subgroup'),
                    dict(name='catalog', object_bytes=512, objects_per_second=1,
                         objects_per_group=1, delivery='subgroup')])
            cases.append(dict(name=name, scenario=name, duration=duration,
                              client_count=clients, total_sessions=total,
                              tracks_per_session=len(track_manifest), steady_from=30, min_steady_samples=5,
                              min_delivery_ratio=.95, max_p90_ms=500, max_p99_ms=500,
                              model=model, tracks=track_manifest,
                              publisher_mode='track' if model == 'video' else 'namespace',
                              requested_video_mbps=rate,
                              actual_video_mbps=video_size * 8 * 30 / 1e6,
                              per_viewer_payload_mbps=sum(t['object_bytes'] * 8 * t['objects_per_second']
                                                          for t in track_manifest) / 1e6,
                              description=f'{rate:g} Mbps synthetic video, 30 objects/s, 2-second groups'
                              + ('; 128 kbps synthetic audio and 512-byte synthetic catalog every second'
                                 if model != 'video' else '')))
    output = Path(output)
    # Never overwrite an earlier experiment, even if its files look similar.
    if output.exists() and any(output.iterdir()):
        raise ValueError('Output directory must be new or empty')
    output.mkdir(parents=True, exist_ok=True)
    spec = dict(name='short-video-scale' if model == 'video' else 'short-viewer-scale', client_count=clients,
                model=model,
                scope=('Synthetic single-track fanout' if model == 'video' else
                       'Three synthetic tracks on each viewer connection; catalog payload is not MSF JSON '
                       'and subscriptions use fixed names, not catalog discovery')
                + '; short indicators, not a soak or maximum-capacity proof.',
                load_tool='moq-load-sim',
                transport_model='One client and transport per viewer; subscribers-per-process is process grouping, '
                                'not adaptive-bench shared-transport worker batching.',
                required_capabilities=['multi-track-subscriber-groups', 'p99-reporting',
                                       'one-publisher-session-per-namespace',
                                       'per-track-receiver-evidence',
                                       'per-track-publisher-queued-evidence']
                if model != 'video' else ['p99-reporting'],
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
            size = max(64, round(int(publisher['bitrate_kbps']) * 1000 / 8 / rate))
        bps += size * rate * 8
    return bps * case['total_sessions'] / 1e6


def assess_tracks(case, folders):
    """Assess per-track cumulative samples; never infer audio from video bytes.

    Each host's track-samples.jsonl has one record per five-second report:
    t (elapsed seconds), complete_viewers, tracks keyed by manifest name.
    Tracks carry active_viewers, timed_viewers, total_bytes, total_objects,
    lat_n, p90_ms and p99_ms. Bytes/objects integrate between consecutive
    records, including the record before steady_from. Tails remain worst
    reported track percentiles; they are not population-pooled percentiles.
    """
    reasons, observations = [], []
    unresolved = False
    expected_names = {t['name'] for t in case['tracks']}
    expected_viewers = case['total_sessions'] // case['client_count']
    required_ticks = set(range(case['steady_from'], case['duration'], 5))
    required_ticks = {t for t in required_ticks if t <= case['duration'] - 5}
    for host, folder in folders.items():
        if host == 'relay':
            continue
        path = Path(folder) / 'track-samples.jsonl'
        if not path.is_file():
            unresolved = True
            reasons.append(f'{host}: missing per-track steady delivery and timestamp coverage (track-samples.jsonl)')
            continue
        try:
            rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
            seen = set()
            previous = None
            for row in rows:
                now = float(row['t'])
                if not math.isfinite(now) or now < 0 or (previous and now <= float(previous['t'])):
                    raise ValueError('Sample times must increase and be finite')
                if now < case['steady_from'] - 5:
                    continue  # Warmup may legitimately have no worker reports yet.
                if set(row['tracks']) != expected_names:
                    raise ValueError('Missing or unexpected track')
                if row.get('missing_shards', 0) != 0:
                    raise ValueError('Missing worker shard evidence')
                for name, values in row['tracks'].items():
                    for field in ('active_viewers', 'timed_viewers', 'total_bytes', 'total_objects', 'lat_n'):
                        value = values[field]
                        if type(value) is not int or value < 0:
                            raise ValueError(f'{name}: invalid {field}')
                    for field in ('p90_ms', 'p99_ms'):
                        value = float(values[field])
                        if not math.isfinite(value) or value < 0:
                            raise ValueError(f'{name}: invalid {field}')
                tick = round(now)
                if tick in required_ticks:
                    if tick in seen:
                        raise ValueError('Duplicate steady sample')
                    seen.add(tick)
                    if type(row['complete_viewers']) is not int or row['complete_viewers'] != expected_viewers:
                        reasons.append(f'{host} T+{tick}: incomplete full-viewer population')
                    if previous is None:
                        reasons.append(f'{host} T+{tick}: missing preceding counter sample')
                    else:
                        dt = now - float(previous['t'])
                        if not 2.5 <= dt <= 7.5:
                            reasons.append(f'{host} T+{tick}: missing or irregular report interval')
                        for track in case['tracks']:
                            name = track['name']
                            values, before = row['tracks'][name], previous['tracks'][name]
                            track_dt = float(values.get('counter_time_s', now)) - float(before.get('counter_time_s', previous['t']))
                            if not math.isfinite(track_dt) or not 2.5 <= track_dt <= 7.5:
                                reasons.append(f'{host} T+{tick} {name}: invalid counter sampling interval')
                                continue
                            age = float(values.get('max_sample_age_s', 0))
                            if not math.isfinite(age) or not 0 <= age <= 2.5:
                                reasons.append(f'{host} T+{tick} {name}: stale or invalid shard evidence')
                            if values['active_viewers'] != expected_viewers:
                                reasons.append(f'{host} T+{tick} {name}: incomplete track population')
                            if values['timed_viewers'] != expected_viewers or values['lat_n'] <= 0:
                                reasons.append(f'{host} T+{tick} {name}: missing timestamp coverage')
                            db = values['total_bytes'] - before['total_bytes']
                            do = values['total_objects'] - before['total_objects']
                            if db < 0 or do < 0:
                                reasons.append(f'{host} T+{tick} {name}: cumulative counter reset')
                            expected_objects = track['objects_per_second'] * expected_viewers * track_dt
                            if (do < expected_objects * case['min_delivery_ratio'] or
                                    db < expected_objects * track['object_bytes'] * case['min_delivery_ratio']):
                                reasons.append(f'{host} T+{tick} {name}: delivery below track floor')
                            if values['p90_ms'] <= 0 or values['p99_ms'] <= 0:
                                reasons.append(f'{host} T+{tick} {name}: timing uncertain: non-positive latency tails may conceal clock skew')
                            if values['p90_ms'] > case['max_p90_ms'] or values['p99_ms'] > case['max_p99_ms']:
                                reasons.append(f'{host} T+{tick} {name}: latency SLO exceeded')
                            observations.append(dict(host=host, t=now, track=name, interval_s=track_dt,
                                                     received_bytes=db, received_objects=do))
                previous = row
            if required_ticks - seen:
                reasons.append(f'{host}: missing steady per-track sample(s): {sorted(required_ticks - seen)}')
        except (OSError, ValueError, TypeError, KeyError) as exc:
            reasons.append(f'{host}: invalid per-track evidence ({exc})')
    return dict(passed=not reasons, unresolved=unresolved, reasons=reasons, intervals=observations)


def assess_publisher(case, folder):
    """Check one namespace owner's queued counters, independently of delivery.

    Publisher elapsed time starts before the receivers when publisher_lead_s
    is positive. Source monotonic times measure counter intervals; elapsed_s
    aligns them with the receiver's steady window. Neither queued bytes nor
    namespace registration establish receiver delivery.
    """
    reasons = []
    result = dict(passed=False, unresolved=False, reasons=reasons,
                  scope='Per-track publisher queued counters; receiver delivery is assessed independently')
    path = Path(folder) / 'publisher-samples.jsonl' if folder is not None else None
    if path is None or not path.is_file():
        result['unresolved'] = True
        reasons.append('Missing per-track publisher evidence (publisher-samples.jsonl)')
        return result
    try:
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        names = {track['name'] for track in case['tracks']}
        previous, namespaces = None, set()
        for row in rows:
            namespace = row['namespace']
            if not isinstance(namespace, str) or not namespace:
                raise ValueError('Invalid namespace owner')
            namespaces.add(namespace)
            if (type(row.get('transport_connections')) is not int or
                    row['transport_connections'] != 1 or set(row.get('tracks', {})) != names):
                raise ValueError('Expected one publisher transport and every track')
            if row['state'] not in ('registration_complete', 'running', 'stopping', 'failed'):
                raise ValueError('Unknown publisher state')
            if row['state'] == 'failed':
                reasons.append('Namespace publisher failed: ' + str(row.get('detail', 'unknown failure')))
            for key in ('t', 'elapsed_s'):
                if not math.isfinite(row[key]) or row[key] < 0:
                    raise ValueError('Invalid publisher time')
                if previous and row[key] < previous[key]:
                    raise ValueError('Publisher timestamps went backwards')
            if previous and row['t'] == previous['t']:
                raise ValueError('Publisher source timestamps did not increase')
            for values in row['tracks'].values():
                for key in ('queued_objects', 'queued_bytes'):
                    if type(values.get(key)) is not int or values[key] < 0:
                        raise ValueError('Invalid publisher counters')
            if previous:
                for name in names:
                    if any(row['tracks'][name][key] < previous['tracks'][name][key]
                           for key in ('queued_objects', 'queued_bytes')):
                        raise ValueError('Publisher counter reset')
            previous = row
        if len(namespaces) != 1:
            raise ValueError('Expected exactly one namespace owner for this viewer scenario')
        lead = case.get('publisher_lead_s', 0)
        if not math.isfinite(lead) or lead < 0:
            raise ValueError('Invalid publisher lead time')
        start_time, end_time = case['steady_from'] + lead, case['duration'] - 5 + lead
        steady = [row for row in rows if start_time <= row['elapsed_s'] <= end_time]
        if len(steady) < 5:
            raise ValueError('Missing publisher steady evidence')
        start, end = steady[0], steady[-1]
        duration = end['t'] - start['t']
        if (start['elapsed_s'] > start_time + 2 or end['elapsed_s'] < end_time - 2 or
                duration < end_time - start_time - 4):
            raise ValueError('Insufficient publisher steady coverage')
        if any(b['t'] - a['t'] > 3 or b['elapsed_s'] - a['elapsed_s'] > 3
               for a, b in zip(steady, steady[1:])):
            raise ValueError('Publisher steady telemetry gap')
        intervals = {}
        for track in case['tracks']:
            name = track['name']
            first, last = start['tracks'][name], end['tracks'][name]
            objects = last['queued_objects'] - first['queued_objects']
            size = last['queued_bytes'] - first['queued_bytes']
            floor = track['objects_per_second'] * duration * case['min_delivery_ratio']
            if objects < floor or size < floor * track['object_bytes']:
                reasons.append(name + ': publisher queued payload below floor')
            intervals[name] = dict(queued_objects=objects, queued_bytes=size, interval_s=duration)
        result.update(namespace=next(iter(namespaces)), intervals=intervals)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        reasons.append('Invalid per-track publisher evidence: ' + str(exc))
    result['passed'] = not reasons
    return result


def assess(case, folders, scenario_dir):
    """Combine reports from distinct hosts, preserving failure and worst tails.

    Each client directory contains finished.json, output.log and report.csv.
    A directory named relay is publisher evidence, not a subscriber report.
    Clients use the same start epoch. publisher_lead_s records any publisher
    lead relative to that epoch. Percentiles are NOT pooled.
    """
    sets, reasons, verdicts = [], [], []
    track_evidence = None
    publisher_evidence = None
    if case.get('tracks_per_session', 1) > 1:
        track_evidence = assess_tracks(case, folders)
        reasons.extend(track_evidence['reasons'])
        publisher_evidence = assess_publisher(case, folders.get('relay'))
        reasons.extend(publisher_evidence['reasons'])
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
                per_track_evidence=track_evidence,
                publisher_evidence=publisher_evidence,
                total_sessions=case['total_sessions'],
                track_subscriptions=case['total_sessions'] * case['tracks_per_session'],
                expected_mbps=expected, steady_samples=len(steady),
                mean_received_mbps=statistics.mean(s['mbps'] for s in steady) if steady else None,
                worst_reported_p90_ms=max((s['p90'] for s in steady), default=None),
                worst_reported_p99_ms=max((s['p99'] for s in steady), default=None), samples=samples)
