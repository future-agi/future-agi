# Temporal upgrade runbook

This runbook covers upgrading the Future AGI Temporal SDK (`temporalio`) and
Temporal server images across Docker Compose and Kubernetes (Helm / GitOps)
installations without breaking in-flight workflow history replay.

## Pinned versions

Verify that every artifact in the target release matches the locked pins before
approving an upgrade:

| Component | Pin | Source of truth |
| --- | --- | --- |
| Python Temporal SDK | `temporalio==1.35.0` | `futureagi/requirements.txt`, `futureagi/requirements-test.txt`, `futureagi/uv.lock` (`temporalio[opentelemetry]` in `futureagi/pyproject.toml`) |
| Docker Compose Temporal server | `temporalio/auto-setup` >= `1.29.7` (single digest-pinned `x.y.z@sha256:...` release shared by app and PeerDB compose files) | Enforced by `deploy/tests/test_temporal_compose_images.py` |
| Helm bundled Temporal server (evaluation only) | `temporalio/temporal:1.9.1` | `deploy/helm/futureagi/README.md` |
| External Temporal server (production Kubernetes) | Self-hosted `1.2x` over plain gRPC | `deploy/helm/futureagi/README.md` |

All backend, bootstrap, and worker images (`futureagi/future-agi` and
`futureagi/future-agi-simulation-runner`) must come from the same reviewed
release so every worker polling a task queue runs the same `temporalio==1.35.0`
SDK build and workflow definitions.

## 1. Pre-upgrade replay verification

Before rolling worker images onto a new `temporalio` pin or workflow revision:

1. Verify that workflow code changes that alter command sequences guard old
   histories with `workflow.patched("<patch-id>")` and never remove an active
   patch while pre-patch executions can still be open.
2. Run the committed replay suites under `futureagi/tfc/temporal/tests/replay/`
   against the locked `temporalio==1.35.0` SDK:
   - `futureagi/tfc/temporal/tests/replay/eval_tasks/test_replay_eval_task_histories.py`
   - `futureagi/tfc/temporal/tests/replay/experiments/test_experiments_replay.py`
   - `futureagi/tfc/temporal/tests/replay/run_control/test_run_control_replay.py`
   - `futureagi/tfc/temporal/tests/replay/other/test_replay_other.py`
3. Verify Compose server image pin alignment with:
   ```sh
   python3 -m unittest deploy/tests/test_temporal_compose_images.py
   ```
4. Check known SDK transition caveats before upgrading from `temporalio` 1.21.x
   to `temporalio==1.35.0`: a workflow cancelled while sitting in
   `workflow.sleep` that then issues additional commands expects a
   `TIMER_CANCELED` event absent from 1.21.1 histories (tracked as strict xfail
   in `futureagi/tfc/temporal/tests/replay/other/test_replay_other.py`). Drain
   or terminate affected sleeping simulation workflows before rolling workers.

## 2. Pause schedules, drain workers, and back up Temporal state

1. List and pause active Temporal schedules before stopping or replacing
   workers, recording every paused schedule ID:
   ```sh
   python manage.py register_temporal_schedules --list
   python manage.py register_temporal_schedules --describe <schedule-id>
   python manage.py register_temporal_schedules --pause <schedule-id>
   ```
   Confirm `State: paused` with `--describe <schedule-id>`.
2. Allow in-flight workflow and activity tasks to finish draining within the
   worker graceful shutdown window (`TEMPORAL_GRACEFUL_SHUTDOWN_TIMEOUT` /
   `worker.gracefulShutdownSeconds`). When changing the `temporalio` SDK or
   Temporal server version alongside schema changes, scale workers to zero
   after draining rather than mixing old and new SDK workers on the same task
   queue.
3. Take a coordinated backup of Temporal persistence (its backing database for
   external Temporal, or the PVC/volume snapshot for bundled Temporal) alongside
   PostgreSQL, ClickHouse, object storage, and encryption keys.

## 3. Upgrade Temporal server and workers

1. If upgrading the Temporal server (`temporalio/auto-setup` >= `1.29.7` in
   Compose, or your external self-hosted 1.2x cluster on Kubernetes), upgrade
   the server and confirm gRPC health on port `7233` before starting workers on
   the new `temporalio==1.35.0` image.
2. Run the release bootstrap step (`SERVICE_TYPE=bootstrap` /
   `bootstrap_install`), which runs `register_temporal_schedules` idempotently
   and preserves existing schedule pauses.
3. Roll out the new backend and worker deployments (`futureagi/future-agi` on
   `temporalio==1.35.0`) and verify `/readyz/` and worker logs show no
   `NondeterminismError` or task-queue poll failures.

## 4. Resume schedules and verify

1. Unpause only the schedule IDs recorded in step 2:
   ```sh
   python manage.py register_temporal_schedules --unpause <schedule-id>
   python manage.py register_temporal_schedules --describe <schedule-id>
   ```
   Confirm `State: running`.
2. Verify one representative background workflow (for example an evaluation
   task or experiment run) completes cleanly on the upgraded workers.

## Rollback

Do not roll worker images back across an unpatched workflow history change or a
Temporal server schema upgrade without restoring the coordinated Temporal
persistence backup from step 2. Keep workers stopped while restoring Temporal
persistence so old and recovered workers do not accept divergent workflow tasks.
