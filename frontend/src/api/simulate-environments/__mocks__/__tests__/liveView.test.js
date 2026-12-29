import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { setupServer } from "msw/node";
import { afterAll, afterEach, beforeAll, describe, expect, it } from "vitest";
import { OPENAPI_CONTRACT } from "src/api/contracts/openapi-contract.generated";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
  createLiveViewHandlers,
  liveViewHandlers,
} from "../liveView";

const currentDir = path.dirname(fileURLToPath(import.meta.url));
const examplesPath = path.resolve(
  currentDir,
  "..",
  "..",
  "..",
  "..",
  "..",
  "..",
  "api_contracts",
  "harness",
  "live-view.examples.json",
);
const canonicalExamples = JSON.parse(fs.readFileSync(examplesPath, "utf8"));

const BASE = "http://localhost:8000";
const server = setupServer(...liveViewHandlers);

beforeAll(() => server.listen({ onUnhandledRequest: "error" }));
afterEach(() => server.resetHandlers());
afterAll(() => server.close());

function assertCountsInvariants(counts) {
  expect(counts.done).toBe(counts.passed + counts.failed + counts.not_scored);
  expect(counts.total).toBe(
    counts.queued +
      counts.running +
      counts.grading +
      counts.done +
      counts.interrupted +
      counts.not_started,
  );
}

describe("Live View MSW fixtures & contract parity", () => {
  it("matches api_contracts/harness/live-view.examples.json verbatim", () => {
    expect(LIVE_VIEW_FIXTURES.alkV14Events).toEqual(
      canonicalExamples.alk_v14_events,
    );
    expect(LIVE_VIEW_FIXTURES.snapshotRunning).toEqual(
      canonicalExamples.snapshot_running,
    );
    expect(LIVE_VIEW_FIXTURES.snapshotPaused).toEqual(
      canonicalExamples.snapshot_paused,
    );
    expect(LIVE_VIEW_FIXTURES.snapshotStopped).toEqual(
      canonicalExamples.snapshot_stopped,
    );
    expect(LIVE_VIEW_FIXTURES.eventsPage).toEqual(
      canonicalExamples.events_page,
    );
    expect(LIVE_VIEW_FIXTURES.trialEvidenceLive).toEqual(
      canonicalExamples.trial_evidence_live,
    );
    expect(LIVE_VIEW_FIXTURES.trialEvidenceFinal).toEqual(
      canonicalExamples.trial_evidence_final,
    );
    expect(LIVE_VIEW_FIXTURES.wsEventFrame).toEqual(
      canonicalExamples.ws_event_frame,
    );
    expect(LIVE_VIEW_FIXTURES.wsResyncFrame).toEqual(
      canonicalExamples.ws_resync_frame,
    );
    expect(LIVE_VIEW_FIXTURES.runNotCreated503).toEqual(
      canonicalExamples.run_not_created_503,
    );
    expect(LIVE_VIEW_FIXTURES.runSubmitUnconfirmed202).toEqual(
      canonicalExamples.run_submit_unconfirmed_202,
    );
    expect(LIVE_VIEW_FIXTURES.byIdempotencyKey).toEqual(
      canonicalExamples.by_idempotency_key,
    );
    expect(LIVE_VIEW_FIXTURES.resumePlan).toEqual(
      canonicalExamples.resume_plan,
    );
    expect(LIVE_VIEW_FIXTURES.costProvisional).toEqual(
      canonicalExamples.cost_provisional,
    );
    expect(LIVE_VIEW_FIXTURES.runGroupCreateRequest).toEqual(
      canonicalExamples.run_group_create_request,
    );
    expect(LIVE_VIEW_FIXTURES.runGroupCreateResponse).toEqual(
      canonicalExamples.run_group_create_response,
    );
    expect(LIVE_VIEW_FIXTURES.runGroupDetail).toEqual(
      canonicalExamples.run_group_detail,
    );
    expect(LIVE_VIEW_FIXTURES.shareCreateRequest).toEqual(
      canonicalExamples.share_create_request,
    );
    expect(LIVE_VIEW_FIXTURES.shareResponse).toEqual(
      canonicalExamples.share_response,
    );
    expect(LIVE_VIEW_FIXTURES.sharedRunReport).toEqual(
      canonicalExamples.shared_run_report,
    );
    expect(LIVE_VIEW_FIXTURES.runPlanExtended).toEqual(
      canonicalExamples.run_plan_extended,
    );
  });

  it("enforces snapshot count invariants and listen_url containment", () => {
    for (const snapshot of [
      LIVE_VIEW_FIXTURES.snapshotRunning,
      LIVE_VIEW_FIXTURES.snapshotPaused,
      LIVE_VIEW_FIXTURES.snapshotStopped,
    ]) {
      assertCountsInvariants(snapshot.run.counts);
      expect(
        snapshot.run.critical.passed + snapshot.run.critical.failed,
      ).toBeLessThanOrEqual(snapshot.run.critical.total);
      expect(snapshot.trials.length).toBeLessThanOrEqual(500);
      for (const trial of snapshot.trials) {
        if (trial.state === "done") {
          expect(["passed", "failed", "unmeasured"]).toContain(trial.verdict);
        } else {
          expect(trial.verdict).toBeNull();
        }
      }
      expect(JSON.stringify(snapshot)).not.toContain("listen_url");
    }

    const baseSeq = Number(LIVE_VIEW_FIXTURES.snapshotRunning.cursor);
    const eventSeqs = LIVE_VIEW_FIXTURES.eventsPage.events.map(
      (event) => event.seq,
    );
    expect(eventSeqs).toEqual(eventSeqs.map((_, index) => baseSeq + 1 + index));
    expect(LIVE_VIEW_FIXTURES.eventsPage.cursor).toBe(
      String(eventSeqs[eventSeqs.length - 1]),
    );

    expect(JSON.stringify(LIVE_VIEW_FIXTURES.eventsPage)).not.toContain(
      "listen_url",
    );
    expect(JSON.stringify(LIVE_VIEW_FIXTURES.sharedRunReport)).not.toContain(
      "listen_url",
    );
    expect(LIVE_VIEW_FIXTURES.sharedRunReport).not.toHaveProperty(
      "listen_live",
    );
  });

  it("registers every mocked route in the generated OpenAPI contract", () => {
    const requiredRoutes = [
      ["/simulate/v3/test-executions/{test_execution_id}/live/", "get"],
      ["/simulate/v3/test-executions/{test_execution_id}/live/events/", "get"],
      [
        "/simulate/v3/test-executions/{test_execution_id}/live/trials/{call_execution_id}/",
        "get",
      ],
      ["/simulate/v3/test-executions/{test_execution_id}/resume-plan/", "get"],
      ["/simulate/v3/test-executions/{test_execution_id}/cost/", "get"],
      ["/simulate/v3/test-executions/{test_execution_id}/share/", "get"],
      ["/simulate/v3/test-executions/{test_execution_id}/share/", "post"],
      ["/simulate/v3/test-executions/{test_execution_id}/share/", "delete"],
      ["/simulate/v3/shared-runs/{token}/", "get"],
      [
        "/simulate/api/harness-environments/{id}/runs/by-idempotency-key/",
        "get",
      ],
      ["/simulate/api/harness-environments/{id}/run/", "post"],
      ["/simulate/api/harness-environments/{id}/run-plan/", "get"],
      ["/simulate/api/run-groups/", "post"],
      ["/simulate/api/run-groups/{group_id}/", "get"],
    ];

    for (const [route, method] of requiredRoutes) {
      expect(OPENAPI_CONTRACT.endpoints[route]?.[method]).toBeDefined();
    }
  });

  it("serves snapshot, events filtering, and trial evidence via MSW", async () => {
    const executionId = LIVE_VIEW_IDS.testExecutionId;

    const snapshotResponse = await fetch(
      `${BASE}/simulate/v3/test-executions/${executionId}/live/`,
    );
    expect(snapshotResponse.status).toBe(200);
    const snapshotBody = await snapshotResponse.json();
    expect(snapshotBody.run.status).toBe("running");
    expect(snapshotBody.trials).toHaveLength(4);

    const eventsResponse = await fetch(
      `${BASE}/simulate/v3/test-executions/${executionId}/live/events/?after=19&limit=50`,
    );
    expect(eventsResponse.status).toBe(200);
    const eventsBody = await eventsResponse.json();
    expect(eventsBody.events).toHaveLength(1);
    expect(eventsBody.events[0].seq).toBe(20);
    expect(eventsBody.events[0].type).toBe("call_monitor");
    expect(eventsBody.events[0].payload.redacted).toBe(true);
    expect(eventsBody.events[0].payload.listen_url).toBeUndefined();

    const liveTrialResponse = await fetch(
      `${BASE}/simulate/v3/test-executions/${executionId}/live/trials/${LIVE_VIEW_IDS.callExecutionRunningId}/`,
    );
    expect(liveTrialResponse.status).toBe(200);
    const liveTrialBody = await liveTrialResponse.json();
    expect(liveTrialBody.final).toBe(false);
    expect(liveTrialBody.listen.available).toBe(true);

    const finalTrialResponse = await fetch(
      `${BASE}/simulate/v3/test-executions/${executionId}/live/trials/${LIVE_VIEW_IDS.callExecutionPassedId}/`,
    );
    expect(finalTrialResponse.status).toBe(200);
    const finalTrialBody = await finalTrialResponse.json();
    expect(finalTrialBody.final).toBe(true);
    expect(finalTrialBody.listen.available).toBe(false);
    expect(finalTrialBody.recording.combined_url).toBeTruthy();
  });

  it("serves resume-plan, cost, share lifecycle, run groups, run-plan, and submit outcomes", async () => {
    const executionId = LIVE_VIEW_IDS.testExecutionId;
    const environmentId = LIVE_VIEW_IDS.environmentId;

    const resumeResponse = await fetch(
      `${BASE}/simulate/v3/test-executions/${executionId}/resume-plan/`,
    );
    expect(resumeResponse.status).toBe(200);
    expect((await resumeResponse.json()).finished_count).toBe(2);

    const costResponse = await fetch(
      `${BASE}/simulate/v3/test-executions/${executionId}/cost/`,
    );
    expect(costResponse.status).toBe(200);
    const costBody = await costResponse.json();
    expect(costBody.state).toBe("provisional");
    expect(
      costBody.by_action.reduce((sum, row) => sum + row.credits, 0),
    ).toBeCloseTo(costBody.credits_total);

    const shareCreate = await fetch(
      `${BASE}/simulate/v3/test-executions/${executionId}/share/`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ expires_in_days: 30 }),
      },
    );
    expect(shareCreate.status).toBe(201);
    const shareBody = await shareCreate.json();

    const publicReport = await fetch(
      `${BASE}/simulate/v3/shared-runs/${shareBody.token}/`,
    );
    expect(publicReport.status).toBe(200);
    expect((await publicReport.json()).status).toBe("stopped");

    const shareRevoke = await fetch(
      `${BASE}/simulate/v3/test-executions/${executionId}/share/`,
      { method: "DELETE" },
    );
    expect(shareRevoke.status).toBe(204);

    const revokedReport = await fetch(
      `${BASE}/simulate/v3/shared-runs/${shareBody.token}/`,
    );
    expect(revokedReport.status).toBe(404);

    const groupCreate = await fetch(`${BASE}/simulate/api/run-groups/`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Idempotency-Key": LIVE_VIEW_IDS.idempotencyKey,
      },
      body: JSON.stringify(LIVE_VIEW_FIXTURES.runGroupCreateRequest),
    });
    expect(groupCreate.status).toBe(202);
    const groupCreateBody = await groupCreate.json();
    expect(groupCreateBody.runs).toHaveLength(2);
    expect(groupCreateBody.runs[1].status).toBe("failed");

    const groupDetail = await fetch(
      `${BASE}/simulate/api/run-groups/${groupCreateBody.group_id}/`,
    );
    expect(groupDetail.status).toBe(200);
    expect((await groupDetail.json()).member_count).toBe(2);

    const lookupFound = await fetch(
      `${BASE}/simulate/api/harness-environments/${environmentId}/runs/by-idempotency-key/?key=${LIVE_VIEW_IDS.idempotencyKey}`,
    );
    expect(lookupFound.status).toBe(200);
    expect((await lookupFound.json()).test_execution_id).toBe(executionId);

    const lookupMissing = await fetch(
      `${BASE}/simulate/api/harness-environments/${environmentId}/runs/by-idempotency-key/?key=missing-key`,
    );
    expect(lookupMissing.status).toBe(404);

    const runPlanResp = await fetch(
      `${BASE}/simulate/api/harness-environments/${environmentId}/run-plan/?trials=3`,
    );
    expect(runPlanResp.status).toBe(200);
    expect((await runPlanResp.json()).conversations).toBe(156);

    server.use(...createLiveViewHandlers({ submitOutcome: "not_created" }));
    const refused = await fetch(
      `${BASE}/simulate/api/harness-environments/${environmentId}/run/`,
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Idempotency-Key": LIVE_VIEW_IDS.idempotencyKey,
        },
        body: JSON.stringify({ trials: 1 }),
      },
    );
    expect(refused.status).toBe(503);
    expect((await refused.json()).code).toBe("run_not_created");

    server.use(...createLiveViewHandlers({ submitOutcome: "unconfirmed" }));
    const unconfirmed = await fetch(
      `${BASE}/simulate/api/harness-environments/${environmentId}/run/`,
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Idempotency-Key": LIVE_VIEW_IDS.idempotencyKey,
        },
        body: JSON.stringify({ trials: 1 }),
      },
    );
    expect(unconfirmed.status).toBe(202);
    const unconfirmedBody = await unconfirmed.json();
    expect(unconfirmedBody.code).toBe("run_submit_unconfirmed");
    expect(unconfirmedBody.idempotency_key).toBe(LIVE_VIEW_IDS.idempotencyKey);
  });
});
