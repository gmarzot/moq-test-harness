from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
ENV = {'PATH': '/usr/bin:/bin', 'RROOT': '/home/opc/Projects'}


def sh(script, lib='lib/container.sh', **env):
    r = subprocess.run(['bash', '-c', f'set -euo pipefail; source {lib}; {script}'], cwd=ROOT,
                       capture_output=True, text=True, env={**ENV, **env})
    return r.returncode, r.stdout.strip()


class Container(unittest.TestCase):
    def test_relay_is_named_pinned_and_shares_host_paths(self):
        code, out = sh('image_relay_cmd reg/relay:1 relay --port 4533', RELAY_CPUS='1-3')
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith('exec sudo docker run --rm --init --network host'))
        for part in ('--security-opt label=disable', '-v /home/opc/Projects:/home/opc/Projects',
                     '-w /home/opc/Projects', '-v /tmp:/tmp', '--name moqbench-relay', '--cpuset-cpus 1-3'):
            self.assertIn(part, out)
        self.assertTrue(out.endswith('reg/relay:1 relay --port 4533'))

    def test_unpinned_relay_has_no_cpuset(self):
        self.assertNotIn('--cpuset-cpus', sh('container_run relay reg/relay:1')[1])

    def test_tool_runs_as_the_login_user_with_its_environment(self):
        code, out = sh('container_run tool reg/aiomoqt:1 MALLOC_ARENA_MAX=2')
        self.assertEqual(code, 0)
        for part in ('-i', '--label moqbench=loadgen', '--user $(id -u):$(id -g)', '-e MALLOC_ARENA_MAX=2'):
            self.assertIn(part, out)
        self.assertNotIn('--name', out)
        self.assertTrue(out.endswith(' reg/aiomoqt:1'))

    def test_container_limits_apply_to_relay_and_tools(self):
        for kind in ('relay', 'tool'):
            with self.subTest(kind=kind):
                code, out = sh(f'container_run {kind} reg/image:1')
                self.assertEqual(code, 0)
                self.assertIn('--pids-limit 16384 --shm-size 512m', out)
                code, out = sh(f'container_run {kind} reg/image:1',
                               CONTAINER_PIDS_LIMIT='32768', CONTAINER_SHM_SIZE='1g')
                self.assertEqual(code, 0)
                self.assertIn('--pids-limit 32768 --shm-size 1g', out)

    def test_invalid_limits_do_not_produce_a_relay_command(self):
        for env in ({'CONTAINER_PIDS_LIMIT': '0'}, {'CONTAINER_PIDS_LIMIT': '2;false'},
                    {'CONTAINER_SHM_SIZE': '-1'}, {'CONTAINER_SHM_SIZE': '1g --privileged'}):
            with self.subTest(env=env):
                code, out = sh('image_relay_cmd reg/image:1 relay', **env)
                self.assertEqual(code, 2)
                self.assertEqual(out, '')

    def test_unknown_kind_fails(self):
        self.assertEqual(sh('container_run other reg/x:1')[0], 2)

    def test_aiomoqt_relay_runs_from_the_image_when_set(self):
        script = 'RUSER=opc; source lib/run.sh; relay_cmd aiomoqt 1'
        host = sh(script, lib='/dev/null')[1]
        image = sh(script, lib='/dev/null', AIOMOQT_IMAGE='reg/aiomoqt:1')[1]
        self.assertTrue(host.startswith('aiomoqt/.venv/bin/aiomoqt-relay --dual'))
        self.assertIn('--name moqbench-relay', image)
        self.assertIn('reg/aiomoqt:1 aiomoqt-relay --dual', image)
        self.assertEqual(host.split('aiomoqt-relay', 1)[1], image.split('aiomoqt-relay', 1)[1])
