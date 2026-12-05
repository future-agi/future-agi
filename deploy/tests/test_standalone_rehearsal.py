"""Exercise the standalone rehearsal's pg_dump hook without a Docker daemon."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class RehearsalHookTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / 'backups').mkdir()
        self.hook = self.root / 'backup-hook.sh'
        shutil.copyfile(Path(__file__).parent / 'update_e2e/standalone_pg_dump.sh', self.hook)
        docker = self.root / 'docker'
        docker.write_text('''#!/bin/sh
case "$1 $2" in
  'compose version') exit 0;;
  'compose config') printf '%s\\n' '{"services":{"postgres":{"environment":{"POSTGRES_USER":"user","POSTGRES_DB":"db"}}}}';;
  'compose exec') printf '%s' "$DUMP"; exit "$DUMP_RC";;
  *) exit 64;;
esac
''')
        docker.chmod(0o755)
        self.proof = self.root / 'response'
        self.proof.touch()

    def run_hook(self, dump, rc):
        env = dict(os.environ, PATH=f'{self.root}:{os.environ["PATH"]}', DUMP=dump, DUMP_RC=str(rc),
                   FUTURE_AGI_UPDATE_ROOT=str(self.root), FUTURE_AGI_UPDATE_PROJECT='test',
                   FUTURE_AGI_UPDATE_FROM_VERSION='a', FUTURE_AGI_UPDATE_TO_VERSION='b',
                   FUTURE_AGI_UPDATE_BACKUP_ATTESTATION_FILE=str(self.proof),
                   FUTURE_AGI_UPDATE_BACKUP_ATTEMPT_ID='current-attempt')
        return subprocess.run(['bash', str(self.hook)], env=env, capture_output=True)

    def test_completed_dump_attests_this_attempt_in_place(self):
        with self.proof.open('rb') as response:
            result = self.run_hook('a nonempty dump', 0)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(response.read(), b'current-attempt\n')
        self.assertNotIn(b'current-attempt', result.stdout + result.stderr)
        [backup] = (self.root / 'backups').glob('*.sql')
        self.assertEqual(backup.read_text(), 'a nonempty dump')

    def test_failed_or_empty_dump_does_not_attest(self):
        for dump, rc in [('partial', 1), ('', 0)]:
            with self.subTest(dump=dump, rc=rc):
                self.assertNotEqual(self.run_hook(dump, rc).returncode, 0)
                self.assertEqual(self.proof.read_bytes(), b'')
                self.assertEqual(list((self.root / 'backups').glob('*.sql')), [])
