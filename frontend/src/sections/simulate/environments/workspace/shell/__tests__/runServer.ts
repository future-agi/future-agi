import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import type { HarnessRunSubmitResponseApi } from "src/generated/api-contracts/api.schemas";

export const RUN_TEST_ID = "33333333-3333-4333-8333-333333333333";
export const EXECUTION_ID = "44444444-4444-4444-8444-444444444444";
export const JOB_ID = "55555555-5555-4555-8555-555555555555";
export const RUN_URL = "*/simulate/api/harness-environments/:envId/run/";
export const RUN_LOOKUP_URL =
  "*/simulate/api/harness-environments/:envId/runs/by-idempotency-key/";

export interface SentRun {
  envId: string;
  body: unknown;
  key: string | null;
}

export const server = setupServer();

export const startedRun = (
  envId: string,
  extra: Partial<HarnessRunSubmitResponseApi> = {},
): HarnessRunSubmitResponseApi => ({
  environment_id: envId,
  job_id: JOB_ID,
  run_id: EXECUTION_ID,
  run_test_id: RUN_TEST_ID,
  test_execution_id: EXECUTION_ID,
  scenario_count: 3,
  trials: 1,
  total_calls: 3,
  state: "queued",
  stage: "queued",
  versions: {
    agent: null,
    environment: null,
    suite: null,
    split: null,
    locked_version: null,
  },
  warnings: [],
  selection: {
    suite_total: 3,
    excluded: { count: 0, keys: [], truncated: false, reason: "not_selected" },
    changed: {
      count: 0,
      keys: [],
      truncated: false,
      since: { run_id: EXECUTION_ID, suite_version: { label: "v1" } },
    },
    requested: 3,
    running: 3,
    held_back: { count: 0, keys: [], truncated: false, names: {}, by: {} },
    reasons: {},
  },
  ...extra,
});

/** Records every run sent, and answers each with `answer`. */
export function serveRuns(
  answer: (sent: SentRun) => Response | Promise<Response> = ({ envId }) =>
    HttpResponse.json(startedRun(envId), { status: 202 }),
) {
  const sent: SentRun[] = [];
  server.use(
    http.post(RUN_URL, async ({ request, params }) => {
      const run = {
        envId: String(params.envId),
        body: await request.json(),
        key: request.headers.get("Idempotency-Key"),
      };
      sent.push(run);
      return answer(run);
    }),
  );
  return sent;
}

/** An answer the test gives when it chooses to. */
export function heldAnswer() {
  let give: (answer: Response) => void = () => {};
  const answer = new Promise<Response>((resolve) => {
    give = resolve;
  });
  return { answer, give };
}

/** A refusal in the server's own envelope, which repeats its text under each name. */
export const refused = (status: number, code: string, message: string) =>
  HttpResponse.json(
    {
      status: false,
      code,
      detail: message,
      message,
      error: message,
      result: message,
    },
    { status },
  );
