import ast
import collections
from contextlib import contextmanager, redirect_stdout
import copy
from datetime import datetime, timezone
import io
import json
import unittest
from types import SimpleNamespace

from scripts import rehearse_update_compatibility as rehearsal
from scripts import update_rehearsal_call_snapshot_reference as reference
from scripts import update_rehearsal_shipping as shipping


CONTEXT = dict(namespace='synthetic-snapshot-unit', organization_id='1' * 32, workspace_id='2' * 32)


class ReferenceTransport:
    def __init__(self):
        self.calls = []
        self.corpus = {}
        self.witnesses = SimpleNamespace(namespaces={'source': {'namespace': CONTEXT['namespace'],
            'headers': {'X-Organization-Id': CONTEXT['organization_id'], 'X-Workspace-Id': CONTEXT['workspace_id'],
                'Authorization': 'synthetic-do-not-forward'}}})
        self.prepared = False
        self.committed = set()
        self.interrupt = None
        self.corrupt = False

    def app_python(self, program, arguments):
        self.calls.append((program, arguments))
        if program == reference.PREPARE:
            self.prepared = True
            return {'ready': True}
        assert self.prepared
        start, stop = arguments['start'], arguments['stop']
        if program == reference.CHUNK:
            if start == self.interrupt:
                raise RuntimeError('synthetic interrupted transaction')
            skipped = start in self.committed
            self.committed.add(start)
            return {'skipped': skipped}
        assert program == reference.VERIFY and start in self.committed
        cohorts = reference.call_snapshot_reference_plan(stop-start)
        if self.corrupt and start == 0:
            cohorts['call_and_eval:failed'] -= 1
        return {'cohorts': {name: count for name, count in cohorts.items() if count}}


class CallSnapshotReferenceTests(unittest.TestCase):
    def test_payloads_have_linked_parents_and_exact_cohorts(self):
        namespace = {'a': CONTEXT}
        exec(reference.ROWS, namespace)
        rows = namespace['payloads'](0, reference.CHUNK_ROWS)
        self.assertEqual(len(rows['Test']), 25)
        self.assertEqual(len(rows['Call']), 2500)
        self.assertEqual(len(rows['Snapshot']), 2500)
        tests = {row['id']: row for row in rows['Test']}
        calls = {row['id']: row for row in rows['Call']}
        cohort_counts = collections.Counter()
        for snapshot in rows['Snapshot']:
            parent = calls[snapshot['call_execution_id']]
            execution = tests[parent['test_execution_id']]
            self.assertEqual(execution['scenario_ids'], [str(parent['scenario_id'])])
            self.assertLess(parent['completed_at'], snapshot['snapshot_timestamp'])
            self.assertEqual(snapshot['eval_outputs'], parent['eval_outputs'])
            self.assertEqual(snapshot['provider_call_data'], parent['provider_call_data'])
            if snapshot['rerun_type'] == 'eval_only':
                for field in ('status', 'started_at', 'cost_cents', 'avg_agent_latency_ms', 'transcripts'):
                    self.assertNotIn(field, snapshot)
                self.assertTrue(snapshot['eval_outputs'])
            else:
                self.assertEqual(snapshot['status'], parent['status'])
                self.assertGreater(snapshot['cost_cents'], 0)
                self.assertEqual(bool(snapshot['transcripts']), snapshot['status'] == 'completed')
            fields = set(snapshot) - {'call_execution_id'} | {'call_execution'}
            self.assertLessEqual(fields, set(reference.SNAPSHOT_FIELDS))
            cohort_counts[f"{snapshot['rerun_type']}:{snapshot.get('status', 'no_call_status')}"] += 1
        self.assertEqual(cohort_counts, reference.call_snapshot_reference_plan(2500))
        self.assertGreater(len({row.get('cost_cents') for row in rows['Snapshot']}), 10)
        self.assertGreater(len({row.get('avg_agent_latency_ms') for row in rows['Snapshot']}), 100)
        self.assertEqual(rows, namespace['payloads'](0, reference.CHUNK_ROWS))
        tail = namespace['payloads'](100000, 100002)
        self.assertEqual(tail['Test'][0]['trials'], 2)
        self.assertEqual(tail['Test'][0]['failed_calls'], 1)
        self.assertNotIn(tail['Snapshot'][0]['id'], {row['id'] for row in rows['Snapshot']})

    def test_exact_json_comparison_preserves_boolean_and_numeric_types(self):
        namespace = {'a': CONTEXT}
        exec(reference.ROWS, namespace)
        exact = namespace['exact_values']
        fields = [SimpleNamespace(get_internal_type=lambda: 'JSONField')]
        self.assertNotEqual(exact(fields, [{'ordinal': 1}]), exact(fields, [{'ordinal': True}]))
        self.assertEqual(exact(fields, [{'ordinal': 1, 'enabled': False}]),
            exact(fields, [{'enabled': False, 'ordinal': 1}]))

    def test_container_programs_compile_against_source_inventory(self):
        for program in (reference.PREPARE, reference.CHUNK, reference.VERIFY):
            compile(shipping.DJANGO_PREFIX + program, '<call-snapshot-product-operation>', 'exec')
            self.assertNotIn('customer_cost_cents', program)
            self.assertNotIn('customer_cost_breakdown', program)
        self.assertIn('mapped==columns', reference.PREPARE)
        self.assertIn('SET TRANSACTION READ ONLY', reference.VERIFY)

    def seed(self, driver, rows=100000):
        reference.seed_call_snapshot_reference(driver, rows, prefix='', producer=rehearsal)

    def test_registered_scale_prepares_then_seeds_and_verifies_in_bounds(self):
        driver = ReferenceTransport()
        self.seed(driver, 100002)
        self.assertEqual([program for program, _ in driver.calls],
            [reference.PREPARE] + [reference.CHUNK]*41 + [reference.VERIFY]*41)
        self.assertEqual(driver.calls[0][1], dict(CONTEXT, rows=100002))
        self.assertEqual(driver.calls[-1][1], dict(CONTEXT, rows=100002, start=100000, stop=100002))
        operation, = driver.corpus['reference_seed_operations']
        self.assertEqual(operation['counts'], {'simulate_call_execution_snapshot': 100002})
        self.assertEqual(operation['cohorts'], {'eval_only:no_call_status': 60000, 'call_and_eval:completed': 30001,
            'call_and_eval:failed': 10001})
        driver.calls.clear()
        self.seed(driver, 100002)
        self.assertEqual([program for program, _ in driver.calls], [reference.VERIFY]*41)
        self.assertEqual(len(driver.corpus['reference_seed_operations']), 1)

    def test_interrupted_seed_replays_committed_chunks_and_refuses_bad_verification(self):
        driver = ReferenceTransport()
        driver.interrupt = 2500
        with self.assertRaisesRegex(RuntimeError, 'interrupted transaction'):
            self.seed(driver)
        self.assertEqual(driver.committed, {0})
        self.assertFalse(driver.corpus)
        driver.interrupt = None
        driver.corrupt = True
        with self.assertRaisesRegex(rehearsal.ManualRelease, 'high_volume_reference_unavailable'):
            self.seed(driver)
        self.assertFalse(driver.corpus)
        driver.corrupt = False
        self.seed(driver)
        self.assertEqual(len(driver.committed), 40)
        self.assertEqual(driver.corpus['reference_seed_operations'][0]['cohorts'],
            {'eval_only:no_call_status': 60000, 'call_and_eval:completed': 30000, 'call_and_eval:failed': 10000})

    def test_invalid_scale_or_context_leaves_database_untouched(self):
        driver = ReferenceTransport()
        for rows in (True, 99999, 100000001):
            with self.subTest(rows=rows), self.assertRaisesRegex(rehearsal.ManualRelease, 'high_volume_reference_unavailable'):
                self.seed(driver, rows)
        del driver.witnesses.namespaces['source']['headers']['X-Workspace-Id']
        with self.assertRaisesRegex(rehearsal.ManualRelease, 'high_volume_reference_unavailable'):
            self.seed(driver)
        self.assertEqual(driver.calls, [])


class CallReferenceTransport(ReferenceTransport):
    """Both fixtures over one committed chunk set, since they share executions and calls.

    A snapshot chunk over calls the call reference wrote alone is partial, as
    the fixed write_chunk reports it.
    """
    def __init__(self):
        super().__init__()
        self.call_prepared = False
        self.snapshots = set()

    def app_python(self, program, arguments):
        if program in (reference.PREPARE, reference.CHUNK, reference.VERIFY):
            if program == reference.CHUNK and arguments['start'] in self.committed - self.snapshots:
                raise AssertionError('call_snapshot_reference: partial atomic chunk')
            result = super().app_python(program, arguments)
            if program == reference.CHUNK:
                self.snapshots.add(arguments['start'])
            return result
        self.calls.append((program, arguments))
        if program == reference.CALL_PREPARE:
            self.call_prepared = True
            return {'ready': True}
        assert self.call_prepared
        start, stop = arguments['start'], arguments['stop']
        if program == reference.CALL_CHUNK:
            if start == self.interrupt:
                raise RuntimeError('synthetic interrupted transaction')
            skipped = start in self.committed
            self.committed.add(start)
            return {'skipped': skipped}
        assert program == reference.CALL_VERIFY and start in self.committed
        cohorts = reference.call_execution_reference_plan(stop-start)
        if self.corrupt and start == 0:
            cohorts['failed'] -= 1
        return {'cohorts': {name: count for name, count in cohorts.items() if count}}


# The double's insert time; the fixture must replace it with its own history.
INSERTED = datetime(2099, 1, 1, tzinfo=timezone.utc)


class Rows:
    """Only the primary-key reads, inserts and updates the fixed write_chunk makes."""
    def __init__(self, model, pks=None):
        self.model, self.pks = model, pks

    def order_by(self):
        return self

    def filter(self, pk__in):
        return Rows(self.model, list(pk__in))

    def selected(self):
        return [self.model.records[pk] for pk in self.pks if pk in self.model.records]

    def count(self):
        return len(self.selected())

    def bulk_create(self, objects, batch_size):
        assert batch_size == 250
        for obj in objects:
            assert obj.pk not in self.model.records, 'duplicate PK'
            # Django sets auto_now(_add) fields on insert even when supplied.
            self.model.records[obj.pk] = self.model.stored(dict(vars(obj), created_at=INSERTED, updated_at=INSERTED))

    def update(self, **values):
        for row in self.selected():
            row.update(values)

    def values_list(self, *names):
        return [tuple(row['id' if name == 'pk' else name] for name in names) for row in self.selected()]


def model_double(kind, sample, stored):
    class Model:
        records = {}

        def __init__(self, **kwargs):
            self.__dict__.update(copy.deepcopy(kwargs))

        @property
        def pk(self):
            return self.id
    Model.__name__ = kind
    Model.stored = staticmethod(stored)
    Model._meta = SimpleNamespace(concrete_fields=[SimpleNamespace(attname=key, primary_key=key == 'id',
        get_internal_type=lambda: 'Field') for key in sample])
    Model.all_objects = Rows(Model)
    return Model


def call_env(stored_call=lambda row: row):
    """The call programs' own functions over model doubles, without Django or SQL."""
    env = {'a': dict(CONTEXT, rows=100000)}
    exec(reference.ROWS, env)
    functions = ast.Module(body=[node for node in ast.parse(reference.CALL_COMMON).body
        if isinstance(node, ast.FunctionDef)], type_ignores=[])
    exec(compile(functions, '<call-reference-functions>', 'exec'), env)
    sample = env['call_payloads'](0, 10)
    env['models'] = dict(Test=model_double('Test', sample['Test'][0], lambda row: row),
        Call=model_double('Call', sample['Call'][0], stored_call))

    @contextmanager
    def atomic():
        before = {kind: dict(model.records) for kind, model in env['models'].items()}
        try:
            yield
        except BaseException:
            for kind, records in before.items():
                env['models'][kind].records = records
            raise
    env['transaction'] = SimpleNamespace(atomic=atomic)
    return env


def run_body(env, body):
    with redirect_stdout(io.StringIO()) as output:
        exec(body, env)
    return json.loads(output.getvalue())


class CallExecutionReferenceTests(unittest.TestCase):
    def seed_calls(self, driver, rows=100000):
        reference.seed_call_execution_reference(driver, rows, prefix='', producer=rehearsal)

    def seed_snapshots(self, driver, rows=100000):
        reference.seed_call_snapshot_reference(driver, rows, prefix='', producer=rehearsal)

    def test_plan_counts_every_tenth_call_as_failed(self):
        self.assertEqual(reference.call_execution_reference_plan(100000), {'completed': 90000, 'failed': 10000})
        self.assertEqual(reference.call_execution_reference_plan(100002), {'completed': 90001, 'failed': 10001})
        env = {'a': CONTEXT}
        exec(reference.ROWS, env)
        calls = env['payloads'](0, reference.CHUNK_ROWS)['Call']
        self.assertEqual(collections.Counter(row['status'] for row in calls),
            reference.call_execution_reference_plan(reference.CHUNK_ROWS))
        tail = env['payloads'](100000, 100002)['Call']
        self.assertEqual([row['status'] for row in tail], ['failed', 'completed'])

    def test_call_programs_check_the_source_before_writes_and_name_no_target_field(self):
        for program in (reference.CALL_PREPARE, reference.CALL_CHUNK, reference.CALL_VERIFY):
            compile(shipping.DJANGO_PREFIX + program, '<call-execution-product-operation>', 'exec')
            self.assertNotIn('surface_measurement_status', program)
            self.assertNotIn('SNAPSHOT_FIELDS', program)
            self.assertNotIn("queryset('Snapshot')", program)
        body = reference.CALL_PREPARE[len(reference.CALL_COMMON):]
        first_write = body.index('write_chunk(roots())')
        for text in ("assert mapped==columns, 'call_execution_reference: call model columns differ",
                'call_columns(models[kind],rows,kind)', 'physical FK drift', 'status choice drift',
                'source workspace mismatch'):
            self.assertLess(body.index(text), first_write)
        self.assertIn('read_only()', reference.CALL_VERIFY[len(reference.CALL_COMMON):])

    def test_call_columns_come_from_the_source_model(self):
        env = call_env()
        env['NOT_PROVIDED'] = object()
        rows = env['call_payloads'](0, 10)['Call']

        def field(attname, null=True, default=False, db_default=env['NOT_PROVIDED']):
            return SimpleNamespace(attname=attname, null=null, has_default=lambda: default, db_default=db_default)

        def model(*fields):
            return SimpleNamespace(_meta=SimpleNamespace(concrete_fields=list(fields)))
        payload = [field(key, null=False) for key in rows[0]]
        # Nullable, defaulted or insert-filled source columns are left to the source.
        touched = SimpleNamespace(**vars(field('touched_at', null=False)), auto_now=True)
        newer = model(*payload, field('phone_number'), field('rank', null=False, default=True),
            field('state', null=False, db_default='open'), touched)
        self.assertEqual(set(env['call_columns'](newer, rows, 'Call')),
            set(rows[0]) | {'phone_number', 'rank', 'state', 'touched_at'})
        with self.assertRaisesRegex(AssertionError, 'source column without default Call.required'):
            env['call_columns'](model(*payload, field('required', null=False)), rows, 'Call')
        with self.assertRaisesRegex(AssertionError, 'payload column not in source Call'):
            env['call_columns'](model(*[f for f in payload if f.attname != 'scenario_id']), rows, 'Call')

    def test_call_chunk_reads_back_inside_its_transaction(self):
        body = reference.CALL_CHUNK[len(reference.CALL_COMMON):]
        env = call_env()
        env['a'].update(start=0, stop=reference.CHUNK_ROWS)
        models = env['models']
        self.assertEqual(run_body(env, body), {'skipped': False})
        self.assertEqual({kind: len(model.records) for kind, model in models.items()}, dict(Test=25, Call=2500))
        self.assertEqual(collections.Counter(row['status'] for row in models['Call'].records.values()),
            reference.call_execution_reference_plan(reference.CHUNK_ROWS))
        self.assertNotIn(INSERTED, {row[name] for model in models.values() for row in model.records.values()
            for name in ('created_at', 'updated_at')})
        stored = {kind: copy.deepcopy(model.records) for kind, model in models.items()}
        self.assertEqual(run_body(env, body), {'skipped': True})
        self.assertEqual({kind: model.records for kind, model in models.items()}, stored)
        del models['Call'].records[next(iter(models['Call'].records))]
        with self.assertRaisesRegex(AssertionError, 'partial atomic chunk'):
            run_body(env, body)
        # A stored call that differs from its payload fails the read-back inside
        # the chunk's transaction, which also removes the chunk's executions.
        env = call_env(stored_call=lambda row: dict(row, status=None))
        env['a'].update(start=0, stop=reference.CHUNK_ROWS)
        with self.assertRaisesRegex(AssertionError, 'incompatible existing Call'):
            run_body(env, body)
        self.assertEqual({kind: len(model.records) for kind, model in env['models'].items()}, dict(Test=0, Call=0))

    def test_registered_scale_seeds_exact_calls_and_replay_only_verifies(self):
        driver = CallReferenceTransport()
        self.seed_calls(driver, 100002)
        self.assertEqual([program for program, _ in driver.calls],
            [reference.CALL_PREPARE] + [reference.CALL_CHUNK]*41 + [reference.CALL_VERIFY]*41)
        self.assertEqual(driver.calls[0][1], dict(CONTEXT, rows=100002))
        self.assertEqual(driver.calls[-1][1], dict(CONTEXT, rows=100002, start=100000, stop=100002))
        self.assertNotIn('synthetic-do-not-forward', json.dumps([arguments for _, arguments in driver.calls]))
        operation, = driver.corpus['reference_seed_operations']
        self.assertEqual((operation['table'], operation['operation'], operation['counts']),
            ('simulate_call_execution', 'call_execution_reference_fixture', {'simulate_call_execution': 100002}))
        self.assertEqual(operation['cohorts'], {'completed': 90001, 'failed': 10001})
        self.assertEqual((operation['chunks'], operation['replayed_chunks']), (41, 0))
        driver.calls.clear()
        self.seed_calls(driver, 100002)
        self.assertEqual([program for program, _ in driver.calls], [reference.CALL_VERIFY]*41)
        self.assertEqual(len(driver.corpus['reference_seed_operations']), 1)
        driver.calls.clear()
        with self.assertRaisesRegex(rehearsal.ManualRelease, 'high_volume_reference_unavailable'):
            self.seed_calls(driver, 100003)
        self.assertEqual(driver.calls, [])

    def test_call_reference_after_the_snapshot_fixture_writes_nothing(self):
        driver = CallReferenceTransport()
        self.seed_snapshots(driver)
        committed = set(driver.committed)
        driver.calls.clear()
        self.seed_calls(driver)
        self.assertEqual(driver.committed, committed)
        self.assertEqual([program for program, _ in driver.calls],
            [reference.CALL_PREPARE] + [reference.CALL_CHUNK]*40 + [reference.CALL_VERIFY]*40)
        snapshots, calls = driver.corpus['reference_seed_operations']
        self.assertEqual(snapshots['counts'], {'simulate_call_execution_snapshot': 100000})
        self.assertEqual((calls['counts'], calls['replayed_chunks']), ({'simulate_call_execution': 100000}, 40))
        self.assertEqual(calls['cohorts'], {'completed': 90000, 'failed': 10000})
        # The snapshot fixture's own table callback then only verifies.
        driver.calls.clear()
        self.seed_snapshots(driver)
        self.assertEqual([program for program, _ in driver.calls], [reference.VERIFY]*40)

    def test_call_reference_never_precedes_or_diverges_from_the_snapshot_fixture(self):
        # The snapshot fixture refuses to start over calls written without snapshots.
        driver = CallReferenceTransport()
        self.seed_calls(driver)
        driver.calls.clear()
        with self.assertRaisesRegex(rehearsal.ManualRelease, 'high_volume_reference_unavailable'):
            self.seed_snapshots(driver)
        self.assertEqual(driver.calls, [])
        # A snapshot fixture of another size refuses before any call program.
        driver = CallReferenceTransport()
        driver._call_snapshot_reference = dict(CONTEXT, rows=200000)
        with self.assertRaisesRegex(rehearsal.ManualRelease, 'high_volume_reference_unavailable'):
            self.seed_calls(driver)
        self.assertEqual(driver.calls, [])
        # After the snapshot fixture, a chunk that still has to write refuses.
        driver = CallReferenceTransport()
        self.seed_snapshots(driver)
        driver.committed.discard(2500)
        driver.snapshots.discard(2500)
        with self.assertRaisesRegex(rehearsal.ManualRelease, 'high_volume_reference_unavailable'):
            self.seed_calls(driver)
        self.assertFalse(hasattr(driver, '_call_execution_reference'))
        self.assertEqual(len(driver.corpus['reference_seed_operations']), 1)

    def test_malformed_results_refuse_without_completing(self):
        changes = [
            (reference.CALL_PREPARE, lambda result: None),
            (reference.CALL_PREPARE, lambda result: {'ready': False}),
            (reference.CALL_CHUNK, lambda result: None),
            (reference.CALL_CHUNK, lambda result: {'skipped': 0}),
            (reference.CALL_VERIFY, lambda result: None),
            (reference.CALL_VERIFY, lambda result: {'cohorts': []}),
            (reference.CALL_VERIFY, lambda result: {'cohorts': dict(result['cohorts'], cancelled=1)}),
            (reference.CALL_VERIFY, lambda result: {'cohorts': dict(result['cohorts'], failed=True)}),
            (reference.CALL_VERIFY, lambda result: {'cohorts': dict(result['cohorts'], failed=0)}),
            (reference.CALL_VERIFY, lambda result: {'cohorts': dict(result['cohorts'], completed=reference.CHUNK_ROWS + 1)}),
        ]
        for index, (target, change) in enumerate(changes):
            driver = CallReferenceTransport()
            observe = driver.app_python

            def answer(program, arguments, target=target, change=change, observe=observe):
                result = observe(program, arguments)
                return change(result) if program == target else result
            driver.app_python = answer
            with self.subTest(change=index), self.assertRaisesRegex(rehearsal.ManualRelease, 'high_volume_reference_unavailable'):
                self.seed_calls(driver)
            self.assertFalse(driver.corpus)
            self.assertFalse(hasattr(driver, '_call_execution_reference'))

    def test_interrupted_call_seed_resumes_and_refuses_bad_verification(self):
        driver = CallReferenceTransport()
        driver.interrupt = 2500
        with self.assertRaisesRegex(RuntimeError, 'interrupted transaction'):
            self.seed_calls(driver)
        self.assertEqual(driver.committed, {0})
        self.assertFalse(driver.corpus)
        driver.interrupt = None
        driver.corrupt = True
        with self.assertRaisesRegex(rehearsal.ManualRelease, 'high_volume_reference_unavailable'):
            self.seed_calls(driver)
        self.assertFalse(driver.corpus)
        driver.corrupt = False
        self.seed_calls(driver)
        operation, = driver.corpus['reference_seed_operations']
        self.assertEqual((operation['chunks'], operation['replayed_chunks']), (40, 40))
        self.assertEqual(operation['cohorts'], {'completed': 90000, 'failed': 10000})

    def test_invalid_call_scale_or_context_leaves_database_untouched(self):
        driver = CallReferenceTransport()
        for rows in (True, 99999, 100000001):
            with self.subTest(rows=rows), self.assertRaisesRegex(rehearsal.ManualRelease, 'high_volume_reference_unavailable'):
                self.seed_calls(driver, rows)
        del driver.witnesses.namespaces['source']['headers']['X-Workspace-Id']
        with self.assertRaisesRegex(rehearsal.ManualRelease, 'high_volume_reference_unavailable'):
            self.seed_calls(driver)
        self.assertEqual(driver.calls, [])
