# Load test

`bin/loadtest <profile> --run-id <16-hex>` runs the trace-ingest driver
(`fi-collector/benchmark/run-profile.sh`) and then writes a per-component report.
It never provisions, seeds or changes a stack. Use synthetic tenants only.

```bash
export BENCH_PROJECT_ID=<test project uuid> BENCH_PROJECT_NAME=<test project>
bin/loadtest launch5k --run-id "$(openssl rand -hex 8)"   # offline plan, no traffic
bin/loadtest launch5k --run-id <id> --execute --confirm-load <id> \
  --allow-host collector.staging.example --confirm-remote <id> \
  --prometheus https://mimir.staging.example/prometheus --allow-host mimir.staging.example \
  --backend-image <deployed image tag>
```

- Safety lives in each driver. `bin/loadtest` keeps no allowlist: it passes
  `--allow-host`, `--confirm-remote` and `--confirm-load` through, and `otlpbench`
  refuses before any request. Collector endpoints and credentials come from the
  `BENCH_*` variables in `fi-collector/benchmark/README.rst`.
- `launch20k-req` runs 8 processes at once. Child run IDs are the first 16 hex
  characters of `sha256("<run id>:<n>")`, n = 0..7. A confirm equal to the run ID
  is passed to each child as that child's ID. With `BENCH_GRPC_URL`, processes 4-7
  use OTLP/gRPC.
- Prometheus or Mimir credentials come from `LOADTEST_PROM_AUTHORIZATION` (the
  `Authorization` header value) and `LOADTEST_PROM_ORG_ID` (`X-Scope-OrgID`), never
  from the command line.

The report lands in `loadtest/results/<run_id>/report.{json,md}` (git-ignored;
`--results` to change it). Thresholds and queries are in
`loadtest/report/components.json`. A source with no data is reported as "not
measured", never as zero. "First to saturate" is the earliest timed threshold
crossing. The report also diffs against the previous report of the same profile.
A process that ran load but saw rejections (otlpbench exits 1 with its result
written) is still published and reported; `bin/loadtest` then exits 1.

Not built yet: the UI/API and WebSocket driver and the env-run driver. Their
signals (API latency and errors, gateway in-flight gate sheds, sandbox admission)
show as "not measured".

Tests: `node --test loadtest/report/collect.test.mjs loadtest/bin-loadtest.test.mjs`.
