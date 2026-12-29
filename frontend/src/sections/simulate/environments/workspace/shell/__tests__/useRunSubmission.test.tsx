import { act, screen as dom, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import { queryScenarioFixture } from "src/api/simulate-environments/_fixtures/scenariosFixtures";
import { harnessEnvironmentKey } from "src/api/simulate-environments/environment";
import { paths } from "src/routes/paths";
import { resetUnconfirmedSubmissionStore } from "../../run/unconfirmedSubmissionStore";
import type { RunRequest } from "../runSubmissionApi";
import useRunSubmission from "../useRunSubmission";
import { ELSEWHERE, ENV_ID, OTHER_ENV_ID, renderInPage } from "./renderInPage";
import {
  EXECUTION_ID,
  heldAnswer,
  JOB_ID,
  refused,
  RUN_LOOKUP_URL,
  RUN_TEST_ID,
  server,
  serveRuns,
  startedRun,
} from "./runServer";

const { environments } = paths.dashboard.simulate;
const RUN_PAGE = environments.execution(ENV_ID, RUN_TEST_ID, EXECUTION_ID);
const SCENARIOS_URL = "*/simulate/api/harness-jobs/:envId/scenarios/";
const AGENT_V2 = "66666666-6666-4666-8666-666666666666";
const SUITE_V4 = "77777777-7777-4777-8777-777777777777";
const NO_CREDITS = "Your credits have run out.";
const VIEWER_REFUSAL =
  "Viewers can't start a paid run. Ask a workspace admin for the Member role.";

function openPage({
  unscorable = [] as string[],
  liveViewEnabled = false,
} = {}) {
  const onOpenRun = vi.fn();
  const onCreditError = vi.fn();
  const page = renderInPage((envId) =>
    useRunSubmission({
      submissionEnvId: envId,
      unscorable: new Set(unscorable),
      liveViewEnabled,
      onOpenRun,
      onCreditError,
    }),
  );
  const run = (request: RunRequest = {}) =>
    act(async () => page.screen.current.dispatchRun(request));
  return { ...page, run, onOpenRun, onCreditError };
}

beforeAll(async () => {
  server.listen({ onUnhandledRequest: "error" });
  await loadOpenApiContract();
});
beforeEach(() => resetUnconfirmedSubmissionStore());
afterEach(() => server.resetHandlers());
afterAll(() => server.close());

describe("the request each kind of run sends", () => {
  it.each<[string, RunRequest, object]>([
    ["the whole suite", {}, { trials: 1 }],
    [
      "chosen scenarios, versions, seed and credit limit",
      {
        ids: ["refund", "cancel"],
        trials: 3,
        picks: { agent: AGENT_V2, suite: SUITE_V4 },
        seed: "7",
        maxCredits: 40,
      },
      {
        scenario_ids: ["refund", "cancel"],
        trials: 3,
        agent_version_id: AGENT_V2,
        suite_version_id: SUITE_V4,
        seed: "7",
        max_credits: 40,
      },
    ],
    [
      "the whole suite less the scenarios left out",
      { exclude: ["refund"] },
      { trials: 1, exclude_scenario_ids: ["refund"] },
    ],
    [
      "one split, whose scenarios the server picks",
      { split: "test", exclude: ["refund"] },
      { trials: 1, split: "test" },
    ],
    [
      "a re-run of the failed calls, which the server also picks",
      {
        ids: ["refund"],
        rerun: { sourceRunId: EXECUTION_ID, only: "failed" },
      },
      { trials: 1, source_run_id: EXECUTION_ID, only: "failed" },
    ],
  ])("%s", async (_, request, body) => {
    const sent = serveRuns();
    const { run, address, onOpenRun } = openPage();

    await run(request);

    await waitFor(() => expect(address()).toBe(RUN_PAGE));
    expect(sent).toEqual([
      { envId: ENV_ID, body, key: expect.stringMatching(/\S/) },
    ]);
    expect(onOpenRun).toHaveBeenCalledTimes(1);
  });

  it("names the scenarios that can be scored when some can't", async () => {
    server.use(
      http.get(SCENARIOS_URL, ({ request }) => {
        const page = Number(new URL(request.url).searchParams.get("page"));
        const keys = [
          ["refund", "cancel"],
          ["broken", "upgrade"],
        ][page - 1];
        const { results, ...list } = queryScenarioFixture({});
        return HttpResponse.json({
          ...list,
          current_page: page,
          total_pages: 2,
          results: keys.map((key, index) => ({
            ...results[index],
            scenario_key: key,
          })),
        });
      }),
    );
    const sent = serveRuns();
    const { run, address } = openPage({ unscorable: ["broken"] });

    await run({ exclude: ["cancel"] });

    await waitFor(() => expect(address()).toBe(RUN_PAGE));
    expect(sent.map(({ body }) => body)).toEqual([
      { trials: 1, scenario_ids: ["refund", "upgrade"] },
    ]);
  });
});

describe("a started run", () => {
  it("opens with the job that is starting it", async () => {
    serveRuns();
    const { run, router } = openPage();

    await run();

    await waitFor(() =>
      expect(router.state.location.state).toEqual({ harnessJobId: JOB_ID }),
    );
  });

  it("sends one run when pressed twice", async () => {
    const sent = serveRuns();
    const { screen, address } = openPage();

    await act(async () => {
      screen.current.dispatchRun({ ids: ["refund"] });
      screen.current.dispatchRun({ ids: ["refund"] });
    });

    await waitFor(() => expect(address()).toBe(RUN_PAGE));
    // The server starts one run per key, however many requests carry it.
    expect(new Set(sent.map(({ key }) => key)).size).toBe(1);
  });
});

describe("a run the server refuses", () => {
  it("says why, stays on the page and offers the credits screen", async () => {
    serveRuns(() => refused(402, "insufficient_credits", NO_CREDITS));
    const { run, address, onCreditError, onOpenRun } = openPage();

    await run();

    expect(await dom.findByText(NO_CREDITS)).toBeInTheDocument();
    expect(onCreditError).toHaveBeenCalledWith(
      expect.objectContaining({ statusCode: 402 }),
    );
    expect(onOpenRun).not.toHaveBeenCalled();
    expect(address()).toBe(environments.detail(ENV_ID));
  });

  it("tells a Viewer that they can't start one", async () => {
    serveRuns(() => refused(403, "viewer_read_only", VIEWER_REFUSAL));
    const { run, address } = openPage();

    await run();

    expect(await dom.findByText(VIEWER_REFUSAL)).toBeInTheDocument();
    expect(address()).toBe(environments.detail(ENV_ID));
  });

  it("leaves a refusal of the picked versions to the run plan", async () => {
    serveRuns(() =>
      HttpResponse.json(
        {
          error: "version_not_runnable",
          message: "This version can't run yet.",
        },
        { status: 400 },
      ),
    );
    const { run, screen, onCreditError } = openPage();

    await run({ picks: { agent: AGENT_V2 } });

    await waitFor(() =>
      expect(screen.current.runErrorForCurrent).toMatchObject({
        error: "version_not_runnable",
      }),
    );
    expect(onCreditError).not.toHaveBeenCalled();
    expect(dom.queryByText("This version can't run yet.")).toBeNull();
  });

  it("is the same run on the next press after a server error, and a new one after a refusal", async () => {
    const statuses = [503, 400, 202];
    const sent = serveRuns(({ envId }) => {
      const status = statuses.shift();
      return status === 202
        ? HttpResponse.json(startedRun(envId), { status })
        : refused(
            status ?? 500,
            status === 503 ? "run_not_created" : "invalid",
            `Refused with ${status}`,
          );
    });
    const { run, address } = openPage();

    await run();
    await dom.findByText("Refused with 503");
    await run();
    await dom.findByText("Refused with 400");
    await run();
    await waitFor(() => expect(address()).toBe(RUN_PAGE));

    const [afterStart, afterServerError, afterRefusal] = sent.map(
      ({ key }) => key,
    );
    expect(afterServerError).toBe(afterStart);
    expect(afterRefusal).not.toBe(afterServerError);
  });
});

describe("an answer that lands after the page is gone", () => {
  it("never moves someone who left, and still refreshes the environment", async () => {
    const { answer, give } = heldAnswer();
    serveRuns(() => answer);
    const { run, goTo, address, queryClient, onOpenRun } = openPage();
    queryClient.setQueryData(harnessEnvironmentKey(ENV_ID), {});

    await run();
    await goTo(ELSEWHERE);
    give(HttpResponse.json(startedRun(ENV_ID), { status: 202 }));

    await waitFor(() =>
      expect(
        queryClient.getQueryState(harnessEnvironmentKey(ENV_ID))?.isInvalidated,
      ).toBe(true),
    );
    expect(address()).toBe(ELSEWHERE);
    expect(onOpenRun).not.toHaveBeenCalled();
  });

  it("says nothing on another environment's page", async () => {
    const { answer, give } = heldAnswer();
    serveRuns(() => answer);
    const { run, screen, goTo, address, onCreditError } = openPage();

    await run();
    await goTo(environments.detail(OTHER_ENV_ID));
    expect(screen.current.runPending).toBe(true);
    expect(screen.current.runPendingForCurrent).toBe(false);
    give(refused(402, "insufficient_credits", NO_CREDITS));

    await waitFor(() => expect(screen.current.runPending).toBe(false));
    expect(screen.current.runErrorForCurrent).toBeNull();
    expect(dom.queryByText(NO_CREDITS)).toBeNull();
    expect(onCreditError).not.toHaveBeenCalled();
    expect(address()).toBe(environments.detail(OTHER_ENV_ID));
  });
});

describe("a run the server could not confirm", () => {
  const unconfirmed = () =>
    serveRuns(({ envId, key }) =>
      HttpResponse.json(
        startedRun(envId, {
          code: "run_submit_unconfirmed",
          idempotency_key: key ?? "",
        }),
        { status: 202 },
      ),
    );

  it("stays on the page, then opens once it is found by its key", async () => {
    const sent = unconfirmed();
    const lookedUp: (string | null)[] = [];
    server.use(
      http.get(RUN_LOOKUP_URL, ({ request }) => {
        lookedUp.push(new URL(request.url).searchParams.get("key"));
        return HttpResponse.json({
          run_test_id: RUN_TEST_ID,
          test_execution_id: EXECUTION_ID,
          status: "queued",
        });
      }),
    );
    const { run, screen, address } = openPage({ liveViewEnabled: true });

    await run();
    await waitFor(() => expect(screen.current.submitUnconfirmed).toBe(true));
    expect(address()).toBe(environments.detail(ENV_ID));

    const key = screen.current.unconfirmedSubmission?.idempotencyKey ?? "";
    await act(async () => screen.current.dispatchFindSubmittedRun(key));

    await waitFor(() => expect(address()).toBe(RUN_PAGE));
    expect(lookedUp).toEqual([sent[0].key]);
  });

  it("stays unconfirmed when the look-up finds nothing", async () => {
    unconfirmed();
    server.use(
      http.get(RUN_LOOKUP_URL, () =>
        refused(404, "not_found", "No run has this key yet."),
      ),
    );
    const { run, screen, address } = openPage({ liveViewEnabled: true });
    await run();
    await waitFor(() => expect(screen.current.submitUnconfirmed).toBe(true));

    await act(async () => screen.current.dispatchFindSubmittedRun("a-key"));

    await waitFor(() =>
      expect(screen.current.findErrorForCurrent).toMatchObject({
        statusCode: 404,
        detail: "No run has this key yet.",
      }),
    );
    expect(screen.current.submitUnconfirmed).toBe(true);
    expect(address()).toBe(environments.detail(ENV_ID));
  });
});
