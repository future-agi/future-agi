import { act, screen as dom, waitFor } from "@testing-library/react";
import { HttpResponse } from "msw";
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
import { paths } from "src/routes/paths";
import { resetUnconfirmedSubmissionStore } from "../../run/unconfirmedSubmissionStore";
import useRunPlan from "../useRunPlan";
import type { WorkspaceEnv } from "../workspaceShell.types";
import { ENV_ID, OTHER_ENV_ID, renderInPage } from "./renderInPage";
import {
  EXECUTION_ID,
  heldAnswer,
  refused,
  RUN_TEST_ID,
  server,
  serveRuns,
  startedRun,
} from "./runServer";

const { simulate } = paths.dashboard;
const { environments } = simulate;

interface PageOptions {
  source?: string | null;
  env?: Partial<WorkspaceEnv> & { platform?: object };
  versioningPending?: boolean;
  liveViewEnabled?: boolean;
  search?: string;
}

function openPage({
  source = "harness",
  env = {},
  versioningPending = false,
  liveViewEnabled = false,
  search,
}: PageOptions = {}) {
  const page = renderInPage(
    (envId) =>
      useRunPlan({
        env: { ...env, id: envId },
        envId,
        source,
        unscorable: new Set(),
        liveViewEnabled,
        versioningPending,
        onCreditError: vi.fn(),
      }),
    { search },
  );
  const plan = () => page.screen.current;
  const press = (action: (current: ReturnType<typeof plan>) => void) =>
    act(async () => action(plan()));
  return { ...page, plan, press };
}

beforeAll(async () => {
  server.listen({ onUnhandledRequest: "error" });
  await loadOpenApiContract();
});
beforeEach(() => resetUnconfirmedSubmissionStore());
afterEach(() => server.resetHandlers());
afterAll(() => server.close());

describe("pressing Run", () => {
  it("opens the plan with what was picked, and sends nothing yet", async () => {
    const sent = serveRuns();
    const { plan, press } = openPage();

    await press(({ startRun }) =>
      startRun(["refund"], 3, {
        initialPicks: { agent: "agent-v2" },
        seed: "7",
        maxCredits: 40,
      }),
    );

    expect(plan().runDialog).toMatchObject({
      ids: ["refund"],
      trials: 3,
      initialPicks: { agent: "agent-v2" },
      seed: "7",
      maxCredits: 40,
    });
    expect(sent).toEqual([]);
  });

  it("keeps a locked benchmark's own number of repeats", async () => {
    const { plan, press } = openPage({
      env: { benchmarkRelease: { isLocked: true, repeats: 5 } },
    });

    await press(({ startRun }) => startRun(undefined, 1));

    expect(plan().runDialog?.trials).toBe(5);
  });

  it("waits until the page knows whether versions are on", async () => {
    const { plan, press } = openPage({ versioningPending: true });

    await press(({ startRun }) => startRun());

    expect(plan().runDialog).toBeNull();
  });

  it.each([
    ["the last run of an environment that has one", true],
    ["the simulations list otherwise", false],
  ])("on an older simulation opens %s", async (_, hasRun) => {
    const { plan, press, address } = openPage({
      source: "simulation",
      env: hasRun
        ? {
            platform: {
              runTestId: RUN_TEST_ID,
              testExecutionId: EXECUTION_ID,
            },
          }
        : {},
    });

    await press(({ startRun }) => startRun());

    await waitFor(() =>
      expect(address()).toBe(
        hasRun
          ? simulate.testCallDetails(RUN_TEST_ID, EXECUTION_ID)
          : simulate.test,
      ),
    );
    expect(plan().runDialog).toBeNull();
  });
});

describe("a run on its way", () => {
  it("ignores another press of Run until the server answers", async () => {
    const { answer, give } = heldAnswer();
    const sent = serveRuns(() => answer);
    const { plan, press, address } = openPage();
    await press(({ startRun }) => startRun(["refund"]));
    const opened = plan().runDialog;

    await press(({ submission }) =>
      submission.dispatchRun({ ids: ["refund"] }),
    );
    await waitFor(() => expect(sent).toHaveLength(1));
    await press(({ startRun }) => startRun(["cancel"]));

    expect(plan().runDialog).toBe(opened);
    expect(sent).toHaveLength(1);

    give(HttpResponse.json(startedRun(ENV_ID), { status: 202 }));
    await waitFor(() =>
      expect(address()).toBe(
        environments.execution(ENV_ID, RUN_TEST_ID, EXECUTION_ID),
      ),
    );
  });

  it("leaves the plan open, with the reason shown, when it is refused", async () => {
    serveRuns(() =>
      refused(403, "viewer_read_only", "Viewers can't start a paid run."),
    );
    const { plan, press, address } = openPage();
    await press(({ startRun }) => startRun(["refund"]));

    await press(({ submission }) =>
      submission.dispatchRun({ ids: ["refund"] }),
    );

    expect(
      await dom.findByText("Viewers can't start a paid run."),
    ).toBeInTheDocument();
    expect(plan().runDialog?.ids).toEqual(["refund"]);
    expect(address()).toBe(environments.detail(ENV_ID));
  });

  it("closes the plan of an environment the page has left", async () => {
    const { plan, press, goTo } = openPage();
    await press(({ startRun }) => startRun(["refund"]));

    await goTo(environments.detail(OTHER_ENV_ID));

    expect(plan().runDialog).toBeNull();
  });
});

describe("Run in the scenarios table with a plan already open", () => {
  it("changes only the plan's scenarios", async () => {
    const { plan, press } = openPage();
    await press(({ startRun }) =>
      startRun(["refund"], 4, { seed: "7", maxCredits: 40 }),
    );

    await press(({ startRunFromTab }) =>
      startRunFromTab(undefined, 1, { exclude: ["cancel"] }),
    );

    expect(plan().runDialog).toMatchObject({
      ids: undefined,
      exclude: ["cancel"],
      trials: 4,
      seed: "7",
      maxCredits: 40,
      collapsed: false,
    });
  });

  it("starts a plan of its own for a re-run, which brings its versions", async () => {
    const { plan, press } = openPage();
    await press(({ startRun }) => startRun(["refund"], 4, { seed: "7" }));

    await press(({ startRunFromTab }) =>
      startRunFromTab(["cancel"], 2, { initialPicks: { agent: "agent-v1" } }),
    );

    expect(plan().runDialog).toMatchObject({
      ids: ["cancel"],
      trials: 2,
      initialPicks: { agent: "agent-v1" },
      seed: undefined,
    });
  });
});

describe("reviewing unsaved changes with a plan open", () => {
  const closeReview = environments.detail(ENV_ID);

  it("folds the plan and brings it back when the review closes", async () => {
    const { plan, press, goTo, address } = openPage();
    await press(({ startRun }) => startRun(["refund"]));

    await press(({ openReview }) => openReview());
    expect(address()).toBe(`${closeReview}?reviewChanges=1`);
    expect(plan().changesReviewOpen).toBe(true);
    expect(plan().runDialog?.collapsed).toBe(true);

    await goTo(closeReview);
    expect(plan().changesReviewOpen).toBe(false);
    expect(plan().runDialog).toMatchObject({
      ids: ["refund"],
      collapsed: false,
    });
  });

  it("leaves a plan folded that was folded before the review", async () => {
    const { plan, press, goTo } = openPage();
    await press(({ startRun }) => startRun(["refund"]));
    await press(({ setRunDialog }) =>
      setRunDialog((open) => open && { ...open, collapsed: true }),
    );

    await press(({ openReview }) => openReview());
    await goTo(closeReview);

    expect(plan().runDialog?.collapsed).toBe(true);
  });
});
