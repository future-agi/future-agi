# TrajectDB scale suites

Load, vector, isolation and crash tests against a real `trajectdb` binary with
the real schema pack (`futureagi/tracer/services/trajectdb/schema`). Nothing is
mocked. Python 3.9 or later, standard library only. NumPy is used for the
reference vector search if it is installed.

## Run

```bash
# All seven suites on small data: 40 to 85 seconds, mostly waiting for disk
# syncs. Needs a python3 with pytest
python3 -m pytest tests/trajectdb_scale
# The same without pytest
python3 tests/trajectdb_scale/runner.py --profile ci

# A real load that a shared workstation can carry
python3 tests/trajectdb_scale/runner.py --profile scale
python3 tests/trajectdb_scale/runner.py --profile scale --suite S-03

# On a Linux VM of its own; any size can be raised
python3 tests/trajectdb_scale/runner.py --profile full \
  --set S-01.spans=5000000 --set 'S-03.elephant=[500000,250000]'
```

The binary is `--binary`, else `$TRAJECTDB_BIN`, else `../bin/trajectdb` next to
the repository. Results go to `results/<profile>/<suite>.json`. Exit code 0 means
every gate passed, 1 that one failed, 2 that the host or the arguments were not
usable.

| Suite | What it proves |
| --- | --- |
| S-01 | Concurrent span inserts, throughput, idempotent replay, exact totals, disk use |
| S-02 | 18 SQL and ATQL templates with concurrent readers, while spans are written |
| S-03 | Vector recall against an exact client-side search, latency by slice, tenant filter, tombstones, compaction |
| S-04 | Out-of-order changes on the PostgreSQL mirror tables, dictionaries, `row_deleted`, compaction |
| S-05 | Tenant tokens and read-only mode against reads, injections and writes |
| S-06 | `PURGE TRACE`, `deleted_traces`, late spans, vacuum, restart |
| S-07 | `SIGKILL` under concurrent writes, recovery, retries |

## Gates, targets, findings

- A **gate** is a correctness check. One failure fails the run.
- A **target** is a latency goal of the migration plan. It was set for a
  production host, so a miss is reported and does not fail the run.
- A **finding** is a behaviour that the migration has to handle.

Expected answers come from a ledger the client keeps while it generates data.
They never come from another query. S-03 and S-05 also have controls that must
find a planted row, so that "nothing leaked" cannot mean "nothing was checked".

## Safety

- One server at a time, on a free port in 14430-14435, with its data under
  `/tmp/tdb-scale-*`. Both are removed when a suite ends, fails or is
  interrupted.
- The harness stops a server that passes its memory limit, or when the disk
  runs low. `ci` and `scale` use 512 MB per query and 4 GB per server, `full`
  2 GB and 24 GB. Change them with `--max-query-memory-mb`,
  `--memory-limit-gb` and `--min-disk-gb`.
- `TRAJECTDB_SCALE_JOBS=3` lets three of the small `ci` suites overlap, about
  24 seconds in all. Use it on a CI runner of its own. The other profiles never
  overlap.

## Limits

- One node. No coordinator, no shards, no object store.
- The load generator runs on the same host as the server.
- `SIGKILL` ends the process, not the machine. It says nothing about power loss.
- S-06 runs the collector's lookup SQL from Python. It does not run the Go
  collector.
