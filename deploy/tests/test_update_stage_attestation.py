"""Manual backup hook attestation is private, attempt-bound and never renewed by resume."""
import os
from pathlib import Path
from subprocess import CompletedProcess
from unittest import mock

from deploy.tests import test_update_apply as applies
from deploy.update.apply import FailedBeforeRollout
from deploy.update.orchestrator import GuardRefused

ATTEMPT = 'FUTURE_AGI_UPDATE_BACKUP_ATTEMPT_ID'
FILE = 'FUTURE_AGI_UPDATE_BACKUP_ATTESTATION_FILE'


class StageAttestationTests(applies.UpdaterCase):
    stage = applies.StagedUpdateTests.stage
    finish_plan = applies.StagedUpdateTests.finish_plan

    def setUp(self):
        super().setUp()
        self.binding = dict.fromkeys(('manifest_sha256', 'bundle_sha256', 'installation_fingerprint',
                                      'config_fingerprint', 'profile_fingerprint', 'trust_fingerprint'), 'a' * 64)
        self.binding['manifest_hash'] = self.plan()['manifest_hash']
        self.attempts = []

    def install_hook(self, *, stale=False, rc=0):
        def hook(argv, *, env, **kwargs):
            if FILE in env:
                path = Path(env[FILE])
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.attempts.append((env[ATTEMPT], path))
                token = 'prior-attempt' if stale else env[ATTEMPT]
                path.write_bytes(token.encode('ascii') + b'\n')
            return CompletedProcess(argv, rc)
        self.hook = hook

    def test_hook_attests_stage_then_plain_apply_reuses_it(self):
        self.install_hook()
        staged = self.state.load_receipt(self.stage(release_binding=self.binding))
        saved = self.state.read_private('stage', staged['run_id'])
        self.assertEqual(saved['backup_proof_state'], 'verified')
        self.assertRegex(saved['backup_completed_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertNotIn('backup_completed_at', staged['backup'])
        [(attempt, path)] = self.attempts
        self.assertEqual(attempt, staged['run_id'])
        self.assertFalse(path.exists())
        finished = self.updater().apply(lambda _: self.finish_plan(), {'version': applies.TARGET},
                                        release_binding=self.binding)
        record = self.state.load_receipt(finished)
        self.assertEqual(record['status'], 'succeeded')
        self.assertEqual(self.state.read_private('stage', record['run_id']), saved)
        self.assertEqual(len(self.attempts), 1)
        self.assertNotIn('no verified backup completion', self.out.getvalue())

    def assert_stage_notice(self, path):
        staged = self.state.load_receipt(path)
        self.assertEqual(staged['status'], 'staged')
        self.assertEqual(self.state.read_private('stage', staged['run_id'])['backup_proof_state'], 'legacy_absent')
        text = self.out.getvalue()
        self.assertIn('will refuse this stage as stale', text)
        self.assertIn('with a backup hook that attests completion', text)
        self.assertIn('apply --acknowledge-stale-stage', text)
        with self.assertRaisesRegex(GuardRefused, 'stale_stage'):
            self.updater().apply(lambda _: self.finish_plan(), {'version': applies.TARGET}, release_binding=self.binding)

    def test_non_attesting_hook_stages_with_a_notice(self):
        self.assert_stage_notice(self.stage(release_binding=self.binding))

    def test_allow_no_backup_stages_with_a_notice(self):
        path = self.updater().apply(lambda _: self.plan(), {'version': applies.TARGET},
                                    allow_no_backup=True, stage=True, release_binding=self.binding)
        self.assert_stage_notice(path)

    def test_wrong_attempt_fails_before_env_change(self):
        self.install_hook(stale=True)
        original = self.env_bytes()
        with self.assertRaisesRegex(FailedBeforeRollout, 'attestation'):
            self.stage(release_binding=self.binding)
        self.assertEqual(self.env_bytes(), original)
        self.assertFalse(self.attempts[0][1].exists())
        self.assertFalse(list(self.state.path.glob('stage-*.json')))

    def test_nonzero_exit_cannot_attest(self):
        self.install_hook(rc=2)
        with self.assertRaisesRegex(FailedBeforeRollout, 'exited with code 2'):
            self.stage(release_binding=self.binding)
        self.assertEqual(len(self.attempts), 1)
        self.assertFalse(self.attempts[0][1].exists())
        self.assertFalse(list(self.state.path.glob('stage-*.json')))

    def test_old_attestation_still_refuses_even_for_recent_stage(self):
        self.install_hook()
        staged = self.state.load_receipt(self.stage(release_binding=self.binding))
        saved = self.state.read_private('stage', staged['run_id'])
        self.assertEqual(saved['backup_proof_state'], 'verified')
        saved['backup_completed_at'] = '2000-01-01T00:00:00Z'
        self.state.write_private('stage', staged['run_id'], saved)
        with self.assertRaisesRegex(GuardRefused, 'stale_stage'):
            self.updater().apply(lambda _: self.finish_plan(), {'version': applies.TARGET}, release_binding=self.binding)

    def test_ordinary_apply_does_not_forward_inherited_protocol(self):
        with mock.patch.dict(os.environ, {ATTEMPT: 'old-attempt', FILE: '/unused'}):
            self.apply()
        env = self.hook.calls[0][1]['env']
        self.assertFalse(ATTEMPT in env or FILE in env)
