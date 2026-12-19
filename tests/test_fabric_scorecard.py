"""Mesh scorecard: thresholds, per-run values, grading, run selection, and scorecard.json/scorecard.md."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import config  # noqa: E402
from fabric import scorecard as sc  # noqa: E402

THRESHOLDS = '''
min_repeats = 5
cells = ["moq-fabric/moqx-peering"]

[[metric]]
category = "Convergence"
scenario = "mesh-link-close"
key = "mesh.events.T_svc_ms"
select = { verb = "link.close" }
per_run = "max"
better = "lower"
grades = { A = 250, B = 1000, C = 3000 }
unit = "ms"
note = "graded after the close only"

[[metric]]
category = "Correctness gates"
scenario = "mesh-link-close"
key = "mesh.events.storm"
kind = "gate"
expect = false

[[metric]]
category = "Wire and control"
scenario = "mesh-link-close"
key = "mesh.events.wire_bytes"
per_run = "sum"
better = "lower"
relative = true
grades = { A = 1.25, B = 2, C = 5 }
unit = "bytes"
'''


def mesh_event(index, verb, **kw):
    return dict(dict(index=index, verb=verb, label=None, on='r2', peer='r3', t0=100.0 + index, affected=['sub-r3'],
                     not_recovered=[], T_svc_ms=100.0, gap_max_ms=50.0, lost_max=0, lost_sum=0, dups_sum=0,
                     wire_bytes=20000, T_quiet_ms=400.0, storm=False, cpu_s=0.2), **kw)


def write_run(root, name, adapter='laps', scenario='mesh-link-close', events=(), skipped=(), meta=None,
              summary=True, verdicts=()):
    """A run folder: meta.json, and summary.json with a mesh block of events; skipped: {index: reason}."""
    d = Path(root) / name
    d.mkdir(parents=True)
    m = dict(label=name, provider='docker', test=dict(scenario=scenario, topology='ring'),
             adapters={n: adapter for n in ('r1', 'r2', 'r3')}, unfinished=[],
             images={'r1': {'id': 'sha256:0123456789abcdef', 'tags': [f'{adapter}:t1']}})
    m.update(meta or {})
    (d / 'meta.json').write_text(json.dumps(m))
    if summary:
        evs = [dict(verb=e['verb'], label=e.get('label'), skipped=None) for e in events]
        for i, why in dict(skipped).items():
            evs.insert(i, dict(verb='link.close', label=None, skipped=why))
        s = dict(label=name, scenario=scenario, topology='ring', events=evs, unfinished=[], verdicts=list(verdicts),
                 subscribers={}, mesh=dict(mesh='moq-fabric', events=list(events)))
        (d / 'summary.json').write_text(json.dumps(s))
    return d


def metric(**kw):
    m = dict(category='Continuity', scenario='s', key='mesh.events.lost_max', better='lower',
             grades=dict(A=0, B=1, C=30))
    m.update(kw)
    return sc.checked(m, 'test') | {'index': 1}


def value(summary, **kw):
    return sc.run_value(summary, metric(**kw))


class Thresholds(unittest.TestCase):
    def test_shipped_file_covers_every_mesh_scenario(self):
        th = sc.load(ROOT / 'scorecards/mesh-v1.toml')
        names = {s for m in th['metrics'] for s in m['scenario']}
        for s in ('mesh-reroute-phased', 'mesh-link-close', 'mesh-link-blackhole', 'mesh-node-kill', 'mesh-node-stop',
                  'mesh-node-freeze', 'mesh-link-flap', 'mesh-partition-heal', 'mesh-node-isolate', 'mesh-leave-storm',
                  'mesh-control-cost', 'mesh-impaired-links', 'steady', 'subscribe-race', 'announce-delivery'):
            self.assertIn(s, names)
        gate = next(m for m in th['metrics'] if m['key'] == sc.VERDICTS)
        self.assertEqual((gate['kind'], gate['expect']), ('gate', True))

    def test_bad_tables_say_what_is_wrong(self):
        base = dict(category='Continuity', scenario='s', key='k', better='lower', grades=dict(A=0, B=1, C=30))
        cases = {'better must be lower or higher': dict(base, better='down'),
                 'grades must give A, B and C': dict(base, grades=dict(A=1, B=2)),
                 'A <= B <= C': dict(base, grades=dict(A=3, B=2, C=1)),
                 'a gate needs expect': dict(category='Continuity', scenario='s', key='k', kind='gate'),
                 'a gate takes expect, not better': dict(base, kind='gate', expect=0),
                 'unknown key(s) grade': dict(base, grade='A'),
                 "category 'Speed'": dict(base, category='Speed'),
                 'per_run must be one of': dict(base, per_run='p95')}
        for msg, m in cases.items():
            with self.subTest(msg=msg), self.assertRaises(config.ConfigError) as cm:
                sc.checked(m, 'test')
            self.assertIn(msg, str(cm.exception))

    def test_file_without_metrics_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 't.toml').write_text('min_repeats = 0\n')
            with self.assertRaisesRegex(config.ConfigError, 'min_repeats must be a positive integer'):
                sc.load(Path(tmp) / 't.toml')


class Values(unittest.TestCase):
    S = dict(mesh=dict(events=[mesh_event(0, 'link.down', lost_max=4, label='flap 1/2 down'),
                               mesh_event(1, 'link.clear', lost_max=1, label='flap 1/2 up'),
                               mesh_event(2, 'link.down', lost_max=2, label='flap 2/2 down')]),
             subscribers={'sub-r2': dict(missing=0), 'sub-r3': dict(missing=3)})

    def test_grade_boundaries_lower_and_higher(self):
        lo, hi = dict(A=0, B=1, C=30), dict(A=10, B=5, C=1)
        self.assertEqual([sc.letter(v, lo, 'lower') for v in (0, 0.5, 1, 30, 31)], list('ABBCF'))
        self.assertEqual([sc.letter(v, hi, 'higher') for v in (10, 9, 5, 1, 0.9)], list('ABBCF'))

    def test_per_run_reducers(self):
        want = dict(max=4, min=1, median=2, sum=7, mean=7 / 3, count=3, any=True, all=True)
        for how, v in want.items():
            with self.subTest(how=how):
                self.assertEqual(value(self.S, per_run=how)['value'], v)

    def test_worst_item_by_default(self):
        self.assertEqual(value(self.S)['value'], 4)
        self.assertEqual(value(self.S, better='higher', grades=dict(A=3, B=2, C=1))['value'], 1)

    def test_select_by_field_and_label_prefix(self):
        self.assertEqual(value(self.S, select=dict(verb='link.down'), per_run='sum')['value'], 6)
        self.assertEqual(value(self.S, select=dict(label_prefix='flap 2/2'))['value'], 2)
        self.assertEqual(value(self.S, select=dict(verb='node.kill'))['reason'], 'no item matches verb=node.kill')

    def test_star_maps_over_a_dict(self):
        self.assertEqual(value(self.S, key='subscribers.*.missing')['value'], 3)

    def test_missing_key_and_null(self):
        self.assertEqual(value({}, key='mesh.latency.p99')['reason'], 'no mesh.latency.p99 in the summary')
        self.assertEqual(value(dict(mesh=dict(latency=dict(p99=None))), key='mesh.latency.p99')['reason'],
                         'mesh.latency.p99 is null')

    def test_unrecovered_event_counts_as_never(self):
        ev = mesh_event(0, 'link.close', T_svc_ms=None, ctrl_msgs=None, not_recovered=['sub-r3'])
        s = dict(mesh=dict(events=[ev]))
        self.assertEqual(value(s, key='mesh.events.T_svc_ms')['value'], float('inf'))
        self.assertEqual(value(s, key='mesh.events.ctrl_msgs')['reason'], 'mesh.events.ctrl_msgs is null')
        self.assertEqual(sc.letter(float('inf'), dict(A=250, B=1000, C=3000), 'lower'), 'F')
        self.assertEqual(sc.clean([float('inf'), 1.23456]), ['inf', 1.235])

    def test_skipped_events_are_left_out_with_their_reason(self):
        s = dict(events=[dict(verb='link.close', skipped='laps has no peer_remove'), dict(verb='link.close')],
                 mesh=dict(events=[mesh_event(1, 'link.close', T_svc_ms=80.0)]))
        v = value(s, key='mesh.events.T_svc_ms')
        self.assertEqual((v['value'], v['notes']), (80.0, ['laps has no peer_remove']))
        s['mesh']['events'] = []
        v = value(s, key='mesh.events.T_svc_ms')
        self.assertEqual((v['value'], v['skip'], v['reason']), (None, True, 'SKIP: laps has no peer_remove'))

    def test_gate_over_items_fails_on_any_item(self):
        s = dict(mesh=dict(events=[mesh_event(0, 'link.down'), mesh_event(1, 'link.clear', storm=True)]))
        m = sc.checked(dict(category='Correctness gates', scenario='s', key='mesh.events.storm', kind='gate',
                            expect=False), 't')
        self.assertEqual(sc.run_value(s, m)['value'], True)

    def test_verdicts_pass_gate(self):
        def gate(*rows):
            return sc.run_value(dict(verdicts=[dict(check=c, status=st, reason='why') for c, st in rows]),
                                sc.checked(dict(category='Correctness gates', scenario='s', key=sc.VERDICTS,
                                                kind='gate', expect=True), 't'))
        ok = gate(('a', 'PASS'), ('b', 'XPASS'), ('c', 'SKIP'))
        self.assertEqual((ok['value'], ok['notes']), (True, ['c: why']))
        bad = gate(('a', 'PASS'), ('b', 'XFAIL'))
        self.assertEqual((bad['value'], bad['failed']), (False, ['b']))
        self.assertTrue(gate(('c', 'SKIP'))['skip'])

    def test_cell_names(self):
        self.assertEqual(sc.cell_of({}, dict(adapters=dict(r1='laps', r2='laps'))), 'moq-fabric/laps')
        self.assertEqual(sc.cell_of({}, dict(mesh='mosh', adapters=dict(r1='laps', r2='aiomoqt-relay'))),
                         'mosh/mixed:aiomoqt-relay+laps')
        self.assertEqual(sc.cell_of(dict(mesh=dict(cell='mosh/moqx-peering')), {}), 'mosh/moqx-peering')


class Scorecard(unittest.TestCase):
    """Two cells over repeats: laps with five complete runs, moqx-peering with three, and runs left out."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ['rm', '-rf', str(self.tmp)])
        (self.tmp / 't.toml').write_text(THRESHOLDS)
        self.th = sc.load(self.tmp / 't.toml')
        runs = self.tmp / 'runs'
        for i, t in enumerate((100, 200, 300, 400, 500)):
            write_run(runs / f'laps-{i}', 'mesh-link-close',
                      events=[mesh_event(0, 'link.close', T_svc_ms=float(t), wire_bytes=40000),
                              mesh_event(1, 'link.open', T_svc_ms=9000.0, storm=i == 4)])
        for i in range(3):
            write_run(runs / f'moqx-{i}', 'mesh-link-close', adapter='moqx-peering',
                      events=[mesh_event(1, 'link.close', T_svc_ms=90.0, wire_bytes=20000)],
                      skipped={0: 'first close refused'})
        write_run(runs / 'moqx-partial', 'mesh-link-close', adapter='moqx-peering', meta=dict(partial=True))
        write_run(runs / 'moqx-cut', 'mesh-link-close', adapter='moqx-peering', meta=dict(unfinished=['sub-r3']))
        write_run(runs / 'laps-steady', 'steady', scenario='steady')
        self.runs = runs

    def build(self):
        return sc.build(self.th, [self.runs])

    def entry(self, doc, cell, key):
        return next(e for e in doc['entries'] if e['cell'] == cell and e['key'] == key)

    def test_every_complete_run_feeds_its_cell_and_the_rest_are_listed(self):
        doc = self.build()
        self.assertEqual(list(doc['cells']), ['moq-fabric/moqx-peering', 'moq-fabric/laps'])
        self.assertEqual(len(doc['cells']['moq-fabric/laps']['runs']), 5)
        self.assertEqual({x['run'].split('/')[0]: x['reason'] for x in doc['excluded']},
                         {'moqx-partial': 'partial meta.json: still running or cut short',
                          'moqx-cut': 'clients did not finish: sub-r3', 'laps-steady': 'no metric grades steady'})
        info = doc['cells']['moq-fabric/laps']
        self.assertEqual((info['builds'], info['hosts'], info['adapters']), (['laps:t1@0123456789ab'], ['docker'],
                                                                             ['laps']))

    def test_median_grade_spread_and_incomplete(self):
        doc = self.build()
        e = self.entry(doc, 'moq-fabric/laps', 'mesh.events.T_svc_ms')
        self.assertEqual((e['n'], e['median'], e['min'], e['max'], round(e['p90'], 3), e['grade']),
                         (5, 300, 100, 500, 460, 'B'))
        self.assertEqual(e['values'], [100, 200, 300, 400, 500])
        m = self.entry(doc, 'moq-fabric/moqx-peering', 'mesh.events.T_svc_ms')
        self.assertEqual((m['n'], m['median'], m['grade']), (3, 90, 'I'))
        self.assertEqual(m['skipped'][0]['reason'], 'SKIP (some items): first close refused')

    def test_gate_and_category_grade(self):
        doc = self.build()
        g = self.entry(doc, 'moq-fabric/laps', 'mesh.events.storm')
        self.assertEqual((g['gate'], g['grade']), (dict(passed=4, failed=1, result='FAIL'), 'F'))
        cats = doc['cells']['moq-fabric/laps']['categories']
        self.assertEqual(cats, {'Convergence': 'B', 'Correctness gates': 'F', 'Wire and control': 'A'})

    def test_relative_to_the_best_complete_cell(self):
        doc = self.build()
        e = self.entry(doc, 'moq-fabric/laps', 'mesh.events.wire_bytes')
        self.assertEqual((e['reference'], e['ratio'], e['grade']), ('moq-fabric/laps', 1.0, 'A'))
        self.th['min_repeats'] = 3
        doc = self.build()
        e = self.entry(doc, 'moq-fabric/laps', 'mesh.events.wire_bytes')
        self.assertEqual((e['reference'], e['ratio'], e['grade']), ('moq-fabric/moqx-peering', 3.0, 'C'))

    def test_every_event_skipped_grades_skip(self):
        for i in range(5):
            write_run(self.runs / f'aio-{i}', 'mesh-link-close', adapter='aiomoqt-relay',
                      skipped={0: 'no peer_remove'})
        e = self.entry(self.build(), 'moq-fabric/aiomoqt-relay', 'mesh.events.T_svc_ms')
        self.assertEqual((e['n'], e['grade'], e['skipped'][0]['reason']), (0, 'SKIP', 'SKIP: no peer_remove'))

    def test_meta_only_run_is_analyzed(self):
        write_run(self.runs / 'laps-raw', 'mesh-link-close', summary=False)
        s = json.loads((self.runs / 'laps-0/mesh-link-close/summary.json').read_text())
        with mock.patch.object(sc.report, 'analyze', return_value=s) as analyze:
            doc = self.build()
        analyze.assert_called_once()
        self.assertEqual(len(doc['cells']['moq-fabric/laps']['runs']), 6)

    def test_json_shape(self):
        doc = sc.clean(self.build())
        json.dumps(doc, allow_nan=False)
        self.assertEqual(set(doc), {'thresholds', 'description', 'min_repeats', 'cells', 'entries', 'excluded'})
        e = self.entry(doc, 'moq-fabric/laps', 'mesh.events.T_svc_ms')
        for k in ('category', 'scenario', 'topology', 'cell', 'n', 'median', 'p90', 'min', 'max', 'values', 'grade',
                  'gate', 'skipped', 'runs', 'select', 'per_run', 'unit', 'note'):
            self.assertIn(k, e)
        self.assertEqual(e['runs'][0], {'run': 'laps-0/mesh-link-close', 'value': 100.0})

    def test_markdown_layout(self):
        md = sc.markdown(self.build())
        lines = md.splitlines()
        heads = [x for x in lines if x.startswith('## ')]
        self.assertEqual(heads, ['## Cells', '## Correctness gates', '## Convergence', '## Wire and control',
                                 '## Skipped and incomplete', '## Runs'])
        self.assertIn('| scenario | topology | metric | unit | grades | moq-fabric/moqx-peering | moq-fabric/laps |',
                      lines)
        self.assertIn('| mesh-link-close | ring | mesh.events.T_svc_ms [verb=link.close] max | ms | ≤250/1000/3000 | '
                      '90 [90–90] (3) I | 300 [100–500] (5) B |', lines)
        self.assertIn('| mesh-link-close | ring | mesh.events.storm | - | = false | pass 3/3 I | pass 4/5 F |', lines)
        self.assertIn('| **category** |  |  |  |  | **I** | **B** |', lines)
        self.assertIn('- mesh-link-close, mesh.events.T_svc_ms [verb=link.close] max: graded after the close only',
                      lines)
        self.assertIn('  - SKIP (some items): first close refused (3 runs)', lines)
        self.assertIn('- mesh-link-close on ring (5): ' + ', '.join(f'laps-{i}/mesh-link-close' for i in range(5)),
                      lines)
        self.assertIn('- moqx-cut/mesh-link-close: clients did not finish: sub-r3', lines)

    def test_cli_end_to_end(self):
        out = self.tmp / 'out'
        cmd = [sys.executable, str(ROOT / 'bin/mesh-scorecard.py'), str(self.runs), '--thresholds',
               str(self.tmp / 't.toml'), '--out', str(out)]
        r = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('8 runs in 2 cells, 3 excluded', r.stdout)
        doc = json.loads((out / 'scorecard.json').read_text())
        self.assertEqual(len(doc['entries']), 6)
        self.assertTrue((out / 'scorecard.md').read_text().startswith('# Mesh scorecard'))
        (self.tmp / 'empty').mkdir()
        r = subprocess.run(cmd[:2] + [str(self.tmp / 'empty')] + cmd[3:5], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        r = subprocess.run(cmd[:2] + [str(self.runs), '--thresholds', str(self.tmp / 'none.toml')],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn('none.toml', r.stderr)


if __name__ == '__main__':
    unittest.main()
