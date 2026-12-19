#!/usr/bin/env python3
"""Grade relay meshes from fabric runs: every complete run, grouped by (scenario, topology, cell).

  ./bin/mesh-scorecard.py <run folders or parents...> [--thresholds scorecards/mesh-v1.toml] [--out DIR]

Reads each run's summary.json (bin/fabric-report.py), or analyzes a run that has only meta.json, and writes
scorecard.json and scorecard.md into DIR (default: the first path). Exits 1 when no complete run was found.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from fabric import scorecard  # noqa: E402

if __name__ == '__main__':
    sys.exit(scorecard.main(sys.argv[1:]))
