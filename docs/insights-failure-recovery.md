# Investigate a failure and the change that fixed it

Open **Insights → Topics**, select the project and a topic, then choose **Explain change**. Select a supported evaluation in the live Topics measure picker to investigate that score. In **Observe**, a supported span or evaluation chart has its own **Explain change** action. The confirmation shows the metric and window before analysis starts.

**Project changes** opens a different view. The link in Observe and signed-in Error Feed Trends opens the project's weekly list. Issue filters and the specific error cluster do not define a project-wide rate. Use the back control to return to the source. The links require the applicable Insights and Why gates. Shared public issues do not expose them.

## Read the evidence

- **What failed** compares the baseline with the period beginning at the first detected regression. The measures are means of closed chart buckets. Each n is the number of observations, not the number of distinct users.
- **What changed at recovery** compares the affected period to the period after the metric crossed back past the midpoint of the original shift. The existing check requires the latest three closed readings to be on the baseline side of that threshold. This is an operational recovery signal. It does not establish a permanent fix.
- Inspect recorded error and outcome counts, version transitions, unchanged versions and project release notes separately. A matching revision is stronger context than timing alone. Several changes that shipped together may be inseparable.
- **Evidence details** shows version coverage. Each comparison uses the versions that lost and gained the most share. There must be at least five observations of the outgoing version before and five of the incoming version after, with at least ten percentage points of gain among known values. Each observation can appear in multiple rows. Do not add their counts.
- A concurrent miss-rate comparison requires overlap of at least ten observations per version under common weighting. Each time bucket and combination of other recorded deployment dimensions receives the smaller group's weight. The called tool is excluded from matching because an edit can affect tool choice. This comparison may still have unmeasured confounding. Scores and reversed verdicts have no assumed binary failure direction.
- The original answer remains frozen. For eligible live explanations, the scheduled recheck stores later evidence separately. A saved report is a fixed sample and can only show a recovery that already happened inside its window. Existing snapshots are not backfilled. Start a new analysis to capture version evidence.

## Record changes

Attach deployment identifiers to the affected traces or spans. For code, send a Git revision on the running service, distinct from its release name. Use the version actually serving the request. For a report sample, include the relevant attributes in the report configuration so that they are retained with its units.

| Source | Example attribute |
| --- | --- |
| Code revision | `git.commit.sha` or `vcs.ref.head.revision` |
| Service or project release | `service.version` or `fi.project_version_id` |
| Agent | `gen_ai.agent.version` |
| Prompt | `llm.prompt_template.version` |
| Model and provider | `gen_ai.response.model` and `gen_ai.provider.name` |
| Tool | `gen_ai.tool.name` and `gen_ai.tool.version` |
| Retrieval | `knowledge_base.version` |
| Gateway | `gateway.route.id` |
| Evaluation | `eval.version` or the recorded evaluator definition hash |
| Configuration | `config.version` |
| Environment | `deployment.environment.name` |

The allowlist and supported aliases are in `futureagi/tracer/services/topics/change_dimensions.py`. Unresolvable or conflicting identifiers cannot support a comparison. When child-span enrichment cannot run, live Topics retains available root evidence. Existing topic facts may lack these attributes.

Use **Add a release marker** to record a change by hand. For changes delivered by CI, use the existing authenticated `POST /tracer/why/markers/` endpoint with the actual project, deployment time and version identifiers. For example, a deployment pipeline can send this body after substituting the project and timestamp.

```json
{
  "project_id": "00000000-0000-0000-0000-000000000000",
  "kind": "release",
  "name": "Booking service v3",
  "at": "2026-12-12T09:00:00Z",
  "metadata": {
    "component": "code",
    "previous": "1e5b7a4f1e5b7a4f1e5b7a4f1e5b7a4f1e5b7a4f",
    "current": "b91d30c8b91d30c8b91d30c8b91d30c8b91d30c8",
    "summary": "Restored booking.update and verified the saved time.",
    "url": "https://example.invalid/booking/changes/18"
  }
}
```

Use a short factual description and a clean HTTPS URL to the commit, pull request or deployment. Keep credentials, customer text and signed links out of release metadata. Source-code contents are not fetched or analyzed automatically. The description is supplied evidence. Current notes are loaded separately when the explanation opens, so deleting a marker removes that context. At most six notes are shown near each boundary. A note recorded after the boundary is marked accordingly.

## Scope and limits

- The supported Observe graph handoff preserves the window and up to three compatible span equality filters. Mean latency, an unrepresentable filter or a filtered project eval cannot be substituted with a different metric. The existing broader project link is explicitly labelled.
- Filtered live Topics keeps the active selection in project-, workspace- and user-specific memory. A copied or expired link prompts for re-selection. The server keeps the filter definition with the explanation for rechecks. Detail responses return only the topic filter count. User-relative and date predicates are not supported for saved topic filter scopes. Filtered watches stay unavailable.
- The version comparison reads at most 6,000 observations plus an overflow sentinel. Project eval enrichment limits the trace join to 500 distinct IDs. The saved report limit remains 1,000. A live topic filter above 50,000 matches fails closed. Missing telemetry, incomplete populations and oversized reads leave the metric chart available without a speculative version attribution.
- Apply the tracer migration `0160_why_recovery_evidence` before deploying the updated API and workers. It adds a nullable field. Run the existing Temporal schedule registration as part of rollout. No new third-party service is required.

## Reproduce in isolated staging

Use the distributed stack and flags described in [the browser walkthrough](../e2e/demo/insights/README.md). Run from `e2e/`.

```sh
E2E_CHANGE_JOURNEY=1 E2E_RECORD_VIDEO=1 yarn playwright test \
  --config=demo/insights/playwright.config.ts \
  --project=journey --project=observe-why --workers=2
```

The booking journey inserts 900 synthetic report sessions and two supplied release descriptions. It checks that no explanation exists before the user starts the real workflow. The Observe journey sends 36 spans through the collector and analyzes an error-rate graph without release notes. Its model, configuration and Git revisions change together. The application must not claim that it has isolated a single cause.
