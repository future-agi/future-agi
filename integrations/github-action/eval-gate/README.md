# Future AGI eval gate

A composite GitHub Action that runs Future AGI evaluations for one version of
your app, waits for them to finish, and fails the job when the result misses
your thresholds. It can also post the result as a pull request comment.

It calls the `evaluate-pipeline` API (`/sdk/api/v1/evaluate-pipeline/`) with
only the Python standard library, so it needs nothing beyond `python3` on the
runner.

> This action lives in the Future AGI repository and is not published to the
> GitHub Marketplace yet. Until it is, copy this directory into your own
> repository, for example to `.github/actions/eval-gate`, and reference it with
> a local path as in the example below.

## How it works

1. Your workflow writes the eval inputs to a JSON file (the `eval_data` list
   the `evaluate-pipeline` API takes).
2. The action submits them with your `thresholds` and, optionally, a
   `baseline-version`. Future AGI stores the thresholds with the run.
3. The action polls until every evaluation has finished, then reads the run's
   `verdict`.
4. It writes a report to the job summary, sets outputs, optionally comments on
   the pull request, and exits non-zero when the verdict is `fail`.

## Example

```yaml
name: eval-gate
on: pull_request

permissions:
  contents: read
  pull-requests: write # only for comment-on-pr

jobs:
  evals:
    # Fork PRs get no secrets on pull_request; see "Things to know".
    if: github.event.pull_request.head.repo.full_name == github.repository
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      # Produce eval_data.json from your app, for example by running it on a
      # fixed set of prompts.
      - run: python scripts/build_eval_data.py > eval_data.json

      - uses: ./.github/actions/eval-gate
        with:
          api-key: ${{ secrets.FI_API_KEY }}
          secret-key: ${{ secrets.FI_SECRET_KEY }}
          project-name: my-observe-project
          version: ${{ github.sha }}-${{ github.run_attempt }}
          eval-data-file: eval_data.json
          baseline-version: ${{ vars.EVAL_BASELINE_VERSION }}
          thresholds: >-
            [
              {"eval_template": "toxicity", "min_pass_rate": 95},
              {"eval_template": "groundedness", "min_average_score": 70,
               "max_regression": 5}
            ]
          comment-on-pr: "true"
```

`eval_data.json` uses the same shape as the API and SDK. The eval names and
model below are examples; use the eval templates from your workspace.

```json
[
  {
    "eval_template": "toxicity",
    "inputs": {"output": ["first answer", "second answer"]}
  },
  {
    "eval_template": "groundedness",
    "model_name": "turing_flash",
    "inputs": {
      "input": ["question one", "question two"],
      "output": ["first answer", "second answer"]
    }
  }
]
```

## Thresholds

Each threshold names one eval from `eval_data` and sets at least one of:

| Field | Applies to | Fails when |
| --- | --- | --- |
| `min_pass_rate` | Pass/Fail evals | the share of passing results, 0-100, is lower |
| `min_average_score` | score evals | the average score x 100 is lower |
| `max_regression` | either | the value dropped more than this many points from `baseline-version` |

Values use the same 0-100 scale as `results_summary`, so a minimum average
score of 0.7 is written as `70`. Choice evals cannot be gated yet; they still
appear in the baseline diff.

A gated eval also fails when it has no completed results, when any of its
evaluations errored, when some completed evaluations returned no Pass/Fail
result or no finite score, or when its value is not a finite number, so a
broken or partial run never passes.

The API rejects, with a 400, thresholds for evals not in `eval_data`, two
thresholds for one eval, a metric that does not match the eval's output type,
and `max_regression` without a `baseline-version`. A `baseline-version` with
no run in the project answers 404, as does reading a version that does not
exist in your organization.

## Inputs

| Input | Required | Default | Description |
| --- | --- | --- | --- |
| `api-key` | yes | | Future AGI API key, from a secret. |
| `secret-key` | yes | | Future AGI secret key, from a secret. |
| `base-url` | no | `https://api.futureagi.com` | API URL; set it for a self-hosted install. Must use https. |
| `allow-insecure-http` | no | `false` | Set `true` to allow an `http://` `base-url` on a network you trust. |
| `project-name` | yes | | Observe project that owns the runs. |
| `version` | yes | | Unique version label for this run. |
| `eval-data-file` | no | | JSON file with the `eval_data` list. Leave empty to check a run another step already submitted with thresholds. |
| `thresholds` | no | | JSON list of thresholds. |
| `thresholds-file` | no | | JSON file with the thresholds list instead. |
| `baseline-version` | no | | Earlier version in the same project to compare with. |
| `timeout-seconds` | no | `900` | How long to wait for the evaluations. |
| `poll-interval-seconds` | no | `15` | Seconds between status checks, at least `5`. |
| `fail-on-verdict` | no | `true` | Set `false` to report without failing the job. |
| `comment-on-pr` | no | `false` | Post or update a PR comment with the report. |
| `github-token` | no | `github.token` | Token for the PR comment. |
| `comment-author` | no | `github-actions[bot]` | Account `github-token` posts as; only its comment is updated. |

## Outputs

| Output | Description |
| --- | --- |
| `verdict` | `pass`, `fail`, or `neutral` when only a baseline was given. |
| `passed` | `true` unless the verdict is `fail`. |
| `evaluation-run-id` | ID of the run that was checked. |
| `report-file` | Path to the Markdown report. |

## Credentials

- The `X-Api-Key` and `X-Secret-Key` headers are sent to `base-url` only.
  The action never follows a redirect: a 3xx answer fails the job, so set
  `base-url` to the final API address. `base-url` must use https unless
  `allow-insecure-http` is `true`.
- The GitHub token is sent only to the GitHub API, for the PR comment, and
  redirects are refused there too.
- The action updates only a gate comment posted by `comment-author`; a
  comment by anyone else that copies the marker is left alone.

## Things to know

- Versions are unique within a project and the thresholds are fixed when a
  run is submitted. Include `github.run_attempt` in `version`; resubmitting an
  existing version fails with a clear message instead of reusing the old
  thresholds.
- The job also fails when the evaluations are still running after
  `timeout-seconds`, when the API returns an error, or when the run has no
  verdict because it was submitted without thresholds or a baseline.
- The API limits how often one API key reads runs. On a 429 the action waits
  for the `Retry-After` it gets, at least `poll-interval-seconds`, and keeps
  checking until `timeout-seconds`.
- Pull requests from forks do not receive repository secrets on
  `pull_request`, so `api-key` and `secret-key` are empty and the gate fails.
  Skip the job for fork PRs, for example with
  `if: github.event.pull_request.head.repo.full_name == github.repository`.
  Do not switch to `pull_request_target` to get the secrets: it would run the
  fork's code with them.
