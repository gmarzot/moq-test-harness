"""Mesh scorecard: grade fabric runs, grouped by (scenario, topology, cell), against a thresholds file.

Every complete run counts: meta.json not partial and no unfinished client. Other runs are listed with the reason.
"""
import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import statistics
import sys

import config
from fabric import report

ROOT = Path(__file__).resolve().parents[2]
CATEGORIES = ('Correctness gates', 'Continuity', 'Convergence', 'Latency', 'Wire and control', 'Resources')
REDUCERS = {'max': max, 'min': min, 'median': statistics.median, 'sum': sum, 'mean': statistics.fmean,
            'count': len, 'any': any, 'all': all}
RANK = {'A': 0, 'B': 1, 'C': 2, 'I': 3, 'F': 4}
TOP_KEYS = {'description', 'min_repeats', 'cells', 'metric'}
METRIC_KEYS = {'category', 'scenario', 'topology', 'key', 'select', 'per_run', 'better', 'grades', 'kind', 'expect',
               'unit', 'relative', 'reference', 'floor', 'note'}
VERDICTS = 'verdicts_pass'  # derived gate key: every verdict that applies held
HELD = ('PASS', 'XPASS')
NEVER = ('T_svc_ms', 'gap_max_ms')  # None with not_recovered subscribers means never restored
INF = math.inf


def load(path):
    """The thresholds file, checked, with defaults filled."""
    doc = config.read_toml(path)
    bad = set(doc) - TOP_KEYS
    if bad:
        raise config.ConfigError(f'{path}: unknown key(s) {", ".join(sorted(bad))}; expected '
                                 f'{", ".join(sorted(TOP_KEYS))}')
    n = doc.get('min_repeats', 5)
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        raise config.ConfigError(f'{path}: min_repeats must be a positive integer, not {n!r}')
    metrics = [checked(m, f'{path}: metric {i + 1}') for i, m in enumerate(doc.get('metric', []))]
    if not metrics:
        raise config.ConfigError(f'{path}: no [[metric]] tables')
    for i, m in enumerate(metrics):
        m['index'] = i + 1
    if not isinstance(doc.get('cells', []), list) or not all(isinstance(c, str) for c in doc.get('cells', [])):
        raise config.ConfigError(f'{path}: cells must be a list of cell names, e.g. ["moq-fabric/laps"]')
    return dict(path=str(path), description=doc.get('description'), min_repeats=n, cells=list(doc.get('cells', [])),
                metrics=metrics)


def checked(m, where):
    """One [[metric]] table; ConfigError on anything that cannot be graded."""
    def fail(msg):
        raise config.ConfigError(f'{where} ({m.get("key", "no key")}): {msg}')
    bad = set(m) - METRIC_KEYS
    if bad:
        fail(f'unknown key(s) {", ".join(sorted(bad))}; expected {", ".join(sorted(METRIC_KEYS))}')
    for k in ('category', 'scenario', 'key'):
        if not m.get(k):
            fail(f'{k} is required')
    if m['category'] not in CATEGORIES:
        fail(f'category {m["category"]!r} is not one of {", ".join(CATEGORIES)}')
    names = lambda k: [m[k]] if isinstance(m[k], str) else m[k]  # noqa: E731
    if not isinstance(names('scenario'), list) or not all(isinstance(s, str) for s in names('scenario')):
        fail('scenario must be a name or a list of names')
    if m.get('topology') is not None and not all(isinstance(t, str) for t in names('topology')):
        fail('topology must be a name or a list of names')
    if not isinstance(m.get('select', {}), dict):
        fail('select must be a table of item fields to match, e.g. { verb = "link.down" }')
    if m.get('per_run') is not None and m['per_run'] not in REDUCERS:
        fail(f'per_run must be one of {", ".join(REDUCERS)}, not {m["per_run"]!r}')
    if not isinstance(m.get('floor', 0), (int, float)) or isinstance(m.get('floor'), bool):
        fail(f'floor must be a number, not {m["floor"]!r}')
    out = dict(m, scenario=names('scenario'), topology=None if m.get('topology') is None else names('topology'),
               select=m.get('select', {}), per_run=m.get('per_run'), kind=m.get('kind', 'grade'),
               unit=m.get('unit', ''), relative=bool(m.get('relative')), floor=m.get('floor', 0))
    if out['kind'] == 'gate':
        if 'expect' not in m:
            fail('a gate needs expect, the value of a passing run')
        for k in ('better', 'grades', 'relative', 'reference', 'floor'):
            if k in m:
                fail(f'a gate takes expect, not {k}')
        return out
    if out['kind'] != 'grade':
        fail(f'kind must be grade or gate, not {out["kind"]!r}')
    if m.get('better') not in ('lower', 'higher'):
        fail(f'better must be lower or higher, not {m.get("better")!r}')
    g = m.get('grades')
    if (not isinstance(g, dict) or set(g) != set('ABC')
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in g.values())):
        fail('grades must give A, B and C as numbers, e.g. { A = 250, B = 1000, C = 3000 }')
    ascending = m['better'] == 'lower' or out['relative']
    if not (g['A'] <= g['B'] <= g['C'] if ascending else g['A'] >= g['B'] >= g['C']):
        fail('grades must run from A (best) to C: ' + ('A <= B <= C' if ascending else 'A >= B >= C'))
    return out


def reducer(m):
    """The per_run reducer; a graded metric defaults to its worst item, a gate to every item."""
    if m['per_run'] or m['kind'] == 'gate':
        return m['per_run']
    return 'max' if m['better'] == 'lower' else 'min'


def find_runs(paths):
    """Every folder under paths that holds a meta.json or summary.json."""
    found = set()
    for p in map(Path, paths):
        if (p / 'meta.json').is_file() or (p / 'summary.json').is_file():
            found.add(p)
        else:
            found |= {f.parent for name in ('meta.json', 'summary.json') for f in p.rglob(name)}
    return sorted(found)


def load_run(run):
    """(summary, meta, reason): reason says why the run is not complete, else None."""
    try:
        meta = json.loads((run / 'meta.json').read_text()) if (run / 'meta.json').is_file() else {}
    except ValueError as exc:
        return None, {}, f'unreadable meta.json: {exc}'
    if meta.get('partial'):
        return None, meta, 'partial meta.json: still running or cut short'
    try:
        summary = json.loads((run / 'summary.json').read_text()) if (run / 'summary.json').is_file() else None
        # A summary without a mesh block is analyzed again.
        if summary is None or ('mesh' not in summary and meta):
            summary = report.analyze(run)
    except Exception as exc:
        return None, meta, f'cannot be analyzed: {type(exc).__name__}: {exc}'
    unfinished = meta.get('unfinished') or summary.get('unfinished')
    if unfinished:
        return None, meta, f'clients did not finish: {", ".join(map(str, unfinished))}'
    if not summary.get('scenario'):
        return None, meta, 'no scenario in the summary'
    return summary, meta, None


def cell_of(summary, meta):
    """<mesh>/<adapter>, or <mesh>/mixed:<a>+<b> when the relays run several adapters."""
    mesh = summary.get('mesh') if isinstance(summary.get('mesh'), dict) else {}
    if mesh.get('cell') or meta.get('cell'):
        return mesh.get('cell') or meta['cell']
    name = mesh.get('mesh') or meta.get('mesh') or 'moq-fabric'
    ads = sorted(set((meta.get('adapters') or {}).values())) or [meta.get('adapter') or 'unknown']
    return f'{name}/{ads[0]}' if len(ads) == 1 else f'{name}/mixed:{"+".join(ads)}'


def prepared(summary):
    """The summary with each mesh event's skip reason joined from the run's events, plus skipped events the mesh
    block lacks."""
    mesh = summary.get('mesh')
    if not isinstance(mesh, dict) or not isinstance(mesh.get('events'), list):
        return summary
    evs = summary.get('events') or []
    items = [dict(e) for e in mesh['events']]
    for e in items:
        i = e.get('index')
        if not e.get('skipped') and isinstance(i, int) and 0 <= i < len(evs):
            e['skipped'] = evs[i].get('skipped')
    seen = {e.get('index') for e in items}
    items += [dict({k: e.get(k) for k in ('verb', 'label', 'on', 'peer')}, index=i, skipped=e['skipped'])
              for i, e in enumerate(evs) if e.get('skipped') and i not in seen]
    return dict(summary, mesh=dict(mesh, events=items))


def matches(item, select):
    return all(str(item.get('label') or '').startswith(v) if k == 'label_prefix' else item.get(k) == v
               for k, v in select.items())


def resolve(doc, parts, select, found):
    """Values at a dotted path: a list maps over its items that match select, '*' over a dict's values."""
    if isinstance(doc, list):
        found['list'] = True
        out = []
        for item in doc:
            if isinstance(item, dict):
                if not matches(item, select):
                    continue
                if item.get('skipped'):
                    found['skips'].append(str(item['skipped']))
                    continue
            found['items'] += 1
            out += resolve(item, parts, select, found)
        return out
    if not parts:
        return [doc]
    if isinstance(doc, dict):
        if parts[0] == '*':
            return [v for x in doc.values() for v in resolve(x, parts[1:], select, found)]
        if parts[0] in doc:
            if doc[parts[0]] is None and parts[0] in NEVER and doc.get('not_recovered'):
                return [INF]
            return resolve(doc[parts[0]], parts[1:], select, found)
    found['missing'] = True
    return []


def verdicts_pass(summary, found):
    """[True] when every verdict that applies held (PASS or XPASS; XFAIL is a known failure); SKIPs give reasons."""
    rows = summary.get('verdicts')
    if rows is None:
        found['missing'] = True
        return []
    found['list'] = True
    found['skips'] += [f'{v.get("check")}: {v.get("reason")}' for v in rows if v.get('status') == 'SKIP']
    applied = [v for v in rows if v.get('status') != 'SKIP']
    found['items'] = len(applied)
    found['failed'] = [v.get('check') for v in applied if v.get('status') not in HELD]
    return [not found['failed']] if applied else []


def run_value(summary, m):
    """One run's value for a metric, or the reason there is none; notes are reasons of skipped items."""
    found = dict(list=False, missing=False, items=0, skips=[], failed=[])
    if m['key'] == VERDICTS:
        vals = verdicts_pass(summary, found)
    else:
        vals = resolve(prepared(summary), m['key'].split('.'), m['select'], found)
    vals = [v for v in vals if v is not None]
    notes = sorted(set(found['skips']))
    out = dict(value=None, reason=None, skip=False, notes=notes, failed=found['failed'][:5], list=found['list'])
    if not vals:
        if notes:
            out.update(reason='SKIP: ' + '; '.join(notes), skip=True, notes=[])
        elif found['missing']:
            out['reason'] = f'no {m["key"]} in the summary'
        elif found['list'] and not found['items']:
            out['reason'] = f'no item matches {fmt_select(m["select"])}' if m['select'] else 'no items'
        else:
            out['reason'] = f'{m["key"]} is null'
        return out
    how = reducer(m)
    odd = [v for v in vals if not isinstance(v, (int, float))]
    if odd and how not in (None, 'count', 'any', 'all'):
        out['reason'] = f'{m["key"]} is not a number: {odd[0]!r}'
    elif how:
        out['value'] = REDUCERS[how](vals)
    else:
        out['value'] = next((v for v in vals if v != m['expect']), m['expect'])
    return out


def pct(values, p):
    """report.pct, safe with inf."""
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * p / 100
    lo = int(k)
    if k == lo or s[lo + 1] == s[lo]:
        return s[lo]
    return s[lo] + (s[lo + 1] - s[lo]) * (k - lo)


def letter(value, grades, better):
    for g in 'ABC':
        if (value <= grades[g]) if better == 'lower' else (value >= grades[g]):
            return g
    return 'F'


def entry(m, scenario, topo, cell, runs, min_repeats):
    """One metric for one cell: per-run values, their spread, and the grade (of the median) or gate result."""
    rows = [dict(run=r['run'], **run_value(r['summary'], m)) for r in runs]
    values = [x['value'] for x in rows if x['value'] is not None]
    nums = [v for v in values if isinstance(v, (int, float)) and (m['kind'] == 'grade' or not isinstance(v, bool))]
    n = len(values)
    skipped = defaultdict(list)
    for x in rows:
        if x['reason']:
            skipped[x['reason']].append(x['run'])
        elif x['notes']:
            skipped['SKIP (some items): ' + '; '.join(x['notes'])].append(x['run'])
    e = dict(category=m['category'], scenario=scenario, topology=topo, cell=cell, metric=m['index'], key=m['key'],
             select=m['select'], per_run=reducer(m) if any(x['list'] for x in rows) else m['per_run'],
             kind=m['kind'], unit=m['unit'], n=n,
             median=statistics.median(nums) if nums and len(nums) == n else None, p90=pct(nums, 90),
             min=min(nums, default=None), max=max(nums, default=None), values=values,
             skipped=[dict(reason=k, runs=v) for k, v in skipped.items()],
             runs=[{k: x[k] for k in ('run', 'value', 'reason', 'failed') if x[k] or k == 'value'} for x in rows])
    if m.get('note'):
        e['note'] = m['note']
    all_skip = n == 0 and bool(rows) and all(x['skip'] for x in rows)
    short = 'SKIP' if all_skip else 'I' if n < min_repeats else None
    if m['kind'] == 'gate':
        failed = sum(v != m['expect'] for v in values)
        e.update(expect=m['expect'], gate=dict(passed=n - failed, failed=failed,
                                               result=('FAIL' if failed else 'PASS') if n else None))
        e['grade'] = 'F' if failed else short or 'A'
        return e
    e.update(better=m['better'], grades=m['grades'], relative=m['relative'], gate=None)
    e['grade'] = short or (None if m['relative'] else letter(e['median'], m['grades'], m['better']))
    return e


def relate(row, m, min_repeats):
    """Grade each cell's median as a multiple of the reference: the named cell, else the best complete cell."""
    have = [e for e in row if e['median'] is not None]
    pool = [e for e in have if e['n'] >= min_repeats] or have
    if not pool:
        return
    lower = m['better'] == 'lower'
    named = [e for e in have if e['cell'] == m.get('reference')]
    ref = named[0] if named else (min if lower else max)(pool, key=lambda e: e['median'])
    base = max(ref['median'], m['floor'])
    for e in have:
        v = max(e['median'], m['floor'])
        worse, best = (v, base) if lower else (base, v)
        ratio = 1.0 if worse == best else worse / best if best > 0 else INF
        e.update(reference=ref['cell'], ratio=ratio)
        if e['grade'] is None:
            e['grade'] = letter(ratio, m['grades'], 'lower')


def grade(th, runs):
    """Entries for every metric, scenario and topology the runs cover, one per cell."""
    groups = defaultdict(list)
    for r in runs:
        groups[r['scenario'], r['topology'], r['cell']].append(r)
    entries = []
    for m in th['metrics']:
        for scen in m['scenario']:
            topos = sorted({t for s, t, _ in groups if s == scen and (m['topology'] is None or t in m['topology'])},
                           key=str)
            for topo in topos:
                row = [entry(m, scen, topo, cell, groups[s, t, cell], th['min_repeats'])
                       for s, t, cell in groups if (s, t) == (scen, topo)]
                if m['relative']:
                    relate(row, m, th['min_repeats'])
                entries += row
    return entries


def worse(a, b):
    if a in (None, 'SKIP'):
        return b
    if b == 'SKIP':
        return a
    return a if RANK[a] >= RANK[b] else b


def builds(meta, summary):
    """Each relay image as tag@short id."""
    imgs = [i for i in (meta.get('images') or {}).values() if i] or [i for i in [meta.get('relay_image')] if i]
    out = {f'{(i.get("tags") or ["untagged"])[0]}@{(i.get("id") or "").split(":")[-1][:12]}' for i in imgs}
    return out or set(summary.get('relay_image') or [])


def cell_info(runs, entries):
    """Per cell: mesh, adapters, builds, timer settings, host kinds, the runs that fed it, and category grades."""
    info = {}
    for r in runs:
        meta, s = r['meta'], r['summary']
        c = info.setdefault(r['cell'], dict(mesh=set(), adapters=set(), builds=set(), timers=set(), hosts=set(),
                                            runs=[], categories={}))
        c['mesh'].add((s.get('mesh') or {}).get('mesh') or meta.get('mesh') or 'moq-fabric')
        c['adapters'] |= {a for a in (meta.get('adapters') or {}).values() if a}
        c['builds'] |= builds(meta, s)
        if meta.get('timers'):
            c['timers'].add(json.dumps(meta['timers'], sort_keys=True))
        c['hosts'].add(meta.get('provider') or 'unknown')
        c['runs'].append(dict(run=r['run'], scenario=r['scenario'], topology=r['topology']))
    for e in entries:
        cats = info[e['cell']]['categories']
        cats[e['category']] = worse(cats.get(e['category']), e['grade'])
    return {cell: {k: sorted(v) if isinstance(v, set) else v for k, v in c.items()} for cell, c in info.items()}


def build(th, paths):
    """The scorecard document for the runs under paths."""
    scenarios = {s for m in th['metrics'] for s in m['scenario']}
    runs, excluded = [], []
    for d in find_runs(paths):
        name = f'{d.resolve().parent.name}/{d.resolve().name}'
        summary, meta, why = load_run(d)
        if why is None and summary['scenario'] not in scenarios:
            why = f'no metric grades {summary["scenario"]}'
        if why:
            excluded.append(dict(run=name, reason=why))
            continue
        runs.append(dict(run=name, scenario=summary['scenario'], topology=summary.get('topology'),
                         cell=cell_of(summary, meta), summary=summary, meta=meta))
    entries = grade(th, runs)
    cells = cell_info(runs, entries)
    order = [c for c in th['cells'] if c in cells] + sorted(c for c in cells if c not in th['cells'])
    path = Path(th['path']).resolve()
    return dict(thresholds=str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else th['path'],
                description=th['description'], min_repeats=th['min_repeats'],
                cells={c: cells[c] for c in order}, entries=entries, excluded=excluded)


def clean(x):
    """JSON-safe: inf as "inf", floats to 3 places."""
    if isinstance(x, dict):
        return {k: clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [clean(v) for v in x]
    if isinstance(x, float):
        return 'inf' if math.isinf(x) else report.r3(x)
    return x


def num(v):
    if v is None:
        return '-'
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, str):
        return v
    if math.isinf(v):
        return 'inf'
    if float(v).is_integer():
        return str(int(v))
    return f'{v:.3g}' if abs(v) < 1000 else str(round(v))


def fmt_select(sel):
    return ', '.join(f'{k}={num(v) if not isinstance(v, list) else v}' for k, v in sel.items())


def label(e):
    sel = f' [{fmt_select(e["select"])}]' if e['select'] else ''
    return f'{e["key"]}{sel}' + (f' {e["per_run"]}' if e['per_run'] else '')


def bounds(e):
    if e['kind'] == 'gate':
        return f'= {num(e["expect"])}'
    sign = '×' if e['relative'] else '≤' if e['better'] == 'lower' else '≥'
    return sign + '/'.join(num(e['grades'][g]) for g in 'ABC')


def cell_text(e):
    if e is None:
        return '-'
    if e['kind'] == 'gate' and e['n']:
        return f'pass {e["gate"]["passed"]}/{e["n"]} {e["grade"]}'
    if not e['n']:
        return f'- (0) {e["grade"]}'
    spread = f' [{num(e["min"])}–{num(e["max"])}]' if e['min'] is not None else ''
    ratio = f' ×{e["ratio"]:.2f}' if e.get('ratio') is not None and not math.isinf(e['ratio']) else (
        ' ×inf' if e.get('ratio') is not None else '')
    return f'{num(e["median"])}{spread} ({e["n"]}){ratio} {e["grade"]}'


def esc(s):
    return str(s).replace('|', '\\|')


def table(cols, rows):
    return ['| ' + ' | '.join(cols) + ' |', '|' + '---|' * len(cols)] + ['| ' + ' | '.join(map(esc, r)) + ' |'
                                                                         for r in rows]


def markdown(doc):
    """scorecard.md: cells, one table per category, skipped and incomplete, and the runs behind each cell."""
    cells, n = list(doc['cells']), doc['min_repeats']
    out = [f'# Mesh scorecard{": " + doc["description"] if doc.get("description") else ""}', '',
           f'Thresholds `{doc["thresholds"]}`. Every complete run counts; a cell needs {n} runs of a scenario to be '
           'graded. Cells read `median [min–max] (n) grade`, graded on the median: A, B, C, else F; I is incomplete '
           f'(fewer than {n} runs), SKIP is nothing to grade. Gates read `pass k/n`: one failing run fails the gate. '
           '× marks a multiple of the reference cell. A category grade is the worst grade in it.', '', '## Cells', '']
    out += table(['cell', 'mesh', 'adapters', 'builds', 'timers', 'hosts', 'runs'],
                 [[c, ', '.join(i['mesh']), ', '.join(i['adapters']) or '-', '<br>'.join(i['builds']) or '-',
                   '<br>'.join(i['timers']) or '-', ', '.join(i['hosts']), str(len(i['runs']))]
                  for c, i in doc['cells'].items()])
    for cat in CATEGORIES:
        rows = defaultdict(dict)
        for e in doc['entries']:
            if e['category'] == cat:
                rows[e['metric'], e['scenario'], e['topology']][e['cell']] = e
        if not rows:
            continue
        body = []
        for (_, scen, topo), by_cell in rows.items():
            e = next(iter(by_cell.values()))
            body.append([scen, topo or '-', label(e), e['unit'] or '-', bounds(e)]
                        + [cell_text(by_cell.get(c)) for c in cells])
        body.append(['**category**', '', '', '', ''] + [f'**{doc["cells"][c]["categories"].get(cat, "-")}**'
                                                         for c in cells])
        out += ['', f'## {cat}', ''] + table(['scenario', 'topology', 'metric', 'unit', 'grades'] + cells, body)
        notes = dict.fromkeys((e['scenario'], label(e), e['note']) for by in rows.values() for e in by.values()
                              if e.get('note'))
        out += [''] + [f'- {s}, {k}: {t}' for s, k, t in notes] if notes else []
    out += ['', '## Skipped and incomplete', '']
    gaps = [e for e in doc['entries'] if e['grade'] in ('I', 'SKIP') or e['skipped']]
    for e in gaps:
        out.append(f'- {e["cell"]}, {e["scenario"]} on {e["topology"] or "-"}, {label(e)}: {e["grade"]}, '
                   f'{e["n"]} of {n} runs graded')
        out += [f'  - {s["reason"]} ({len(s["runs"])} run{"s" * (len(s["runs"]) != 1)})' for s in e['skipped']]
    if not gaps:
        out.append('None.')
    out += ['', '## Runs', '', 'Every complete run of a scenario feeds its cell. A run is left out only when its '
            'meta.json is partial, a client did not finish, it cannot be analyzed, or no metric grades its scenario.']
    for c, i in doc['cells'].items():
        out += ['', f'### {c}', '']
        by = defaultdict(list)
        for r in i['runs']:
            by[r['scenario'], r['topology']].append(r['run'])
        out += [f'- {s} on {t or "-"} ({len(rs)}): {", ".join(rs)}' for (s, t), rs in sorted(by.items(), key=str)]
    out += ['', '### Excluded', '']
    out += [f'- {x["run"]}: {x["reason"]}' for x in doc['excluded']] or ['None.']
    return '\n'.join(out)


def main(argv):
    p = argparse.ArgumentParser(prog='mesh-scorecard.py', description='Grade fabric runs into scorecard.json and '
                                'scorecard.md.')
    p.add_argument('paths', nargs='+', help='run folders, or folders holding them')
    p.add_argument('--thresholds', default=str(ROOT / 'scorecards/mesh-v1.toml'))
    p.add_argument('--out', help='where scorecard.json and scorecard.md go (default: the first path)')
    a = p.parse_args(argv)
    missing = [x for x in a.paths if not Path(x).exists()]
    try:
        if missing:
            raise config.ConfigError(f'no such folder: {", ".join(missing)}')
        th = load(a.thresholds)
    except config.ConfigError as exc:
        print(f'mesh-scorecard: {exc}', file=sys.stderr)
        return 2
    doc = build(th, a.paths)
    out = Path(a.out or a.paths[0])
    out.mkdir(parents=True, exist_ok=True)
    (out / 'scorecard.json').write_text(json.dumps(clean(doc), indent=1) + '\n')
    (out / 'scorecard.md').write_text(markdown(doc) + '\n')
    runs = sum(len(c['runs']) for c in doc['cells'].values())
    print(f'{out / "scorecard.md"}: {runs} runs in {len(doc["cells"])} cells, {len(doc["excluded"])} excluded')
    return 0 if runs else 1
