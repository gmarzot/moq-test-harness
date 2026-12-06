"""Replay of short scenarios on a recorded TS: file sources, anchored events, one-shot drops, SRT and
MSFTS knobs and the profile search path."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import config  # noqa: E402
from contrib import emu, profiles, topology  # noqa: E402


def drop_profile(points, direction='fwd', **extra):
    return profiles.parse(dict(id='t', rtt_ms=20, event=[dict(kind='drop', at_ms=points, direction=direction, **extra)]), 't')


class Profiles(unittest.TestCase):
    def test_generic_fifo_profiles(self):
        for rtt in (20, 90):
            p = profiles.load(f'fifo30-q35-rtt{rtt}')
            for side in (p.forward, p.reverse):
                self.assertEqual((side.cap_mbit, side.cap_latency_ms, side.cap_aqm, side.loss), (30, 35, 'fifo', None))
                self.assertEqual(side.delay_ms, rtt / 2)
                self.assertEqual(side.tbf_args(20e6), 'rate 30000000bit burst 64kb latency 35ms')
            self.assertEqual(p.events, [])

    def test_drop_points_and_timeline(self):
        p = profiles.parse(dict(id='t', rtt_ms=20, event=[
            dict(kind='drop', at_ms=[1000, 1020.5], label='hit'), dict(kind='outage', at_s=0.5, for_ms=40),
            dict(kind='drop', at_ms=[3000], direction='both')]), 't')
        self.assertEqual(p.drop_points(), [dict(slot=0, name='hit#1', direction='fwd', at_ms=1000.0),
                                           dict(slot=1, name='hit#2', direction='fwd', at_ms=1020.5),
                                           dict(slot=2, name='drop-3#1', direction='both', at_ms=3000.0)])
        self.assertEqual(p.timeline(2.5), [(0.5, 'outage_on', dict(name='outage-2', direction='both')),
                                           (0.54, 'outage_off', dict(name='outage-2', direction='both')),
                                           (1.0, 'drop', dict(name='hit#1', direction='fwd', slot=0)),
                                           (1.0205, 'drop', dict(name='hit#2', direction='fwd', slot=1))])
        self.assertEqual(p.summary(20e6)['drops'], 3)

    def test_drop_rejects(self):
        for ev in (dict(at_ms=[]), dict(at_ms=[100, 110]), dict(at_ms=[200, 100]), dict(at_ms=[-1]),
                   dict(at_ms=500), dict(at_ms=[100], at_s=1), dict(at_ms=[100], direction='up'), dict(at_ms=[True])):
            with self.subTest(ev=ev), self.assertRaises(config.ConfigError):
                profiles.parse(dict(id='t', rtt_ms=20, event=[dict(kind='drop', **ev)]), 't')
        with self.assertRaises(config.ConfigError):
            drop_profile([i * 20 for i in range(profiles.DROP_MAX + 1)])

    def test_profiles_also_load_from_the_config_folder(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / 'profiles' / 'contrib'
            folder.mkdir(parents=True)
            (folder / 'replay-x.toml').write_text('id = "replay-x"\nbase = "fifo30-q35-rtt20"\n\n[[event]]\n'
                                                  'kind = "drop"\nat_ms = [1500.25, 2600]\n')
            (folder / 'clean-50.toml').write_text('id = "clean-50"\nrtt_ms = 7\n')
            with mock.patch.dict(os.environ, {'MOQBENCH_CONFIG': d}):
                p = profiles.load('replay-x')
                self.assertEqual(p.forward.cap_mbit, 30)
                self.assertEqual([x['at_ms'] for x in p.drop_points()], [1500.25, 2600.0])
                self.assertEqual(profiles.load('clean-50').rtt_ms, 7)
                self.assertIn('replay-x', profiles.names())
            self.assertEqual(profiles.load('clean-50').rtt_ms, 50)


if __name__ == '__main__':
    unittest.main()
