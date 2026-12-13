import type { ReactElement } from "react";
import { describe, it, expect, vi, beforeEach, afterAll } from "vitest";
import { configure, render, within } from "@testing-library/react";
import { screen, fireEvent, waitFor } from "src/utils/test-utils";

import ScenariosStep from "../ScenariosStep";
import { TEST_ENV, envStateFor, renderWithClient } from "./scenariosTestUtils";

// The hard rule: a person never leaves the Add scenarios drawer to add
// scenarios from production. Picking, the peek, linking a project, drafting,
// the review, Run Epoch and its run all happen in place. Nothing calls
// navigate, the path never changes, and every link shown opens a new tab.

configure({ asyncUtilTimeout: 5000 });
afterAll(() => configure({ asyncUtilTimeout: 1000 }));

const snackbar = vi.hoisted(() => ({ enqueue: vi.fn() }));
vi.mock("notistack", async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useSnackbar: () => ({
    enqueueSnackbar: snackbar.enqueue,
    closeSnackbar: vi.fn(),
  }),
}));
vi.mock("src/api/simulate-environments/scenarios", async () => {
  const actual = (await vi.importActual(
    "src/api/simulate-environments/scenarios",
  )) as object;
  return {
    ...actual,
    listScenarios: vi.fn(async (_jobId: string, params: unknown) => {
      const fixtures = await import(
        "src/api/simulate-environments/_fixtures/scenariosFixtures"
      );
      return fixtures.queryScenarioFixture(params, fixtures.SAMPLE_ROWS);
    }),
    amendScenarios: vi.fn(),
    scenarioCoverage: vi.fn(async () => ({
      axes: [],
      per_axis: [],
      rows: [],
      columns: [],
      cells: [],
    })),
  };
});
const router = vi.hoisted(() => ({ navigate: vi.fn() }));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useNavigate: () => router.navigate,
}));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
}));
vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects: async () => [
    { id: kit.PROJECT, name: "Support prod" },
  ],
}));

const { default: axios } = await import("src/utils/axios");
const kit = await import(
  "src/sections/simulate/environments/evidence/__tests__/evidenceTestKit"
);

const env = {
  ...TEST_ENV,
  testSubject: { id: "agent-1", name: "Support agent" },
};
const ENV_PATH = `/environments/${env.id}`;
const ENVS = `/simulate/api/harness-environments/${env.id}/`;
const IMPORTS = `${ENVS}evidence-imports/`;
const IMPORT = kit.IMPORT;
const AGENT = "/simulate/agent-definitions/agent-1/";
const EDIT = "/simulate/agent-definitions/agent-1/edit/";
const SUBTITLE = /Add the ones it couldn't work out from your agent/;
const ROWS = [
  { id: "s1aaaaaa-0000", message: "Where is my refund?" },
  { id: "s2bbbbbb-0000", message: "Change my address" },
  { id: "s3cccccc-0000", message: "Cancel my plan" },
];
const CASES = ROWS.map((row, i) =>
  kit.reviewCase({
    id: `4444444${i}-4444-4444-8444-444444444444`,
    source_id: row.id,
    scenario_name: `Draft ${i + 1}`,
  }),
);
const agent = (project: unknown) => ({
  result: {
    id: "agent-1",
    agent_name: "Support agent",
    agent_kind: "source",
    observe_project: project,
  },
});

// Every link inside an open drawer or dialog, and in a toast's action.
const linksShown = (extra: Element[] = []) =>
  [
    ...document.querySelectorAll(
      ".MuiDrawer-paper a[href], [role='dialog'] a[href]",
    ),
    ...extra.flatMap((root) => [...root.querySelectorAll("a[href]")]),
  ] as HTMLAnchorElement[];

// Nothing moved the page, and every link shown opens a new tab.
const stayed = (extra: Element[] = []) => {
  expect(router.navigate).not.toHaveBeenCalled();
  expect(window.location.pathname).toBe(ENV_PATH);
  const links = linksShown(extra);
  links.forEach((link) => {
    expect(link).toHaveAttribute("target", "_blank");
    expect(link.getAttribute("rel")).toContain("noopener");
  });
  return links.length;
};

const openPanel = async () => {
  fireEvent.click(await screen.findByRole("button", { name: "Add scenarios" }));
  expect(await screen.findByText(SUBTITLE)).toBeInTheDocument();
};
const card = (title: string) =>
  screen.getByRole("button", { name: new RegExp(`^${title}`) });

const start = (routes: Record<string, unknown>) => {
  const served = kit.serve(axios, {
    [`GET ${ENVS}drafts/`]: {},
    ...routes,
  });
  spies = Object.values(served);
  window.history.pushState({}, "", `${ENV_PATH}?tab=scenarios`);
  renderWithClient(<ScenariosStep env={env} envState={envStateFor()} />);
  return served;
};

// The axios spies of the test before; matchMedia's setup mock stays.
let spies: { mockRestore: () => void }[] = [];
beforeEach(() => {
  spies.forEach((spy) => spy.mockRestore());
  router.navigate.mockReset();
  snackbar.enqueue.mockReset();
});

describe("ScenariosStep — From production never leaves the drawer", () => {
  it("picks, peeks, drafts, reviews and runs Epoch in place", async () => {
    const drafted = kit.review(CASES);
    const started = kit.review(
      CASES.map((one) => ({ ...one, status: "added" as const })),
      {
        epoch: kit.epochOf({
          baseline_run_id: kit.BASELINE_RUN,
          baseline_run_test_id: kit.BASELINE_TEST,
        }),
      },
    );
    let review = drafted;
    const { post } = start({
      [`GET ${AGENT}`]: agent({ id: kit.PROJECT, name: "Support prod" }),
      "POST /tracer/trace-session/list_sessions/": kit.sessionPage(ROWS),
      [`GET ${ENVS}evidence-sources/peek/`]: kit.peek(),
      [`POST ${IMPORTS}`]: { id: IMPORT, cases: [] },
      [`POST ${IMPORTS}${IMPORT}/draft/`]: drafted,
      [`GET ${IMPORTS}${IMPORT}/review/`]: () => review,
      ...Object.fromEntries(
        CASES.map((one) => [
          `GET ${IMPORTS}${IMPORT}/cases/${one.id}/`,
          kit.caseDetail({ id: one.id, source_id: one.source_id }),
        ]),
      ),
      [`POST ${IMPORTS}${IMPORT}/run-epoch/`]: () => {
        review = started;
        return started;
      },
    });
    await openPanel();

    // The picker, and the peek's "Open in Observe ↗".
    fireEvent.click(card("From production"));
    expect(await screen.findByText("Where is my refund?")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Peek s1aaaaaa" }));
    await screen.findByTestId("observe-peek-s1aaaaaa-0000");
    expect(stayed()).toBeGreaterThan(0);

    // Draft settings, then drafting progress.
    ROWS.forEach((row) =>
      fireEvent.click(
        screen.getByRole("checkbox", {
          name: `Pick session ${row.id.slice(0, 8)}`,
        }),
      ),
    );
    // Each step's one primary action sits in the pinned footer, beside Cancel.
    const footer = screen.getByRole("button", {
      name: "Cancel",
    }).parentElement!;
    fireEvent.click(
      within(footer).getByRole("button", { name: "Continue with 3 sessions" }),
    );
    const create = await within(footer).findByRole("button", {
      name: /^Create 3 drafts/,
    });
    expect(
      within(footer).queryByRole("button", { name: /^Continue with/ }),
    ).toBeNull();
    fireEvent.click(create);
    expect(await screen.findByText("3 drafts ready")).toBeInTheDocument();
    stayed();

    // The two-pane review, and a draft's source link.
    fireEvent.click(screen.getByRole("button", { name: "Review 3 drafts" }));
    const detail = await screen.findByTestId(`draft-detail-${CASES[0].id}`);
    expect(
      within(detail).getByRole("link", { name: "Open in Observe ↗" }),
    ).toBeInTheDocument();
    expect(window.location.search).toContain(`import=${IMPORT}`);
    stayed();

    // Run Epoch: its confirm, the toast's View run and the baseline link.
    fireEvent.click(
      screen.getByRole("button", { name: "Add 3 and run Epoch" }),
    );
    await screen.findByTestId("run-epoch-confirm");
    stayed();
    fireEvent.click(screen.getByRole("button", { name: "Run Epoch" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        `${IMPORTS}${IMPORT}/run-epoch/`,
        expect.objectContaining({ case_ids: CASES.map((one) => one.id) }),
      ),
    );
    expect(await screen.findByTestId("epoch-measuring")).toBeInTheDocument();
    const [, options] = snackbar.enqueue.mock.calls.at(-1) as [
      string,
      { action: ReactElement },
    ];
    const { container: toast } = render(options.action);
    expect(stayed([toast])).toBeGreaterThanOrEqual(3);
  });

  it("links the agent's Observe project inside the drawer, then lists its sessions", async () => {
    let linked = false;
    const { put } = start({
      [`GET ${AGENT}`]: () =>
        agent(linked ? { id: kit.PROJECT, name: "Support prod" } : null),
      [`PUT ${EDIT}`]: () => {
        linked = true;
        return {};
      },
      "POST /tracer/trace-session/list_sessions/": kit.sessionPage(ROWS),
    });
    await openPanel();
    fireEvent.click(card("From production"));

    expect(
      await screen.findByText(
        "Support agent isn't linked to an Observe project yet",
      ),
    ).toBeInTheDocument();
    stayed();
    fireEvent.mouseDown(screen.getByPlaceholderText("Choose a project"));
    fireEvent.click(
      await screen.findByRole("option", { name: "Support prod" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Link project" }));

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith(EDIT, {
        production_project_id: kit.PROJECT,
      }),
    );
    expect(await screen.findByText("Where is my refund?")).toBeInTheDocument();
    stayed();
  });
});
