# Tests of the span path: collector → TrajectDB → Django

Where the tests are that follow a span from OTLP to what the API shows. How to run
the rest of the suites is in [TESTING.md](../../TESTING.md).

| What it proves | Where | How it runs |
| --- | --- | --- |
| The whole product, in a browser and in the stores behind it | [`e2e/`](../../e2e/README.md) | `bin/e2e up && bin/e2e test`; CI: `e2e-ci.yml` |
| OTLP → collector → TrajectDB, with nothing lost, doubled or changed | `fi-collector/pkg/ingestbench` | CI: the `otlp-benchmark-smoke` job of `fi-collector-ci.yml` |
| What the collector stores for each kind of span | `fi-collector/exporter/trajectdbexporter` | `cd fi-collector && go test ./exporter/trajectdbexporter` |
| The application's readers and writers | `futureagi/tracer/services/trajectdb/**/tests` | `python -m pytest`; the `*_live.py` files start a server of their own |
| Load, vectors, tenant isolation, erasure, crashes | [`tests/trajectdb_scale/`](../../tests/trajectdb_scale/README.md) | CI: the `TrajectDB scale suites` job of `backend-ci.yml` |

## Prerequisites

- Go 1.26.12+ for the collector's tests (`fi-collector/go.mod`)
- A backend virtualenv at `futureagi/.venv` (`cd futureagi && uv sync --frozen`)
- Docker with Compose v2, for the stacks and for the server binary below

## A TrajectDB for the live tests

Tests that need a real server start one on loopback and remove it. They take the
binary from `TRAJECTDB_TEST_BINARY`, or `trajectdb` on `PATH`, and skip without one.
This copies the pinned release out of its image, as CI does:

```bash
bash futureagi/.ci/trajectdb-binary.sh /tmp/trajectdb
export TRAJECTDB_TEST_BINARY=/tmp/trajectdb
```

`docker-compose.test.yml` has a server as well, `test-trajectdb` on port 14318, for
the suites that `bin/test` runs.

## Not ported yet

`futureagi/scripts/run-e2e.sh`, `tracer/tests/test_e2e_collector_to_django.py` and
`tracer/tests/test_e2e_eval_lifecycle.py` were written for ClickHouse and do not run
against TrajectDB. The browser flows `OBS-E2E-001` and `EVAL-E2E-001` cover the same
two paths.
