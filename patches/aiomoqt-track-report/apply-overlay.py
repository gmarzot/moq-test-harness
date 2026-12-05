#!/usr/bin/env python3
"""Create a namespace publisher/reporting overlay from verified load_sim source.

This helper never overwrites the source or an existing destination. Run the
overlay with the matching aiomoqt environment after local validation.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent


def apply(source, output, root=ROOT):
    source, output, root = Path(source), Path(output), Path(root)
    manifest = json.loads((root / 'manifest.json').read_text())
    original = source.read_bytes()
    if hashlib.sha256(original).hexdigest() != manifest['original_sha256']:
        raise ValueError('Source SHA mismatch; rebase the instrumentation explicitly')
    patch = (root / 'load_sim.track-report.patch').read_bytes()
    if hashlib.sha256(patch).hexdigest() != manifest['patch_sha256']:
        raise ValueError('Patch SHA mismatch; no overlay written')
    # Isolate patch's temporary/reject files and never patch the source path.
    with tempfile.TemporaryDirectory(prefix='moq-track-overlay-') as staging:
        staging = Path(staging)
        before, patch_file, after = (staging / n for n in ('original.py', 'change.patch', 'overlay.py'))
        before.write_bytes(original)
        patch_file.write_bytes(patch)
        result = subprocess.run(['patch', '--batch', '--fuzz=0', '--no-backup-if-mismatch',
                                 '--output', str(after), str(before), str(patch_file)],
                                cwd=staging, capture_output=True, text=True)
        if result.returncode:
            raise ValueError('Patch did not apply exactly; no overlay written')
        candidate = after.read_bytes()
    if hashlib.sha256(candidate).hexdigest() != manifest['candidate_sha256']:
        raise ValueError('Patched candidate SHA mismatch; no overlay written')
    compile(candidate, str(output), 'exec')
    with output.open('xb') as stream:
        stream.write(candidate)
    return dict(output=str(output), sha256=manifest['candidate_sha256'], source_unchanged=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(apply(args.source, args.output), indent=2))
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(2, f'STOP: {exc}\n')
