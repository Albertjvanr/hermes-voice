"""Use disposable local refs; no network, credentials or git identity required."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'compare.py'


class Compare(unittest.TestCase):
    def test_peer_feature_and_upstream_diverge(self):
        with TemporaryDirectory() as root:
            env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
            def git(*args):
                return subprocess.check_output(['git', '-c', 'user.name=Test', '-c',
                    'user.email=test@example.invalid', *args], cwd=root, env=env, text=True).strip()
            git('init', '-q', '-b', 'main')
            def commit(name):
                Path(root, name).write_text('test')
                git('add', '--', name)
                git('commit', '-qm', 'fixture')
                return git('rev-parse', 'HEAD')
            start = commit('base')
            git('switch', '-qc', 'feature')
            feature = commit('new')
            git('update-ref', 'refs/remotes/peer/feature', feature)
            git('update-ref', 'refs/remotes/peer/main', start)
            git('switch', '-q', 'main')
            local = commit('other')
            Path(root, 'local').write_text('untouched')
            def compare(remote):
                return subprocess.run([sys.executable, str(SCRIPT), remote], cwd=root, env=env,
                                      capture_output=True, text=True)
            result = compare('peer')
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = json.loads(result.stdout)['branches']
            self.assertEqual([r['incoming'] for r in rows], [1, 0])
            self.assertEqual([r['local_only'] for r in rows], [1, 1])
            self.assertEqual(rows[0]['tip'], feature)
            self.assertNotEqual(compare('--help-me').returncode, 0)
            self.assertNotEqual(compare('missing').returncode, 0)
            self.assertEqual(git('rev-parse', 'HEAD'), local)
            self.assertEqual(git('status', '--porcelain'), '?? local')
