#!/usr/bin/env python3
"""Check staged Git blobs (default), or a revision, before sharing a tree.

Optional --deny-file contains private, literal strings, one per line. Blank lines
and # comments are ignored. Keep that file outside the repository. Findings name
only the path and rule, never matching contents. This is not a complete secret
scanner or a substitute for reviewing every commit being published.
"""
import argparse
from pathlib import Path
import re
import subprocess
import sys


def git(*args):
    return subprocess.check_output(['git', *args])


def entries(ref):
    if ref:
        for item in git('ls-tree', '-rz', ref).split(b'\0'):
            if not item:
                continue
            meta, name = item.split(b'\t', 1)
            mode, kind, oid = meta.split()
            yield name.decode(), oid.decode(), kind == b'blob'
    else:
        for item in git('ls-files', '--stage', '-z').split(b'\0'):
            if not item:
                continue
            meta, name = item.split(b'\t', 1)
            mode, oid, stage = meta.split()
            if stage != b'0':
                raise ValueError('unmerged index; resolve conflicts before checking')
            yield name.decode(), oid.decode(), mode != b'160000'


def private_path(name):
    p = Path(name)
    return (any(part in {'.testbed', '.terraform', '.oci', 'results'} for part in p.parts)
            or p.name == '.env' or p.name.startswith('.env.') and p.name != '.env.example'
            or '.tfstate' in p.name
            or p.suffix in {'.tfplan', '.pem', '.key', '.p12', '.pfx'}
            or p.name.endswith(('.local.toml', '.local.tfvars', '.local.sh')))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ref', help='revision to scan instead of the staging index')
    parser.add_argument('--deny-file', type=Path, help='external file of private literal strings')
    args = parser.parse_args()
    patterns = {
        'cloud identifier': re.compile(rb'ocid[0-9]+\.[a-z]+\.[a-z0-9]+\.[a-z0-9.]{24,}', re.I),
        'private key': re.compile(rb'-----BEGIN (?:[A-Z0-9]+ )*PRIVATE' + rb' KEY-----'),
        'access token': re.compile(rb'\b(?:AKIA[A-Z0-9]{16}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|xox[baprs]-[A-Za-z0-9-]{20,})\b'),
    }
    try:
        denied = [line.strip().lower().encode() for line in args.deny_file.read_text().splitlines()
                  if line.strip() and not line.lstrip().startswith('#')] if args.deny_file else []
        findings = []
        count = 0
        for name, oid, blob in entries(args.ref):
            count += 1
            if private_path(name):
                findings.append((name, 'local-only path'))
            if not blob:
                findings.append((name, 'submodule contents not audited'))
                continue
            data = git('cat-file', 'blob', oid)
            for label, pattern in patterns.items():
                if pattern.search(data):
                    findings.append((name, label))
            if any(value in data.lower() or value in name.lower().encode() for value in denied):
                findings.append((name, 'private deny-list match'))
        for name, rule in findings:
            print(f'{name}: {rule}', file=sys.stderr)
        if findings:
            return 1
        print(f'Checked {count} Git blobs from {args.ref or "index"}; no configured matches. Review still required.')
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f'Cannot complete publication check: {type(exc).__name__}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
