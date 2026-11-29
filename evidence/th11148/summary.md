# Harness environment list: PostgreSQL rehearsal

Reproduced on `fa86d426389427f702099ce68bc570565fb2b5a6` with the regression fixture from `56ed2d7e5`. No production query was run. The fixture seeds 12 environments in one workspace with distinct run tests, 36 scenario registrations, 24 runs, and alternating approval prompts. It warms the authenticated endpoint and checks the full page against a one-row page, including status totals, scenario/run counts and last runs.

| Warm request | Baseline queries | Fixed queries | Baseline elapsed | Fixed elapsed |
| --- | ---: | ---: | ---: | ---: |
| 1 environment | 16 | 14 | 120.3 ms | 75.7 ms |
| 12 environments | 60 | 14 | 533.2 ms | 79.4 ms |

These are individual test-client measurements on a small seeded organization, not production latency percentiles. Four extra statements per additional environment were visible: one approval lookup, plus eval configs, job IDs and grouped trial results for each distinct suite. The list now loads approval state in SQL, batches configs across suites, and groups outcome counts by execution without loading scenario or job data for trial verdicts. Each suite keeps its own scoring thresholds. Scenario/run counts use independent aggregates instead of a join that repeats each scenario for each run. Status totals retain the unfiltered organization/workspace scope.

`before.sql` and `after.sql` contain the captured page, paginator and status SQL plus compact `EXPLAIN (ANALYZE, BUFFERS)` plan trees for the same full-page fixture:

| Statement | Shared buffer hits before → after | Execution time before → after |
| --- | ---: | ---: |
| Paginator count | 390 → 6 | 1.009 → 0.064 ms |
| Page | 720 → 386 | 3.290 → 2.802 ms |
| Status totals | 78 → 7 | 0.423 → 0.118 ms |

No index, schema, migration, frontend, or wire-contract changes. This addresses the observed list scaling defects; blank production spans do not identify which individual queries took 12 s or 7.5 s.

## Verification

- Baseline (fixture only): `pytest simulate/tests/test_harness_environment_list_filters.py::test_list_query_count_does_not_grow_with_page_size` → **1 failed**: “Expected to perform 16 queries but 60 were done.”
- Fixed: `pytest --reuse-db simulate/tests/test_{harness_environment_list_filters,trial_pass,run_reliability_v3,run_results_v3_scoring,harness_verify,agent_overview_api}.py` → **536 passed** in 81.61 s with real Postgres, Redis and ClickHouse. The regression measured 14 queries at both sizes. An intermediate suite found a single-suite config-loader mock incompatibility (397 passed / 1 failed); preserving the existing single-suite loader resolved it before the final run.
- Resource sample during final suite, 13:35:26 UTC: `free -m` total/used/free/shared/cache/available 64293/6008/44089/60/14954/58285. Test runner 615.5 MiB; PG 93.38 MiB; ClickHouse 410.4 MiB; Redis 6.941 MiB. These are samples, not continuous peaks.
- No private EE contract generator (overlay unavailable); no frontend or browser lane because only backend query construction changed. Production latency was not sampled.
