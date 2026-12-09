# OME-260 fix A: rollout note for mixed-version retries (lens finding A-5)

## What happens

Fix A gives each scenario-generation usage event an `event_id` derived from the scheduled activity: `workflow_run_id`, `activity_id`, the step, and its slot (the scenario id, or a branch identity in v3 prepare). The consumer keeps one usage event per `event_id`.

The code before fix A sends these events without an `event_id`, so the consumer gives each one a fresh id.

During a rolling deploy, one scheduled activity can run its attempts on two versions:

1. Attempt 1 runs on a worker with the old code. It publishes its usage events, each with a fresh, consumer-assigned id. It then fails or loses its completion after publishing.
2. Temporal runs attempt 2 on a worker with the new code. It publishes the same steps with keyed ids.
3. The consumer keeps both sets, because the ids differ. The lens measured 2 events for 1 script step, and 4 fresh plus 4 keyed events for one v3 prepare.

The reverse order also records twice: a new-code attempt 1, then an old-code attempt 2.

When both attempts publish, this is the same count as on BASE. Fix A removes a repeat only if both attempts publish the same keyed id. The new code cannot recover an id the consumer assigned to an old attempt.

**OME260A-R2-1 — P3 (fi-sec):** For v3 branch metadata (S10), rely on branch and event id reuse only with unchanged user-supplied `graph_data`. On a generated-graph retry, prepare runs setup again (`futureagi/tfc/temporal/simulate/activities.py:5397`); setup rebuilds the graph at line 3051 and reruns the LLM calls. Changed branch inputs get new event ids, so the consumer counts that new work just as BASE does. If regeneration happens to reproduce the same normalized input and ordinal, the branch event id still matches. This limit does not apply to graph setup or intent extraction: their event ids do not depend on the generated branches.

No path drops usage during the mixed window. Each attempt still publishes, with or without an `event_id`.

## Affected activities

| Site | Activity | Retry policy that can cross versions |
|---|---|---|
| S04 | `create_script_scenario_activity` | `workflows.py` script scenario call, 3 attempts |
| S06 | `setup_graph_scenario_activity` (v2), `prepare_scenario_activity` (v3) | `SETUP_RETRY_POLICY`, 3 attempts |
| S07 | `extract_intents_activity` (v2), `prepare_scenario_activity` (v3) | `LLM_RETRY_POLICY` (v2); `SETUP_RETRY_POLICY` (v3) |
| S10 | `prepare_scenario_activity` (v3 branch fan-out); `process_single_branch_activity` is registered only for in-flight legacy workflows and is not scheduled by the current workflow code | `SETUP_RETRY_POLICY` |

## Rollout

Pick one of these:

- **Drain first (preferred).** Before the new workers take the simulate task queue, wait until no scenario-generation activity on that queue is in a retry. In practice: stop starting new scenario generations, and let running `CreateGraphScenarioWorkflow` and script-scenario workflows finish their current activity. Then switch every simulate worker to the new code at once. Activities that start after the switch run every attempt on the new code.
- **Accept the window.** If draining is not possible, accept that an activity retried across the switch can record its step twice, exactly as the old code does on any retry. The window for one activity lasts as long as its retry policy keeps retrying, plus the run time of its attempts.

Do not run old and new simulate workers side by side on the same task queue for longer than the switch itself.

## Intermediate commits of this branch

The S10 branch key changed twice on this branch before it was accepted:

1. `2f899ba1` (round 1) keyed a branch by its rank in the listing.
2. `629f48a9` (round 2, first fix) keyed it by a digest of the raw branch.
3. `20408287` (round 2, final) keys it by a digest of the hydrated branch, the input its metadata step reads.

Each key gives a different `event_id` for the same branch under the same run and activity. An activity whose attempts run on two of these commits therefore records each branch it already published again. This keyed-to-keyed case is separate from the unkeyed-to-keyed case above. The round-2 verifier showed it for `2f899ba1` followed by `629f48a9`.

None of these intermediate commits was accepted for release. If one was deployed anywhere, for example to a staging worker, drain that worker's queue before it switches to the final commit, as in "Drain first" above. Deploy only the branch head.

## Rollback

A rollback has the same window in reverse: a new-code attempt that published keyed ids, followed by an old-code retry, records twice. Drain the same way before rolling back.
