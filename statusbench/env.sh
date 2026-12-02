# Mirrors .github/workflows/backend-ci.yml backend_database_env (pytest shard env, OSS run, no EE checkout).
export LITELLM_MODE=PRODUCTION CH25_DATABASE=test_tfc CH_DATABASE=test_tfc PYTHONHASHSEED=0 FI_CH25_SCHEMA_APPLY_STRICT=1
export OBSERVED_CATALOG_TEST_CH_HOST=127.0.0.1 OBSERVED_CATALOG_TEST_CH_PORT=18123 OBSERVED_CATALOG_TEST_CH_USER=default
export OBSERVED_CATALOG_TEST_CH_PASSWORD="" OBSERVED_CATALOG_TEST_NATIVE_PORT=19000
export FI_CH_TEST_SIDECAR_NATIVE_PORT=19000 FI_CH_TEST_SIDECAR_HTTP_PORT=18123
export UV_NO_SYNC=true
# TH-8459 status-seed bench: import the app from the checkout (run_walk.sh overrides PYTHONPATH with the state's
# worktree); every service on the local test stack.
export PYTHONPATH=/srv/c/repo/futureagi CH_HOST=127.0.0.1 CH25_HOST=127.0.0.1 PG_HOST=127.0.0.1
# Skip migration 0078's CH 25.3 schema apply (as backend-ci.yml's update-safety job does); build_dbs.sh applies
# the schema to each fixture database itself. Harmless where the migration does not exist.
export FI_SKIP_CH25_MIGRATION=1
# Redis on the test compose sidecar (docker-compose.test.yml test-redis publishes 16379); tfc/settings/test.py
# only setdefaults these names, so these win.
export REDIS_URL=redis://127.0.0.1:16379/0 REDIS_LOCK_URL=redis://127.0.0.1:16379/2
# The sidecar's published ports, named explicitly: the measured span-list reads use the native client on
# CH25_TCP_PORT; CH25_HTTP_PORT is recorded beside it. The repo's live-test guard still takes its port from
# the FI_CH_TEST_SIDECAR_* opt-ins above, which win over these general variables (conftest.py).
export CH25_TCP_PORT=19000 CH25_HTTP_PORT=18123
# Pin the span-list read budgets and the span seed row budget at their shipped defaults
# (tfc/settings/runtime_setting_specs.py: SPAN_LIST_PAGE_WALL_MS 5000, FILTER_SELECTOR_QUERY_TIMEOUT_MS 2500,
# FILTER_SELECTOR_MAX_THREADS 1, FILTER_SELECTOR_SPAN_SEED_TARGET_READ_ROWS 500000) so both states run under the
# same budgets; the driver records the effective values.
export SPAN_LIST_PAGE_WALL_MS=5000 FILTER_SELECTOR_QUERY_TIMEOUT_MS=2500 FILTER_SELECTOR_MAX_THREADS=1
export FILTER_SELECTOR_SPAN_SEED_TARGET_READ_ROWS=500000
