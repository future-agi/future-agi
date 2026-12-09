# OME-260 fix B, round 3: acknowledged publication, durable settlement, scheduled replay

| | |
|---|---|
| Branch | `ome-260/fix-b` (fast-forward only, each commit pushed as made) |
| Start head (checked) | `6bea992a031953389525ac58657ca4778d9a1eae` (code `532efdcf`) |
| PREV | `128745b29c62980fd2c6c3baec06abbf535aa100` |
| Code tip | `7882ca24a0624e12b0dfc10c3648f6720122acdc` |
| Inputs | `/srv/fleet/inputs/o260br3/SHA256SUMS` checked OK |
| Verdict | **INCOMPLETE.** R2-1, B5 and the P3s are closed for the orders their REDs pin. R2-2 is closed for fi-sec's order, but both adversarial fix loops are spent and new orders stay open (listed below). R2-3 is **OPEN** on this branch: its fix exists only on a hand-off branch. |

## Per-finding table

| Finding | Status | RED id (in the fix commit) | Fix commit |
|---|---|---|---|
| R2-1 emit() swallows publisher failures, so receipts are marked sent | **CLOSED** (fi-sec order) | `simulate/tests/test_prompt_chat_usage.py::test_swallowed_publisher_failure_leaves_receipt_pending_for_redelivery`. At `6bea992a`: `assert 'sent' == 'pending'` | `a520307d` |
| R2-2 same-claim retry after a lost worker under-counts | **CLOSED for fi-sec's order; OPEN classes remain** (below) | `simulate/tests/test_prompt_chat_usage.py::test_same_claim_redelivery_settles_completed_turns_from_both_workers`. At the parent: `(20, 3) == (28, 4)` | `a36f2a92`, loop fixes `131c1cb5`, `f007a521` |
| B5 pending receipt must be retried without redelivery | **CLOSED** | `simulate/tests/test_prompt_chat_usage.py::test_registered_prompt_chat_sweep_replays_pending_receipt_without_redelivery`. At the parent: `Prompt chat receipt sweep is not registered on tasks_s` | `d235596a`, loop fixes `131c1cb5`, `f007a521` |
| R2-3 SDK sends on an ongoing prompt run are never recorded | **OPEN** | On the hand-off branch `scratch/o260br3-c` (`50b0cbbe`, `28dbc1d5`, `96b67499`): `simulate/tests/test_prompt_chat_sdk_send_usage.py` | not integrated: the commits conflict with R2-2 in `simulate/services/chat_sim.py` and ran out of time |
| P3 reason table misses 2 words | **CLOSED** (documentation) | n/a. Both words are fixed, value-free literals already in the code | the table below |
| P3 JWT Protect principal omits the workspace | **CLOSED** | `sdk/tests/test_protect_minted_check_id.py::test_jwt_receipts_follow_the_resolved_workspace`. At `6bea992a`: `two resolved JWT workspaces must have distinct receipt IDs; assert 1 == 2` | `7882ca24` |

Loop-fix REDs are in `simulate/tests/test_prompt_chat_receipt_recovery.py`, in commits `131c1cb5` and `f007a521`. Each failed at its parent:
- an unrelated stream entry is not taken as an acknowledgement;
- a closed call recovers turns committed before a worker loss;
- the sweep does not skip a healthy receipt on a selected call, and is not starved by a stuck full batch;
- overlapping retries cannot freeze an incomplete attempt;
- a rerun does not strand the old journal when it has no receipt;
- a loss between the provider answer and the record is recovered;
- a failed nonterminal store does not reuse a turn index;
- the journal is recovered when the run becomes unreadable;
- soft-deleted calls, both terminal and active, keep their recorded work;
- a closed stale delivery cannot freeze an in-flight turn;
- overlapping unkeyed legacy deliveries use one ID;
- a replacement exit preserves an in-flight simulator reply (`empty`, `send-failure`, `interrupted-store`);
- an unversioned retry does not send a second event.

The r2 REDs stay green (C01, E03, B-1 to B-11). A genuinely new operation, that is a rerun with a new claim, still gets a new ID.

## What changed

- **Acknowledged publication (R2-1), `simulate/services/usage_publish.py`.**
  - The publisher reads the last ID on the emitter's `STREAM_KEY` through `get_redis()`, calls `emit(event)`, then scans the stream after that ID for an entry that carries the event ID.
  - If no such entry is found, or Redis raises, it raises. The receipt stays `pending` and is marked `sent` only after this acknowledgement.
  - **Assumption:** a published stream entry contains the event ID as a string. `ee/` is excluded, so this could not be checked against the real emitter, and under the test settings `emit()` writes nothing to Redis. If the assumption is wrong in production, receipts stay pending and are re-published every sweep. That is safe under the one-event-per-ID contract, but noisy.
  - A delivery whose flush fails still raises, so Temporal retries it. Usage is never dropped: it stays pending, and the sweep replays it.
- **Durable settlement (R2-2).**
  - Each completed provider turn is appended under a row lock to a per-attempt journal in `call_metadata`. The entries are keyed by turn and set only if absent, so a turn that is done again is not added twice.
  - Settlement sums the journal, not the in-process tally. A frozen receipt is reused as it is.
  - The rerun reset and the dispatcher carry the journal over.
- **Scheduled replay (B5).**
  - The Temporal activity `flush_pending_prompt_chat_usage` (`simulate/tasks/prompt_chat_usage.py`) is registered and scheduled every **60 s** on `tasks_s`. It runs without any redelivery.
  - It flushes calls that have pending receipts or unfrozen journals, in a bounded batch that rotates so stuck rows cannot starve healthy ones.
  - **Bound:** once the publisher is back, a pending receipt is published within one schedule interval plus the sweep's run time, so within about 60 s plus the run time.
- **P3, JWT principal.** JWT Protect requests add the resolved workspace ID to the length-prefixed HMAC principal. Two workspaces get different IDs. A retry in the same workspace keeps its ID.

## Reason words missing from the r2 table (P3)

| Word | Log event | File | Meaning |
|---|---|---|---|
| `usage_check_failed` | prompt chat usage-check outcome in `run_single_prompt_chat` | `simulate/tasks/chat_sim.py` | the usage check raised, so the call is marked FAILED with a fixed source |
| `usage_refused` | prompt chat usage-check outcome in `run_single_prompt_chat` | `simulate/tasks/chat_sim.py` | the usage check refused the run, so the call is marked FAILED |

## Adversarial verification (one verifier per P2, at most 2 fix loops)

The verifiers were R2-1+B5 (lane v1), R2-2 (v2) and R2-3 (v3). Each ran fi-sec's order and at least two orders of its own: publisher down then up, worker loss at each step, and concurrent same-claim retries.
- **fi-sec's order HOLDS** for R2-1, R2-2 and B5 at the tip, and for R2-3 on its hand-off branch.
- Loop 1 and loop 2 found new classes, and they were fixed RED-first (`131c1cb5`, `f007a521`). The loop-2 verifiers still reported new classes, so per the brief this is **INCOMPLETE**.

**Open orders after loop 2, at `f007a521` (code `71cd211f` in the lane):**
- **R2-1/B5:**
  - The sweep freezes usage before the prompt-model reply is registered. Order: cancel through the API, run the sweep, then release the reply.
  - Run readability splits one legacy call-ID-only dispatch into two event IDs.
  - A retry across the rollout omits turns stored in the transcript before journal support existed.
- **R2-2:**
  - A claimless retry can settle twice when run readability changes.
  - A stale opening can freeze an opening-only receipt after run adoption.
  - Pending-send tracking starts too late to protect an in-flight prompt reply: delivery 2 is blocked in prompt generation while delivery 3 finalizes.
  - A rollout retry ignores earlier turns stored before journal support.
- **R2-3** (hand-off branch, `96b67499`):
  - A completed send loses its retry identity when the cursor advances.
  - Independent identical sends merge into one event.
  - Nonterminal storage that completes during an outage strands the receipt.
  - Terminal provider work can persist before any receipt exists.
  - A terminal receipt can commit with no recovery delivery queued.

## Proof

- **Environment.** `futureagi/docker-compose.test.yml` provided PostgreSQL 16, Redis, ClickHouse and MinIO. Each lane had its own cloned test DB.
- **PREV (`128745b2`), the PREV versions of the touched test files that exist there** (`test_prompt_chat_usage`, `test_protect_check_event_identity`, `test_register_schedules`, `test_prompt_simulation_rerun_dispatch`): **66 passed**. The other touched test files do not exist at PREV.
- **Start head (`6bea992a`)**, the 4 core files: 67 passed.
- **Tip (`7882ca24`)**, every touched test file plus the schedule and rerun-dispatch tests: see the task result for counts and PASS_TO_FAIL by id.
- **gitleaks v8.28.0** over `6bea992a..7882ca24`: 6 commits scanned, **no leaks found**.

## Commits (`6bea992a..7882ca24`)

| SHA | Subject |
|---|---|
| `a520307d` | Keep prompt chat receipts pending until stream publication is confirmed |
| `a36f2a92` | Settle prompt chat receipts from durable provider turns across retries |
| `d235596a` | Retry pending prompt chat receipts on a scheduled sweep |
| `131c1cb5` | Recover prompt chat receipts without blocking other deliveries |
| `f007a521` | Preserve prompt chat usage across overlapping deliveries and soft deletion |
| `7882ca24` | Scope JWT Protect receipt IDs to the resolved workspace |

The writers' worktree commits were cherry-picked as fast-forwards onto the branch. Author and committer are `nik13 <oss@futureagi.com>`.

## Hygiene and deviations

- No new test name contains a forbidden word. Synthetic values only. No settings, `.env*`, `values*.yaml` or `openapi.py` file was opened.
- **Deviation:** two early scoping greps in the main session ran over `futureagi/` without excluding `ee/`. They printed `ee/` file names and counts of emitter import names, but no file contents. The main session also listed `dir()` of the emitter module once at runtime, to confirm its public names. Every later search excluded `ee`.
- Method: Opus 5.5 main session. Workflow sub-agents used gpt-6.2-sol: 3 writers, 4 fix writers, and 9 verifier runs.
