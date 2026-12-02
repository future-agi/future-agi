# Mirrors .github/workflows/backend-ci.yml backend_database_env (pytest shard env, OSS run, no EE checkout).
export LITELLM_MODE=PRODUCTION CH25_DATABASE=test_tfc CH_DATABASE=test_tfc PYTHONHASHSEED=0 FI_CH25_SCHEMA_APPLY_STRICT=1
export OBSERVED_CATALOG_TEST_CH_HOST=127.0.0.1 OBSERVED_CATALOG_TEST_CH_PORT=18123 OBSERVED_CATALOG_TEST_CH_USER=default
export OBSERVED_CATALOG_TEST_CH_PASSWORD="" OBSERVED_CATALOG_TEST_NATIVE_PORT=19000
export FI_CH_TEST_SIDECAR_NATIVE_PORT=19000 FI_CH_TEST_SIDECAR_HTTP_PORT=18123
export UV_NO_SYNC=true
# TH-10979 users remap bench (PR #5363, base vs head): the default import root is the HEAD checkout /srv/c/repo
# (build_dbs.sh and seed_fixtures.py run from it); run_walk.sh overrides PYTHONPATH per walk with the walk's own
# worktree (/srv/c/wt-base or /srv/c/wt-head). Every service is on the local test stack.
export PYTHONPATH=/srv/c/repo/futureagi CH_HOST=127.0.0.1 CH25_HOST=127.0.0.1 PG_HOST=127.0.0.1
# Skip migration 0078's CH 25.3 schema apply (as backend-ci.yml's update-safety job does); build_dbs.sh
# applies the schema to each cluster database itself.
export FI_SKIP_CH25_MIGRATION=1
# Redis on the test compose sidecar (docker-compose.test.yml test-redis publishes 16379); the names are the
# ones tfc/settings/test.py reads (it only setdefaults them, so these win).
export REDIS_URL=redis://127.0.0.1:16379/0 REDIS_LOCK_URL=redis://127.0.0.1:16379/2
# The sidecar's published ports, named explicitly: the measured Users reads use the native client on
# CH25_TCP_PORT; CH25_HTTP_PORT is recorded beside it. The repo's live-test guard still takes its port from
# the FI_CH_TEST_SIDECAR_* opt-ins above, which win over these general variables (conftest.py).
export CH25_TCP_PORT=19000 CH25_HTTP_PORT=18123
# Pin the Users cursor page wall at its shipped default (tfc/settings/runtime_setting_specs.py, 5000 ms) so
# every walk runs under the same budget; the driver records the effective module constant.
export USER_LIST_PAGE_WALL_MS=5000
