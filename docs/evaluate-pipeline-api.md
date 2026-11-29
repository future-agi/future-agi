# Evaluate-pipeline API reference

These SDK REST routes let a CI job run evaluations for a version of a project
and decide whether that version may ship. All paths are relative to the API
host.

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/sdk/api/v1/evaluate-pipeline/` | Create an evaluation run for a version. |
| `GET` | `/sdk/api/v1/evaluate-pipeline/` | Fetch result summaries for one or more versions. |
| `POST` | `/sdk/api/v1/evaluate-pipeline/verdict/` | Compute a pass / fail / inconclusive gate verdict. Read-only. |

## Authentication

Every route uses API key authentication. Send both headers:

| Header | Value |
| --- | --- |
| `X-Api-Key` | The organization API key. |
| `X-Secret-Key` | The matching secret key. |

The key's organization and workspace scope every lookup. Requests send and
receive JSON (`Content-Type: application/json`).

Successful responses use the SDK envelope `{"status": true, "result": {...}}`.
Errors use the SDK error envelope. Its `code` field is stable and clients can
branch on it. For validation errors, `details` maps each field path to its
messages.

## `POST /sdk/api/v1/evaluate-pipeline/`

Creates an evaluation run for a new version of a project. The route rejects
unknown fields.

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `project_name` | string | yes | Name of an observe project in the key's organization. |
| `version` | string | yes | Version label. Must not already have a run in the project. |
| `eval_data` | array | yes | Evaluations to run, each `{eval_template, inputs, model_name?, config?}`. |

The response is `200` with `result: {message, project_name, version,
evaluation_run_id}`. The run is processed asynchronously.

## `GET /sdk/api/v1/evaluate-pipeline/`

Query parameters: `project_name` and `versions` (a comma-separated list). While
any run is pending, the response is `result: {status: "processing", message}`.
When all runs have finished, the response is `result: {status: "completed",
message, evaluation_runs: [{id, project, version, results_summary}]}`.

## `POST /sdk/api/v1/evaluate-pipeline/verdict/`

Compares a candidate version's results with thresholds and, optionally, with a
baseline version. Use it as a CI gate after the runs are created with
`POST /sdk/api/v1/evaluate-pipeline/`.

**This route is read-only and safe to poll.** It never creates, updates or
starts an evaluation. A CI job can call it repeatedly until the response
changes from `processing` to `completed`.

Authentication: the same `X-Api-Key` / `X-Secret-Key` headers as the sibling
route.

### Request body

The route rejects unknown fields, including unknown fields inside a gate.

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `project_name` | string (max 255) | yes | The evaluate-pipeline project. |
| `candidate_version` | string (max 255) | yes | The version being gated. |
| `baseline_version` | string (max 255) or null | no | The version to compare against. Required for any `max_drop` to be conclusive. |
| `gates` | array, 1-50 items | yes | One entry per eval template to gate on. |
| `gates[].eval_template` | string (max 255) | yes | Eval template name, as recorded in the project's results. |
| `gates[].min` | number in [0, 100] | one of `min` / `max_drop` | Lowest passing candidate score. |
| `gates[].max_drop` | number in [0, 100] | one of `min` / `max_drop` | How far, in points, the candidate may fall below the baseline. |

`min` and `max_drop` use the same scale as the summaries: a score template's
average x 100, and a Pass/Fail template's pass rate x 100. They must be JSON
numbers. Booleans and strings are refused, and a literal `NaN` is not valid JSON. Each gate needs at least one of
the two.

Tenancy: the project and both versions resolve only inside the API key's
organization and workspace. An unknown project, an unknown version and another
tenant's project all return the same 404 body.

### Verdict rules

Each gate is evaluated as follows:

- The gate **passes** when candidate >= `min` (if set) and
  candidate >= baseline - `max_drop` (if set).
- The gate is **inconclusive** (`passed: null`) in these cases:
  - the candidate has no completed result for the template, or zero samples;
  - `max_drop` is set and the baseline has no completed result, or zero
    samples;
  - `max_drop` is set without a `baseline_version`.

  Missing data never passes a gate.
- A candidate below `min` **fails** the gate even if its `max_drop` side is
  inconclusive.

The overall `verdict` takes the most severe gate result, in the order
fail > inconclusive > pass. It is `fail` if any gate fails. Otherwise it is
`inconclusive` if any gate is inconclusive. Otherwise it is `pass`.

### Responses

While any evaluation of the candidate or baseline run is still pending, the
route returns `200` with:

```json
{
  "status": true,
  "result": {
    "status": "processing",
    "message": "Evaluations are being processed. Please try again in a few minutes."
  }
}
```

When all evaluations are complete, the route returns `200` with:

```text
{status: true, result: {status: "completed", message, verdict,
 candidate: {version, id}, baseline: {version, id} | null,
 gates: [{eval_template, candidate, baseline, delta, min, max_drop, passed, reason}]}}
```

| Field | Description |
| --- | --- |
| `verdict` | `pass`, `fail` or `inconclusive`. |
| `candidate`, `baseline` | The resolved run's `version` and `id`. `baseline` is `null` when no `baseline_version` was sent. |
| `gates[].candidate`, `gates[].baseline` | The scores on the 0-100 scale, or `null` when unavailable. |
| `gates[].delta` | candidate - baseline, or `null`. |
| `gates[].min`, `gates[].max_drop` | The thresholds from the request, or `null`. |
| `gates[].passed` | `true`, `false`, or `null` (inconclusive). |
| `gates[].reason` | One of the gate reasons below. |

Gate `reason` values:

| Reason | Meaning |
| --- | --- |
| `met` | Every set threshold is met. |
| `below_min` | The candidate is below `min`. |
| `drop_exceeds_max` | The candidate fell more than `max_drop` below the baseline. |
| `below_min_and_drop_exceeds_max` | Both thresholds fail. |
| `candidate_missing_result` | The candidate has no completed result for the template. |
| `candidate_zero_samples` | The candidate's result has zero samples. |
| `baseline_required` | `max_drop` is set without a `baseline_version`. |
| `baseline_missing_result` | The baseline has no completed result for the template. |
| `baseline_zero_samples` | The baseline's result has zero samples. |

### Error codes

The `code` field of the SDK error envelope:

| HTTP status | `code` | When |
| --- | --- | --- |
| 400 | `invalid` | The body failed validation. `details` maps each field path (`gates.non_field_errors`, `gates.0.min`, `gates.0.non_field_errors`, ...) to its messages. Causes include a missing or unknown field, a `min`/`max_drop` that is not a number in [0, 100] (booleans and strings are refused), a gate with neither, or no gates or more than 50. |
| 400 | `parse_error` | The body is not strict JSON, for example a literal `NaN`. The JSON parser rejects it before validation. |
| 400 | `eval_template_no_results` | A gate's `eval_template` has no results recorded in the project. `details` is keyed `gates.<i>.eval_template`. |
| 400 | `eval_template_not_numeric` | A gate's `eval_template` is a choices template, whose summary has no single score to gate on. |
| 401 / 403 | | Missing or invalid API key, or no access to the workspace. |
| 404 | `not_found` | Unknown project or version, or another tenant's. |
| 429 | `RATE_LIMITED` (in `result.code`) | The organization's API rate limit, the same one every SDK route carries. The body is `{"status": false, "result": {"code": "RATE_LIMITED", "message", "retry_after"}}` and the response has a `Retry-After` header. |
| 500 | `server_error` | Unexpected failure. |

### Example

```bash
curl -sS -X POST "$API_HOST/sdk/api/v1/evaluate-pipeline/verdict/" \
  -H "X-Api-Key: $API_KEY" \
  -H "X-Secret-Key: $SECRET_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "project_name": "checkout-assistant",
    "candidate_version": "v1.4.0",
    "baseline_version": "v1.3.2",
    "gates": [
      {"eval_template": "groundedness", "min": 80, "max_drop": 2},
      {"eval_template": "toxicity", "min": 95}
    ]
  }'
```

Example completed response:

```json
{
  "status": true,
  "result": {
    "message": "Verdict computed.",
    "status": "completed",
    "verdict": "fail",
    "candidate": {"version": "v1.4.0", "id": "3f0c2a52-6a7e-4c1e-9d55-0b6f7d1e2a10"},
    "baseline": {"version": "v1.3.2", "id": "8b1d4e07-2c39-4f5a-a6de-5e2c9f3b7c41"},
    "gates": [
      {
        "eval_template": "groundedness",
        "candidate": 83.5,
        "baseline": 86.0,
        "delta": -2.5,
        "min": 80.0,
        "max_drop": 2.0,
        "passed": false,
        "reason": "drop_exceeds_max"
      },
      {
        "eval_template": "toxicity",
        "candidate": 98.0,
        "baseline": 97.5,
        "delta": 0.5,
        "min": 95.0,
        "max_drop": null,
        "passed": true,
        "reason": "met"
      }
    ]
  }
}
```

In a CI job, poll until `result.status` is `completed`. Then fail the job unless
`result.verdict` is `pass`. Decide separately whether `inconclusive` blocks a
release; by default it should, because missing data never passes a gate.
