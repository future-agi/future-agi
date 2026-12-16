import collections
import json
import unittest
from types import SimpleNamespace

from scripts import rehearse_update_compatibility as rehearsal
from scripts import update_rehearsal_cell_reference as reference
from scripts import update_rehearsal_shipping as shipping


CONTEXT = dict(
    namespace='synthetic-cell-unit',
    organization_id='1' * 32,
    workspace_id='2' * 32,
)


class CellReferenceTransport:
    def __init__(self):
        self.calls = []
        self.corpus = {}
        self.witnesses = SimpleNamespace(
            namespaces={
                'source': {
                    'namespace': CONTEXT['namespace'],
                    'headers': {
                        'X-Organization-Id': CONTEXT['organization_id'],
                        'X-Workspace-Id': CONTEXT['workspace_id'],
                        'Authorization': 'synthetic-do-not-forward',
                    },
                }
            }
        )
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
        cohorts = reference.cell_reference_plan(stop - start)
        if self.corrupt and start == 0:
            cohorts['api_legacy_failure'] -= 1
        return {'cohorts': {name: count for name, count in cohorts.items() if count}}


class CellReferenceTests(unittest.TestCase):
    def test_payloads_have_linked_parents_and_exact_cohorts(self):
        namespace = {'a': CONTEXT}
        exec(reference.ROWS, namespace)
        roots = namespace['roots']()
        dataset, = roots['Dataset']
        columns = roots['Column']
        self.assertEqual(len(columns), 4)
        self.assertEqual(dataset['column_order'], [str(c['id']) for c in columns])

        rows = namespace['payloads'](0, reference.CHUNK_ROWS)
        self.assertEqual(len(rows['Row']), reference.CHUNK_ROWS // 4)
        self.assertEqual(len(rows['Cell']), reference.CHUNK_ROWS)
        self.assertEqual(len({c['id'] for c in rows['Cell']}), reference.CHUNK_ROWS)

        row_map = {r['id']: r for r in rows['Row']}
        col_map = {c['id']: c for c in columns}
        cohorts = collections.Counter()
        for cell in rows['Cell']:
            self.assertIn(cell['row_id'], row_map)
            col = col_map[cell['column_id']]
            self.assertEqual(cell['dataset_id'], dataset['id'])
            infos = cell['value_infos']
            is_400 = infos == {'response_status': 400} or (
                isinstance(infos, str) and json.loads(infos) == {'response_status': 400}
            )
            if col['source'] == 'OTHERS':
                cohorts['input_pass'] += 1
                self.assertEqual(cell['status'], 'pass')
                self.assertTrue(cell['value'])
            elif col['source'] == 'conditional':
                if is_400:
                    cohorts['conditional_legacy_failure'] += 1
                    self.assertIsInstance(infos, str)
                else:
                    cohorts['conditional_pass'] += 1
            elif col['status'] == 'Completed':
                if is_400:
                    cohorts['api_legacy_failure'] += 1
                    self.assertEqual(cell['status'], 'pass')
                elif cell['status'] == 'error':
                    cohorts['api_error'] += 1
                else:
                    cohorts['api_pass'] += 1
                    self.assertGreater(cell['prompt_tokens'], 0)
            else:
                if cell['deleted']:
                    cohorts['soft_deleted'] += 1
                    self.assertIsNotNone(cell['deleted_at'])
                elif is_400:
                    cohorts['api_running_legacy_failure'] += 1
                else:
                    cohorts['api_running'] += 1
                    self.assertEqual(cell['status'], 'running')
            fields = set(cell) - {'column_id', 'row_id', 'dataset_id'} | {'column', 'row', 'dataset'}
            self.assertEqual(fields, set(reference.SOURCE_FIELDS['Cell']))
        self.assertEqual(cohorts, reference.cell_reference_plan(reference.CHUNK_ROWS))
        self.assertEqual(rows, namespace['payloads'](0, reference.CHUNK_ROWS))
        tail = namespace['payloads'](100000, 100002)
        self.assertEqual(len(tail['Row']), 1)
        self.assertEqual(len(tail['Cell']), 2)

    def test_exact_json_comparison_and_read_only_guards(self):
        namespace = {'a': CONTEXT}
        exec(reference.ROWS, namespace)
        exact = namespace['exact_values']
        fields = [SimpleNamespace(get_internal_type=lambda: 'JSONField')]
        self.assertNotEqual(exact(fields, [{'response_status': 400}]), exact(fields, ['{"response_status": 400}']))
        self.assertEqual(exact(fields, [{'a': 1, 'b': False}]), exact(fields, [{'b': False, 'a': 1}]))
        self.assertIn('mapped==columns', reference.PREPARE)
        self.assertIn('SET TRANSACTION READ ONLY', reference.VERIFY)

    def seed(self, driver, rows=100000):
        reference.seed_cell_reference(driver, rows, prefix='', producer=rehearsal)

    def test_registered_scale_prepares_then_seeds_and_verifies_in_bounds(self):
        driver = CellReferenceTransport()
        self.seed(driver, 100002)
        self.assertEqual(
            [program for program, _ in driver.calls],
            [reference.PREPARE] + [reference.CHUNK] * 41 + [reference.VERIFY] * 41,
        )
        self.assertEqual(driver.calls[0][1], dict(CONTEXT, rows=100002))
        self.assertEqual(driver.calls[-1][1], dict(CONTEXT, rows=100002, start=100000, stop=100002))
        operation, = driver.corpus['reference_seed_operations']
        self.assertEqual(operation['counts'], {'model_hub_cell': 100002})
        self.assertEqual(sum(operation['cohorts'].values()), 100002)
        driver.calls.clear()
        self.seed(driver, 100002)
        self.assertEqual([program for program, _ in driver.calls], [reference.VERIFY] * 41)
        self.assertEqual(len(driver.corpus['reference_seed_operations']), 1)

    def test_interrupted_seed_replays_committed_chunks_and_refuses_bad_verification(self):
        driver = CellReferenceTransport()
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
        self.assertEqual(driver.corpus['reference_seed_operations'][0]['counts'], {'model_hub_cell': 100000})

    def test_invalid_scale_or_context_leaves_database_untouched(self):
        driver = CellReferenceTransport()
        for rows in (True, 99999, 100000001):
            with self.subTest(rows=rows), self.assertRaisesRegex(rehearsal.ManualRelease, 'high_volume_reference_unavailable'):
                self.seed(driver, rows)
        del driver.witnesses.namespaces['source']['headers']['X-Workspace-Id']
        with self.assertRaisesRegex(rehearsal.ManualRelease, 'high_volume_reference_unavailable'):
            self.seed(driver)
        self.assertEqual(driver.calls, [])

    def test_shipping_dispatch_routes_model_hub_cell_only(self):
        driver = object.__new__(shipping.ShippingRehearsal)
        calls = []
        driver.seed_cell_reference = lambda rows: calls.append(rows)
        driver.seed_reference_table({'database': 'postgres', 'table': 'model_hub_cell', 'app_label': 'model_hub', 'model': 'Cell'}, 100000)
        self.assertEqual(calls, [100000])
        with self.assertRaisesRegex(rehearsal.ManualRelease, 'high_volume_reference_unavailable'):
            driver.seed_reference_table({'database': 'clickhouse', 'table': 'model_hub_cell'}, 100000)
