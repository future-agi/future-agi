"""Daemon-free child-to-parent diagnostics; never product qualification evidence."""
from contextlib import nullcontext
import inspect
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from deploy.update.contracts import ReasonCode
from deploy.update.orchestrator import GuardRefused
from deploy.update.processes import ProcessSupervisor
from scripts import rehearse_update_compatibility as p
from scripts import update_rehearsal_milestone as m


PRIVATE = 'PRIVATE-password-SQL-rows-env-attempt-witness'


class InterruptionDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root/'output'
        self.output.mkdir()
        self.driver = m.RestoreMilestone(self.output, context='unit-no-daemon', boot_timeout=4200)
        self.driver.deadline += m.INTERRUPTION_TOTAL_SECONDS
        ledger_dir = self.root/'ledger'
        ledger_dir.mkdir()
        (ledger_dir/'backup-seal.json').write_text(PRIVATE)
        self.ledger = SimpleNamespace(directory=ledger_dir, phase='previous_verifying',
            direction='restore_decided', backup_seal={'private': PRIVATE},
            snapshot={'blocked_reason': PRIVATE, 'pending': None})
        driver = self.driver
        driver.ledger = self.ledger
        driver.expected = SimpleNamespace(attempt_id=PRIVATE)
        driver.store = SimpleNamespace(path=self.root)
        (self.root/'attempts').mkdir()
        driver.engine = SimpleNamespace(_open_automatic_ledger=lambda ledger: ledger)
        driver.fresh_process_objects = mock.Mock()
        driver.observe_source = mock.Mock()
        driver.forward_operation_counts = lambda: dict(archive=len(p.VOLUME_ROLES),
            compose_create=1, env_commit=1, start=1)
        driver.locks = nullcontext
        driver._remember_resources = mock.Mock()
        driver._collect_diagnostics = lambda: driver._diagnostic_data.update(child_private=PRIVATE)
        driver.retain_authority = lambda: (driver.output/'authority-inventory.json').write_text(PRIVATE)
        # Forward/storage are synthetic. The recovery closure and fork/file/parent
        # handoff are real, so in-memory-only diagnostic changes cannot pass.
        def child(operation, *, killed=False, result_name='child-result.json'):
            if killed:
                return 1
            pid = m.RestoreMilestone.child_process(driver, operation, result_name=result_name)
            if self.tamper is not None:
                self.tamper(driver.output/'fresh-recovery-refusal.json')
            return pid
        self.tamper = None
        driver.child_process = child
        self.popen = mock.patch('deploy.update.processes.subprocess.Popen',
            side_effect=AssertionError('unit tests must not launch commands')).start()
        self.addCleanup(mock.patch.stopall)

    def fail_recovery(self, boundary, kind):
        driver = self.driver
        def recover():
            if driver.output.name != 'interruption-'+boundary:
                return
            try:
                if kind == 'deadline':
                    runner = ProcessSupervisor(m.restore_policy(), docker_context='unit-no-daemon', environment={})
                    runner.deadline = 0
                    runner._run(['unit-command-must-not-run'])
                elif kind == 'observation_deadline':
                    driver.registration = SimpleNamespace()
                    driver.descriptor = {}
                    driver.backup = SimpleNamespace()
                    (self.ledger.directory/'proof.json').write_text('{}')
                    driver.lifecycle()._verification_window(SimpleNamespace(runner=SimpleNamespace(deadline=0)))
                else:
                    driver.source_migrations = {}
                    driver.witnesses = SimpleNamespace(read=lambda _: [dict(domain='postgres_app', identity=PRIVATE)],
                        namespaces={'source': {'namespace': PRIVATE, 'headers': {
                            'X-Organization-Id': PRIVATE, 'X-Workspace-Id': PRIVATE}}})
                    driver.app_python = mock.Mock(return_value=[])
                    driver.project_witnesses = []
                    driver.corpus['source_witnesses'] = []
                    with mock.patch.object(m.ProductHarness, 'migration_inventory', return_value={}):
                        driver.verify_restored_source()
            except Exception as cause:
                raise GuardRefused(ReasonCode.RECOVERY_REQUIRED) from cause
            raise AssertionError('fixture did not produce the intended recovery refusal')
        driver.recover = recover

    def run_failed(self):
        with self.assertRaisesRegex(p.RehearsalError, '^interruption_recovery_required$') as caught:
            self.driver._phase('interruption_restore', self.driver.interruption_restore)
        failure = p.failure_diagnostics(caught.exception, self.driver)
        p.retain_diagnostics(self.output, self.driver, failure=failure)
        exported = json.loads((self.output/'diagnostics.json').read_bytes())
        self.assertFalse(exported['qualification_evidence'])
        self.assertFalse(exported['failure']['eligible'])
        self.assertEqual(exported['product']['phase_timings'][-1]['outcome'], 'failed')
        self.assertNotIn(PRIVATE, json.dumps(exported))
        self.assertNotIn(str(self.root), json.dumps(exported))
        self.assertNotIn('child_private', exported['product'])
        self.assertEqual(self.driver.output, self.output)
        summary = json.loads((self.output/'interruption-summary.json').read_bytes())
        self.assertEqual(summary['boundaries'][-1]['outcome'], 'recovery_required')
        return exported['product']['interruption_recovery']

    def check_location(self, function, check):
        lines, start = inspect.getsourcelines(function)
        number = start + next(index for index, line in enumerate(lines) if check in line)
        return Path(inspect.getsourcefile(function)).name+':'+str(number)

    def test_bounded_dispatch_names_the_attempt_refused_for_budget(self):
        driver = self.driver
        driver.output = self.root / 'bounded'
        for name in ('assemble', 'install_and_boot', 'seed', 'prefetch_target'):
            setattr(driver, name, mock.Mock())
        driver.deadline = m.time.monotonic() + 60
        driver.cleanup = mock.Mock()
        driver._collect_diagnostics = mock.Mock()
        env = {'GITHUB_ACTIONS': 'true', 'RUNNER_ARCH': 'X64'}
        with mock.patch.object(m, 'RestoreMilestone', return_value=driver), \
                mock.patch.object(m.sys, 'platform', 'linux'), \
                mock.patch.dict(m.os.environ, env), \
                mock.patch.object(Path, 'home', return_value=self.root):
            code = p.qualify([
                '--through', 'interruption_restore', '--out', str(driver.output),
            ])
        self.assertEqual(code, 2)
        failure = json.loads((driver.output / 'failure.json').read_bytes())['failure']
        self.assertEqual(failure['detail'], 'interruption_job_budget_insufficient')
        self.assertEqual(failure['interruption_boundary'], 'backup_sealed')
        diagnostics = json.loads((driver.output / 'diagnostics.json').read_bytes())
        self.assertEqual(diagnostics['interruption_boundary'], 'backup_sealed')
        driver.fresh_process_objects.assert_not_called()

    def test_later_attempt_is_exported_before_its_summary_row_exists(self):
        driver = self.driver
        driver.recover = lambda: None
        child = driver.child_process

        def recover_or_refuse(operation, **kwargs):
            if not kwargs.get('killed') and driver.output.name == (
                'interruption-target_started'
            ):
                p.need(False, 'fresh recovery process failed')
            return child(operation, **kwargs)

        driver.child_process = recover_or_refuse
        driver.executed_cases = cases = p.ExecutedCases()
        with self.assertRaisesRegex(p.RehearsalError, 'fresh recovery process failed'):
            cases.check(
                'interruption_restore', 'updater_process_terminated',
                driver.interruption_restore,
            )
        summary = json.loads((self.output / 'interruption-summary.json').read_bytes())
        self.assertEqual(
            [row['boundary'] for row in summary['boundaries']],
            ['backup_sealed', 'env_selected'],
        )
        with self.assertRaises(p.ManualRelease) as outer:
            cases.complete()
        failure = p.failure_diagnostics(outer.exception, driver)
        p.retain_diagnostics(self.output, driver, failure=failure)
        exported = json.loads((self.output / 'diagnostics.json').read_bytes())
        self.assertEqual(exported['failure']['interruption_boundary'], 'target_started')

    def test_deadline_cause_crosses_real_recovery_fork_at_actual_boundary(self):
        boundary = 'target_started'
        self.fail_recovery(boundary, 'deadline')
        rows = self.run_failed()
        self.assertEqual([row['boundary'] for row in rows], list(m.INTERRUPTION_BOUNDARIES[:3]))
        row = rows[-1]
        self.assertEqual(row['outcome'], 'recovery_required')
        self.assertEqual(row['phase'], 'previous_verifying')
        self.assertEqual(row['direction'], 'restore_decided')
        self.assertTrue(row['retained_evidence'])
        self.assertEqual(row['collection_status'], 'collected')
        self.assertEqual([cause['exception_type'] for cause in row['causes']], ['GuardRefused', 'ProcessError'])
        self.assertEqual([cause['reason'] for cause in row['causes']], ['recovery_required', 'operation_timeout'])
        self.assertEqual(row['causes'][-1]['location'], self.check_location(ProcessSupervisor._run,
            'raise ProcessError(ReasonCode.OPERATION_TIMEOUT)'))
        self.popen.assert_not_called()

    def test_witness_assertion_and_observation_deadline_keep_fixed_check_not_message(self):
        for kind, detail in (('witness', 'restored A witnesses differ'),
                             ('observation_deadline', 'restore observation deadline exceeded')):
            with self.subTest(kind=kind):
                # Each run has its own boundary directories.
                if kind == 'observation_deadline':
                    self.driver.output = self.output/'second-run'
                    self.driver.output.mkdir()
                    self.output = self.driver.output
                self.fail_recovery('backup_sealed', kind)
                rows = self.run_failed()
                cause = rows[-1]['causes'][-1]
                self.assertEqual(cause['exception_type'], 'RehearsalError')
                self.assertEqual(cause['reason'], 'suite_failed')
                function, check = ((m.RestoreMilestone.verify_restored_source, 'p.equal(sorted(rows')
                    if kind == 'witness' else (m.RestoreMilestone.lifecycle, 'p.need(time.monotonic()'))
                self.assertEqual(cause['location'], self.check_location(function, check))
                self.assertNotIn(detail, json.dumps(rows))
                private = json.loads((self.output/'interruption-backup_sealed/fresh-recovery-refusal.json').read_bytes())
                self.assertEqual(private['causes'][-1]['detail'], detail)

    def test_missing_malformed_and_oversized_causes_preserve_original_failure(self):
        mutations = (
            ('missing', lambda path: path.unlink()),
            ('malformed', lambda path: path.write_text('{'+PRIVATE)),
            ('oversized', lambda path: path.write_text(PRIVATE*m.INTERRUPTION_DIAGNOSTIC_BYTES)),
        )
        for status, tamper in mutations:
            with self.subTest(status=status):
                self.driver.output = self.output/status
                self.driver.output.mkdir()
                self.output = self.driver.output
                self.fail_recovery('backup_sealed', 'deadline')
                self.tamper = tamper
                row = self.run_failed()[-1]
                self.assertEqual(row['collection_status'], status)
                self.assertEqual(row['causes'], [])
                self.assertEqual(row['boundary'], 'backup_sealed')
                self.assertTrue(row['retained_evidence'])

    def projection(self, document):
        (self.output/'fresh-recovery-refusal.json').write_text(json.dumps(document))
        return m.interruption_diagnostic(self.output,
            dict(boundary='extract_intent', outcome='recovery_required', retained_evidence=True), self.ledger)

    def test_private_and_malicious_fields_are_closed_and_eight_causes_are_maximum(self):
        self.ledger.phase = PRIVATE
        self.ledger.direction = PRIVATE
        cause = dict(exception_type=PRIVATE, reason=PRIVATE, detail=PRIVATE,
            location='/private/'+PRIVATE+'/processes.py:123', env=PRIVATE, rows=[PRIVATE])
        row = self.projection(dict(causes=[cause]*12, boundary=PRIVATE, attempt_id=PRIVATE, witnesses=[PRIVATE]))
        self.assertEqual(row['collection_status'], 'truncated')
        self.assertEqual(row['boundary'], 'extract_intent')
        self.assertEqual(row['causes'], [dict(exception_type='OtherError', reason='suite_failed')]*8)
        self.assertNotIn('phase', row)
        self.assertNotIn('direction', row)
        self.assertNotIn(PRIVATE, json.dumps(row))
        for field in ('exception_type', 'reason', 'location'):
            for value in ([PRIVATE], {PRIVATE: PRIVATE}, PRIVATE*200):
                with self.subTest(field=field, value_type=type(value).__name__):
                    row = self.projection(dict(causes=[dict(cause, **{field: value})]))
                    self.assertEqual(row['collection_status'], 'filtered')
                    self.assertNotIn(PRIVATE, json.dumps(row))
                    self.assertEqual(row['causes'], [dict(exception_type='OtherError', reason='suite_failed')])
        row = self.projection(dict(causes=[dict(exception_type='ManualRelease', reason='suite_timed_out',
            location='processes.py:123', detail=PRIVATE)]))
        self.assertEqual(row['causes'], [dict(exception_type='ManualRelease', reason='suite_timed_out',
            location='processes.py:123')])

    def test_helper_exit_code_stderr_class_and_state_cross_the_real_recovery_fork(self):
        from deploy.update.processes import ProcessError
        driver = self.driver
        def recover():
            if driver.output.name != 'interruption-extract_intent':
                return
            try:
                raise ProcessError(ReasonCode.PROCESS_FAILED, uncertain=True, returncode=2,
                                   stderr_class='unexpected_eof', helper_state='running')
            except ProcessError as cause:
                raise GuardRefused(ReasonCode.RECOVERY_REQUIRED) from cause
        driver.recover = recover
        row = self.run_failed()[-1]
        self.assertEqual(row['boundary'], 'extract_intent')
        self.assertEqual(row['collection_status'], 'collected')
        self.assertEqual([row['causes'][0][k] for k in ('exception_type', 'reason')],
                         ['GuardRefused', 'recovery_required'])
        cause = row['causes'][-1]
        keys = ('exception_type', 'reason', 'exit_code', 'stderr_class', 'helper_state')
        self.assertEqual({k: cause[k] for k in keys},
                         dict(exception_type='ProcessError', reason='process_failed', exit_code=2,
                              stderr_class='unexpected_eof', helper_state='running'))

    def test_helper_fields_are_closed_values_and_anything_else_is_filtered(self):
        base = dict(exception_type='ProcessError', reason='process_failed', location='processes.py:285')
        row = self.projection(dict(causes=[dict(base, exit_code=-15, stderr_class='tar_error', helper_state='exited')]))
        self.assertEqual(row['collection_status'], 'collected')
        self.assertEqual(row['causes'], [dict(base, exit_code=-15, stderr_class='tar_error', helper_state='exited')])
        for field, value in (('exit_code', '2'), ('exit_code', 2.0), ('exit_code', True), ('exit_code', 100000),
                             ('stderr_class', PRIVATE), ('stderr_class', ['tar_error']),
                             ('helper_state', PRIVATE), ('helper_state', None)):
            with self.subTest(field=field, value=value):
                row = self.projection(dict(causes=[dict(base, **{field: value})]))
                self.assertEqual(row['collection_status'], 'filtered')
                self.assertEqual(row['causes'], [base])
                self.assertNotIn(PRIVATE, json.dumps(row))

    def test_process_fields_are_only_taken_from_process_errors(self):
        from deploy.update.processes import ProcessError
        self.assertEqual(m.interruption_process_fields(ProcessError(ReasonCode.PROCESS_FAILED)), {})
        self.assertEqual(m.interruption_process_fields(ProcessError(ReasonCode.PROCESS_FAILED, returncode=0,
            stderr_class='none')), dict(exit_code=0, stderr_class='none'))
        lookalike = RuntimeError(PRIVATE)
        lookalike.returncode, lookalike.stderr_class = 2, PRIVATE
        self.assertEqual(m.interruption_process_fields(lookalike), {})

    def test_malformed_shapes_nonregular_files_and_io_errors_are_bounded(self):
        for document in (None, [], {}, {'causes': []}, {'causes': {}}, {'causes': [None]},
                         {'causes': [dict(exception_type='ProcessError'), None]}):
            with self.subTest(document=document):
                row = self.projection(document)
                self.assertEqual(row['collection_status'], 'malformed')
                self.assertEqual(row['causes'], [])
        path = self.output/'fresh-recovery-refusal.json'
        path.write_bytes(b'['*2000+b']'*2000)
        result = dict(boundary='env_selected', outcome='recovery_required', retained_evidence=False)
        self.assertEqual(m.interruption_diagnostic(self.output, result, self.ledger)['collection_status'], 'malformed')
        path.unlink()
        path.symlink_to(self.ledger.directory/'backup-seal.json')
        self.assertEqual(m.interruption_diagnostic(self.output, result, self.ledger)['collection_status'], 'unavailable')
        path.unlink()
        path.mkdir()
        self.assertEqual(m.interruption_diagnostic(self.output, result, self.ledger)['collection_status'], 'unavailable')
        with mock.patch.object(m.os, 'open', side_effect=PermissionError(PRIVATE)):
            self.assertEqual(m.interruption_diagnostic(self.output, result, self.ledger)['collection_status'], 'unavailable')

    def test_arbitrary_traceback_filename_is_not_a_safe_basename(self):
        namespace = {}
        try:
            exec(compile('raise AssertionError("private")', '/private/processes.py', 'exec'), namespace)
        except AssertionError as exc:
            self.assertIsNone(m.interruption_cause_location(exc))
        for location in ('processes.py:0', 'processes.py:9999999', 'private.py:1', 'processes.py:1\n'+PRIVATE):
            row = self.projection(dict(causes=[dict(location=location)]))
            self.assertNotIn('location', row['causes'][0])

    def test_complete_restored_matrix_is_unchanged_and_missing_retention_still_fails(self):
        self.driver.recover = lambda: None
        self.driver._phase('interruption_restore', self.driver.interruption_restore)
        rows = self.driver.diagnostics()['interruption_recovery']
        self.assertEqual([row['boundary'] for row in rows], list(m.INTERRUPTION_BOUNDARIES))
        self.assertTrue(all(row['outcome'] == 'restored' and row['collection_status'] == 'not_required' for row in rows))
        self.assertEqual(self.driver.diagnostics()['phase_timings'][-1]['outcome'], 'passed')
        with self.assertRaisesRegex(p.RehearsalError, 'interruption_recovery_evidence_missing'):
            m.validate_interruption_results([dict(boundary='extract_intent', outcome='recovery_required',
                retained_evidence=False)])


if __name__ == '__main__':
    unittest.main()
