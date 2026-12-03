"""Publication checks must examine what Git will share, not cleaned work files."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CHECK = Path(__file__).resolve().parents[1] / 'bin/check-public-tree.py'


class PublicTree(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.git('init', '-q')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.root)

    def check(self, *args):
        return subprocess.run([sys.executable, str(CHECK), *args], cwd=self.root,
                              capture_output=True, text=True)

    def put(self, name, data):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(data)
        self.git('add', name)
        return p

    def test_staged_secret_not_hidden_by_clean_worktree(self):
        secret = '-----BEGIN RSA PRIVATE' + ' KEY-----'
        p = self.put('config.txt', secret)
        p.write_text('clean now')
        r = self.check()
        self.assertEqual(r.returncode, 1)
        self.assertIn('config.txt: private key', r.stderr)
        self.assertNotIn(secret, r.stderr)

    def test_local_deny_list_checks_contents_and_paths_without_echoing_values(self):
        deny = self.root / 'deny.txt'
        deny.write_text('# private settings\ncustomer-unique.example.invalid\nprivate-label\n')
        self.put('config.txt', 'https://CUSTOMER-UNIQUE.EXAMPLE.INVALID')
        self.put('private-label/notes.md', 'ordinary content')
        r = self.check('--deny-file', str(deny))
        self.assertEqual(r.returncode, 1)
        self.assertIn('config.txt: private deny-list match', r.stderr)
        self.assertIn('private-label/notes.md: private deny-list match', r.stderr)
        self.assertNotIn('customer-unique.example.invalid', r.stderr.lower())

    def test_forced_local_artifacts_are_rejected_but_templates_are_allowed(self):
        self.put('.env.example', 'KEY=example')
        self.put('deployments/example.local.toml.example', 'example')
        self.assertEqual(self.check().returncode, 0)
        self.put('.testbed/local.tfvars', 'anything')
        r = self.check()
        self.assertEqual(r.returncode, 1)
        self.assertIn('local-only path', r.stderr)

    def test_commit_is_scanned_independently_of_index(self):
        self.put('readme.txt', 'public example')
        self.git('commit', '-qm', 'public')
        self.put('deploy.tfstate', '{}')
        self.assertEqual(self.check('--ref', 'HEAD').returncode, 0)
        self.assertEqual(self.check().returncode, 1)

    def test_bad_ref_fails_closed(self):
        self.assertEqual(self.check('--ref', 'no-such-ref').returncode, 2)


if __name__ == '__main__':
    unittest.main()
