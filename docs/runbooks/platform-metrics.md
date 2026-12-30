# Platform metrics and alerts runbook

How to scrape the platform's own Prometheus metrics, what they mean, which
alerts to set, and what to check when one fires. It covers the eval backlog
(served by the API) and span ingest (served by `fi-collector`).

## What serves which metrics

| Source | Address | Access | Metrics |
| --- | --- | --- | --- |
| API | `/metrics` on the API port | `Authorization: Bearer <METRICS_AUTH_TOKEN>` | `futureagi_eval_*`, `futureagi_metrics_read_success` |
| `fi-collector` | `/metrics` on the admin port (9464) | `Authorization: Bearer <FI_COLLECTOR_ADMIN_TOKEN>` | `fi_collector_*` |
| Temporal workers | `/metrics` on `TEMPORAL_METRICS_PROMETHEUS_BIND_ADDRESS` (Helm: `worker.metricsPort`) | none, keep the port internal | `temporal_*` |

An unset token keeps the API and collector endpoints closed: they answer `401`,
the same as for a wrong token. The
[configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference)
says where to set each one.

The two endpoints count in different ways, and a query has to follow that:

- **API: take `max`, never `sum`.** The values are read from Postgres and
  describe the whole deployment, so every replica reports the same numbers.
  Scraping one replica through the Service is enough.
- **Collector: scrape every pod, then `sum`.** Each process counts only its own
  rows. A scrape through the Service reaches a different pod each time and
  makes the counters jump. For a lag, take `max`.

## Scrape them

The Helm chart does not create a ServiceMonitor. Add the jobs to Prometheus
yourself. For Kubernetes, with the release in the namespace `futureagi`:

```yaml
scrape_configs:
  - job_name: futureagi-api
    metrics_path: /metrics
    authorization:
      credentials_file: /etc/prometheus/secrets/metrics-auth-token
    static_configs:
      - targets: ["<backend service>.futureagi.svc:<port>"]

  - job_name: futureagi-collector
    metrics_path: /metrics
    authorization:
      credentials_file: /etc/prometheus/secrets/fi-collector-admin-token
    kubernetes_sd_configs:
      - role: pod
        namespaces:
          names: ["futureagi"]
    relabel_configs:
      - source_labels:
          - __meta_kubernetes_pod_label_app_kubernetes_io_component
          - __meta_kubernetes_pod_container_port_name
        regex: fi-collector;admin
        action: keep
```

- If you set `networkPolicy.ingressFrom`, it has to admit Prometheus.
- On Docker Compose, Distributed publishes the collector's admin port on the
  host's loopback address. Standalone listens on the loopback address inside the
  container: to scrape it, set `FI_ADMIN_ADDR` in a Compose override and keep
  the port private.
- If you restrict `ALLOWED_HOSTS`, the host name in the API target has to be in
  it, or the API answers `400`. The chart adds the backend Service's names.
- Keep the scrape timeout of the API job at 10 seconds or more: its reads stop
  on their own before that.

Check both by hand before you rely on an alert:

```sh
curl -sS -H "Authorization: Bearer $METRICS_AUTH_TOKEN" http://<api>/metrics
curl -sS -H "Authorization: Bearer $FI_COLLECTOR_ADMIN_TOKEN" http://<collector>:9464/metrics
```

## Dashboard

Import
[`backend-eval-workers.json`](../../deploy/grafana/dashboards/backend-eval-workers.json)
into Grafana and choose the Prometheus data source that scrapes the jobs above.
Its rows are the eval backlog, the eval workers and span ingest.

## Metrics

### Eval backlog (API)

All of these are gauges.

| Metric | Meaning |
| --- | --- |
| `futureagi_eval_tasks{status}` | Eval tasks by status. |
| `futureagi_eval_entries_queued` | Entries of pending and running tasks that wait for a worker, counted up to 100,000. |
| `futureagi_eval_entries_running` | Entries of those tasks that a worker has claimed, counted up to 100,000. |
| `futureagi_eval_oldest_queued_entry_age_seconds` | Time since the oldest queued entry was created, 0 when none is queued. Entries that wait for another eval's result are left out. |
| `futureagi_eval_entries_finished_last_5m{status}` | Entries that finished in the last 5 minutes: `completed`, `errored` or `skipped`. This is already a 5 minute count, so do not wrap it in `rate()`. |
| `futureagi_metrics_read_success{read}` | 1 when the read behind a group of metrics worked. At 0 the metrics of that group are missing, which does not mean an empty queue. |

### Span ingest (collector)

The counters start at 0 when the process starts.

| Metric | Type | Meaning |
| --- | --- | --- |
| `fi_collector_writer_ingest_lag_seconds` | gauge | While rows are queued, the age of the oldest one. Otherwise how long the last batch waited, and 0 once the collector is idle. |
| `fi_collector_writer_queue_depth` | gauge | Accepted rows whose write has not started. |
| `fi_collector_writer_batches_inserted_total` | counter | Batches that ClickHouse confirmed. |
| `fi_collector_writer_batches_retried_total` | counter | Retry attempts. One batch can add several. |
| `fi_collector_writer_batches_failed_total` | counter | Batches that ended without a confirmed insert, including those whose dead-letter write failed too. |
| `fi_collector_writer_last_batch_flush_duration_seconds` | gauge | Time the most recent flush took, retries included. |
| `fi_collector_writer_rows_accepted_total` | counter | Rows acknowledged to clients. |
| `fi_collector_writer_rows_inserted_total` | counter | Rows that ClickHouse confirmed. |
| `fi_collector_writer_rows_dead_lettered_total` | counter | Rows written to the dead-letter file. They can be replayed. |
| `fi_collector_writer_rows_lost_total` | counter | Rows neither confirmed nor dead-lettered. |

How to read lag and queue depth:

- A batch starts when `FI_INGEST_BATCH_SIZE` rows wait (5,000 by default) or
  every `FI_BATCH_MAX_AGE` (5 seconds by default). A lag of up to about
  `FI_BATCH_MAX_AGE` is therefore normal, also under light traffic.
- Both cover the wait before a write starts, not the write. While ClickHouse is
  slow, up to `FI_INSERT_CONCURRENCY` batches are already being written and are
  in neither number. The panel "Span rows waiting to be written" includes them,
  and the flush duration shows how long they take.
- Queue depth alone is a poor alert: it follows traffic. Alert on lag.

The [collector README](../../fi-collector/README.md#measurement-and-durability-boundaries)
lists every collector metric, including authentication, redaction and usage
events.

## Alerts

### Grafana rules in this repository

| Rule | File | Fires when |
| --- | --- | --- |
| `collector-span-rows-lost` | [`platform-slos.json`](../../deploy/grafana/alerts/platform-slos.json) | A collector lost rows or could not write its dead-letter file. |
| `collector-usage-events-dropped`, `collector-usage-events-kept` | [`platform-slos.json`](../../deploy/grafana/alerts/platform-slos.json) | Usage events do not reach Redis. |
| `eval-task-stalled`, `eval-task-still-failed` | [`eval-task-failures.json`](../../deploy/grafana/alerts/eval-task-failures.json) | One continuous eval task stopped making progress or stays failed. |

Each file says how to apply it. The rules read the metrics and data sources
named in them, so set up the scrape jobs first.

### Prometheus rules to add

These cover the backlog, the lag and failing batches. The thresholds are
starting points: set them above what your deployment shows in a normal week.

```yaml
groups:
  - name: futureagi-eval-backlog
    rules:
      - alert: FutureAGIEvalMetricsMissing
        expr: |
          absent(futureagi_metrics_read_success)
            or min by (read) (futureagi_metrics_read_success) == 0
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "The API's eval metrics are missing"
      - alert: FutureAGIEvalBacklogOld
        expr: max(futureagi_eval_oldest_queued_entry_age_seconds) > 3600
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "An eval entry has waited more than an hour for a worker"
      - alert: FutureAGIEvalErrorRateHigh
        # At least 20 finished entries, so one error is not a rate of 100%.
        expr: |
          (
            max(futureagi_eval_entries_finished_last_5m{status="errored"})
              / clamp_min(sum(max by (status) (futureagi_eval_entries_finished_last_5m)), 1)
              > 0.2
          )
          and sum(max by (status) (futureagi_eval_entries_finished_last_5m)) >= 20
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "More than 20% of eval entries end in an error"

  - name: futureagi-span-ingest
    rules:
      - alert: FiCollectorMetricsMissing
        expr: absent(fi_collector_start_time_seconds)
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "No collector is being scraped"
      - alert: FiCollectorIngestLagHigh
        # The highest value of 5 minutes: the lag drops each time a batch starts.
        expr: |
          max by (instance) (
            max_over_time(fi_collector_writer_ingest_lag_seconds[5m])
          ) > 60
        for: 5m
        labels: { severity: warning }
        annotations:
          summary: "Span rows wait more than a minute for their write on {{ $labels.instance }}"
      - alert: FiCollectorBatchFailures
        expr: |
          sum(increase(fi_collector_writer_batches_failed_total[5m]))
            / clamp_min(
                sum(increase(fi_collector_writer_batches_inserted_total[5m]))
                  + sum(increase(fi_collector_writer_batches_failed_total[5m])),
                1
              )
            > 0.05
        for: 5m
        labels: { severity: critical }
        annotations:
          summary: "More than 5% of span batches fail"
      - alert: FiCollectorRowsDeadLettered
        expr: sum by (instance) (increase(fi_collector_writer_rows_dead_lettered_total[5m])) > 0
        labels: { severity: warning }
        annotations:
          summary: "Span rows went to the dead-letter file on {{ $labels.instance }}"
```

`absent()` notices only that no target is left. To notice a single target that
is down, alert on `up == 0` for the two jobs.

`increase()` needs two samples, so it does not see what a new collector pod
counted before its first scrape. The
[collector README](../../fi-collector/README.md#measurement-and-durability-boundaries)
has rules on the raw loss counters that close this gap.

## When an alert fires

### Eval metrics missing

1. Open the endpoint with `curl` as shown above. `401` means the token is unset
   on the API or differs from the one Prometheus sends. `400` means the host
   name is not in `ALLOWED_HOSTS`.
2. If it answers and `futureagi_metrics_read_success` is 0 for a `read`, that
   read failed or ran into its time limit. Look for the log event
   `backend_metrics_read_failed` in the API logs: it names the read and the type
   of the error. Then check that Postgres is reachable, and its load.

### Eval backlog old

1. Compare the panels "Eval entries queued and running" and "Eval entries
   finished in the last 5 minutes".
   - Nothing runs and nothing finishes: the workers are down or do not poll.
     Check the worker pods and their logs, then Temporal.
   - Entries run and finish, but the queue grows: the workers are at capacity.
     "Wait for a free worker slot (p95)" rises too. Add worker replicas.
   - Entries run but few finish: "Eval run latency" is high. Check the model
     provider's latency and rate limits.
2. If the alert `eval-task-stalled` fires as well, start with the task it names.

### Eval error rate high

`errored` includes failed judge calls. Open a failed entry in the app to see its
error. Many different tasks failing at once point to the model provider, its
credentials or the gateway; one failing task points to its own configuration.

### Collector metrics missing

1. Check that the collector pods run and that `/healthz` on the admin port
   answers. It needs no token for the short status.
2. `401` on `/metrics` means `FI_COLLECTOR_ADMIN_TOKEN` is unset on the
   collector or differs from the one Prometheus sends.

### Ingest lag high

1. Look at "Last span batch flush duration" and at the retries.
   - Both are high: ClickHouse is slow or refuses writes. Check its CPU, memory,
     disk, running merges and the number of parts.
   - Both are normal: more rows arrive than the collector can write. Add
     collector replicas. Raise `FI_INSERT_CONCURRENCY` only if the collector has
     the memory for it: see
     [ingest limits](../../fi-collector/README.md#ingest-limits-and-backpressure).
2. If the lag is high on one instance only, check that pod's CPU, memory and
   network path to ClickHouse.
3. Check `fi_collector_busy_refusals_total`. If it grows, the collector refuses
   requests with `503` or `UNAVAILABLE`. Exporters retry these for a limited
   time, so spans can be dropped on the client side if it lasts.

### Batches fail or rows are dead-lettered

1. Read the collector logs for the ClickHouse error.
   - A `4xx` answer other than `429` fails the batch at once, without a retry.
     It points to the table's schema or to the data.
   - An insert that ClickHouse answered but did not confirm is not retried
     either, because its rows may already be stored.
   - After any other error, the batch fails when its retries are used up.
   - Rows can be dead-lettered while no batch fails: a value in them could not be
     encoded as JSON. The log names the row and its columns.
2. Fix the cause first. Rows in the dead-letter file are safe while its volume
   exists, so do not delete collector pods or their volumes.
3. Replay the file as described in
   [replaying the dead-letter file](../../fi-collector/README.md#replaying-the-dead-letter-file).

### Rows lost

1. The dead-letter file could not be written. Check the free space and the
   permissions of its volume (`FI_DEAD_LETTER_FILE`).
2. Restore ClickHouse or the volume, whichever is quicker: either one stops the
   loss.
3. Lost rows cannot be replayed. The counter gives the number and the time. It
   can be too high, because an insert that was not confirmed may still have been
   stored.

`/healthz` on the collector reports `"degraded": true` after a loss until the
process restarts. A loss does not change its status code, so the pod keeps taking
traffic. The code becomes `503` when, of more than 100 batches, over half failed
and went to the dead-letter file.
