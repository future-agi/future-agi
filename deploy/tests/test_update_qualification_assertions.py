"""Synthetic callback integration through the real strict ExecutedCases sink.

These tests execute validators/assertion wiring, not Docker or qualification.
"""
import ast
import copy
from contextlib import contextmanager, nullcontext, redirect_stdout
import inspect
import io
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from deploy.tests.test_update_qualification_executor import envelope_fixture
from deploy.tests.test_update_qualify_assembly import SyntheticExecutor
from deploy.tests.update_e2e.real_automatic import ProductHarness
from scripts import rehearse_update_compatibility as p
from scripts import update_rehearsal_qualification as q


def driver_fixture():
    fixture = SyntheticExecutor()
    driver = object.__new__(q.QualificationRehearsal)
    cases = p.ExecutedCases()
    driver.executed_cases = cases
    driver.sink = SimpleNamespace(check=cases.check, reference=[])
    driver.row, driver.target = fixture.row, fixture.target
    driver.row.release.manifest_sha256 = p.manifest_hash(driver.row.release.manifest)
    driver.corpus = copy.deepcopy(fixture.corpus)
    witnesses = p.witness_inventory(driver.corpus['source_witnesses'])
    driver.corpus.update(source_witnesses=witnesses, source_witnesses_rechecked=copy.deepcopy(witnesses))
    driver.registry = p.load_high_volume_registry()
    driver._source_migrations = dict(pending=[], applied=[], planned=[])
    driver.ledger = SimpleNamespace(backup_seal=object(), phase='restored')
    driver.artifact = SimpleNamespace(seal=driver.ledger.backup_seal,
        proof=SimpleNamespace(covered_domains=p.topology_profile('standalone', ()).backup_domains))
    driver._primary_snapshot = copy.deepcopy(driver.corpus['source_snapshot_inventory'])
    driver.binding = SimpleNamespace(raw=json.dumps(driver._primary_snapshot['binding']))
    driver.engine = SimpleNamespace(automatic_outcome='restored')
    driver.current_source_witnesses = mock.Mock(side_effect=lambda: copy.deepcopy(witnesses))
    driver.verify_restored_source = mock.Mock(return_value=SimpleNamespace(
        facts=SimpleNamespace(runtime_observation=SimpleNamespace(ready=True, stable=True))))
    driver.witnesses = SimpleNamespace(assert_absent=mock.Mock(return_value=True))
    return driver, cases


def migration_driver():
    driver, cases = driver_fixture()
    fields, corpus, target, refs = envelope_fixture()
    driver.corpus.update(corpus)
    driver.target = target
    driver._bootstrap_measurement = copy.deepcopy(fields['migration_measurements'])
    driver.migration_evidence = lambda: copy.deepcopy(fields['migration_evidence'])
    pending = [[row['app_label'], row['name']] for row in corpus['target_pending_plan']]
    driver._target_migrations = dict(pending=[], applied=pending, inventory_sha256='c'*64)
    driver.target_plan = dict(planned=copy.deepcopy(pending), inventory_sha256='c'*64)
    driver.sink.reference = copy.deepcopy(list(refs.values()))
    driver.corpus['large_volume_reference'] = dict(snapshot_generation='a'*64,
        registry_sha256=p.sha((p.ROOT/'deploy/update/high-volume-tables.json').read_bytes()),
        reference_rows=p.REFERENCE_ROWS, tables=copy.deepcopy(driver.sink.reference))
    target_witnesses = [dict(row, identity='target/'+row['identity']) for row in driver.corpus['source_witnesses']]
    driver.witnesses.create = mock.Mock(return_value=copy.deepcopy(target_witnesses))
    driver.witnesses.read = mock.Mock(return_value=copy.deepcopy(target_witnesses))
    driver.witnesses.mirror_follows = mock.Mock(return_value=None)
    return driver, cases


class QualificationAssertionTests(unittest.TestCase):
    def assert_suite(self, cases, suite, omitted=()):
        required = p.required_cases(suite, p.topology_profile('standalone', ())) - set(omitted)
        self.assertEqual(set(cases.cases[suite]), required)
        self.assertIsNone(cases.failed)
        self.assertTrue(all(row['outcome']=='passed' for row in cases.timings))

    def test_source_callbacks_validate_data_then_return_none(self):
        driver, cases = driver_fixture()
        driver.source_suite()
        self.assert_suite(cases, 'source_snapshot')
        # Completing one suite is never full affirmative qualification.
        with self.assertRaisesRegex(p.ManualRelease, 'suite_unrun'):
            cases.complete()

    def test_invalid_or_changed_source_namespace_still_raises_and_latches_failure(self):
        for change in ('missing_domain', 'changed_payload'):
            driver, cases = driver_fixture()
            if change == 'missing_domain':
                driver.corpus['source_witnesses_rechecked'].pop()
            else:
                driver.corpus['source_witnesses_rechecked'][0]['payload_sha256'] = 'f'*64
            with self.subTest(change=change), self.assertRaises(p.RehearsalError):
                driver.source_suite()
            self.assertEqual(cases.failed, ('source_snapshot', 'witness_namespace_complete'))
            self.assertNotIn('witness_namespace_complete', cases.cases['source_snapshot'])
            with self.assertRaisesRegex(p.ManualRelease, 'suite_failed'):
                cases.complete()

    def test_source_reference_must_match_prepared_measurements_even_when_empty(self):
        driver, cases = driver_fixture()
        driver.sink.reference = [dict(engine='postgres', table='public.unmeasured', rows=100000, bytes=1)]
        with self.assertRaisesRegex(p.RehearsalError, 'prepared reference'):
            driver.source_suite()
        self.assertEqual(cases.failed, ('source_snapshot', 'large_volume_reference'))

    def test_migration_callbacks_use_real_scope_envelope_and_reference_validators(self):
        driver, cases = migration_driver()
        driver.migration_suite()
        self.assert_suite(cases, 'migration_forward')
        driver.witnesses.mirror_follows.assert_called_once_with('source')
        driver.witnesses.create.assert_called_once_with('target')
        driver.witnesses.read.assert_called_once_with('target')

    def test_resource_validator_failure_or_boolean_result_cannot_become_a_pass(self):
        for result in (False, True):
            driver, cases = migration_driver()
            with self.subTest(result=result), mock.patch.object(q, 'validate_bootstrap_envelope', return_value=result), \
                 self.assertRaisesRegex(p.RehearsalError, 'validated bootstrap measurement differs'):
                driver.migration_suite()
            self.assertEqual(cases.failed, ('migration_forward', 'migration_resource_measurements'))
            driver.witnesses.create.assert_not_called()
        driver, cases = migration_driver()
        driver.corpus['bootstrap_envelope']['ordered_plan_sha256'] = 'f'*64
        with self.assertRaises(p.RehearsalError):
            driver.migration_suite()
        self.assertEqual(cases.failed, ('migration_forward', 'migration_resource_measurements'))

    def test_changed_reference_or_underseeding_still_refuses(self):
        for change in ('prepared', 'underseeded'):
            driver, cases = migration_driver()
            if change == 'prepared': driver.sink.reference[0]['bytes'] += 1
            else: driver.corpus['large_volume_reference']['tables'][0]['rows'] -= 1
            with self.subTest(change=change), self.assertRaises(p.RehearsalError):
                driver.assert_reference_inventory()

    def test_primary_snapshot_remeasures_after_all_fixtures(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory/'proof.json').write_text('{}')
            for change in ('append', 'bytes_only', 'unchanged'):
                with self.subTest(change=change):
                    self.check_primary_snapshot(change, directory)

    def test_primary_snapshot_requires_the_measured_reference_scope(self):
        driver, _ = driver_fixture()
        driver._primary_sealed = False
        driver.observe_source = lambda: None
        driver.measure_reference_table = mock.Mock()
        with self.assertRaisesRegex(p.RehearsalError, 'pre-start reference scope not measured'):
            driver.take_snapshot()
        driver.measure_reference_table.assert_not_called()

    def check_primary_snapshot(self, change, directory):
        driver, _ = driver_fixture()
        driver.reference_registry = [dict(database='postgres', table=name) for name in ('first', 'second')]
        live, reads, events = {}, [], []

        def seed(entry, rows):
            name = entry['table']
            live[name] = dict(engine=entry['database'], table='public.' + name, rows=rows, bytes=8 * rows)
            if name == 'second':
                if change == 'append':
                    live['first']['rows'] += 1
                elif change == 'bytes_only':
                    live['first']['bytes'] += 8

        def measure(entry):
            events.append(entry['table'])
            row = live[entry['table']].copy()
            reads.append(row)
            return row

        driver.measure_reference_table = measure
        driver.sink.reference = p.seed_reference_tables(driver.reference_registry, seed, measure)
        self.before_primary_snapshot(driver, directory, events)
        expected = ['first', 'second', 'observe', 'first', 'second']
        with mock.patch.object(q.SnapshotMilestone, 'take_snapshot', side_effect=lambda *_: events.append('backup')), \
             mock.patch.object(p.VolumeRoleTransfers, 'finish', return_value={}):
            if change == 'append':
                with self.assertRaisesRegex(p.RehearsalError, 'reference tables changed before backup'):
                    driver.take_snapshot()
                self.assertEqual(events, expected)
                return
            driver.take_snapshot()
            self.assertEqual(events, expected + ['reserve', 'backup'])
            tables = driver.corpus['large_volume_reference']['tables']
            self.assertEqual(tables, reads[2:])
            for saved, fresh in zip(tables, reads[2:]):
                self.assertIs(saved, fresh)
            self.assertEqual(driver.sink.reference, tables)

    @staticmethod
    def before_primary_snapshot(driver, directory, events):
        driver._primary_sealed = False
        driver.target_version = 'v1.55.0'
        driver.observe_source = lambda: events.append('observe')
        driver.locks = nullcontext
        driver.store = mock.Mock()
        driver.store.read_state.return_value.failed_target_latch = None
        driver.store.reserve_attempt.side_effect = lambda *_: events.append('reserve')
        driver.ledger.directory = directory
        driver.capture_snapshot = lambda: (driver.corpus['source_snapshot_inventory'],
                                           driver.corpus['source_snapshot_members'])
        driver.transfer_roles = lambda *_: nullcontext()

    def test_a_size_that_moved_without_a_write_passes_every_later_comparison(self):
        # Clean-up in the database can change the bytes of a table between the
        # seed and the backup; the rows are the same.
        for moved in (0, 8192):
            driver, cases = migration_driver()
            before_backup = copy.deepcopy(driver.sink.reference)
            driver.sink.reference[0]['bytes'] -= moved
            driver.reference_registry = p.select_reference_registry(driver.registry,
                driver.corpus['pending_migration_tables'], plan=driver.corpus['target_pending_plan'])
            driver.measure_reference_table = mock.Mock(side_effect=copy.deepcopy(before_backup))
            with self.subTest(moved=moved), tempfile.TemporaryDirectory() as temp, \
                 mock.patch.object(p, 'measure_transfer', return_value=(
                     None, {}, dict(started_monotonic=0., completed_monotonic=1.))), \
                 mock.patch.object(p.VolumeRoleTransfers, 'finish', return_value={}):
                (Path(temp)/'proof.json').write_text('{}')
                self.before_primary_snapshot(driver, Path(temp), [])
                driver._diagnostic_data = {}
                driver.take_snapshot()
                size = before_backup[0]['bytes']
                self.assertEqual(driver._diagnostic_data['reference_changes'], [] if moved == 0 else [dict(
                    engine='postgres', table=driver.reference_registry[0]['table'],
                    seeded=dict(rows=100000, bytes=size-moved), before_backup=dict(rows=100000, bytes=size))])
                driver.assert_reference_inventory()
                driver.migration_suite()
                self.assert_suite(cases, 'migration_forward')

    def test_a_changed_row_count_is_refused_and_the_diagnostics_name_the_table_and_both_counts(self):
        driver, _ = migration_driver()
        table = driver.sink.reference[0]['table'].split('.')[1]
        driver.reference_registry = p.select_reference_registry(driver.registry, driver.corpus['pending_migration_tables'])
        driver.measure_reference_table = lambda entry: dict(driver.sink.reference[0], rows=100001)
        self.before_primary_snapshot(driver, None, [])
        driver._diagnostic_data = {}
        with self.assertRaisesRegex(p.RehearsalError, 'reference tables changed before backup'):
            driver.take_snapshot()
        size = driver.sink.reference[0]['bytes']
        self.assertEqual(driver._diagnostic_data['reference_changes'], [dict(engine='postgres', table=table,
            seeded=dict(rows=100000, bytes=size), before_backup=dict(rows=100001, bytes=size))])
        # Names come from the registry alone, also when a measurement holds another one.
        self.assertEqual(q.reference_changes(driver.registry, driver.sink.reference,
            [*driver.sink.reference, dict(engine='postgres', table='public.not_registered', rows=1, bytes=1)]), [])

    def test_restore_callbacks_return_none_and_reobserve_source_readiness(self):
        for suite in ('failure_restore', 'interruption_restore'):
            driver, cases = driver_fixture()
            with self.subTest(suite=suite), mock.patch.object(ProductHarness, 'migration_inventory',
                                                            return_value=driver._source_migrations):
                driver.restore_assertions(suite)
            omitted = ('failure_after_migration',) if suite=='failure_restore' else (
                'updater_process_terminated', 'fresh_recovery_process', 'durable_boundaries')
            self.assert_suite(cases, suite, omitted)
            driver.verify_restored_source.assert_called_once_with()
            driver.witnesses.assert_absent.assert_called_once_with('target')

    def test_same_volume_objects_reads_the_binding_that_source_ready_recaptured(self):
        # The real verify ends with observe_source, which re-captures
        # self.binding; the volume comparison must see that restored binding.
        for suite, omitted in (('failure_restore', ('failure_after_migration',)),
                               ('interruption_restore', ('updater_process_terminated', 'fresh_recovery_process',
                                                         'durable_boundaries'))):
            for recaptured_matches in (True, False):
                driver, cases = driver_fixture()
                restored = copy.deepcopy(driver._primary_snapshot['binding'])
                if not recaptured_matches:
                    restored['volume_root_ids'] = 'replaced-by-restore'
                stale = copy.deepcopy(driver._primary_snapshot['binding'])
                stale['volumes'] = 'captured-before-recovery'
                driver.binding = SimpleNamespace(raw=json.dumps(stale))
                observed = driver.verify_restored_source.return_value
                def verify(driver=driver, restored=restored, observed=observed):
                    driver.binding = SimpleNamespace(raw=json.dumps(restored))
                    return observed
                driver.verify_restored_source.side_effect = verify
                with self.subTest(suite=suite, recaptured_matches=recaptured_matches), \
                     mock.patch.object(ProductHarness, 'migration_inventory', return_value=driver._source_migrations):
                    if recaptured_matches:
                        driver.restore_assertions(suite)
                        self.assert_suite(cases, suite, omitted)
                    else:
                        with self.assertRaisesRegex(p.RehearsalError, 'replaced original volume objects'):
                            driver.restore_assertions(suite)
                        self.assertEqual(cases.failed, (suite, 'same_volume_objects'))
                    driver.verify_restored_source.assert_called_once_with()

    def test_an_incomplete_shipping_restore_is_reported_before_any_source_verify(self):
        driver, cases = driver_fixture()
        driver.ledger.phase = 'restoring'
        with self.assertRaisesRegex(p.RehearsalError, 'did not reach restored'):
            driver.restore_assertions('failure_restore')
        self.assertEqual(cases.failed, ('failure_restore', 'shipping_restore'))
        driver.verify_restored_source.assert_not_called()

    def interruption_driver(self, temp, *, reused=None):
        driver, cases = driver_fixture()
        driver.evidence_root = Path(temp)
        def interrupted():
            rows = [
                dict(boundary=b, outcome='restored', killed_pid=101,
                     recovery_pid=101 if b == reused else 202)
                for b in q.INTERRUPTION_BOUNDARIES
            ]
            (driver.output / 'interruption-summary.json').write_text(
                json.dumps({'boundaries': rows})
            )
        driver.interruption_restore = mock.Mock(side_effect=interrupted)
        held = {'locked': False}
        @contextmanager
        def locks():
            held['locked'] = True
            try:
                yield
            finally:
                held['locked'] = False
        driver.locks = locks
        return driver, cases, held

    def test_interruption_check_records_boundary_even_before_recovery(self):
        driver, cases = driver_fixture()
        driver.deadline = 0
        driver.policy = SimpleNamespace(required_cold_budget_seconds=60)
        with tempfile.TemporaryDirectory() as temp:
            driver.evidence_root = Path(temp)
            with self.assertRaisesRegex(p.RehearsalError, 'budget_insufficient'):
                driver.interruption_suite()
        with self.assertRaisesRegex(p.ManualRelease, 'suite_failed') as outer:
            cases.complete()
        failure = p.failure_diagnostics(outer.exception, driver)
        self.assertEqual(failure['interruption_boundary'], 'backup_sealed')
        self.assertEqual(failure['failed_assertion'], [
            'interruption_restore', 'updater_process_terminated',
        ])
        self.assertEqual(
            failure['failed_assertion_detail'], 'interruption_job_budget_insufficient'
        )

    def test_interruption_suite_verifies_the_restored_source_once_under_the_locks(self):
        with tempfile.TemporaryDirectory() as temp:
            driver, cases, held = self.interruption_driver(temp)
            under_lock = []
            observed = driver.verify_restored_source.return_value
            driver.verify_restored_source.side_effect = lambda: (under_lock.append(held['locked']), observed)[1]
            with mock.patch.object(q, 'validate_interruption_results', return_value=None), \
                 mock.patch.object(ProductHarness, 'migration_inventory', return_value=driver._source_migrations):
                driver.interruption_suite()
        self.assertEqual(under_lock, [True])
        self.assert_suite(cases, 'interruption_restore')

    def test_a_failed_restored_source_verify_latches_interruption_source_ready(self):
        with tempfile.TemporaryDirectory() as temp:
            driver, cases, _ = self.interruption_driver(temp)
            driver.verify_restored_source.side_effect = p.RehearsalError('restored A HTTP failed')
            with mock.patch.object(q, 'validate_interruption_results', return_value=None), \
                 mock.patch.object(ProductHarness, 'migration_inventory', return_value=driver._source_migrations), \
                 self.assertRaisesRegex(p.RehearsalError, 'restored A HTTP failed'):
                driver.interruption_suite()
        self.assertEqual(cases.failed, ('interruption_restore', 'source_ready'))
        driver.verify_restored_source.assert_called_once_with()
        with self.assertRaisesRegex(p.ManualRelease, 'suite_failed'):
            cases.complete()

    @staticmethod
    def absence_witnesses(remaining):
        from scripts.update_rehearsal_shipping import ProductWitnesses

        relations = ('project', 'workspace', 'organization', 'user')

        def stored(sql, params):
            # Exactly the two TrajectDB stores: the span, and the mirror's copy of a PostgreSQL row.
            kind = {('trace', 'span'): 'collector span', ('dataset',): 'mirrored dataset'}[tuple(params)]
            return [{'id': 'private-row'}] if kind in remaining else []

        spool = mock.Mock(return_value='dead-letter record' not in remaining)
        io_driver = SimpleNamespace(
            deadline=float('inf'), _diagnostic_data={},
            app_python=mock.Mock(side_effect=[
                {kind: kind in remaining for kind in relations},
                {'absent': 'stored object' not in remaining},
                {'absent': 'Temporal workflow' not in remaining},
            ]),
            trajectdb=mock.Mock(side_effect=stored),
            spool_witness=SimpleNamespace(assert_absent=spool),
        )
        witnesses = ProductWitnesses(io_driver)
        witnesses.namespaces['target'] = dict(
            account={'email': 'private-user@example.invalid'},
            headers={'X-Organization-Id': 'private-o', 'X-Workspace-Id': 'private-w'},
            namespace='private-target',
            trace_id='private-trace',
            span_id='private-span',
            object=dict(bucket='private-b', key='private-key', body='private-body'),
            workflow={'run_id': 'private-run'},
            dataset_id='private-dataset',
        )
        return witnesses

    def test_absence_diagnostics_name_only_surviving_kinds_in_order(self):
        all_kinds = (
            'user', 'organization', 'workspace', 'project', 'collector span', 'mirrored dataset',
            'stored object', 'Temporal workflow', 'dead-letter record',
        )
        scenarios = [(), ('collector span', 'stored object'), all_kinds]
        scenarios.extend((kind,) for kind in all_kinds)
        suite = 'failure_restore'
        prefix = 'target-only witnesses present after restore: '
        for remaining in scenarios:
            driver, cases = driver_fixture()
            driver.witnesses = self.absence_witnesses(remaining)
            io_driver = driver.witnesses.d
            session = SimpleNamespace(executed_cases=cases)
            migrations = mock.patch.object(
                ProductHarness, 'migration_inventory',
                return_value=driver._source_migrations,
            )
            with self.subTest(remaining=remaining), migrations, \
                    tempfile.TemporaryDirectory() as temp:
                failure = None
                if remaining:
                    detail = prefix + ', '.join(remaining)
                    with self.assertRaises(p.RehearsalError) as observed:
                        driver.restore_assertions(suite)
                    self.assertEqual(str(observed.exception), detail)
                    with self.assertRaises(p.ManualRelease) as outer:
                        cases.complete()
                    failure = p.failure_diagnostics(outer.exception, session)
                    self.assertEqual(failure['reason'], 'suite_failed')
                    self.assertEqual(
                        failure['failed_assertion'], [suite, 'candidate_only_absent']
                    )
                    self.assertEqual(failure['failed_assertion_detail'], detail)
                    self.assertNotIn('interruption_boundary', failure)
                    self.assertNotIn('candidate_only_absent', cases.cases[suite])
                else:
                    driver.restore_assertions(suite)
                    self.assert_suite(cases, suite, ('failure_after_migration',))
                    self.assertIsNone(cases.failed_assertion_detail)
                p.retain_diagnostics(Path(temp), session, failure=failure)
                exported = (Path(temp) / 'diagnostics.json').read_text()
                self.assertNotIn('private-', exported)
                if remaining:
                    self.assertEqual(json.loads(exported)['failure'], failure)
                else:
                    self.assertNotIn('failed_assertion_detail', exported)
                self.assertEqual(io_driver.app_python.call_count, 3)
                self.assertEqual(io_driver.trajectdb.call_count, 2)
                io_driver.spool_witness.assert_absent.assert_called_once_with('target')

    def test_interruption_details_identify_the_state_under_test(self):
        for reused, boundary, assertion, detail in (
            ('env_selected', 'env_selected', 'fresh_recovery_process',
             'recovery reused killed process'),
            (None, 'extract_intent', 'candidate_only_absent',
             'target-only witnesses present after restore: stored object'),
        ):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as temp:
                driver, cases, _ = self.interruption_driver(temp, reused=reused)
                driver.witnesses = self.absence_witnesses(('stored object',))
                with mock.patch.object(
                    ProductHarness, 'migration_inventory',
                    return_value=driver._source_migrations,
                ), self.assertRaises(p.RehearsalError):
                    driver.interruption_suite()
                with self.assertRaises(p.ManualRelease) as outer:
                    cases.complete()
                failure = p.failure_diagnostics(outer.exception, driver)
                self.assertEqual(failure['failed_assertion'], [
                    'interruption_restore', assertion,
                ])
                self.assertEqual(failure['interruption_boundary'], boundary)
                self.assertEqual(failure['failed_assertion_detail'], detail)
                self.assertNotIn('private-', json.dumps(failure))

    def test_probe_errors_preserve_first_error_and_confirmed_survivors(self):
        present = dict(user=True, organization=False, workspace=False, project=False)
        error = RuntimeError('private-read-error')
        for responses, stores in (
            ([present, error, {'absent': True}], ['object_store']),
            ([present, {'absent': True}, error], ['temporal']),
            ([present, error, OSError('private')], ['object_store', 'temporal']),
        ):
            with self.subTest(stores=stores):
                witnesses = self.absence_witnesses(('dead-letter record',))
                witnesses.d.app_python.side_effect = responses
                with self.assertRaises(RuntimeError) as caught:
                    witnesses.assert_absent('target')
                self.assertIs(caught.exception, error)
                self.assertEqual(witnesses.d._diagnostic_data['witness_absence'], {
                    'failed_probes': stores, 'survivors': ['user', 'dead-letter record'],
                })

    def test_no_more_probes_start_after_the_read_budget_expires(self):
        witnesses = self.absence_witnesses(('user',))
        error = OSError('private-service')

        def expire(*args, **kwargs):
            witnesses.d.deadline = 0
            raise error

        witnesses.d.trajectdb.side_effect = expire
        with self.assertRaises(OSError) as caught:
            witnesses.assert_absent('target')
        self.assertIs(caught.exception, error)
        self.assertEqual(witnesses.d.app_python.call_count, 1)
        witnesses.d.spool_witness.assert_absent.assert_not_called()
        self.assertEqual(witnesses.d._diagnostic_data['witness_absence'], {
            'failed_probes': ['trajectdb'], 'survivors': ['user'],
        })

    def test_failed_object_read_exports_only_operation_status_and_witness_kinds(self):
        from scripts.update_rehearsal_shipping import ShippingRehearsal

        witnesses = self.absence_witnesses(())
        driver = object.__new__(ShippingRehearsal)
        driver.trajectdb = witnesses.d.trajectdb
        driver.spool_witness = witnesses.d.spool_witness
        witnesses.d = driver
        driver.deadline = float('inf')
        driver.root = p.ROOT
        driver.cleanup_verified = False
        driver._diagnostic_data = dict(
            product_operations=[], product_logs={}, resources=[], collection_errors=[]
        )
        driver.project = 'unit-project'
        driver.installation = SimpleNamespace(
            docker=['docker'], subprocess_env=dict,
            containers=lambda: [dict(id='app-id', service='app')],
        )
        obj = witnesses.namespaces['target']['object']
        error = 'connection failed: http://service/' + obj['bucket'] + '/' + obj['key']
        driver.runner = mock.Mock(side_effect=[
            SimpleNamespace(returncode=0, stdout=json.dumps(dict(
                user=True, organization=False, workspace=False, project=False,
            ))),
            SimpleNamespace(returncode=1, stderr=error.encode(), stdout=b''),
            SimpleNamespace(returncode=0, stdout=b'{"absent":false}'),
        ])
        session = object.__new__(p.QualificationSession)
        session.executor, session.binding = driver, None
        session.shipping_executor_available = False
        session.executed_cases = cases = p.ExecutedCases()
        driver._secret_values = {obj['bucket'], obj['key']}

        def inspection(service):
            labels = {
                "com.docker.compose.project": driver.project,
                "com.docker.compose.service": service,
            }
            record = {
                "Id": service + "-id",
                "Config": {"Labels": labels},
                "State": {},
                "RestartCount": 0,
            }
            return SimpleNamespace(stdout=json.dumps([record]))

        user_id = 'sentinel-signup-user-id'
        name = 'target-only-signup-name'
        email = name + '@example.test'
        request = json.dumps(dict(
            event='signup_request',
            payload=dict(full_name=name, company_name=name, email=email),
        ))
        login = json.dumps(dict(event='signup_auto_login', user_id=user_id, email=email))
        pending_id = 'unregistered-witness-user-id'
        failed_login = json.dumps(
            dict(event='login_infrastructure_unavailable', user_id=pending_id)
        )
        account_event = json.dumps(
            {
                "event": "request_failed",
                "user_id": pending_id,
                "detail": "signup_request",
            }
        )
        object_path = obj['bucket'] + '/' + obj['key']
        console_login = (
            "2026-01-01T00:00:00Z 2026-01-01T00:00:00Z [info     ] "
            "\x1b[1msignup_auto_login\x1b[0m user_id=" + user_id
        )
        sentinel = "runner-only-plain-stderr"
        stderr = "\n".join(
            (
                "2026-01-01T00:00:00.000000000Z " + request,
                login,
                failed_login,
                account_event,
                object_path,
                sentinel,
            )
        )
        with mock.patch('deploy.update.docker_host.bounded_installation') as bounded:
            bounded.return_value.containers.return_value = [
                {"id": "postgres-id"},
                {"id": "app-id"},
            ]
            docker_run = bounded.return_value.docker_run
            docker_run.side_effect = [
                inspection("postgres"),
                SimpleNamespace(returncode=1, stdout=login, stderr=sentinel),
                inspection("app"),
                SimpleNamespace(
                    returncode=0,
                    stdout="\n".join((sentinel, login, console_login)),
                    stderr=stderr,
                ),
                SimpleNamespace(stdout='{"ID":"app-id"}'),
            ]
            with self.assertRaisesRegex(p.RehearsalError, 'product witness operation'):
                cases.check('failure_restore', 'candidate_only_absent',
                            lambda: witnesses.assert_absent('target'))
            bounded.return_value.containers.assert_called_once_with()
            docker_run.assert_any_call(
                "logs",
                "--timestamps",
                "--tail",
                "60",
                "postgres-id",
                check=False,
            )
        with self.assertRaises(p.ManualRelease) as outer:
            cases.complete()
        failure = p.failure_diagnostics(outer.exception, session)
        with tempfile.TemporaryDirectory() as temp:
            p.retain_diagnostics(Path(temp), session, failure=failure)
            raw = (Path(temp) / 'diagnostics.json').read_text()
        self.assertNotIn('private-', raw)
        self.assertNotIn('connection failed', raw)
        self.assertNotIn(user_id, raw)
        self.assertNotIn(pending_id, raw)
        self.assertNotIn(email, raw)
        self.assertNotIn(name, raw)
        self.assertNotIn(sentinel, raw)
        product = json.loads(raw)["product"]["product"]
        streams = product["product_logs"]["app"]
        self.assertEqual(
            streams["stdout"],
            {"events": {"signup_auto_login": 2}, "dropped_lines": 1},
        )
        self.assertEqual(
            streams["stderr"],
            {
                "events": {
                    "signup_request": 1,
                    "signup_auto_login": 1,
                    "login_infrastructure_unavailable": 1,
                },
                "dropped_lines": 3,
            },
        )
        self.assertEqual(product["collection_errors"], [{"kind": "log_read_failed"}])
        self.assertEqual(
            product["product_logs"]["postgres"],
            {
                "stdout": {"events": {"signup_auto_login": 1}, "dropped_lines": 0},
                "stderr": {"events": {}, "dropped_lines": 1},
            },
        )
        self.assertEqual(product["resources"][-1]["stats"], [{"ID": "app-id"}])
        (operation,) = product['product_operations']
        self.assertEqual(operation['operation'], 'object_store_absence')
        self.assertEqual(operation['exit_code'], 1)
        self.assertEqual(operation['stderr_class'], 'other')
        self.assertNotIn('stderr', operation)
        self.assertEqual(product['witness_absence'], {
            'failed_probes': ['object_store'],
            'survivors': ['user', 'Temporal workflow'],
        })

    def test_failed_log_read_of_a_running_app_keeps_the_bootstrap_status(self):
        from scripts.update_rehearsal_shipping import ShippingRehearsal

        driver = object.__new__(ShippingRehearsal)
        driver._diagnostic_data = dict(
            product_operations=[], product_logs={}, resources=[], collection_errors=[]
        )
        driver.project = 'unit-project'
        driver.installation = object()
        labels = {
            "com.docker.compose.project": driver.project,
            "com.docker.compose.service": "app",
        }
        record = {
            "Id": "app-id",
            "Config": {"Labels": labels},
            "State": {"Running": True, "Status": "running"},
            "RestartCount": 0,
        }
        with mock.patch('deploy.update.docker_host.bounded_installation') as bounded:
            bounded.return_value.containers.return_value = [{"id": "app-id"}]
            bounded.return_value.docker_run.side_effect = [
                SimpleNamespace(stdout=json.dumps([record])),
                SimpleNamespace(returncode=1, stdout='', stderr=''),
                SimpleNamespace(
                    returncode=0, stdout='{"phase":"postgres_schema_bootstrap"}'
                ),
                SimpleNamespace(stdout=''),
            ]
            driver._collect_diagnostics()
        data = driver._diagnostic_data
        self.assertEqual(data['collection_errors'], [{"kind": "log_read_failed"}])
        self.assertEqual(
            data['resources'][-1]['bootstrap'], {'phase': 'postgres_schema_bootstrap'}
        )

    def test_dead_letter_presence_and_an_unavailable_file_are_distinct(self):
        from scripts.update_rehearsal_spool import DeadLetterWitnessError

        witnesses = self.absence_witnesses(('user', 'dead-letter record'))
        with self.assertRaises(p.RehearsalError) as caught:
            witnesses.assert_absent('target')
        self.assertEqual(
            str(caught.exception),
            'target-only witnesses present after restore: user, dead-letter record',
        )

        witnesses = self.absence_witnesses(('user',))
        error = DeadLetterWitnessError('dead-letter file is unavailable or unsupported')
        witnesses.d.spool_witness.assert_absent.side_effect = error
        with self.assertRaises(DeadLetterWitnessError) as caught:
            witnesses.assert_absent('target')
        self.assertIs(caught.exception, error)

        # No answer at all is not an absence either.
        for answer in (None, 1, 'absent'):
            witnesses = self.absence_witnesses(())
            witnesses.d.spool_witness.assert_absent.return_value = answer
            with self.subTest(answer=answer), self.assertRaisesRegex(
                p.RehearsalError, 'absence was not observed'
            ):
                witnesses.assert_absent('target')

    def test_restore_callback_requires_positive_absence_confirmation(self):
        for verdict in (False, None, 1, {'absent':True}):
            driver, cases = driver_fixture()
            driver.witnesses.assert_absent.return_value = verdict
            with self.subTest(verdict=verdict), mock.patch.object(ProductHarness, 'migration_inventory',
                                                                return_value=driver._source_migrations), \
                 self.assertRaisesRegex(p.RehearsalError, 'absence was not observed'):
                driver.restore_assertions('failure_restore')
            self.assertEqual(cases.failed, ('failure_restore', 'candidate_only_absent'))

    def test_unready_or_unstable_restored_source_never_counts_as_ready(self):
        for ready, stable in ((False, True), (True, False)):
            driver, cases = driver_fixture()
            observed = driver.verify_restored_source.return_value.facts.runtime_observation
            observed.ready, observed.stable = ready, stable
            with self.subTest(ready=ready, stable=stable), self.assertRaisesRegex(p.RehearsalError, 'ready and stable'):
                driver.restore_assertions('failure_restore')
            self.assertEqual(cases.failed, ('failure_restore', 'source_ready'))
            driver.witnesses.assert_absent.assert_not_called()

    def test_restored_namespace_difference_still_fails_at_the_real_sink(self):
        driver, cases = driver_fixture()
        changed = copy.deepcopy(driver.corpus['source_witnesses'])
        changed[0]['payload_sha256'] = 'f'*64
        driver.current_source_witnesses.side_effect = lambda: changed
        with mock.patch.object(ProductHarness, 'migration_inventory', return_value=driver._source_migrations), \
             self.assertRaisesRegex(p.RehearsalError, 'restored witness namespace changed'):
            driver.restore_assertions('failure_restore')
        self.assertEqual(cases.failed, ('failure_restore', 'restored_namespace_complete'))


class TargetApplicationMappingTests(unittest.TestCase):
    def setUp(self):
        from deploy.update.standalone_state import load_migration_mapping
        self.mapping = load_migration_mapping()
        self.active = [(row, Path('/app/backend')/row['source_root']) for row in self.mapping['apps']
                       if row['location']=='backend' and row['condition']=='always']
        self.actual = [SimpleNamespace(label=row['label'], name=row['module'], path=str(root))
                       for row, root in self.active]

    def run_registry_check(self, actual):
        from deploy.update.docker_host import fixed_source
        from scripts.update_rehearsal_shipping import DJANGO_PREFIX
        fixed = fixed_source('standalone.py').decode('utf-8')
        self.assertEqual(q.target_app_mapping_probe(), DJANGO_PREFIX+fixed+q.TARGET_APP_MAPPING_CHECK)
        # The fixed AST-based active_apps probe has its own source-fixture tests.
        # Here exercise the real comparison/digest code against a Django registry
        # double, without importing application code into the test host.
        namespace = {'a':self.mapping}
        exec(compile(fixed, 'fixed-standalone-probe', 'exec'), namespace)
        namespace['active_apps'] = mock.Mock(return_value=self.active)
        django_apps = SimpleNamespace(apps=SimpleNamespace(get_app_configs=lambda:actual))
        output = io.StringIO()
        with mock.patch.dict('sys.modules', {'django.apps':django_apps}), redirect_stdout(output):
            exec(compile(q.TARGET_APP_MAPPING_CHECK, 'target-app-mapping-check', 'exec'), namespace)
        namespace['active_apps'].assert_called_once_with(self.mapping)
        return json.loads(output.getvalue())

    def test_real_registry_check_hashes_the_same_structured_mapping_as_the_host(self):
        result = self.run_registry_check(list(reversed(self.actual)))
        self.assertEqual(result, {'active_app_mapping_sha256':p.manifest_hash(self.mapping)})
        raw_configs = [vars(row) for row in self.actual]
        self.assertNotEqual(result['active_app_mapping_sha256'], p.manifest_hash(raw_configs))

    def test_registry_label_module_path_presence_and_duplicates_must_match(self):
        for change in ('label','name','path','extra','missing','duplicate'):
            actual = copy.deepcopy(self.actual)
            if change in ('label','name','path'): setattr(actual[0], change, 'different')
            elif change == 'extra': actual.append(SimpleNamespace(label='unknown',name='unknown',path='/other'))
            elif change == 'missing': actual.pop()
            else: actual.append(copy.deepcopy(actual[0]))
            with self.subTest(change=change), self.assertRaisesRegex(AssertionError, 'registry differs'):
                self.run_registry_check(actual)

    def test_target_ready_checks_the_fixed_mapping_and_source_binding(self):
        driver, _ = driver_fixture()
        driver.corpus['source_runtime_observation']['active_app_mapping_sha256'] = p.manifest_hash(self.mapping)
        def execute(source, argument):
            self.assertEqual(source, q.target_app_mapping_probe())
            self.assertEqual(argument, self.mapping)
            return self.run_registry_check(self.actual)
        driver.app_python = mock.Mock(side_effect=execute)
        migrations = dict(applied=[],pending=[],planned=[])
        with mock.patch.object(ProductHarness, 'migration_inventory', return_value=migrations):
            self.assertIsNone(driver.target_ready(object(), {}))
            self.assertEqual(driver._target_migrations, migrations)
            driver.corpus['source_runtime_observation']['active_app_mapping_sha256'] = 'f'*64
            with self.assertRaisesRegex(p.RehearsalError, 'differs from source'):
                driver.target_ready(object(), {})
            driver.app_python.side_effect = None
            driver.app_python.return_value = {'active_app_mapping_sha256':'e'*64}
            with self.assertRaisesRegex(p.RehearsalError, 'fixed host contract'):
                driver.target_ready(object(), {})


def method_body(cls, name):
    """Statements of cls.name, parsed from its module's source; nothing is executed.

    The whole module is parsed because a method's own source can hold string
    lines at column 0, which no dedent can make a valid parse on its own.
    """
    tree = ast.parse(inspect.getsource(inspect.getmodule(cls)))
    (definition,) = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == cls.__name__]
    (method,) = [node for node in definition.body if isinstance(node, ast.FunctionDef) and node.name == name]
    return method.body


def self_call(statement, name):
    """True for an expression statement `self.<name>()` with no arguments."""
    return (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
            and isinstance(statement.value.func, ast.Attribute) and statement.value.func.attr == name
            and isinstance(statement.value.func.value, ast.Name) and statement.value.func.value.id == 'self'
            and not statement.value.args and not statement.value.keywords)


class RestoredSourceVerifyRecapturesBindingTests(unittest.TestCase):
    """restore_assertions relies on source_ready's verify re-capturing self.binding
    before same_volume_objects reads it. The restore_assertions tests mock the
    verify, so pin the real chain here: the base verify ends with observe_source,
    the qualification verify runs the base verify, and the qualification
    observe_source assigns self.binding from capture_binding."""

    def test_base_verify_ends_with_observe_source_then_returns(self):
        from scripts import update_rehearsal_milestone as m
        body = method_body(m.RestoreMilestone, 'verify_restored_source')
        self.assertIsInstance(body[-1], ast.Return)
        self.assertTrue(self_call(body[-2], 'observe_source'), ast.dump(body[-2]))

    def test_qualification_verify_runs_the_base_verify_first(self):
        self.assertTrue(issubclass(q.QualificationRehearsal, q.RestoreMilestone))
        first = method_body(q.QualificationRehearsal, 'verify_restored_source')[0]
        self.assertIsInstance(first, ast.Assign)
        call = first.value
        self.assertIsInstance(call, ast.Call)
        self.assertEqual(call.func.attr, 'verify_restored_source')
        self.assertIsInstance(call.func.value, ast.Call)
        self.assertEqual(call.func.value.func.id, 'super')

    def test_qualification_observe_source_recaptures_the_binding(self):
        assigned = [node for node in ast.walk(ast.Module(
                        body=method_body(q.QualificationRehearsal, 'observe_source'), type_ignores=[]))
                    if isinstance(node, ast.Assign) and any(
                        isinstance(target, ast.Attribute) and target.attr == 'binding'
                        and isinstance(target.value, ast.Name) and target.value.id == 'self'
                        for target in node.targets)]
        self.assertTrue(assigned, 'observe_source no longer assigns self.binding')
        self.assertTrue(all(isinstance(node.value, ast.Call) and getattr(node.value.func, 'id', None) == 'capture_binding'
                            for node in assigned), [ast.dump(node.value) for node in assigned])


if __name__ == '__main__':
    unittest.main()
