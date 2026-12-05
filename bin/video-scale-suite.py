#!/usr/bin/env python3
"""Prepare short aiomoqt video cases or evaluate collected per-client reports."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from video_scale import prepare, assess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    make = sub.add_parser('prepare')
    make.add_argument('--output', required=True, type=Path)
    make.add_argument('--rates', type=float, nargs='+', default=[2, 4, 10], help='Mbps per track')
    make.add_argument('--aggregates', type=float, nargs='+', default=[3600, 7200], help='Target aggregate Mbps')
    make.add_argument('--clients', type=int, default=2)
    make.add_argument('--duration', type=int, default=65)
    make.add_argument('--model', choices=['video', 'av-stream', 'av-mixed'], default='video',
                      help='One video track, or catalog+video+audio on each viewer session; mixed uses audio datagrams')
    report = sub.add_parser('report')
    report.add_argument('--suite', required=True, type=Path)
    report.add_argument('--case', required=True)
    report.add_argument('--client', type=Path, action='append', required=True,
                        help='Artifact directory for each distinct client; repeat for every client')
    report.add_argument('--publisher', type=Path,
                        help='Publisher artifact directory with publisher-samples.jsonl; required for A/V assessment')
    args = parser.parse_args()
    try:
        if args.command == 'prepare':
            result = prepare(args.output, args.rates, args.aggregates, args.clients, args.duration,
                             model=args.model)
        else:
            if len({p.resolve() for p in args.client}) != len(args.client):
                raise ValueError('Each client directory must be distinct')
            spec = json.loads(args.suite.read_text())
            case = next((c for c in spec['cases'] if c['name'] == args.case), None)
            if case is None:
                raise ValueError('Unknown case')
            folders = {f'client{i}': p for i, p in enumerate(args.client)}
            if args.publisher is not None:
                if args.publisher.resolve() in {p.resolve() for p in args.client}:
                    raise ValueError('Publisher and client directories must be distinct')
                folders['relay'] = args.publisher
            result = assess(case, folders, args.suite.parent)
        print(json.dumps(result, indent=2))
        return 0 if args.command == 'prepare' or result['passed'] else 1
    except (ValueError, OSError, KeyError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    raise SystemExit(main())
