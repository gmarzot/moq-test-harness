import hashlib
import difflib
import ast
import asyncio
import importlib.util
import json
import math
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1] / 'patches/aiomoqt-track-report'
spec = importlib.util.spec_from_file_location('apply_overlay', ROOT / 'apply-overlay.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def fixture(tmp_path):
    source = tmp_path / 'original.py'
    source.write_bytes(b'print("before")\n')
    candidate = tmp_path / 'load_sim.py'
    candidate.write_bytes(b'print("after")\n')
    patch = tmp_path / 'load_sim.track-report.patch'
    patch.write_text(''.join(difflib.unified_diff(source.read_text().splitlines(True),
                     candidate.read_text().splitlines(True), fromfile='a/load_sim.py', tofile='b/load_sim.py')))
    (tmp_path / 'manifest.json').write_text(json.dumps(dict(
        original_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        patch_sha256=hashlib.sha256(patch.read_bytes()).hexdigest(),
        candidate_sha256=hashlib.sha256(candidate.read_bytes()).hexdigest())))
    return source


def test_overlay_is_new_and_preserves_source(tmp_path):
    source = fixture(tmp_path)
    original = source.read_bytes()
    target = tmp_path / 'overlay.py'
    m.apply(source, target, tmp_path)
    assert source.read_bytes() == original
    assert target.read_bytes() == (tmp_path / 'load_sim.py').read_bytes()
    with pytest.raises(FileExistsError):
        m.apply(source, target, tmp_path)


@pytest.mark.parametrize('what', ['original.py', 'load_sim.track-report.patch'])
def test_hash_mismatch_writes_nothing(tmp_path, what):
    source = fixture(tmp_path)
    (tmp_path / what).write_text('# unexpected revision\n')
    target = tmp_path / 'overlay.py'
    with pytest.raises(ValueError, match='SHA mismatch'):
        m.apply(source, target, tmp_path)
    assert not target.exists()


def namespace_helpers():
    """Exercise the complete helper addition without vendoring upstream source."""
    lines = (ROOT / 'load_sim.track-report.patch').read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line == '+def publisher_batches(specs):')
    added = []
    for line in lines[start:]:
        if not line.startswith('+'):
            break
        added.append(line[1:])
    tree = ast.parse('\n'.join(added))
    namespace = dict(math=math, asyncio=asyncio)
    exec(compile(tree, 'namespace-publisher-patch', 'exec'), namespace)
    return namespace


def publisher_specs():
    return [SimpleNamespace(key='bench/' + name, namespace='bench', track=name,
                            start_delay=0, duration=55)
            for name in ('video', 'audio', 'catalog')]


@pytest.mark.parametrize('invalid', ['duplicate', 'duration', 'infinite', 'negative'])
def test_namespace_batch_rejects_incompatible_tracks(invalid):
    helper = namespace_helpers()['publisher_batches']
    specs = publisher_specs()
    assert len(helper(specs)) == 1
    if invalid == 'duplicate': specs.append(specs[0])
    if invalid == 'duration': specs[1].duration += 1
    if invalid == 'infinite': specs[1].duration = float('inf')
    if invalid == 'negative': specs[1].start_delay = -1
    with pytest.raises(ValueError):
        helper(specs)


def test_all_tracks_attach_before_single_namespace_announcement(monkeypatch):
    namespace = namespace_helpers()
    calls, events = [], []
    stop = asyncio.Event()

    class Session:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def client_session_init(self): calls.append('setup')
        def close(self): calls.append('close')

    class Client:
        def __init__(self, *args, **kwargs): calls.append('connection')
        def connect(self): return Session()

    class Track:
        def __init__(self, session, **kwargs):
            self.trackname = kwargs['trackname']
            self._total_sent, self._total_bytes = 2, kwargs['object_size'] * 2
        def attach(self): calls.append(('attach', self.trackname))
        async def publish(self, **kwargs):
            assert sum(isinstance(call, tuple) and call[0] == 'attach' for call in calls) == 3
            calls.append(('publish', self.trackname, kwargs['announce_namespace']))
            if self.trackname == 'catalog': stop.set()

    package, track_module, types_module = (ModuleType(name) for name in ('aiomoqt', 'aiomoqt.track', 'aiomoqt.types'))
    track_module.PublishedTrack = Track
    types_module.ForwardingPreference = SimpleNamespace(DATAGRAM='datagram', SUBGROUP='subgroup')
    for module in (package, track_module, types_module):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    namespace.update(MOQTClient=Client, _bridge_stop_event=lambda _: stop,
                     parse_relay_url=lambda *a, **k: SimpleNamespace(host='localhost', port=4444, path='', use_quic=True),
                     apply_compat=lambda _: None, _transport_options=lambda _: {},
                     time=SimpleNamespace(monotonic=lambda: 1), _post=lambda _, event: events.append(event))
    cfg = dict(relay_url='moqt://localhost:4444/', namespace='bench', namespace_tracks=[
        dict(track=name, object_size=size, group_size=group, streams=1, fps=rate, delivery=delivery)
        for name, size, group, rate, delivery in [('video', 8333, 60, 30, 'subgroup'),
                                                ('audio', 320, 1, 50, 'datagram'),
                                                ('catalog', 512, 1, 1, 'subgroup')]])
    asyncio.run(namespace['_namespace_publisher_task'](cfg, None, None))
    assert calls.count('connection') == 1
    publications = [call for call in calls if isinstance(call, tuple) and call[0] == 'publish']
    assert len(publications) == 3 and sum(call[2] for call in publications) == 1
    assert events[0]['state'] == 'registration_complete'
    assert set(events[0]['tracks']) == {'video', 'audio', 'catalog'}


def test_publisher_health_needs_each_track_and_propagates_namespace_failure():
    specs = publisher_specs()
    members = {spec.key: SimpleNamespace(spec=spec, published=False, namespace_failure=None) for spec in specs}
    owner = members[specs[0].key]
    owner.namespace_specs = specs
    event = dict(namespace='bench', state='running', tracks={
        spec.track: dict(queued_objects=1, queued_bytes=320) for spec in specs})
    event['tracks']['audio'] = dict(queued_objects=0, queued_bytes=0)
    helper = namespace_helpers()['apply_namespace_publisher_event']
    helper(owner, event, members)
    assert members['bench/video'].published and not members['bench/audio'].published
    event.update(state='failed', detail='connection lost')
    helper(owner, event, members)
    assert all(member.namespace_failure == 'connection lost' for member in members.values())
