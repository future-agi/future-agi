import collections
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
        self.assertEqual(len({row['id'] for row in rows['Call']}), 2500)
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
        # The released snapshot inventory includes the customer cost fields
        # (simulate 0129), but the fixture never writes them: they stay empty.
        self.assertLessEqual({'customer_cost_cents', 'customer_cost_breakdown'}, set(reference.SNAPSHOT_FIELDS))
        for program in (reference.ROWS, reference.CHUNK, reference.VERIFY):
            self.assertNotIn('customer_cost_cents', program)
            self.assertNotIn('customer_cost_breakdown', program)
        # The unreleased customer_call_id column (simulate 0204) is only in dev's
        # reviewed shape: the fixture never seeds or reads it.
        self.assertNotIn('customer_call_id', reference.SNAPSHOT_FIELDS)
        for program in (reference.ROWS, reference.CHUNK, reference.VERIFY):
            self.assertNotIn('customer_call_id', program)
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


class CallSnapshotInventoryTests(unittest.TestCase):
    def test_every_seedable_release_and_dev_is_a_reviewed_shape(self):
        from deploy.tests.reference_inventory_sources import inventory_mismatches
        models = {name: ('simulate', name) for name in reference.SNAPSHOT_INVENTORY}
        problems = inventory_mismatches(
            reference.SNAPSHOT_INVENTORY, models, name="SNAPSHOT_INVENTORY"
        )
        self.assertFalse(problems, '\n'.join(problems))
