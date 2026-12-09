# be per-file results (F7 158d0600 vs tip)

Cells: STATE total/passed/failed(incl. errors)/skipped. ABSENT = file does not exist at that arm (added in range).

Files in list: 25; files not run on at least one arm (NOT RUN, coverage gap): 0

- f7: {'files': 9, 'total': 174, 'passed': 173, 'failed': 1, 'skipped': 0, 'load_fail': 0, 'timeout': 0}
- tip: {'files': 25, 'total': 327, 'passed': 326, 'failed': 1, 'skipped': 0, 'load_fail': 0, 'timeout': 0}

## P2F by id (passed at F7, failed/error at tip): 0

## IDs passed at F7 and missing at tip: 0

## Failures in files added in range (absent at F7): 0

## Per file

| file | F7 | tip | total drift | flags |
|---|---|---|---|---|
| futureagi/model_hub/tests/test_image_upload_replay.py | ABSENT | PASS 8/8/0/0 |  |  |
| futureagi/model_hub/tests/test_image_upload_worker_redrive.py | ABSENT | PASS 16/16/0/0 |  |  |
| futureagi/model_hub/tests/test_import_image_slot_ownership.py | ABSENT | PASS 19/19/0/0 |  |  |
| futureagi/model_hub/tests/test_import_image_slot_purge.py | ABSENT | PASS 6/6/0/0 |  |  |
| futureagi/model_hub/tests/test_import_image_slot_sweep.py | ABSENT | PASS 16/16/0/0 |  |  |
| futureagi/model_hub/tests/test_import_image_slot_targets.py | ABSENT | PASS 6/6/0/0 |  |  |
| futureagi/model_hub/tests/test_task_compare_legacy_experiments.py | PASS 12/12/0/0 | PASS 25/25/0/0 | +108.3% |  |
| futureagi/model_hub/tests/test_task_comparison_partial.py | ABSENT | PASS 12/12/0/0 |  |  |
| futureagi/simulate/tests/test_branch_metadata_usage_event_id.py | ABSENT | PASS 9/9/0/0 |  |  |
| futureagi/simulate/tests/test_graph_setup_usage_event_id.py | ABSENT | PASS 4/4/0/0 |  |  |
| futureagi/simulate/tests/test_intent_extraction_usage_event_id.py | ABSENT | PASS 5/5/0/0 |  |  |
| futureagi/simulate/tests/test_script_scenario_usage_event_id.py | ABSENT | PASS 3/3/0/0 |  |  |
| futureagi/tracer/tests/test_dataset_import_chunk_drain_schedule.py | ABSENT | PASS 2/2/0/0 |  |  |
| futureagi/tracer/tests/test_dataset_import_chunk_runtime.py | ABSENT | PASS 13/13/0/0 |  |  |
| futureagi/tracer/tests/test_dataset_import_request_replay.py | ABSENT | PASS 10/10/0/0 |  |  |
| futureagi/tracer/tests/test_dataset_import_source_context.py | PASS 11/11/0/0 | PASS 11/11/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_dataset_import_usage_replay.py | ABSENT | PASS 3/3/0/0 |  |  |
| futureagi/tracer/tests/test_span_image_upload_replay.py | ABSENT | PASS 8/8/0/0 |  |  |
| futureagi/tracer/tests/test_simulation_reader_inventory.py | PASS 25/25/0/0 | PASS 25/25/0/0 | +0.0% |  |
| futureagi/accounts/tests/test_hard_erase_sql_source.py | FAIL_TEST 7/6/1/0 | FAIL_TEST 7/6/1/0 | +0.0% |  |
| futureagi/simulate/tests/test_migration_update_safety.py | PASS 24/24/0/0 | PASS 24/24/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_tracer_migration_declarations.py | PASS 20/20/0/0 | PASS 20/20/0/0 | +0.0% |  |
| futureagi/tests/test_update_safety_gate_django.py | PASS 59/59/0/0 | PASS 59/59/0/0 | +0.0% |  |
| futureagi/accounts/tests/test_hard_erase_census_flow.py | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| futureagi/accounts/tests/test_hard_erase_migrations_flow.py | PASS 10/10/0/0 | PASS 10/10/0/0 | +0.0% |  |
