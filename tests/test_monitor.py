"""moqbench monitor: spec checks, generated scripts and units, and the per-second rollup."""
import collections
import datetime
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(ROOT / 'remote' / 'monitor'))

from monitor import cli, deploy, spec  # noqa: E402
import clock  # noqa: E402
import frames  # noqa: E402
import rollup  # noqa: E402

SPEC = '''
name = "t"
[receiver]
ssh = "u@192.0.2.10"
dir = "mon"
python = "venv/bin/python"
srt = "/opt/srt/bin/srt-live-transmit"
[sender]
ssh = "src"
dir = "/srv/p2p"
python = "/srv/venv/bin/python"
srt = "/srv/srt/bin/srt-live-transmit"
cpus = "6-7"
source = "docker rm -f s 2>/dev/null; exec docker run --rm --name s img -O ip 127.0.0.1:{port}"
source_stop = "docker rm -f s"
[[lane]]
name = "relay-a"
kind = "relay"
url = "moqt://relay.example:4433"
namespace = "a/b/c"
[[lane]]
name = "moqt"
kind = "moqt"
port = 4440
[[lane]]
name = "moqt-repair"
kind = "moqt"
port = 4441
repair_ms = 250
[[lane]]
name = "srt-500"
kind = "srt"
port = 4442
latency_ms = 500
rtt_ms = 60
'''


PUB = (SPEC.replace('name = "t"\n', 'name = "t"\nbudgets = [500, 200]\n', 1)
       .replace('srt = "/opt/srt/bin/srt-live-transmit"\n', 'srt = "/opt/srt/bin/srt-live-transmit"\nclock_port = 4449\n', 1)
       + '''
[[publisher]]
name = "pub"
url = ["moqt://a.example:4433", "moqt://b.example:4433"]
[[lane]]
name = "via-a"
kind = "relay"
url = "moqt://a.example:4433"
publisher = "pub"
[[lane]]
name = "merge"
kind = "relay"
url = ["moqt://a.example:4433", "moqt://b.example:4433"]
ha = "merge"
publisher = "pub"
''')


def load(text=SPEC):
    with tempfile.NamedTemporaryFile('w', suffix='.toml', delete=False) as f:
        f.write(text)
    try:
        return spec.load(f.name)
    finally:
        os.unlink(f.name)


class SpecTest(unittest.TestCase):
    def test_lanes(self):
        mon = load()
        self.assertEqual([x.name for x in mon.lanes], ['relay-a', 'moqt', 'moqt-repair', 'srt-500'])
        self.assertEqual(mon.lanes[0].buffers, list(spec.RELAY_BUFFERS))
        self.assertEqual(mon.lanes[3].buffers, [500])
        self.assertEqual(mon.receiver.address, '192.0.2.10')

    def test_rejected(self):
        bad = {
            'p2p lanes without a sender': SPEC.split('[sender]')[0] + SPEC.split('cpus = "6-7"\n')[1].split('\n', 1)[1],
            'repeated port': SPEC.replace('port = 4441', 'port = 4440'),
            'unknown kind': SPEC.replace('kind = "srt"', 'kind = "rist"'),
            'srt without latency': SPEC.replace('latency_ms = 500\n', ''),
            'moqt with buffers': SPEC.replace('port = 4440\n', 'port = 4440\nbuffers = [500]\n'),
            'bad name': SPEC.replace('name = "moqt"\n', 'name = "MoQT"\n'),
            'unknown key': SPEC.replace('rtt_ms = 60', 'rtt_ms = 60\nlatency = 1'),
            'label not a string': SPEC.replace('rtt_ms = 60', 'rtt_ms = 60\nlabel = 5'),
            'label too long': SPEC.replace('rtt_ms = 60', f'rtt_ms = 60\nlabel = "{"x" * 49}"'),
            'detail on two lines': SPEC.replace('rtt_ms = 60', 'rtt_ms = 60\ndetail = "a\\nb"'),
            'path too long': SPEC.replace('name = "t"\n', f'name = "t"\npath = "{"x" * 121}"\n'),
        }
        for why, text in bad.items():
            with self.subTest(why), self.assertRaises(spec.SpecError):
                load(text)


    def test_budgets_publishers_and_clock(self):
        mon = load(PUB)
        self.assertEqual(mon.budgets, [200, 500])
        self.assertEqual(load().budgets, list(spec.BUDGETS))
        self.assertEqual([(p.name, p.url) for p in mon.publishers], [('pub', ['moqt://a.example:4433', 'moqt://b.example:4433'])])
        self.assertEqual(mon.lanes[-1].publisher, 'pub')
        self.assertTrue(mon.clock() and not load().clock())
        bad = {
            'budgets not a list': PUB.replace('budgets = [500, 200]', 'budgets = 500'),
            'a zero budget': PUB.replace('budgets = [500, 200]', 'budgets = [0, 200]'),
            'a relay not of the publisher': PUB.replace('url = "moqt://a.example:4433"\npublisher', 'url = "moqt://c:4433"\npublisher'),
            'an unknown publisher': PUB.replace('publisher = "pub"', 'publisher = "nope"'),
            'namespace and publisher': PUB.replace('publisher = "pub"', 'publisher = "pub"\nnamespace = "a/b"'),
            'a publisher without url': PUB.replace('url = ["moqt://a.example:4433", "moqt://b.example:4433"]\n[[lane]]', '[[lane]]'),
            'a publisher named like a unit': PUB.replace('name = "pub"', 'name = "clock"'),
            'a lane named like a unit': SPEC.replace('name = "moqt"\n', 'name = "fan"\n'),
            'clock on a lane port': PUB.replace('clock_port = 4449', 'clock_port = 4440'),
            'a lane budget not scored': PUB.replace('rtt_ms = 60', 'rtt_ms = 60\nbudget_ms = 300'),
            'srt latency at its budget': PUB.replace('rtt_ms = 60', 'rtt_ms = 60\nbudget_ms = 500'),
            'a negative lane budget': PUB.replace('repair_ms = 250\n', 'repair_ms = 250\nbudget_ms = -1\n'),
        }
        for why, text in bad.items():
            with self.subTest(why), self.assertRaises(spec.SpecError):
                load(text)


    def test_labels_and_path(self):
        mon = load(SPEC.replace('name = "t"\n', 'name = "t"\npath = "sender → receiver, long path"\n')
                   .replace('rtt_ms = 60', 'rtt_ms = 60\nlabel = " SRT, direct "\ndetail = "latency 500 ms"'))
        self.assertEqual(mon.path, 'sender → receiver, long path')
        self.assertEqual((mon.lanes[3].label, mon.lanes[3].detail), ('SRT, direct', 'latency 500 ms'))
        self.assertEqual((mon.lanes[0].label, mon.lanes[0].detail), ('', ''))
        self.assertEqual(load().path, '')

    def test_bakeoff_example(self):
        mon = spec.load(ROOT / 'monitors' / 'bakeoff.example.toml')
        self.assertEqual((mon.name, mon.budgets, mon.clock()), ('bakeoff', [120, 500], True))
        self.assertEqual([(x.name, x.kind, x.ha, x.budget_ms) for x in mon.lanes],
                         [('srt-120', 'srt', '', 120), ('srt-500', 'srt', '', 500), ('moqt', 'moqt', '', 0),
                          ('moqt-tuned-120', 'moqt', '', 120), ('moqt-tuned-500', 'moqt', '', 500),
                          ('relay-repair', 'relay', '', 500),
                          ('ha-failover-120', 'relay', 'failover', 120), ('ha-failover-500', 'relay', 'failover', 500),
                          ('ha-merge-120', 'relay', 'merge', 120), ('ha-merge-500', 'relay', 'merge', 500)])
        for x in mon.lanes:
            if x.budget_ms and x.kind != 'srt':
                self.assertEqual((x.repair_ms, x.deadline_ms, x.delivery_timeout_ms), (x.budget_ms,) * 3, x.name)
        tx = deploy.tx_scripts(mon, '/home/s')
        self.assertIn('ip 127.0.0.1:5000', tx['source'])
        self.assertIn('--fetch-history', tx['moqt-tuned-120'])
        self.assertNotIn('--fetch-history', tx['moqt'])
        self.assertIn('--deadline 120 --delivery-timeout 120', deploy.rx_lane_script(mon, 3, mon.lanes[3], '/home/u'))
        files, units = deploy.receiver_files(mon, '/home/u', 'u')
        self.assertIn('moqmon-bakeoff-rx-ha-merge-500.service', units)
        self.assertEqual(json.loads(files['monitor.json'])['budgets'], [120, 500])


class ScriptTest(unittest.TestCase):
    def setUp(self):
        self.mon = load()

    def test_relay_lane(self):
        s = deploy.rx_lane_script(self.mon, 0, self.mon.lanes[0], '/home/u')
        self.assertIn('sub_media moqt://relay.example:4433 -N a/b/c --draft 18 --analyze -i 1 --report - -t 0', s)
        self.assertIn('/home/u/venv/bin/python /home/u/mon/bin/stamp.py data --watchdog 30 -- '
                      '/home/u/venv/bin/python -m aiomoqt.tools.sub_media', s)
        self.assertIn('[ $((SECONDS - s)) -ge 30 ] && sleep 1 || sleep 10; done', s)

    def test_ha_relay_lane(self):
        mon = load(SPEC + '[[lane]]\nname = "ha"\nkind = "relay"\nurl = ["moqt://a:4433", "moqt://b:4433"]\n'
                          'ha = "failover"\nnamespace = "a/b/c"\n')
        s = deploy.rx_lane_script(mon, 0, mon.lanes[-1], '/home/u')
        self.assertIn('sub_media moqt://a:4433 moqt://b:4433 -N a/b/c --draft 18 --ha failover --analyze', s)
        for bad in ('url = ["moqt://a:4433", "moqt://b:4433"]', 'url = "moqt://a:4433"\nha = "merge"',
                    'url = ["moqt://a:4433", "moqt://b:4433"]\nha = "both"'):
            with self.assertRaises(spec.SpecError):
                load(SPEC + f'[[lane]]\nname = "ha"\nkind = "relay"\n{bad}\nnamespace = "a/b/c"\n')

    def test_moqt_lane_ports_match(self):
        s = deploy.rx_lane_script(self.mon, 1, self.mon.lanes[1], '/home/u')
        p0, _ = deploy.tap_ports(1, self.mon.lanes[1])
        self.assertIn(f'--ts-out udp://127.0.0.1:{p0}', s)
        self.assertIn(f'tstap.py --udp out=127.0.0.1:{p0} --clock real', s)
        self.assertNotIn('playout', s)
        self.assertIn('-Q -p 4440 --cert tls/cert.pem --key tls/key.pem -N moqmon/t/moqt', s)
        self.assertNotIn('--repair', s)
        self.assertIn('--repair 250', deploy.rx_lane_script(self.mon, 2, self.mon.lanes[2], '/home/u'))

    def test_srt_lane(self):
        s = deploy.rx_lane_script(self.mon, 3, self.mon.lanes[3], '/home/u')
        self.assertIn('srt://:4442?mode=listener&latency=500', s)
        self.assertIn('/opt/srt/bin/srt-live-transmit', s)
        p0, _ = deploy.tap_ports(3, self.mon.lanes[3])
        self.assertIn(f'udp://127.0.0.1:{p0}', s)
        self.assertIn(f'--udp out=127.0.0.1:{p0}', s)

    def test_sender(self):
        tx = deploy.tx_scripts(self.mon, '/home/s')
        self.assertEqual(set(tx), {'source', 'fan', 'moqt', 'moqt-repair', 'srt-500'})
        self.assertIn('ip 127.0.0.1:5000', tx['source'])
        self.assertIn('udpfan.py 127.0.0.1:5000 127.0.0.1:5001 127.0.0.1:5002 127.0.0.1:5003', tx['fan'])
        self.assertIn('pub_media moqt://192.0.2.10:4440 -k --pub-ns --draft 18 -N moqmon/t/moqt '
                      '--ts udp://@127.0.0.1:5001 --msfts --msfts-packets 348', tx['moqt'])
        self.assertNotIn('--fetch-history', tx['moqt'])
        self.assertIn('--fetch-history', tx['moqt-repair'])
        self.assertIn('"udp://127.0.0.1:5003" "srt://192.0.2.10:4442?mode=caller&latency=500', tx['srt-500'])

    def test_publisher_lanes_and_source_clock(self):
        mon = load(PUB)
        tx = deploy.tx_scripts(mon, '/home/s')
        self.assertEqual(set(tx), {'source', 'fan', 'moqt', 'moqt-repair', 'srt-500', 'pub', 'clock'})
        self.assertIn('udpfan.py 127.0.0.1:5000 ' + ' '.join(f'127.0.0.1:{p}' for p in range(5001, 5006)), tx['fan'])
        self.assertIn('pub_media moqt://a.example:4433 moqt://b.example:4433 --pub-both --draft 18 -N moqmon/t/pub '
                      '--ts udp://@127.0.0.1:5004 --msfts --msfts-packets 348 --timestamp-mapping --fetch-history ', tx['pub'])
        self.assertIn('/home/s/srv/p2p/bin/clock.py send --udp 127.0.0.1:5005 --to 192.0.2.10:4449'.replace('/home/s/srv', ''),
                      tx['clock'])
        self.assertIn('--msfts-packets 348 --timestamp-mapping --cc-algo bbr', tx['moqt'])
        s = deploy.rx_lane_script(mon, 4, mon.lanes[4], '/home/u')
        self.assertIn('sub_media moqt://a.example:4433 -N moqmon/t/pub --draft 18 --ts-out udp://127.0.0.1:6040 --analyze', s)
        s = deploy.rx_lane_script(mon, 5, mon.lanes[5], '/home/u')
        self.assertIn('sub_media moqt://a.example:4433 moqt://b.example:4433 -N moqmon/t/pub --draft 18 --ha merge', s)
        check = 'bin/frames.py --source /home/u/mon/clock/frames --log frames '
        self.assertIn(check + '--udp out=127.0.0.1:6040', deploy.rx_lane_script(mon, 4, mon.lanes[4], '/home/u'))
        self.assertIn(check + '--udp out=127.0.0.1:6010', deploy.rx_lane_script(mon, 1, mon.lanes[1], '/home/u'))
        self.assertIn(check + '--udp out=', deploy.rx_lane_script(mon, 3, mon.lanes[3], '/home/u'))
        foreign = deploy.rx_lane_script(mon, 0, mon.lanes[0], '/home/u')       # not the monitor's source
        self.assertNotIn('frames.py', foreign + deploy.rx_lane_script(self.mon, 3, self.mon.lanes[3], '/home/u'))
        self.assertNotIn('--ts-out', foreign)
        units = deploy.receiver_files(mon, '/home/u', 'u')[1]
        self.assertIn('CPUWeight=200', units['moqmon-t-rx-via-a.service'])
        self.assertNotIn('CPUWeight', units['moqmon-t-rx-relay-a.service'])
        files, units = deploy.receiver_files(mon, '/home/u', 'u')
        self.assertIn('/home/u/mon/bin/clock.py serve --port 4449 --out /home/u/mon/clock\n', files['run/rx-clock.sh'])
        self.assertIn(f'Nice={deploy.LANE_NICE}', units['moqmon-t-rx-clock.service'])
        self.assertTrue(json.loads(files['monitor.json'])['clock'])
        files, units = deploy.sender_files(mon, '/srv', 'gm')
        self.assertIn('moqmon-t-tx-clock.service', units)
        self.assertIn('bin/tslib.py', files)
        self.assertNotIn('moqmon-t-rx-clock.service', deploy.receiver_files(self.mon, '/home/u', 'u')[1])


    def test_units(self):
        files, units = deploy.sender_files(self.mon, '/srv', 'gm')
        self.assertTrue(all('CPUAffinity=6-7' in u for u in units.values()))
        self.assertIn("ExecStop=-/bin/bash -c 'docker rm -f s'\nExecStopPost=-/bin/bash -c 'docker rm -f s'\n"
                      "SuccessExitStatus=137 143", units['moqmon-t-tx-source.service'])
        self.assertNotIn('ExecStopPost', units['moqmon-t-tx-fan.service'])
        files, units = deploy.receiver_files(self.mon, '/home/u', 'u')
        self.assertIn('moqmon-t-rx-relay-a.service', units)
        self.assertIn('moqmon-t-rx-rollup.service', units)
        self.assertTrue(all(u.startswith('# moqmon-hash ') for u in units.values()))
        m = json.loads(files['monitor.json'])
        self.assertEqual(m['lanes'][3], dict(name='srt-500', kind='srt', buffers=list(spec.BUDGETS), tap='out'))
        self.assertEqual((m['lanes'][0]['buffers'], m['lanes'][1]['tap'], m['budgets'], m['clock']),
                         (list(spec.BUDGETS), 'out', list(spec.BUDGETS), False))

    def test_lane_budget(self):
        mon = load(PUB.replace('latency_ms = 500', 'latency_ms = 450\nbudget_ms = 500'))
        self.assertEqual(mon.lanes[3].budget_ms, 500)
        m = json.loads(deploy.monitor_json(mon))
        self.assertEqual([x['buffers'] for x in m['lanes']], [[200, 500], [200, 500], [200, 500], [500], [200, 500], [200, 500]])
        self.assertIn('latency=450&', deploy.receiver_files(mon, '/home/u', 'u')[0]['run/rx-srt-500.sh'])

    def test_paused_lane(self):
        mon = load(PUB.replace('ha = "merge"\n', 'ha = "merge"\npaused = true\n'))
        self.assertEqual([x.name for x in mon.lanes], ['relay-a', 'moqt', 'moqt-repair', 'srt-500', 'via-a'])
        self.assertEqual([x.name for x in mon.paused], ['merge'])
        self.assertEqual(mon.order, ['relay-a', 'moqt', 'moqt-repair', 'srt-500', 'via-a', 'merge'])
        m = json.loads(deploy.monitor_json(mon))
        self.assertEqual([x['name'] for x in m['lanes']], mon.order[:-1])
        self.assertEqual([x.get('tap') for x in m['lanes']], [None, 'out', 'out', 'out', 'out'])  # relay-a: no publisher
        self.assertEqual(m['paused'], [dict(name='merge', kind='relay', buffers=[200, 500], tap='out')])
        self.assertEqual(m['order'], mon.order)
        files, units = deploy.receiver_files(mon, '/home/u', 'u')
        self.assertFalse([k for k in [*files, *units] if 'merge' in k])
        with self.assertRaisesRegex(spec.SpecError, 'paused is true or false'):
            load(SPEC.replace('rtt_ms = 60', 'rtt_ms = 60\npaused = "yes"'))
        with self.assertRaisesRegex(spec.SpecError, 'not paused'):
            load(SPEC.replace('kind = "', 'paused = true\nkind = "'))

    def test_files_carry_the_deploy_time(self):
        with tarfile.open(fileobj=io.BytesIO(deploy.tar_of({'www/index.html': 'x'}))) as t:
            self.assertGreater(t.getmember('www/index.html').mtime, time.time() - 60)

    def test_monitor_json_labels_and_run(self):
        mon = load(SPEC.replace('rtt_ms = 60', 'rtt_ms = 60\nlabel = "SRT, direct"\ndetail = "latency 500 ms"'))
        builds = {'receiver': {'aiomoqt': '1.0'}, 'sender': {'aiomoqt': '1.0', 'srt': '1.5'}}
        files, units = deploy.receiver_files(mon, '/home/u', 'u', builds)
        m = json.loads(files['monitor.json'])
        self.assertEqual(m['lanes'][3], dict(name='srt-500', kind='srt', buffers=list(spec.BUDGETS), tap='out',
                                             label='SRT, direct', detail='latency 500 ms'))
        self.assertNotIn('label', m['lanes'][0])
        self.assertEqual(m['run'], dict(source='MPEG-TS, 20 Mb/s mux', path='sender → receiver, 60 ms RTT',
                                        builds=builds))
        mon.path = 'a → b'
        self.assertEqual(deploy.run_info(mon)['path'], 'a → b')
        # labels change monitor.json, so the rollup restarts and no lane or sender unit does
        _, plain = deploy.receiver_files(load(), '/home/u', 'u')
        changed = {n for n in units if units[n].split('\n')[0] != plain[n].split('\n')[0]}
        self.assertEqual(changed, {'moqmon-t-rx-rollup.service'})
        self.assertEqual(deploy.sender_files(mon, '/srv', 'gm'), deploy.sender_files(load(), '/srv', 'gm'))

    def test_builds(self):
        calls = []
        out = 'aiomoqt 0.15.0\naiopquic 0.8.0\nsrt 1.5.7\n'
        orig = deploy.ssh
        deploy.ssh = lambda host, cmd, data=None, check=True: calls.append(cmd) or out
        try:
            found = deploy.builds('rx', '/home/u', self.mon.receiver)
            self.mon.receiver.srt = ''
            deploy.builds('rx', '/home/u', self.mon.receiver)
        finally:
            deploy.ssh = orig
        self.assertEqual(found, {'aiomoqt': '0.15.0', 'aiopquic': '0.8.0', 'srt': '1.5.7'})
        self.assertIn('/home/u/venv/bin/python -c ', calls[0])
        self.assertIn('/opt/srt/bin/srt-live-transmit -version', calls[0])
        self.assertNotIn('srt-live-transmit', calls[1])

    def test_live_feed_and_srt_stats_cadence(self):
        files, _ = deploy.receiver_files(self.mon, '/home/u', 'u')
        self.assertIn('/home/u/mon/bin/rollup.py /home/u/mon --loop 30 --live 5\n', files['run/rollup.sh'])
        pps = int(self.mon.sender.mux_bps / 8 / 1316)
        s = deploy.rx_lane_script(self.mon, 3, self.mon.lanes[3], '/home/u')
        self.assertIn(f'-chunk:1316 -s:{pps} -pf:json -statsout:tap/$run/srt-rcv.json', s)

    def test_tap_priority_and_cpu_weights(self):
        files, units = deploy.receiver_files(self.mon, '/home/u', 'u')
        tap = f'\nnice -n {deploy.TAP_NICE - deploy.LANE_NICE} /home/u/venv/bin/python /home/u/mon/bin/tstap.py '
        for name in ('moqt', 'srt-500'):
            self.assertIn(tap, files[f'run/rx-{name}.sh'])
            self.assertIn('--clock real --daily ', files[f'run/rx-{name}.sh'])
            self.assertIn(f'Nice={deploy.LANE_NICE}', units[f'moqmon-t-rx-{name}.service'])
        weight = {n: next((x for x in u.splitlines() if x.startswith('CPUWeight=')), None) for n, u in units.items()}
        self.assertEqual(weight['moqmon-t-rx-moqt.service'], f'CPUWeight={deploy.TAP_WEIGHT}')
        self.assertEqual(weight['moqmon-t-rx-moqt-repair.service'], f'CPUWeight={deploy.TAP_WEIGHT}')
        self.assertEqual(weight['moqmon-t-rx-rollup.service'], 'CPUWeight=10')
        self.assertEqual(weight['moqmon-t-rx-web.service'], 'CPUWeight=10')
        self.assertIsNone(weight['moqmon-t-rx-relay-a.service'])
        self.assertIsNone(weight['moqmon-t-rx-srt-500.service'])
        self.assertTrue(all('CPUWeight' not in u for u in deploy.sender_files(self.mon, '/srv', 'gm')[1].values()))

    def test_tuned_lanes(self):
        mon = load(PUB.replace('repair_ms = 250\n', 'repair_ms = 500\nsubgroup_ms = 100\ndeadline_ms = 500\n'
                               'delivery_timeout_ms = 500\n')
                   .replace('ha = "merge"\n', 'ha = "failover"\nrepair_ms = 500\narrival_log = true\nlog_level = "info"\n')
                   .replace('url = ["moqt://a.example:4433", "moqt://b.example:4433"]\n[[lane]]',
                            'url = ["moqt://a.example:4433", "moqt://b.example:4433"]\nsubgroup_ms = 100\n[[lane]]')
                   .replace('cpus = "6-7"\n', 'cpus = "6-7"\nbusy = "~/busy.sh --why"\n'))
        tx = deploy.tx_scripts(mon, '/home/s')
        self.assertIn('--msfts-packets 348 --msfts-subgroup-ms 100 --timestamp-mapping --fetch-history ', tx['moqt-repair'])
        self.assertIn('--msfts-packets 348 --timestamp-mapping --cc-algo bbr', tx['moqt'])
        self.assertIn('--msfts-packets 348 --msfts-subgroup-ms 100 --timestamp-mapping --fetch-history ', tx['pub'])
        self.assertIn('/srv/p2p/bin/clock.py busy --cmd \'~/busy.sh --why\' --to 192.0.2.10:4449\n', tx['busy'])
        rx = deploy.rx_lane_script(mon, 2, mon.lanes[2], '/home/u')
        self.assertIn('--repair 500 --deadline 500 --delivery-timeout 500 --log-level warning', rx)
        self.assertNotIn('arrival', rx)
        ha = deploy.rx_lane_script(mon, 5, mon.lanes[5], '/home/u')
        self.assertIn('--ha failover --ts-out udp://127.0.0.1:6050 --analyze -i 1 --report - -t 0 --repair 500 '
                      '--arrival-log arrival/$(date -u +%Y%m%dT%H%M%SZ).jsonl --log-level info', ha)
        self.assertIn('\nmkdir -p arrival\n', ha)
        units = deploy.sender_files(mon, '/srv', 'gm')[1]
        self.assertIn('CPUAffinity=6-7', units['moqmon-t-tx-busy.service'])
        based = load(SPEC.replace('port = 4440\n', 'port = 4440\nbaseline = "moqt-repair"\n'))
        self.assertEqual([x.get('baseline') for x in json.loads(deploy.monitor_json(based))['lanes']],
                         [None, 'moqt-repair', None, None])
        bad = {
            'subgroups on a relay lane': PUB.replace('ha = "merge"\n', 'ha = "merge"\nsubgroup_ms = 100\n'),
            'a deadline on an srt lane': PUB.replace('rtt_ms = 60', 'rtt_ms = 60\ndeadline_ms = 500'),
            'an unknown log level': PUB.replace('ha = "merge"\n', 'ha = "merge"\nlog_level = "loud"\n'),
            'a negative deadline': PUB.replace('ha = "merge"\n', 'ha = "merge"\ndeadline_ms = -1\n'),
            'busy without a clock link': SPEC.replace('cpus = "6-7"\n', 'cpus = "6-7"\nbusy = "true"\n'),
            'a lane named busy': SPEC.replace('name = "moqt"\n', 'name = "busy"\n'),
            'a baseline of itself': SPEC.replace('port = 4440\n', 'port = 4440\nbaseline = "moqt"\n'),
            'a baseline of no lane': SPEC.replace('port = 4440\n', 'port = 4440\nbaseline = "nope"\n'),
        }
        for why, text in bad.items():
            with self.subTest(why), self.assertRaises(spec.SpecError):
                load(text)

    def test_hash_follows_what_a_unit_runs(self):
        a = deploy.unit('d', 'u', '/w', '/w/run.sh', deps='x')
        self.assertEqual(a, deploy.unit('d', 'u', '/w', '/w/run.sh', deps='x'))
        self.assertNotEqual(a.split('\n')[0], deploy.unit('d', 'u', '/w', '/w/run.sh', deps='y').split('\n')[0])


T0 = 1_800_000_000  # a whole minute


STAMP = ROOT / 'remote' / 'monitor' / 'stamp.py'
CHILD = ("import json, sys, time\n"
         "for i in range({n}):\n"
         "    print(json.dumps(dict(type='interval', ts_packets={packets}, buffers={{'500': dict(late={late})}})))\n"
         "    sys.stdout.flush()\n"
         "    time.sleep(0.1)\n")


class StampTest(unittest.TestCase):
    def stamp(self, packets, late, n, watchdog):
        with tempfile.TemporaryDirectory() as d:
            child = CHILD.format(n=n, packets=packets, late=late)
            t0 = time.monotonic()
            subprocess.run([sys.executable, str(STAMP), d, '--watchdog', str(watchdog), '--',
                            sys.executable, '-c', child], check=True, timeout=20)
            rows = [json.loads(x) for f in sorted(Path(d).glob('*.jsonl')) for x in f.read_text().splitlines()]
            return rows, time.monotonic() - t0

    def test_clean_exit(self):
        rows, _ = self.stamp(100, 0, 5, 1)
        self.assertEqual([r['type'] for r in rows], ['interval'] * 5 + ['exit'])
        self.assertEqual(rows[-1], dict(type='exit', rc=0, wall=rows[-1]['wall']))

    def test_no_media(self):
        rows, took = self.stamp(0, 0, 1000, 1)
        self.assertEqual(rows[-1]['watchdog'], 'no media')
        self.assertNotEqual(rows[-1]['rc'], 0)
        self.assertLess(took, 5)

    def test_late_at_every_buffer(self):
        rows, took = self.stamp(100, 100, 1000, 1)
        self.assertEqual(rows[-1]['watchdog'], 'late')
        self.assertLess(took, 5)

    def test_partly_late_is_healthy(self):
        rows, _ = self.stamp(100, 99, 20, 1)
        self.assertNotIn('watchdog', rows[-1])


def interval(wall, packets=13300, cc=0, lost=0, e2e=50.0):
    """A sub_media row; e2e is the second's worst source-to-arrival delay (None: untimed)."""
    return dict(type='interval', wall=wall, ts_packets=packets, cc_errors_total=cc,
                objects=dict(lost=lost, groups_missing=0), delay_ms=dict(p99=5.0, p100=9.0),
                e2e_ms=None if e2e is None else dict(source='frindell', p50=40.0, p99=45.0, p100=e2e),
                buffers={str(d): dict(late=0, breaks=0) for d in spec.RELAY_BUFFERS})


RUN = dict(source='MPEG-TS, 20 Mb/s mux', path='sender → receiver', builds={'receiver': {'aiomoqt': '1.0'}})


class RollupFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        lanes = [dict(name='relay-a', kind='relay', buffers=list(spec.RELAY_BUFFERS)),
                 dict(name='moqt', kind='moqt', buffers=[500], tap='out'),
                 dict(name='srt-500', kind='srt', buffers=[500], tap='out', label='SRT, direct',
                      detail='latency 500 ms')]
        (self.root / 'monitor.json').write_text(json.dumps(dict(name='t', lanes=lanes, run=RUN)))

    def tearDown(self):
        self.tmp.cleanup()

    def rows(self, lane, rows):
        d = self.root / 'lanes' / lane / 'data'
        d.mkdir(parents=True, exist_ok=True)
        with open(d / '2027-01-15.jsonl', 'a') as f:
            for r in rows:
                f.write(json.dumps(r) + '\n')

    def tap(self, lane, name, secs, gaps=(), playout=None):
        d = self.root / 'lanes' / lane / 'tap' / 'run1'
        d.mkdir(parents=True, exist_ok=True)
        (d / f'{name}-sec.csv').write_text('t_s,datagrams,bytes,packets,nulls,cc_errors\n' + ''.join(
            f'{s},1900,2500400,13300,0,{cc}\n' for s, cc in secs))
        (d / f'{name}-gaps.csv').write_text('t_before_ns,t_after_ns\n' + ''.join(f'{a},{b}\n' for a, b in gaps))
        if playout is not None:
            (d / 'playout.jsonl').write_text(''.join(json.dumps(dict(t=t, outs={'500': dict(late=n)})) + '\n'
                                                     for t, n in playout))

    def run_rollup(self, now):
        r = rollup.Rollup(str(self.root))
        r.step(now)
        out = self.root / 'www' / 'data'
        return {n: json.loads((out / f'{n}.json').read_text()) for n in ('status', 'seconds', 'minutes', 'events')}

    def view(self, out, name, window='all'):
        return next(v for v in out['status']['views'] if v['view'] == name)['windows'][window]


class RollupTest(RollupFixture):
    def test_relay_seconds(self):
        rows = [interval(T0 + i + 1.002) for i in range(100)]
        rows[10] = interval(T0 + 11.002, cc=2)
        rows[20] = interval(T0 + 21.002, e2e=150.0)    # late at a 100 ms budget only
        del rows[50:60]                                  # ten seconds with no report: down
        rows.insert(30, dict(type='exit', rc=1, wall=T0 + 31.5))
        self.rows('relay-a', rows)
        out = self.run_rollup(T0 + 100 + rollup.EDGE_S + 1)
        w500, w100 = self.view(out, 'relay-a@500'), self.view(out, 'relay-a@100')
        self.assertEqual(w500['observed'], 100)
        self.assertEqual(w500['causes']['continuity'], 1)
        self.assertEqual(w500['causes']['down'], 10)
        self.assertEqual(w500['errored'], 11)
        self.assertEqual(w100['errored'], 12)            # late at 100 ms only
        self.assertEqual(w500['nines'], 0.96)
        s = out['seconds']['views']['relay-a@500']
        s = s[len(s) - (out['seconds']['edge'] - T0):]   # from T0
        self.assertEqual(s[10], 'C')
        self.assertEqual(s[50:60], 'D' * 10)
        ev = [e for e in out['events'] if e['view'] == 'relay-a@500']
        self.assertEqual(sorted((e['start'] - T0, e['seconds']) for e in ev), [(10, 1), (50, 10)])
        lane = out['minutes']['lanes']['relay-a']
        self.assertEqual(lane['exits'][0], 1)
        self.assertAlmostEqual(lane['mbps'][0], 13300 * 188 * 8 / 1e6, places=2)

    def test_tap_of_an_older_run(self):
        self.tap('moqt', 'b500', [(T0 + i, 3 if i == 10 else 0) for i in range(30)])
        self.rows('moqt', [interval(T0 + i + 1.002) for i in range(30)])
        out = self.run_rollup(T0 + 29 + rollup.EDGE_S + 1)
        self.assertEqual(self.view(out, 'moqt@500')['causes']['continuity'], 1)

    def test_tap_seconds_and_sources(self):
        secs = [(T0 + i, 0) for i in range(60) if i not in (20, 21)]
        secs[5] = (T0 + 5, 7)
        self.tap('srt-500', 'out', secs, gaps=[((T0 + 40) * 10**9 + 1, (T0 + 40) * 10**9 + 300_000_000)])
        self.tap('moqt', 'out', [(T0 + i, 0) for i in range(60)])
        self.rows('moqt', [interval(T0 + i + 1.002, e2e=600.0 if i == 31 else 50.0) for i in range(60)])
        (self.root / 'events.tsv').write_text(f'{T0 + 20}\t{T0 + 22}\tsrt-500\trenewal\n')
        out = self.run_rollup(T0 + 59 + rollup.EDGE_S + 1)
        srt = self.view(out, 'srt-500@500')
        self.assertEqual(srt['causes']['continuity'], 1)
        self.assertNotIn('gap', srt['causes'])           # an output gap alone is not errored
        self.assertEqual(srt['source'], 2)               # the missing seconds fell in the source event
        self.assertEqual(srt['errored'], 1)
        self.assertEqual(srt['observed'], 58)
        moqt = self.view(out, 'moqt@500')
        self.assertEqual((moqt['errored'], moqt['causes']['late']), (1, 1))
        self.assertTrue(any(e['source'] for e in out['events'] if e['view'] == 'srt-500@500'))
        strip = out['seconds']['views']['srt-500@500']
        strip = strip[len(strip) - (out['seconds']['edge'] - T0):]
        self.assertEqual((strip[5], strip[20:22], strip[40]), ('C', 'SS', 'U'))   # no PCR mapping: untimed
        es = out['minutes']['views']['srt-500@500']['es']
        self.assertEqual(es[0], 1)                      # the source seconds are not errored
        self.assertEqual(out['minutes']['lanes']['srt-500']['gaps'][0], 1)

    def test_open_pause_runs_to_now(self):
        self.tap('srt-500', 'out', [(T0 + i, 0) for i in range(30)])
        (self.root / 'events.tsv').write_text(f'{T0 + 30}\t-\tsrt-500\tpaused\n')
        out = self.run_rollup(T0 + 120)
        w = self.view(out, 'srt-500@500')
        self.assertEqual((w['observed'], w['errored']), (30, 0))
        self.assertGreater(w['source'], 60)

    def test_overlapping_events_count_once(self):
        self.tap('srt-500', 'out', [(T0 + i, 0) for i in range(60) if i not in (12, 13)])
        (self.root / 'events.tsv').write_text(f'{T0 + 10}\t{T0 + 30}\tsrt-500\tpaused\n'
                                              f'{T0 + 12}\t{T0 + 14}\tsrt-500\trestart\n'
                                              f'{T0 + 25}\t{T0 + 35}\t*\tbooking\n')
        w = self.view(self.run_rollup(T0 + 59 + rollup.EDGE_S + 1), 'srt-500@500')
        self.assertEqual((w['observed'], w['errored'], w['source']), (35, 0, 25))
        self.assertEqual(rollup.union([(5, 9), (0, 3), (2, 4), (9, 10)]), [(0, 4), (5, 10)])

    def short_gap(self, *exits):
        """40 s of reports without seconds 20 and 21, and exit rows at the given offsets."""
        rows = [interval(T0 + i + 1.002) for i in range(40) if i not in (20, 21)]
        rows += [dict(type='exit', rc=1, wall=T0 + x) for x in exits]
        self.rows('relay-a', sorted(rows, key=lambda r: r['wall']))
        out = self.run_rollup(T0 + 40 + rollup.EDGE_S)
        strip = out['seconds']['views']['relay-a@500']
        return self.view(out, 'relay-a@500'), strip[len(strip) - (out['seconds']['edge'] - T0):]

    def test_a_short_gap_after_an_exit_is_down(self):
        for at in (20.1, 20.9, 21.8):                    # just after the last report, and inside the gap
            with self.subTest(exit=at):
                self.tearDown()
                self.setUp()
                w, strip = self.short_gap(at)
                self.assertEqual((w['observed'], w['errored'], w['causes']['down']), (40, 2, 2))
                self.assertEqual(strip[18:24], '..DD..')

    def test_a_short_gap_without_an_exit_is_a_late_report(self):
        for exits in ((), (10.6,), (30.6,)):             # none, or not in the gap
            with self.subTest(exits=exits):
                self.tearDown()
                self.setUp()
                w, _ = self.short_gap(*exits)
                self.assertEqual((w['observed'], w['errored']), (40, 0))

    def test_an_exit_is_remembered_across_a_rollup_restart(self):
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(20)] + [dict(type='exit', rc=1, wall=T0 + 20.4)])
        r = rollup.Rollup(str(self.root))
        r.step(T0 + 21)
        r.save()
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(22, 40)])
        r = rollup.Rollup(str(self.root))
        r.load()
        r.step(T0 + 40 + rollup.EDGE_S)
        self.assertEqual([i for i, x in enumerate(self.bits(r, 'relay-a@500', 0, 40)) if x & rollup.ERR], [20, 21])

    def outage(self, events, secs=100, down=(50, 60)):
        """100 s of reports with 10 s down, scored with an events.tsv."""
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(secs) if not down[0] <= i < down[1]])
        self.tap('srt-500', 'out', [(T0 + i, 0) for i in range(secs)])
        if events is not None:
            (self.root / 'events.tsv').write_text(events)
        return self.run_rollup(T0 + secs + rollup.EDGE_S)

    def test_a_planned_event_stays_in_availability(self):
        plain = self.view(self.outage(None), 'relay-a@500')
        self.assertEqual((plain['observed'], plain['errored'], plain['availability']), (100, 10, 0.9))
        (self.root / 'events.tsv').write_text(f'{T0 + 48}\t{T0 + 62}\trelay-a\trelay upgrade\tplanned\n')
        out = self.run_rollup(T0 + 100 + rollup.EDGE_S)
        w = self.view(out, 'relay-a@500')
        second = w.pop('without_planned')
        self.assertEqual(w, plain)
        self.assertEqual((second['observed'], second['errored'], second['planned'], second['availability']), (86, 0, 14, 1.0))
        self.assertNotIn('source', second)
        self.assertNotIn('without_planned', self.view(out, 'srt-500@500'))      # another lane
        self.assertEqual(out['status']['sources'], [dict(start=T0 + 48, end=T0 + 62, lanes=['relay-a'],
                                                         label='relay upgrade', planned=True)])
        self.assertIn('D' * 10, out['seconds']['views']['relay-a@500'])
        self.assertNotIn('S', out['seconds']['views']['relay-a@500'])
        self.assertEqual(sum(out['minutes']['views']['relay-a@500']['es']), 10)
        self.assertEqual([e['source'] for e in out['events'] if e['view'] == 'relay-a@500'], [False])

    def test_only_planned_seconds_leave_the_second_figure(self):
        out = self.outage(f'{T0 + 50}\t{T0 + 54}\t*\trelay upgrade\tplanned\n')
        w = self.view(out, 'relay-a@500')
        self.assertEqual((w['errored'], w['without_planned']['errored'], w['without_planned']['observed']), (10, 6, 96))
        srt = self.view(out, 'srt-500@500')                                     # planned, and it lost nothing
        self.assertEqual((srt['errored'], srt['without_planned']['errored'], srt['without_planned']['planned']), (0, 0, 4))

    def test_the_second_figure_only_in_windows_with_a_planned_event(self):
        out = self.outage(f'{T0 + 50}\t{T0 + 60}\trelay-a\trelay upgrade\tplanned\n', secs=4000)
        self.assertNotIn('without_planned', self.view(out, 'relay-a@500', '1h'))
        for window in ('24h', '7d', 'all'):
            self.assertEqual(self.view(out, 'relay-a@500', window)['without_planned']['errored'], 0)

    def test_planned_and_source_events_that_overlap_count_once(self):
        out = self.outage(f'{T0 + 40}\t{T0 + 55}\trelay-a\tpublisher restart\n'
                          f'{T0 + 50}\t{T0 + 60}\trelay-a\trelay upgrade\tplanned\n'
                          f'{T0 + 58}\t{T0 + 65}\trelay-a\trelay upgrade, second try\tplanned\n')
        w = self.view(out, 'relay-a@500')
        self.assertEqual((w['observed'], w['errored'], w['source']), (85, 5, 15))
        second = w['without_planned']
        self.assertEqual((second['observed'], second['errored'], second['planned']), (75, 0, 10))

    def test_files_without_planned_events_read_as_before(self):
        out = self.outage('# comment\n'
                          f'{T0 + 50}\t{T0 + 52}\trelay-a\tplanned\n'            # only the fifth column says planned
                          f'{T0 + 52} {T0 + 54} * restart of the source planned\n'
                          f'{T0 + 54}\t{T0 + 56}\trelay-a\tsource\tnote\n')
        w = self.view(out, 'relay-a@500')
        self.assertEqual((w['observed'], w['errored'], w['source']), (94, 4, 6))
        self.assertTrue(all('without_planned' not in x for v in out['status']['views'] for x in v['windows'].values()))
        self.assertEqual([x['label'] for x in out['status']['sources']], ['planned', 'restart of the source planned', 'source'])
        self.assertTrue(all(set(x) == {'start', 'end', 'lanes', 'label'} for x in out['status']['sources']))

    def clock_rows(self, rows):
        d = self.root / 'clock'
        d.mkdir(exist_ok=True)
        with open(d / '2027-01-15.jsonl', 'a') as f:
            for r in rows:
                f.write(json.dumps(r) + '\n')

    def test_the_sender_hosts_busy_spans_are_notes(self):
        self.tap('srt-500', 'out', [(T0 + i, 0) for i in range(600)])
        busy = lambda t, b, why='busy: moqx process running': dict(type='busy', wall=T0 + t, busy=b, why=why)
        self.clock_rows([busy(0, False), busy(60, True), busy(120, True), busy(180, False),
                         busy(240, True), busy(300, True),                              # then no report: lapsed
                         busy(540, True, '')])                                           # still open
        out = self.run_rollup(T0 + 600)
        notes = [x for x in out['status']['sources'] if x.get('note')]
        lanes = ['relay-a', 'moqt', 'srt-500']
        self.assertEqual(notes, [dict(start=T0 + 60, end=T0 + 180, lanes=lanes, label='sender host busy: busy: moqx process running', note=True),
                                 dict(start=T0 + 240, end=T0 + 300, lanes=lanes, label='sender host busy: busy: moqx process running', note=True),
                                 dict(start=T0 + 540, end=T0 + 600, lanes=lanes, label='sender host busy', note=True)])
        w = self.view(out, 'srt-500@500')
        self.assertEqual((w['errored'], w.get('source', 0)), (0, 0))                   # their seconds stay in
        self.assertNotIn('S', out['seconds']['views']['srt-500@500'])

    def test_a_tap_run_closed_by_a_newer_one_is_gzipped_once_read(self):
        self.tap('srt-500', 'out', [(T0 + i, 0) for i in range(30)])
        newer = self.root / 'lanes' / 'srt-500' / 'tap' / 'run2'
        shutil.copytree(self.root / 'lanes' / 'srt-500' / 'tap' / 'run1', newer)
        (newer / 'out-sec.csv').write_text('t_s,datagrams,bytes,packets,nulls,cc_errors\n' + ''.join(
            f'{T0 + i},1900,2500400,13300,0,{1 if i == 40 else 0}\n' for i in range(30, 60)))
        r = rollup.Rollup(str(self.root))
        r.step(T0 + 60 + rollup.EDGE_S)
        r.gzip_old()
        old = self.root / 'lanes' / 'srt-500' / 'tap' / 'run1'
        self.assertEqual(sorted(p.name for p in old.iterdir()), ['out-gaps.csv.gz', 'out-sec.csv.gz'])
        self.assertTrue((newer / 'out-sec.csv').exists())
        w = self.view(self.run_rollup(T0 + 60 + rollup.EDGE_S), 'srt-500@500')    # a rebuild reads the .gz
        self.assertEqual((w['observed'], w['errored']), (60, 1))

    def test_late_at_a_budget_by_the_corrected_delay(self):
        rows = [interval(T0 + i + 1.002, e2e=505.0 if i == 5 else 50.0) for i in range(30)]
        rows[8] = interval(T0 + 9.002, e2e=None)                     # media, no source timestamp: untimed
        self.rows('relay-a', rows)
        out = self.run_rollup(T0 + 30 + rollup.EDGE_S)
        w = self.view(out, 'relay-a@500')
        self.assertEqual((w['errored'], w['causes']['late'], w['untimed']), (1, 1, 1))
        strip = out['seconds']['views']['relay-a@500']
        strip = strip[len(strip) - (out['seconds']['edge'] - T0):]
        self.assertEqual(strip[4:10], '.T..U.')
        # the receiver's clock runs 10 ms ahead of the sender's: the delay was 495 ms
        self.clock_rows([dict(type='offset', wall=T0 + 3, theta_ms=30.0, rtt_ms=60.0),
                         dict(type='offset', wall=T0 + 4, theta_ms=10.0, rtt_ms=20.0)])   # the lower round trip wins
        out = self.run_rollup(T0 + 30 + rollup.EDGE_S)
        self.assertEqual(self.view(out, 'relay-a@500')['errored'], 0)
        self.assertEqual(out['status']['clock'], dict(at=T0, theta_ms=10.0, rtt_ms=20.0, minutes_24h=1))
        self.assertEqual(out['minutes']['lanes']['relay-a']['e2e_max'][0], 495.0)

    def srt_pcr(self, delays_ms, pid=100, start=T0, off_us=7_000_000, map_pid=100, lane='srt-500'):
        """A PCR every 20 ms released delays_ms[k] after it left the source, by a sender mapping of off_us."""
        self.clock_rows([dict(type='pcr', wall=start + k, pid=map_pid, pcr=0, off_us=off_us)
                         for k in range(len(delays_ms) // 50 + 2)])
        lines = []
        for k, d in enumerate(delays_ms):
            pcr = k * 20_000 * 27                                    # 20 ms apart
            src_us = pcr / 27 + off_us + start * 10**6 - off_us     # sender wall time it left
            lines.append(f'{pid},{pcr},{int((src_us + d * 1000) * 1000)},0\n')
        run = self.root / 'lanes' / lane / 'tap' / 'run1'
        run.mkdir(parents=True, exist_ok=True)
        (run / 'out-pcr.csv').write_text('pid,pcr,t_ns,n\n' + ''.join(lines))

    def test_srt_delays_from_the_senders_pcr_mapping(self):
        delays = [480.0] * 500                                       # 10 s
        delays[150] = 520.0                                          # in second 3
        self.srt_pcr(delays, off_us=T0 * 10**6)
        self.tap('srt-500', 'out', [(T0 + i, 0) for i in range(12)])
        out = self.run_rollup(T0 + 12 + rollup.EDGE_S)
        w = self.view(out, 'srt-500@500')
        self.assertEqual((w['errored'], w['causes']['late']), (1, 1))
        lane = out['minutes']['lanes']['srt-500']
        self.assertEqual(lane['e2e_max'][0], 520.0)
        self.assertEqual(lane['e2e'][0], 480.0)
        strip = out['seconds']['views']['srt-500@500']
        strip = strip[len(strip) - (out['seconds']['edge'] - T0):]
        self.assertEqual(strip[:12], '...T.....UUU')   # 9 and 10 not settled yet; 11 has no PCR

    def test_a_rebuild_times_srt_seconds_older_than_the_kept_mappings(self):
        self.srt_pcr([480.0] * 500, off_us=T0 * 10**6)
        self.clock_rows([dict(type='pcr', wall=T0 + 300, pid=100, pcr=0, off_us=T0 * 10**6)])
        self.tap('srt-500', 'out', [(T0 + i, 0) for i in range(12)])
        with mock.patch.object(rollup.Clock, 'KEEP_S', 5):
            out = self.run_rollup(T0 + 12 + rollup.EDGE_S)
        strip = out['seconds']['views']['srt-500@500']
        self.assertEqual(strip[len(strip) - (out['seconds']['edge'] - T0):][:12], '.........UUU')

    def test_srt_without_a_mapping_of_its_pid_is_untimed(self):
        self.srt_pcr([480.0] * 500, map_pid=200, off_us=T0 * 10**6)
        self.tap('srt-500', 'out', [(T0 + i, 0) for i in range(12)])
        w = self.view(self.run_rollup(T0 + 12 + rollup.EDGE_S), 'srt-500@500')
        self.assertEqual((w['errored'], w['untimed'], w['observed']), (0, 12, 12))

    def test_source_time_across_a_pcr_wrap(self):
        c = rollup.Clock()
        wrap_us = rollup.PCR_WRAP_US
        c.add(dict(type='pcr', wall=T0, pid=100, pcr=0, off_us=T0 * 10**6 - int(wrap_us)))   # mapped before the wrap
        pcr = 27 * 1_000_000                                         # 1 s after the wrap
        self.assertAlmostEqual(c.source_us(100, pcr, (T0 + 1.5) * 1e6), (T0 + 1) * 1e6, delta=1)
        self.assertIsNone(c.source_us(101, pcr, (T0 + 1.5) * 1e6))
        self.assertIsNone(c.source_us(100, pcr, (T0 + rollup.MAP_STALE_S + 5) * 1e6))


    def tap_timed(self):
        """A monitor with the source clock: a moqt lane and a relay lane with taps, a relay lane without one."""
        lanes = [dict(name='moqt', kind='moqt', buffers=[100, 200], tap='out'),
                 dict(name='via', kind='relay', buffers=[100, 200], tap='out'),
                 dict(name='relay-a', kind='relay', buffers=[100, 200])]
        (self.root / 'monitor.json').write_text(json.dumps(dict(name='t', clock=True, lanes=lanes, run=RUN)))

    def strip(self, out, view, n=12):
        s = out['seconds']['views'][view]
        return s[len(s) - (out['seconds']['edge'] - T0):][:n]

    def test_moqt_and_relay_lanes_are_timed_by_their_taps_pcrs(self):
        self.tap_timed()
        delays = [80.0] * 500
        delays[150] = 150.0                                          # second 3: late at 100, on time at 200
        for lane in ('moqt', 'via'):
            self.srt_pcr(delays, off_us=T0 * 10**6, lane=lane)
            self.tap(lane, 'out', [(T0 + i, 0) for i in range(12)])
            self.rows(lane, [interval(T0 + i + 1.002, e2e=600.0, lost=1 if i == 5 else 0) for i in range(12)])
        out = self.run_rollup(T0 + 12 + rollup.EDGE_S)
        for lane in ('moqt', 'via'):
            self.assertEqual(self.strip(out, f'{lane}@100'), '...T.L...UUU')   # sub_media's 600 ms is not used
            self.assertEqual(self.strip(out, f'{lane}@200'), '.....L...UUU')
            m = out['minutes']['lanes'][lane]
            self.assertEqual((m['e2e_max'][0], m['e2e'][0]), (150.0, 80.0))
            self.assertAlmostEqual(m['mbps'][0], 2500400 * 8 / 1e6, places=2)  # the rate is the tap's

    def test_a_tapped_lanes_seconds_are_untimed_until_their_pcrs_arrive(self):
        self.tap_timed()
        self.tap('moqt', 'out', [(T0 + i, 0) for i in range(12)])
        r = rollup.Rollup(str(self.root))
        r.step(T0 + 12 + rollup.EDGE_S)
        status = json.loads((self.root / 'www' / 'data' / 'status.json').read_text())
        w = next(v for v in status['views'] if v['view'] == 'moqt@100')['windows']['all']
        self.assertEqual((w['observed'], w['untimed'], w['errored']), (12, 12, 0))
        self.srt_pcr([80.0] * 500, off_us=T0 * 10**6, lane='moqt')
        r.step(T0 + 12 + rollup.EDGE_S)
        status = json.loads((self.root / 'www' / 'data' / 'status.json').read_text())
        w = next(v for v in status['views'] if v['view'] == 'moqt@100')['windows']['all']
        self.assertEqual((w['observed'], w['untimed'], w['errored']), (12, 3, 0))

    def test_a_relay_lane_without_a_tap_keeps_sub_medias_delay(self):
        self.tap_timed()
        self.rows('relay-a', [interval(T0 + i + 1.002, e2e=150.0 if i == 3 else 80.0) for i in range(12)])
        out = self.run_rollup(T0 + 12 + rollup.EDGE_S)
        self.assertEqual(self.strip(out, 'relay-a@100'), '...T........')
        self.assertEqual(self.strip(out, 'relay-a@200'), '............')
        self.assertEqual(out['minutes']['lanes']['relay-a']['e2e_max'][0], 150.0)

    def test_without_the_source_clock_moqt_keeps_sub_medias_delay(self):
        self.tap('moqt', 'out', [(T0 + i, 0) for i in range(12)])
        self.rows('moqt', [interval(T0 + i + 1.002, e2e=600.0 if i == 3 else 50.0) for i in range(12)])
        out = self.run_rollup(T0 + 12 + rollup.EDGE_S)
        self.assertEqual(self.strip(out, 'moqt@500'), '...T........')

    def test_a_lost_or_corrupt_frame_errors_its_second_at_every_budget(self):
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(30)])
        log = clock.Log(str(self.root / 'lanes' / 'relay-a' / 'frames'))
        for i in range(30):
            log.write(dict(wall=T0 + i, frames=60, lost=2 if i == 5 else 0, corrupt=40 if i in (5, 6) else 0,
                           unchecked=1 if i == 9 else 0, run=1, n=i))
        (self.root / 'events.tsv').write_text(f'{T0 + 6}\t{T0 + 7}\trelay-a\trestart\tplanned\n')
        out = self.run_rollup(T0 + 30 + rollup.EDGE_S)
        for v in ('relay-a@200', 'relay-a@1000'):
            w = self.view(out, v)
            self.assertEqual((w['errored'], w['causes']['lost'], w['causes']['corrupt']), (2, 1, 2))
            self.assertEqual(w['frames'], dict(frames=1800, lost=2, corrupt=80, unchecked=1))
            self.assertEqual(w['without_planned']['frames'], dict(frames=1740, lost=2, corrupt=40, unchecked=1))
        strip = out['seconds']['views']['relay-a@500']
        self.assertEqual(strip[len(strip) - (out['seconds']['edge'] - T0):][4:8], '.LX.')
        self.assertEqual(out['minutes']['lanes']['relay-a']['frames_corrupt'][0], 80)

    def test_a_budgets_lanes_are_counted_from_when_the_last_one_started(self):
        self.rows('relay-a', [interval(T0 + i + 1.002, e2e=600.0 if i in (5, 45) else 50.0) for i in range(60)])
        self.tap('srt-500', 'out', [(T0 + i, 0) for i in range(40, 60)])
        out = self.run_rollup(T0 + 60 + rollup.EDGE_S)
        late = lambda view, window: (lambda w: (w['observed'], w['causes']['late']))(self.view(out, view, window))
        self.assertEqual(late('relay-a@500', 'all'), (60, 2))
        self.assertEqual(late('relay-a@500', 'together'), (20, 1))
        self.assertEqual(late('relay-a@1000', 'together'), (60, 0))      # no other lane at this budget
        self.assertEqual(self.view(out, 'srt-500@500', 'together')['observed'], 20)
        self.assertEqual({v['together'] for v in out['status']['views'] if v['D'] == 500 and v['first']}, {T0 + 40})

    def test_a_paused_lane_is_listed_not_scored(self):
        spec_ = json.loads((self.root / 'monitor.json').read_text())
        spec_['paused'] = [dict(name='relay-b', kind='relay', buffers=list(spec.RELAY_BUFFERS), label='Relay B')]
        spec_['order'] = ['relay-a', 'relay-b', 'moqt', 'srt-500']
        (self.root / 'monitor.json').write_text(json.dumps(spec_))
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(30)])
        out = self.run_rollup(T0 + 30 + rollup.EDGE_S + 1)
        self.assertEqual([(x['name'], x.get('paused', False)) for x in out['status']['lanes']],
                         [('relay-a', False), ('relay-b', True), ('moqt', False), ('srt-500', False)])
        self.assertFalse([v for v in out['status']['views'] if v['lane'] == 'relay-b'])
        live = json.loads((self.root / 'www' / 'data' / 'live.json').read_text())
        self.assertEqual([x['name'] for x in live['lanes']], ['relay-a', 'moqt', 'srt-500'])
        self.assertEqual(live['meta'], out['status']['lanes'])

    def test_labels_reach_outputs(self):
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(30)])
        out = self.run_rollup(T0 + 30 + rollup.EDGE_S + 1)
        meta = {x['name']: x for x in out['status']['lanes']}
        self.assertEqual(meta['srt-500'], dict(name='srt-500', kind='srt', label='SRT, direct', detail='latency 500 ms',
                                               buffers=[500]))
        self.assertEqual(meta['relay-a'], dict(name='relay-a', kind='relay', label='relay-a', detail='',
                                               buffers=list(spec.RELAY_BUFFERS)))
        self.assertEqual(out['status']['run'], RUN)
        live = json.loads((self.root / 'www' / 'data' / 'live.json').read_text())
        lanes = {x['name']: x for x in live['lanes']}
        self.assertEqual((lanes['srt-500']['label'], lanes['srt-500']['detail']), ('SRT, direct', 'latency 500 ms'))
        self.assertEqual((lanes['moqt']['label'], lanes['moqt']['detail']), ('moqt', ''))
        self.assertEqual(live['run'], RUN)

    def test_events_capped_per_view(self):
        n = rollup.EVENTS_PER_VIEW + 50
        self.rows('relay-a', [interval(T0 + i + 1.002, cc=i % 2) for i in range(2 * n)])   # n stretches
        self.tap('srt-500', 'out', [(T0 + i, 1 if i in (3, 7) else 0) for i in range(2 * n)])
        out = self.run_rollup(T0 + 2 * n + rollup.EDGE_S + 1)
        per = collections.Counter(e['view'] for e in out['events'])
        self.assertEqual(per['relay-a@500'], rollup.EVENTS_PER_VIEW)
        self.assertEqual(per['srt-500@500'], 2)                  # older than every relay stretch, still kept
        kept = [e['start'] for e in out['events'] if e['view'] == 'relay-a@500']
        self.assertEqual(min(kept) - T0, 2 * (n - rollup.EVENTS_PER_VIEW) + 1)   # the newest ones
        self.assertEqual([e['start'] for e in out['events']], sorted((e['start'] for e in out['events']), reverse=True))

    def test_covered(self):
        self.assertTrue(rollup.covered(5, 10, [(0, 6), (6, 12)]))
        self.assertFalse(rollup.covered(5, 10, [(0, 6), (7, 12)]))
        self.assertFalse(rollup.covered(5, 10, []))

    def test_clean_run_bounds_nines(self):
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(3000)])
        w = self.view(self.run_rollup(T0 + 3000 + rollup.EDGE_S + 1), 'relay-a@500')
        self.assertEqual((w['errored'], w['availability'], w['nines']), (0, 1.0, None))
        self.assertEqual(w['nines95'], 3.0)

    def test_incremental_and_stall(self):
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(30)])
        r = rollup.Rollup(str(self.root))
        r.step(T0 + 30 + rollup.EDGE_S + 1)
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(30, 40)])
        r.step(T0 + 40 + rollup.EDGE_S + 1)
        self.assertEqual(r.views['relay-a@500'].last, T0 + 39)
        r.step(T0 + 40 + rollup.EDGE_S + rollup.STALL_S + 20)   # silent since: down to the edge
        out = json.loads((self.root / 'www' / 'data' / 'status.json').read_text())
        w = next(v for v in out['views'] if v['view'] == 'relay-a@500')['windows']['all']
        self.assertGreater(w['causes']['down'], rollup.STALL_S)
        self.assertEqual(w['errored'], w['causes']['down'])

    def bits(self, r, v, a, b):
        return r.views[v].span(T0 + a, T0 + b)

    def test_late_rows_clear_provisional_stall(self):
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(40)])
        self.tap('moqt', 'out', [(T0 + i, 0) for i in range(40)])
        r = rollup.Rollup(str(self.root))
        r.step(T0 + 100 + rollup.EDGE_S)                 # the rollup is behind: 40..99 marked
        self.assertTrue(all(x & rollup.DOWN for x in self.bits(r, 'relay-a@500', 40, 99)))
        self.assertTrue(all(x & rollup.NODATA for x in self.bits(r, 'moqt@500', 40, 99)))
        r.save()
        r = rollup.Rollup(str(self.root))
        r.load()                                         # provisional marks survive a restart
        self.rows('relay-a', [interval(T0 + i + 1.002, cc=1 if i == 70 else 0) for i in range(40, 110)])
        self.tap('moqt', 'out', [(T0 + i, 0) for i in range(110)])
        r.step(T0 + 110 + rollup.EDGE_S)
        relay, moqt = self.bits(r, 'relay-a@500', 0, 110), self.bits(r, 'moqt@500', 0, 110)
        self.assertEqual([i for i, x in enumerate(relay) if x & rollup.ERR], [70])
        self.assertEqual([i for i, x in enumerate(moqt) if x & rollup.ERR], [])
        self.assertTrue(all(x & rollup.OBS for x in relay + moqt))

    def test_stall_final_after_window(self):
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(40)])
        r = rollup.Rollup(str(self.root))
        r.step(T0 + 100 + rollup.EDGE_S)
        r.step(T0 + 100 + rollup.EDGE_S + rollup.PROVISIONAL_S + 60)   # 40..99 now final
        self.assertTrue(all(sec >= T0 + 160 for sec in r.provisional['relay-a@500']))
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(40, 100)])
        r.step(T0 + 100 + rollup.EDGE_S + rollup.PROVISIONAL_S + 61)
        self.assertTrue(all(x & rollup.DOWN for x in self.bits(r, 'relay-a@500', 40, 99)))


def srt_stats(t, sid=7, ms=None, lost=0, retrans=0, rtt=20.0, msbuf=480):
    tp = datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f+0000')
    return json.dumps(dict(sid=sid, timepoint=tp, time=int((t - T0) * 1000) if ms is None else ms,
                           link=dict(rtt=rtt, bandwidth=100.0),
                           recv=dict(packetsLost=lost, packetsRetransmitted=retrans, packetsDropped=0,
                                     packetsBelated=1, msBuf=msbuf, mbitRate=10.0, msTsbPdDelay=500))) + '\n'


def pcr_packet(pid, pcr):
    base, ext = divmod(pcr, 300)
    b = bytearray(188)
    b[0], b[1], b[2], b[3], b[4], b[5] = 0x47, (pid >> 8) & 0x1F, pid & 0xFF, 0x30, 7, 0x10
    b[6:10] = bytes(((base >> 25) & 0xFF, (base >> 17) & 0xFF, (base >> 9) & 0xFF, (base >> 1) & 0xFF))
    b[10], b[11] = ((base & 1) << 7) | 0x7E | ((ext >> 8) & 1), ext & 0xFF
    return bytes(b)


class ClockTest(unittest.TestCase):
    def test_theta(self):
        # sender sends at 0; the receiver, 7 ms ahead, gets it at 25 + 7 and answers 1 ms later; back after 25 ms
        th, rtt = clock.theta(0, 32_000_000, 33_000_000, 51_000_000)
        self.assertEqual((th, rtt), (7.0, 50.0))

    def test_source_clock_keeps_the_least_offset_and_starts_over_on_a_jump(self):
        c = clock.SourceClock()
        c.feed(pcr_packet(100, 27 * 1000) + pcr_packet(200, 0), 1_000_000 + 1000)   # offset 1 s; PID 200 ignored
        c.feed(pcr_packet(100, 27 * 2000), 1_000_000 + 2000 + 300)                 # arrived 300 µs late
        self.assertEqual((c.pid, c.offset()), (100, 1_000_000))
        c.feed(pcr_packet(100, 27 * 3000), 1_000_000 + 3000 - 50)                  # early: the new least
        self.assertEqual(c.offset(), 1_000_000 - 50)
        c.feed(pcr_packet(100, 27 * 4000), 5_000_000 + 4000)                       # 4 s jump: a new timebase
        self.assertEqual(c.offset(), 5_000_000)

    def test_serve_answers_probes_and_logs(self):
        with tempfile.TemporaryDirectory() as d:
            log = clock.Log(d)
            echo = json.loads(clock.handle(json.dumps(dict(k='probe', id=3, t1=5)).encode(), 9, log))
            self.assertEqual((echo['k'], echo['id'], echo['t1'], echo['t2']), ('echo', 3, 5, 9))
            t2 = T0 * 10**9
            self.assertIsNone(clock.handle(json.dumps(dict(k='offset', t1=t2 - 32_000_000, t2=t2, t3=t2 + 1_000_000,
                                                           t4=t2 + 19_000_000)).encode(), t2, log))
            self.assertIsNone(clock.handle(json.dumps(dict(k='pcr', pid=100, pcr=27, off_us=4)).encode(), t2, log))
            for junk in (b'not json', b'[1]', json.dumps(dict(k='offset', t1='x')).encode()):
                self.assertIsNone(clock.handle(junk, t2, log))
            log.f.close()
            rows = [json.loads(x) for x in Path(d, time.strftime('%Y-%m-%d', time.gmtime(T0)) + '.jsonl').read_text().splitlines()]
        self.assertEqual(rows, [dict(type='offset', wall=T0, theta_ms=7.0, rtt_ms=50.0),
                                dict(type='pcr', wall=T0, pid=100, pcr=27, off_us=4)])

    def test_serve_logs_the_sender_hosts_busy_state(self):
        with tempfile.TemporaryDirectory() as d:
            log = clock.Log(d)
            self.assertIsNone(clock.handle(json.dumps(dict(k='busy', busy=True, why='busy: a bench')).encode(),
                                           T0 * 10**9, log))
            clock.handle(json.dumps(dict(k='busy')).encode(), T0 * 10**9, log)          # no state: dropped
            log.f.close()
            rows = [json.loads(x) for x in Path(d, time.strftime('%Y-%m-%d', time.gmtime(T0)) + '.jsonl').read_text().splitlines()]
        self.assertEqual(rows, [dict(type='busy', wall=T0, busy=True, why='busy: a bench')])


class FramesTest(unittest.TestCase):
    """60 frames a second, a key frame every 30, PTS 1500 apart."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sent = [dict(pts=9000 + i * 1500, key=int(i % 30 == 0), hash=f'{i:016x}', broken=0) for i in range(240)]

    def listed(self, sent=None):
        """The list as serve writes it, every message arriving three times."""
        shutil.rmtree(self.root / 'source', ignore_errors=True)
        src, log = frames.Source(T0), frames.SourceLog(clock.Log(str(self.root / 'source')))
        for r in sent or self.sent:
            src.frame(r)
        msgs = [m for t in (0, 1, 2, 7, 9) for m in src.due(t)]
        for m in msgs:
            self.assertLess(len(m), clock.MAX_MSG)
            clock.handle(m, T0 * 10**9, None, log)
        rows = [json.loads(x) for x in next((self.root / 'source').iterdir()).read_text().splitlines()]
        self.assertEqual((len(msgs), [r['n'] for r in rows]), (3 * len(rows), list(range(0, len(self.sent), frames.BATCH))))
        return frames.SourceList(str(self.root / 'source'))

    def check(self, got, source=None, last=None):
        """{second after T0: (received, lost, corrupt, unchecked)} for frames received as sent, 60 a second."""
        c = frames.Check(source or self.listed(), clock.Log(str(self.root / 'lane')), last)
        for r in got:
            c.take(dict(r, t_last=T0 * 10**9 + 5_000_000 + (r['pts'] - 9000) // 1500 * 10**9 // 60))
        c.poll((T0 + 3600) * 10**9)
        c.close()
        rows = [json.loads(x) for f in (self.root / 'lane').iterdir() for x in f.read_text().splitlines()]
        return {r['wall'] - T0: (r['frames'], r['lost'], r['corrupt'], r['unchecked']) for r in rows}

    def test_frames_as_sent(self):
        self.assertEqual(self.check(self.sent), {s: (60, 0, 0, 0) for s in range(4)})

    def test_a_changed_frame_is_corrupt_until_the_next_key_frame(self):
        for bad in (dict(hash='0' * 15 + 'x'), dict(broken=1)):
            with self.subTest(bad):
                got = [dict(r, **bad) if i == 80 else r for i, r in enumerate(self.sent)]
                self.assertEqual(self.check(got)[1], (60, 0, 10, 0))
                shutil.rmtree(self.root / 'lane')

    def test_lost_frames_are_spread_and_damage_the_rest_of_the_group(self):
        out = self.check(self.sent[:50] + self.sent[130:])
        self.assertEqual([out[s][1] for s in range(4)], [10, 60, 10, 0])
        self.assertEqual([out[s][2] for s in (0, 2, 3)], [0, 20, 0])

    def test_a_damaged_key_frame_heals_nothing(self):
        got = [dict(r, broken=1) if i == 90 else r for i, r in enumerate(self.sent)]
        self.assertEqual([v[2] for v in self.check(got).values()], [0, 30, 0, 0])

    def test_pictures_shown_before_the_key_frame_stay_corrupt(self):
        sent = [dict(r) for r in self.sent]
        sent[120]['pts'], sent[121]['pts'], sent[122]['pts'] = (self.sent[i]['pts'] for i in (122, 120, 121))
        got = [dict(r, broken=1) if i == 119 else r for i, r in enumerate(sent)]
        self.assertEqual([v[2] for v in self.check(got, self.listed(sent)).values()], [0, 1, 2, 0])

    def test_frames_sent_again_or_not_listed(self):
        self.assertEqual(self.check(self.sent[:100] + self.sent[90:])[1], (60, 0, 0, 0))
        shutil.rmtree(self.root / 'lane')
        source = self.listed([dict(r, broken=int(i == 70)) for i, r in enumerate(self.sent)])
        out = self.check([dict(r, pts=r['pts'] + 1) if i == 10 else r for i, r in enumerate(self.sent)], source)
        self.assertEqual((out[0], out[1]), ((60, 1, 19, 1), (60, 0, 0, 1)))    # the moved PTS is lost and unlisted

    def test_a_lane_starts_at_a_key_frame_and_a_restart_goes_on(self):
        self.assertEqual(self.check(self.sent[10:90])[0][0], 30)
        last = frames.last_row(str(self.root / 'lane'))
        self.assertEqual(last, (T0, 89, (T0 + 2) * 10**9))
        out = self.check(self.sent[130:], last=last)
        self.assertEqual((out[2][1], out[2][2]), (40, 20))
        self.assertIsNone(frames.last_row(str(self.root / 'none')))

    def test_pts_wrap(self):
        self.assertTrue(frames.before((1 << 33) - 1500, 0) and frames.before(0, 1500))
        self.assertFalse(frames.before(0, (1 << 33) - 1500) or frames.before(5, 5))

    def test_the_list_is_read_from_its_end_and_across_files(self):
        log = clock.Log(str(self.root / 'source'))
        row = lambda n, wall: dict(wall=wall, run=1, n=n, f=[[n, 1, 'h']])
        for n in range(50):
            log.write(row(n, T0))
        with mock.patch.object(frames, 'TAIL', 300):
            source = frames.SourceList(str(self.root / 'source'))
        source.read()
        self.assertTrue(0 < len(source.by_pts) < 10 and 49 in source.by_pts)
        log.write(row(50, T0))
        log.write(row(51, T0 + 86400))
        source.read()
        self.assertTrue(50 in source.by_pts and 51 in source.by_pts)


class EventCommandTest(unittest.TestCase):
    def run_cli(self, *argv, existing=''):
        """The text each ssh command wrote, with events.tsv holding `existing`."""
        written = []

        def ssh(host, cmd, data=None, check=True):
            if data is not None:
                written.append((cmd, data.decode()))
            return existing if cmd.startswith('cat ') and data is None else ''
        with tempfile.NamedTemporaryFile('w', suffix='.toml') as f, mock.patch.object(deploy, 'ssh', ssh), \
                mock.patch.object(deploy, 'remote_home', lambda host: ('/home/u', 'u')), mock.patch('builtins.print'):
            f.write(SPEC)
            f.flush()
            self.assertEqual(cli.main([argv[0], f.name, *argv[1:]]), 0)
        return written

    def test_event_lines(self):
        args = ('event', '100', '200', 'relay-a', 'relay upgrade')
        self.assertEqual(self.run_cli(*args), [('cat >> /home/u/mon/events.tsv', '100\t200\trelay-a\trelay upgrade\n')])
        self.assertEqual(self.run_cli(*args, '--planned')[0][1], '100\t200\trelay-a\trelay upgrade\tplanned\n')

    def test_start_closes_the_pause_and_keeps_planned_events(self):
        planned = '50\t-\trelay-a\tpaused\tplanned'
        (_, text), = self.run_cli('start', existing=f'{planned}\n100\t-\trelay-a\tpaused\n')
        kept, closed = text.splitlines()
        self.assertEqual(kept, planned)
        self.assertRegex(closed, r'^100\t\d+\trelay-a\tpaused$')


class MinutesTest(unittest.TestCase):
    def test_delay_max_keeps_negative_values(self):
        m = rollup.Minutes()
        m.add(120, d99=-80.0, d100=-60.0)
        m.add(121, d99=-70.0)
        m.add(122, n=1)
        r = m.rows[2]
        self.assertEqual((r['d99'], r['d100'], r['n']), (-70.0, -60.0, 1))
        m.add(180, n=1)
        self.assertIsNone(m.rows[3]['d99'])


class LiveTest(RollupFixture):
    def live(self, r, now):
        r.step(now, full=False)
        return json.loads((self.root / 'www' / 'data' / 'live.json').read_text())

    def test_the_sender_hosts_state_and_a_baseline_lane(self):
        spec_ = json.loads((self.root / 'monitor.json').read_text())
        spec_['lanes'][1]['baseline'] = 'srt-500'
        (self.root / 'monitor.json').write_text(json.dumps(spec_))
        self.tap('srt-500', 'out', [(T0 + i, 0) for i in range(400)])
        d = self.root / 'clock'
        d.mkdir(exist_ok=True)
        r = rollup.Rollup(str(self.root))
        self.assertIsNone(self.live(r, T0 + 10)['sender'])                                  # no report yet
        (d / '2027-01-15.jsonl').write_text(json.dumps(dict(type='busy', wall=T0 + 60, busy=False, why='')) + '\n')
        self.assertEqual(self.live(r, T0 + 70)['sender'], dict(busy=False, since=None))
        with open(d / '2027-01-15.jsonl', 'a') as f:
            f.write(json.dumps(dict(type='busy', wall=T0 + 120, busy=True, why='a bench')) + '\n')
        out = self.live(r, T0 + 130)
        self.assertEqual(out['sender'], dict(busy=True, why='a bench', since=T0 + 120))
        self.assertIsNone(self.live(r, T0 + 120 + rollup.BUSY_LAPSE_S + 1)['sender'])       # reports stopped
        self.assertEqual([m.get('baseline') for m in out['meta']], [None, 'srt-500', None])

    def test_live_json(self):
        ha = dict(mode='failover', relays=[dict(url='moqt://a:1', up=True, role='standby'),
                                           dict(url='moqt://b:1', up=True, role='active')])
        rows = []
        for i in range(rollup.LIVE_S + 40):
            row = interval(T0 + i + 1.002, packets=1000, lost=1 if i == rollup.LIVE_S + 20 else 0,
                           e2e=600.0 if i == rollup.LIVE_S + 30 else 50.0)
            row['ha'] = dict(ha, switches=1 if i == rollup.LIVE_S + 10 else 0)
            rows.append(row)
        self.rows('relay-a', rows)
        end = T0 + rollup.LIVE_S + 39
        self.tap('moqt', 'out', [(T0 + i, 3 if i == rollup.LIVE_S + 5 else 0) for i in range(rollup.LIVE_S + 40)])
        self.tap('srt-500', 'out', [(T0 + i, 0) for i in range(rollup.LIVE_S + 40)],
                 gaps=[((end - 10) * 10**9, (end - 10) * 10**9 + 300_000_000)])
        run = self.root / 'lanes' / 'srt-500' / 'tap' / 'run1'
        (run / 'srt-rcv.json').write_text(''.join(srt_stats(end - 5 + i + 0.5, lost=2 * (i == 1), retrans=4)
                                                  for i in range(4)))
        r = rollup.Rollup(str(self.root))
        out = self.live(r, end + rollup.LIVE_EDGE_S + 0.5)
        self.assertEqual(len(out['t']), rollup.LIVE_S)
        self.assertEqual(out['t'][-1], end)
        lanes = {x['name']: x for x in out['lanes']}
        self.assertEqual(list(lanes), ['relay-a', 'moqt', 'srt-500'])
        relay = lanes['relay-a']
        i = out['t'].index
        self.assertEqual(relay['mbps'][-1], round(1000 * 188 * 8e-6, 3))
        self.assertEqual((relay['d99'][-1], relay['d50'][-1], relay['e2e'][-1], relay['e2e_max'][-1]),
                         (5.0, None, 40.0, 50.0))
        self.assertEqual(relay['lost'][i(T0 + rollup.LIVE_S + 20)], 1)
        self.assertEqual(relay['late']['500'][i(T0 + rollup.LIVE_S + 30)], 1)
        self.assertEqual(relay['late']['1000'][i(T0 + rollup.LIVE_S + 30)], 0)
        self.assertEqual(relay['late']['500'][i(T0 + rollup.LIVE_S + 31)], 0)
        self.assertEqual(relay['ha']['relays'], ['moqt://a:1', 'moqt://b:1'])
        self.assertEqual((relay['ha']['active'][-1], relay['ha']['up'][-1]), (1, 2))
        self.assertEqual(sum(relay['ha']['switches']), 1)
        self.assertEqual(relay['last'], end)
        moqt = lanes['moqt']
        self.assertEqual(moqt['mbps'][-1], round(2500400 * 8e-6, 3))
        self.assertEqual(moqt['cc'][i(T0 + rollup.LIVE_S + 5)], 3)
        self.assertEqual(moqt['late']['500'], [None] * rollup.LIVE_S)   # no analyze rows for this lane
        self.assertEqual(moqt['lost'], [None] * rollup.LIVE_S)
        self.assertNotIn('ha', moqt)
        srt = lanes['srt-500']
        self.assertEqual(srt['late'], {'500': [None] * rollup.LIVE_S})   # no PCR delays
        self.assertEqual(srt['gaps'][i(end - 10)], 1)
        self.assertEqual(srt['srt']['t'], [end - 5 + k + 0.5 for k in range(4)])
        self.assertEqual(srt['srt']['lost'], [0, 2, 0, 0])
        self.assertEqual(srt['srt']['retrans'], [4, 4, 4, 4])
        self.assertEqual((srt['srt']['rtt'][0], srt['srt']['ms_buf'][0], srt['srt']['mbps'][0]), (20.0, 480, 10.0))
        self.assertNotIn('srt', relay)

        with open(run / 'srt-rcv.json', 'a') as f:     # read incrementally; counts per second over 2 s
            f.write(srt_stats(end + 0.5, retrans=8))
        self.rows('relay-a', [interval(end + 2.002, packets=0)])
        out = self.live(r, end + 2 + rollup.LIVE_EDGE_S + 0.5)
        lanes = {x['name']: x for x in out['lanes']}
        self.assertEqual(lanes['srt-500']['srt']['retrans'][-1], 4)
        self.assertEqual(len(lanes['srt-500']['srt']['t']), 5)
        self.assertEqual(lanes['relay-a']['mbps'][-2:], [0, None])   # the newest second has no row yet

    def test_srt_stats_restart(self):
        run = self.root / 'lanes' / 'srt-500' / 'tap' / 'run1'
        run.mkdir(parents=True)
        (run / 'srt-rcv.json').write_text(srt_stats(T0 + 10, retrans=5) + srt_stats(T0 + 11, retrans=5))
        r = rollup.Rollup(str(self.root))
        r.step(T0 + 15, full=False)
        (run / 'srt-rcv.json').write_text(srt_stats(T0 + 12, sid=8, ms=100, retrans=3))
        out = self.live(r, T0 + 15)
        self.assertEqual(out['lanes'][2]['srt']['retrans'], [5, 5, 3])

    def test_ring_bound(self):
        ring = rollup.Ring(10)
        for sec in range(T0, T0 + 1000):
            ring.at(sec)['x'] = sec
        self.assertEqual(len(ring.slots), 10)
        self.assertEqual(sorted(s['s'] for s in ring.slots), list(range(T0 + 990, T0 + 1000)))
        self.assertIsNone(ring.at(T0 + 980))                     # older than the ring: dropped
        self.assertIsNone(ring.get(T0 + 989))
        self.assertEqual(ring.get(T0 + 995)['x'], T0 + 995)
        ring.at(T0 + 1005)
        self.assertIsNone(ring.get(T0 + 995))                    # its slot was reused
        r = rollup.Rollup(str(self.root))
        self.rows('relay-a', [interval(T0 + i + 1.002) for i in range(3 * rollup.LIVE_S)])
        r.step(T0 + 3 * rollup.LIVE_S + 5, full=False)
        self.assertEqual(len(r.live['relay-a'].slots), rollup.LIVE_S)
        self.assertEqual(r.srt['srt-500'].maxlen, rollup.LIVE_S)

    def test_full_outputs_on_loop_cadence(self):
        r = rollup.Rollup(str(self.root))
        calls = []
        r.write = lambda now: calls.append('full')
        r.write_live = lambda now: calls.append('live')
        r.stalls = lambda now: None
        r.gzip_old = lambda: calls.append('gzip')
        clock = [0.0]
        rollup.run(r, 30, 5, steps=13, clock=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s))
        self.assertEqual(calls.count('live'), 13)
        self.assertEqual(calls.count('full'), 3)                 # steps 0, 6 and 12
        self.assertEqual(calls.count('gzip'), 3)
        self.assertEqual([i for i, c in enumerate(x for x in calls if x != 'gzip') if c == 'full'], [1, 8, 15])
        self.assertEqual(clock[0], 65.0)
        calls.clear()
        rollup.run(r, 30, 0, steps=2, clock=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s))
        self.assertEqual(calls, ['full', 'gzip', 'full', 'gzip'])


if __name__ == '__main__':
    unittest.main()
