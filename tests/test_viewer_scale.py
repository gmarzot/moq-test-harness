import csv
import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('video_scale', Path(__file__).resolve().parents[1] / 'lib/video_scale.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


@pytest.mark.parametrize('model', ['av-stream', 'av-mixed'])
def test_one_viewer_has_three_tracks_and_bounded_total_rate(tmp_path, model):
    suite = m.prepare(tmp_path / model, rates=[2, 4, 10], aggregates=[1600, 2400, 3200],
                      clients=2, duration=55, model=model)
    assert len(suite['cases']) == 9
    for case in suite['cases']:
        scenario = json.loads((tmp_path / model / (case['scenario'] + '.json')).read_text())
        assert len(scenario['subscribers']) == 1
        audience = scenario['subscribers'][0]
        assert 'track' not in audience
        assert audience['tracks'] == ['catalog', 'video', 'audio']
        assert audience['subs'] * 2 == case['total_sessions']
        assert case['tracks_per_session'] == 3
        assert case['publisher_mode'] == 'namespace'
        assert case['steady_from'] == 30 and case['duration'] == 55
        video = next(p for p in scenario['publishers'] if p['track'] == 'video')
        audio = next(p for p in scenario['publishers'] if p['track'] == 'audio')
        cat = next(p for p in scenario['publishers'] if p['track'] == 'catalog')
        assert audio['object_size'] * audio['fps'] * 8 == 128000
        assert cat['object_size'] * cat['fps'] * 8 == 4096
        assert audio['delivery'] == ('datagram' if model == 'av-mixed' else 'subgroup')
        assert audio['object_size'] <= 1150
        assert cat['delivery'] == 'subgroup'
        assert video['fps'] == 30 and video['gop_s'] == 2
        assert abs(case['requested_video_mbps'] - case['actual_video_mbps']) < .00012
        assert m.expected_mbps(case, tmp_path / model) == pytest.approx(
            case['total_sessions'] * case['per_viewer_payload_mbps'])
    for case, target in zip(suite['cases'], [1600, 2400, 3200] * 3):
        assert m.expected_mbps(case, tmp_path / model) <= target


def test_synthetic_scope_is_explicit(tmp_path):
    suite = m.prepare(tmp_path / 'av', rates=[2], aggregates=[400], model='av-mixed')
    assert 'not MSF JSON' in suite['scope']
    assert 'not adaptive-bench shared-transport' in suite['transport_model']


def test_total_only_evidence_does_not_pass_as_complete_viewers(tmp_path):
    root = tmp_path / 'av'
    suite = m.prepare(root, rates=[2], aggregates=[400], model='av-stream')
    case = suite['cases'][0]
    folders = {}
    for i in range(2):
        p = tmp_path / str(i)
        p.mkdir()
        (p / 'finished.json').write_text('{"runner_exit":0}')
        (p / 'output.log').write_text('RESULT: OK\n')
        with (p / 'report.csv').open('w') as f:
            w = csv.writer(f)
            w.writerow(['t', 'live', 'rx_mbps', 'p90_ms', 'p99_ms'])
            for t in range(30, 65, 5):
                w.writerow([t, case['total_sessions'] // 2, m.expected_mbps(case, root) / 2, 10, 20])
        folders[str(i)] = p
    report = m.assess(case, folders, root)
    assert not report['passed']
    assert len(report['reasons']) == 3 and 'per-track steady delivery' in report['reasons'][0]
    assert report['publisher_evidence']['unresolved']
    assert report['track_subscriptions'] == case['total_sessions'] * 3


def test_unknown_model_does_not_create_output(tmp_path):
    with pytest.raises(ValueError, match='Model must'):
        m.prepare(tmp_path / 'bad', model='typo')
    assert not (tmp_path / 'bad').exists()


def track_evidence(tmp_path):
    root = tmp_path / 'av'
    suite = m.prepare(root, rates=[2], aggregates=[400], model='av-mixed')
    case = suite['cases'][0]
    folders = {}
    viewers = case['total_sessions'] // 2
    for i in range(2):
        p = tmp_path / str(i)
        p.mkdir()
        rows = []
        for t in range(25, 65, 5):
            row = dict(t=t, complete_viewers=viewers, tracks={})
            for tr in case['tracks']:
                n = int(t * tr['objects_per_second'] * viewers)
                row['tracks'][tr['name']] = dict(active_viewers=viewers, timed_viewers=viewers,
                    total_objects=n, total_bytes=n * tr['object_bytes'], lat_n=viewers,
                    p90_ms=10, p99_ms=20)
            rows.append(row)
        (p / 'track-samples.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
        folders[str(i)] = p
    return case, folders


def test_integrated_track_delivery_passes_with_complete_evidence(tmp_path):
    case, folders = track_evidence(tmp_path)
    result = m.assess_tracks(case, folders)
    assert result['passed'] and not result['unresolved']
    assert len(result['intervals']) == 7 * 3 * 2


@pytest.mark.parametrize('failure', ['missing-track', 'audio-stall', 'catalog-stall', 'zero-timing',
                                    'population', 'reset', 'missing-interval', 'missing-shard', 'high-tail'])
def test_one_client_cannot_hide_bad_track_evidence(tmp_path, failure):
    case, folders = track_evidence(tmp_path)
    p = folders['1'] / 'track-samples.jsonl'
    rows = [json.loads(x) for x in p.read_text().splitlines()]
    row = rows[2]  # t35; client0 remains healthy
    if failure == 'missing-track': del row['tracks']['audio']
    if failure.endswith('-stall'):
        name = failure.removesuffix('-stall')
        row['tracks'][name]['total_objects'] = rows[1]['tracks'][name]['total_objects']
        row['tracks'][name]['total_bytes'] = rows[1]['tracks'][name]['total_bytes']
        # Extra video traffic cannot compensate for missing audio/catalog.
        row['tracks']['video']['total_bytes'] *= 10
    if failure == 'zero-timing': row['tracks']['audio'].update(lat_n=0, timed_viewers=0)
    if failure == 'population': row['complete_viewers'] -= 1
    if failure == 'reset': row['tracks']['audio']['total_bytes'] = 0
    if failure == 'missing-interval': rows.pop(2)
    if failure == 'missing-shard': row['missing_shards'] = 1
    if failure == 'high-tail': row['tracks']['audio']['p99_ms'] = 501
    p.write_text(''.join(json.dumps(r) + '\n' for r in rows))
    result = m.assess_tracks(case, folders)
    assert not result['passed'] and result['reasons']


@pytest.mark.parametrize('field', ['p90_ms', 'p99_ms'])
def test_zero_track_tail_cannot_mask_negative_clock_skew(tmp_path, field):
    case, folders = track_evidence(tmp_path)
    path = folders['1'] / 'track-samples.jsonl'
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    # Positive sample counts do not establish valid one-way timing if max(0, tail)
    # erased a negative observation caused by clock offset.
    rows[2]['tracks']['audio'][field] = 0
    assert rows[2]['tracks']['audio']['lat_n'] > 0
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
    result = m.assess_tracks(case, folders)
    assert not result['passed']
    assert any('audio: timing uncertain' in reason for reason in result['reasons'])


@pytest.mark.parametrize('rate', [2, 4, 10, 2.12345, .0001])
def test_default_video_preserves_workload_and_describes_derived_shape(tmp_path, rate):
    suite = m.prepare(tmp_path / 'video', rates=[rate], aggregates=[rate * 20])
    case = suite['cases'][0]
    scenario = json.loads((tmp_path / 'video' / (case['scenario'] + '.json')).read_text())
    publisher = scenario['publishers'][0]
    # This is the pre-A/V publisher shape. Preserve fixed 30 fps and let
    # PubSpec derive object size from the serialized integer-kbps bitrate.
    assert publisher == dict(namespace='bench', track='video',
                             bitrate_kbps=round(rate * 1000), fps=30,
                             gop_s=2, duration=65, streams=1)
    expected_size = max(64, round(publisher['bitrate_kbps'] * 1000 / 8 / 30))
    assert case['tracks'] == [dict(name='video', object_bytes=expected_size,
                                   objects_per_second=30, objects_per_group=60,
                                   delivery='subgroup')]
    assert case['actual_video_mbps'] == expected_size * 8 * 30 / 1e6
    assert case['per_viewer_payload_mbps'] == case['actual_video_mbps']
    assert m.expected_mbps(case, tmp_path / 'video') == pytest.approx(
        case['per_viewer_payload_mbps'] * case['total_sessions'])


def publisher_evidence(tmp_path, lead=0):
    case = m.prepare(tmp_path / 'cases', rates=[2], aggregates=[400],
                     model='av-stream', duration=55)['cases'][0]
    case['publisher_lead_s'] = lead
    rows = [dict(namespace='bench', transport_connections=1, state='running',
                 t=100 + t, elapsed_s=t, tracks={track['name']: dict(
                     queued_objects=t * track['objects_per_second'],
                     queued_bytes=t * track['objects_per_second'] * track['object_bytes'])
                     for track in case['tracks']}) for t in range(25, 53 + lead)]
    folder = tmp_path / 'publisher'
    folder.mkdir()
    (folder / 'publisher-samples.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
    return case, folder, rows


@pytest.mark.parametrize('lead', [0, 2])
def test_publisher_window_matches_receiver_timeline(tmp_path, lead):
    case, folder, _ = publisher_evidence(tmp_path, lead)
    result = m.assess_publisher(case, folder)
    assert result['passed']
    assert result['intervals']['audio'] == dict(queued_objects=1000, queued_bytes=320000, interval_s=20)


@pytest.mark.parametrize('failure', ['missing-track', 'audio-stall', 'catalog-stall', 'reset',
                                    'connections', 'boolean-connections', 'namespace', 'failure', 'gap', 'short', 'reversed-time'])
def test_publisher_requires_each_track_and_one_healthy_owner(tmp_path, failure):
    case, folder, rows = publisher_evidence(tmp_path)
    if failure == 'missing-track':
        del rows[12]['tracks']['audio']
    if failure.endswith('-stall'):
        for row in rows:
            row['tracks'][failure.removesuffix('-stall')] = dict(queued_objects=0, queued_bytes=0)
    if failure == 'reset': rows[12]['tracks']['audio']['queued_bytes'] = 0
    if failure == 'connections': rows[12]['transport_connections'] = 3
    if failure == 'boolean-connections': rows[12]['transport_connections'] = True
    if failure == 'namespace': rows[-1]['namespace'] = 'replacement'
    if failure == 'failure': rows[-1].update(state='failed', detail='connection lost')
    if failure == 'gap': rows = [r for r in rows if not 35 <= r['elapsed_s'] <= 39]
    if failure == 'short': rows = rows[:-10]
    if failure == 'reversed-time': rows[12]['elapsed_s'] = 0
    (folder / 'publisher-samples.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
    result = m.assess_publisher(case, folder)
    assert not result['passed'] and result['reasons']


def test_av_assessment_requires_publisher_and_receiver_evidence(tmp_path):
    case, folders = track_evidence(tmp_path)
    root = tmp_path / 'av'
    for folder in folders.values():
        (folder / 'finished.json').write_text('{"runner_exit":0}')
        (folder / 'output.log').write_text('RESULT: OK\n')
        with (folder / 'report.csv').open('w') as stream:
            writer = csv.writer(stream)
            writer.writerow(['t', 'live', 'rx_mbps', 'p90_ms', 'p99_ms'])
            for t in range(30, 65, 5):
                writer.writerow([t, case['total_sessions'] // 2, m.expected_mbps(case, root) / 2, 10, 20])
    assert not m.assess(case, folders, root)['passed']
    publisher, rows = tmp_path / 'publisher', []
    publisher.mkdir()
    for t in range(25, 65):
        rows.append(dict(namespace='bench', transport_connections=1, state='running', t=100+t, elapsed_s=t,
                         tracks={tr['name']: dict(queued_objects=t * tr['objects_per_second'],
                             queued_bytes=t * tr['objects_per_second'] * tr['object_bytes']) for tr in case['tracks']}))
    (publisher / 'publisher-samples.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
    folders['relay'] = publisher
    assert m.assess(case, folders, root)['passed']
    (folders['1'] / 'track-samples.jsonl').unlink()
    assert not m.assess(case, folders, root)['passed']
