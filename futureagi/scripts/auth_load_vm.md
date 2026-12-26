# TH-14726 VM checks

Run from `futureagi/` on the review VM with its configured database and cache. Apply `accounts/0047_auth_scope_revision` before deploying the cache reader or starting the timing endpoint.

```sh
.venv/bin/pytest -q accounts/tests/test_rest_auth_cache.py accounts/tests/test_token_cache_fallback.py accounts/tests/test_session_security.py accounts/tests/test_multi_org_auth.py accounts/tests/test_workspace_write_guards.py accounts/tests/test_rbac_regressions.py saml2_auth/tests/test_session.py
.venv/bin/ruff check accounts/authentication.py accounts/models/__init__.py accounts/models/auth_scope_revision.py accounts/models/user.py tfc/middleware/workspace_context.py accounts/tests/test_rest_auth_cache.py saml2_auth/tests/test_session.py scripts/auth_load_wsgi.py
make mypy
```

The warm GET regression requires exactly one SELECT. The membership regression requires zero additional queries for repeated membership checks. The bulk-revocation regressions warm the cache, update the token or delete a workspace seat directly, and check refusal on the next request.

## Load test

Start the isolated timing endpoint on the VM using the production-equivalent settings and cache. The endpoint returns the time spent inside the REST authenticator in microseconds.

```sh
.venv/bin/granian --interface wsgi --host 127.0.0.1 --port 8765 --workers 8 --blocking-threads 16 scripts.auth_load_wsgi:application
```

In another shell on the same VM, set `AUTH_LOAD_TOKENS` to a protected file containing one valid VM bearer token per line. Use the 20,000-user cohort with existing organization and workspace memberships. The driver schedules 2,000 requests per second for 900 seconds and reports missed arrivals, failures and auth p50 and p95.

```sh
.venv/bin/python -m scripts.auth_load_wsgi "$AUTH_LOAD_TOKENS"
```

During the run, sample the primary database in a separate psql session and retain the output with the load result.

```sql
SELECT clock_timestamp(), pid, wait_event
FROM pg_stat_activity
WHERE pid <> pg_backend_pid()
  AND wait_event_type = 'Lock'
  AND query ILIKE '%accounts_auth_token%';
\watch 0.1
```

Sampling can miss short waits. Record the database lock-wait logs and their reporting threshold alongside the samples.
