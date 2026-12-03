import csv
import importlib.util
import json
from pathlib import Path
import pytest

spec = importlib.util.spec_from_file_location('video_scale', Path(__file__).resolve().parents[1] / 'lib/video_scale.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def reports(tmp_path):
    spec = m.prepare(tmp_path / 'suite', rates=[2], aggregates=[400], clients=2)
    case = spec['cases'][0]
    folders = {}
    for i in range(2):
        p = tmp_path / str(i)
        p.mkdir()
        (p / 'finished.json').write_text('{"runner_exit":0}')
        (p / 'output.log').write_text('RESULT: OK\n')
        write_rows(p)
        folders[str(i)] = p
    return case, folders, tmp_path / 'suite'


def write_rows(p, rate=200, live=100, p99=20):
    with (p / 'report.csv').open('w') as f:
        w = csv.writer(f)
        w.writerow(['t', 'live', 'rx_mbps', 'p90_ms', 'p99_ms'])
        for t in range(30, 65, 5):
            w.writerow([t, live, rate, 10, p99])


def test_population_split_and_short_holds(tmp_path):
    s = m.prepare(tmp_path / 'suite')
    assert [c['total_sessions'] for c in s['cases']] == [1800, 3600, 900, 1800, 360, 720]
    for c in s['cases']:
        scenario = json.loads((tmp_path / 'suite' / (c['scenario'] + '.json')).read_text())
        assert scenario['subscribers'][0]['subs'] * 2 == c['total_sessions']
        assert scenario['publishers'][0]['duration'] == 65


def test_aggregates_without_averaging_tails(tmp_path):
    c, fs, root = reports(tmp_path)
    write_rows(fs['1'], p99=250)
    r = m.assess(c, fs, root)
    assert r['passed'] and r['mean_received_mbps'] == 400
    assert r['worst_reported_p99_ms'] == 250


@pytest.mark.parametrize('change', ['delivery', 'population', 'latency', 'missing', 'tool', 'nan'])
def test_false_success_is_rejected(tmp_path, change):
    c, fs, root = reports(tmp_path)
    if change == 'delivery': write_rows(fs['1'], rate=150)
    if change == 'population': write_rows(fs['1'], live=90)
    if change == 'latency': write_rows(fs['1'], p99=501)
    if change == 'missing': (fs['1'] / 'report.csv').unlink()
    if change == 'tool': (fs['1'] / 'finished.json').write_text('{"runner_exit":124}')
    if change == 'nan': write_rows(fs['1'], rate=float('nan'))
    assert not m.assess(c, fs, root)['passed']


def test_preserves_existing_results(tmp_path):
    m.prepare(tmp_path / 'suite')
    with pytest.raises(ValueError, match='new or empty'):
        m.prepare(tmp_path / 'suite')
