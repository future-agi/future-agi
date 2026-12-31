import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { runsFixture } from "src/sections/simulate/environments/workspace/rl/__tests__/fixtures/runs";
import {
  LOCAL_ENV,
  workspaceRunsFixture,
} from "src/sections/simulate/environments/workspace/rl/__tests__/fixtures/workspaceRuns";
import { workspaceRunsFromApi } from "src/api/rl-training/trainingRuns";

const read = vi.hoisted(() => ({
  current: null,
  args: [],
  readyRuns: null,
  deleteMany: null,
}));
vi.mock("src/api/rl-training/trainingRuns", async (importOriginal) => ({
  ...(await importOriginal()),
  useWorkspaceRuns: (args) => {
    read.args.push(args);
    return read.current;
  },
  useTrainingRuns: () => read.readyRuns ?? { data: undefined },
  useDeleteTrainingRuns: () => ({ mutate: read.deleteMany, isPending: false }),
}));

vi.mock(
  "src/sections/simulate/environments/workspace/rl/RlTrainingView",
  () => ({
    default: ({ env }) => (
      <div data-testid="rl-training-view-stub">{`${env.id}|${env.name}`}</div>
    ),
  }),
);

const readyAccessCalls = vi.hoisted(() => []);
vi.mock("src/api/rl-training/rlAccess", async (importOriginal) => ({
  ...(await importOriginal()),
  useReadyRlAccess: (id, options) => {
    readyAccessCalls.push({ id, options });
    return { data: undefined, isPending: true };
  },
}));

const access = vi.hoisted(() => ({ canEdit: true }));
vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: () => access,
}));

const { default: RlTrainingPage } = await import("../RlTrainingPage");
const { default: RlReadySetupDrawer } = await import("../RlReadySetupDrawer");

const pollMs = (results, environments) =>
  read.args.at(-1).refetchInterval({
    state: { data: { count: results.length, results, environments } },
  });

const ok = (rows, count = rows.length, environments, counts) => ({
  data: workspaceRunsFromApi({
    count,
    page: 1,
    page_size: 10,
    results: rows,
    environments,
    ...(environments && {
      status_counts: STATUS_COUNTS,
      named_count: count,
      ...counts,
    }),
  }),
  isError: false,
});
const STATUS_COUNTS = { running: 2, finished: 38, cancelled: 0 };
const ENVIRONMENTS = [
  {
    environment_id: LOCAL_ENV.environment_id,
    suite_release_id: null,
    name: LOCAL_ENV.environment_name,
    run_count: 40,
  },
];
const Where = () => {
  const { pathname, search } = useLocation();
  return <output>{`${pathname}${search}`}</output>;
};
const renderPage = (initialEntry = "/dashboard/simulate/rl-training") =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <MemoryRouter initialEntries={[initialEntry]}>
          <RlTrainingPage />
          <Where />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );

// The handler's local group (its runs/ rows on its lock), then the fixture's other rows.
const LOCK = {
  id: "lock-3",
  label: "2026.12.3",
  locked_at: "2026-12-13T09:00:00Z",
  unlocked_at: null,
};
const ROWS = [
  ...runsFixture.full.results.slice(0, 5).map((run) => ({
    ...LOCAL_ENV,
    active_lock: LOCK,
    run: { ...run, lock: LOCK },
  })),
  ...workspaceRunsFixture.full.map(([, row]) => row),
];

beforeEach(() => {
  read.current = ok(ROWS);
  read.readyRuns = null;
  read.deleteMany = vi.fn();
  readyAccessCalls.length = 0;
  access.canEdit = true;
});

describe("RlTrainingPage", () => {
  it.each([
    ["a run is live", [{ run: null }, { run: { state: "running" } }], 30000],
    [
      "an environment is locked",
      [{ active_lock: LOCK, run: null }, { run: { state: "finished" } }],
      60000,
    ],
    [
      "a ready-made environment is listed",
      [{ suite_release_id: "s-1", run: { state: "finished" } }],
      60000,
    ],
    [
      "no run is live or can start",
      [
        { run: null },
        { run: { state: "finished" } },
        { run: { state: "cancelled" } },
      ],
      false,
    ],
    ["the workspace has no rows", [], false],
    ["no run matches the filters", [], 60000, ENVIRONMENTS],
  ])("sets how often it re-reads when %s", (_, rows, ms, environments) => {
    renderPage();
    expect(pollMs(rows, environments)).toBe(ms);
  });

  it("groups runs by environment and folds a group", async () => {
    renderPage();
    const name = screen.getByRole("link", {
      name: "Airline Rebooking Assistant",
    });
    expect(name).toHaveAttribute(
      "href",
      "/dashboard/simulate/environments/823adfb3-9dad-4b38-ace9-12c8ce25825b?tab=rl-training",
    );
    expect(screen.getByText("rebook-ppo-1")).toBeInTheDocument();
    expect(screen.getAllByText(/^2026\.12\.3 · locked /)).toHaveLength(5);
    // Untagged attempts read as in Training runs, not as what they train.
    expect(
      screen.getByRole("row", { name: "Open Untagged attempts" }),
    ).toHaveTextContent("add run and round to see a curve");

    await userEvent.click(
      screen.getByRole("button", {
        name: "Collapse Airline Rebooking Assistant",
      }),
    );
    await waitFor(() =>
      expect(screen.queryByText("rebook-ppo-1")).not.toBeInTheDocument(),
    );
    expect(screen.getByText("Refund Desk")).toBeInTheDocument();
  });

  it("shows an environment with no runs with its active lock, or Not locked", () => {
    renderPage();
    const [refunds, loyalty] = screen
      .getAllByText(/^No runs yet/)
      .map((cell) => cell.closest("tr"));
    expect(refunds).toHaveTextContent(
      /^No runs yet · 2026\.11\.3 · locked \w+ \d+$/,
    );
    expect(loyalty).toHaveTextContent("No runs yet · Not locked");
  });

  it("opens a run in its environment's Training runs", async () => {
    renderPage();
    await userEvent.click(
      screen.getByRole("row", { name: "Open rebook-ppo-3" }),
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "?tab=rl-training&rlRun=tr_2a4c6e80-1b3d-4f5a-8c7e-000000000003",
    );
  });

  it("shows a skeleton while loading, and one Try again on error", async () => {
    read.current = { data: undefined, isError: false };
    const loading = renderPage();
    expect(screen.getByTestId("rl-training-skeleton")).toBeInTheDocument();
    loading.unmount();

    const refetch = vi.fn();
    read.current = { data: undefined, isError: true, refetch };
    renderPage();
    const tryAgain = screen.getAllByRole("button", { name: "Try again" });
    expect(tryAgain).toHaveLength(1);
    await userEvent.click(tryAgain[0]);
    expect(refetch).toHaveBeenCalled();
  });

  it("says what's missing when there are no environments", () => {
    read.current = ok([]);
    renderPage();
    expect(screen.getByText("No chat environments yet")).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Build environment" }),
    ).toHaveAttribute("href", "/dashboard/simulate/environments?tab=build");
  });

  it("opens an environment's setup guide without folding its group", async () => {
    renderPage();
    await userEvent.click(
      screen.getByRole("button", {
        name: "Set up training on Airline Rebooking Assistant",
      }),
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      `/dashboard/simulate/environments/${LOCAL_ENV.environment_id}?tab=overview&rlSetup=1`,
    );
  });

  const run = (ref, day, overrides = {}) => ({
    ...LOCAL_ENV,
    active_lock: LOCK,
    ...overrides.row,
    run: {
      ...runsFixture.full.results[1],
      run_ref: ref,
      name: ref,
      trains: "agent",
      started_at: `2026-12-${day}T09:00:00Z`,
      lock: LOCK,
      ...overrides.run,
    },
  });
  const tick = (name) =>
    screen.getByRole("checkbox", { name: new RegExp(name) });

  it("compares ticked runs of one environment, kind and lock, oldest first", async () => {
    read.current = ok([
      run("newest", 20),
      run("oldest", 10),
      run("a-model", 11, { run: { trains: "model" } }),
      run("old-lock", 19, { run: { lock: { ...LOCK, id: "lock-1" } } }),
      run("bucket", 12, { run: { kind: "untagged" } }),
      run("elsewhere", 13, { row: { environment_id: "env-2" } }),
    ]);
    renderPage();
    expect(tick("bucket")).toBeDisabled();
    expect(
      screen.getByLabelText(/^These attempts have no run name/),
    ).toBeInTheDocument();

    const whyNot = (reason) =>
      expect(screen.getByLabelText(`Compare: ${reason}`)).toBeInTheDocument();
    await userEvent.click(tick("newest"));
    whyNot("Select 2 to 5 runs to compare");
    for (const [other, reason] of [
      ["a-model", "Compare models with models, agents with agents"],
      ["elsewhere", "Pick runs of one environment"],
      ["old-lock", "Pick runs trained on the same lock"],
    ]) {
      await userEvent.click(tick(other));
      whyNot(reason);
      await userEvent.click(tick(other));
    }

    await userEvent.click(tick("oldest"));
    await userEvent.click(screen.getByRole("button", { name: "Compare" }));
    expect(screen.getByRole("status")).toHaveTextContent(
      `/dashboard/simulate/environments/${LOCAL_ENV.environment_id}?tab=rl-training&rlCompare=oldest%2Cnewest`,
    );
    expect(screen.getByRole("status")).not.toHaveTextContent("rlLock");
  });

  it("compares runs of an earlier lock, on that lock, once the API filters", async () => {
    const earlier = { run: { lock: { ...LOCK, id: "lock-1" } } };
    read.current = ok(
      [run("now", 20), run("b", 12, earlier), run("a", 11, earlier)],
      3,
      ENVIRONMENTS,
    );
    renderPage();
    await userEvent.click(tick("Select b"));
    await userEvent.click(tick("Select a$"));
    await userEvent.click(screen.getByRole("button", { name: "Compare" }));
    expect(screen.getByRole("status")).toHaveTextContent(
      "rlCompare=a%2Cb&rlLock=lock-1",
    );
  });

  it("sorts by a column from page 1, in the URL, and flips it on a second press", async () => {
    read.current = ok(ROWS, 12, ENVIRONMENTS);
    renderPage("/dashboard/simulate/rl-training?page=2");
    expect(read.args.at(-1).sort).toBeUndefined();
    const press = (name) =>
      userEvent.click(screen.getByRole("button", { name }));
    await press("Attempts");
    expect(read.args.at(-1)).toMatchObject({ page: 1, sort: "-attempts" });
    expect(screen.getByRole("status")).toHaveTextContent("?sort=-attempts");
    expect(
      screen.getByRole("columnheader", { name: "Attempts" }),
    ).toHaveAttribute("aria-sort", "descending");
    await press("Attempts");
    expect(read.args.at(-1).sort).toBe("attempts");
    await press("Run");
    expect(read.args.at(-1).sort).toBe("name");
    await press("Started");
    expect(read.args.at(-1).sort).toBeUndefined();
  });

  it("counts an environment's runs and each filter's", async () => {
    read.current = ok(
      [{ ...run("a", 11), environment_run_count: 5 }],
      5,
      ENVIRONMENTS,
    );
    renderPage("/dashboard/simulate/rl-training?trains=agent");
    expect(
      screen.getByTestId(`rl-group-${LOCAL_ENV.environment_id}`),
    ).toHaveTextContent("· 5 runs");
    expect(
      screen.getByRole("button", { name: "Clear · 5 of 40" }),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("combobox", { name: "Status" }));
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["All statuses40", "Running2", "Done38"]);
  });

  it("deletes the ticked runs it can, then every run the filters match", async () => {
    const done = { run: { state: "finished" } };
    read.current = ok(
      [
        run("a", 11, done),
        run("b", 12, done),
        run("live", 13, { run: { state: "running" } }),
        run("tested", 14, {
          run: { state: "finished", held_out: { state: "running" } },
        }),
      ],
      20,
      ENVIRONMENTS,
      { deletable_count: 18 },
    );
    renderPage("/dashboard/simulate/rl-training?trains=agent");
    const press = (name) =>
      userEvent.click(screen.getByRole("button", { name }));
    const confirm = async (title) => {
      const dialog = screen.getByRole("dialog", { name: title });
      await userEvent.dblClick(
        within(dialog).getByRole("button", { name: "Delete" }),
      );
      return dialog;
    };

    await userEvent.click(tick("on this page"));
    await press("Delete 2");
    expect(await confirm("Delete 2 runs?")).toHaveTextContent(
      "The other 2 selected runs can't be deleted, so they stay.",
    );
    expect(read.deleteMany).toHaveBeenCalledTimes(1);
    expect(read.deleteMany.mock.lastCall[0]).toEqual({ runIds: ["a", "b"] });
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await press("Select all 18");
    expect(tick("Select live")).toBeDisabled();
    expect(tick("Select tested")).toBeDisabled();
    await userEvent.click(tick("Select b"));
    expect(screen.getByText("17 runs selected")).toBeInTheDocument();
    await press("Delete");
    await confirm("Delete 17 runs?");
    expect(read.deleteMany.mock.lastCall[0]).toMatchObject({
      exceptRunIds: ["b"],
      expectedCount: 17,
      filters: { trains: "agent" },
    });
    expect(read.deleteMany).toHaveBeenCalledTimes(2);
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    read.deleteMany.mockImplementation((_, { onError, onSettled }) => {
      onError({ error: "runs_changed", statusCode: 409 });
      onSettled();
    });
    await press("Delete");
    await confirm("Delete 17 runs?");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.queryByText("17 runs selected")).toBeNull();
    expect(screen.getByPlaceholderText(/^Search/)).toHaveFocus();

    await userEvent.click(tick("on this page"));
    await press("Select all 18");
    await press(/^Clear · /);
    await waitFor(() =>
      expect(screen.queryByText("18 runs selected")).toBeNull(),
    );
  });

  it("says how many of the runs to delete aren't on the page", async () => {
    const [a, b, c] = ["a", "b", "c"].map((ref, at) =>
      run(ref, 11 + at, { run: { state: "finished" } }),
    );
    const counts = { deletable_count: 3 };
    read.current = ok([a, b], 30, ENVIRONMENTS, counts);
    renderPage();
    await userEvent.click(tick("on this page"));
    read.current = ok([c], 30, ENVIRONMENTS, counts);
    await userEvent.click(screen.getByRole("button", { name: /next page/i }));
    await userEvent.click(tick("Select c"));
    await userEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(
      screen.getByRole("dialog", { name: "Delete 3 runs?" }),
    ).toHaveTextContent("2 of them aren't on this page.");
  });

  it("leaves select-all once every run is unticked, page by page", async () => {
    const counts = { deletable_count: 2 };
    const rows = [
      run("a", 11, { run: { state: "finished" } }),
      run("live", 13, { run: { state: "running" } }),
    ];
    read.current = ok(rows, 30, ENVIRONMENTS, counts);
    renderPage();
    await userEvent.click(tick("on this page"));
    await userEvent.click(screen.getByRole("button", { name: "Select all 2" }));
    await userEvent.click(tick("on this page"));
    expect(screen.getByText("1 run selected")).toBeInTheDocument();
    expect(tick("Select live")).toBeDisabled();

    read.current = ok(
      [...rows, run("b", 14, { run: { state: "finished" } })],
      30,
      ENVIRONMENTS,
      counts,
    );
    await userEvent.click(screen.getByRole("button", { name: /next page/i }));
    await userEvent.click(tick("Select b"));
    expect(tick("Select live")).toBeEnabled();
  });

  it("filters from page 1, in the URL, and offers to clear when nothing matches", async () => {
    read.current = ok(ROWS, 12, ENVIRONMENTS);
    const { unmount } = renderPage(
      "/dashboard/simulate/rl-training?page=2&trains=nonsense",
    );
    await userEvent.click(screen.getByRole("combobox", { name: "Status" }));
    await userEvent.click(screen.getByRole("option", { name: /^Done/ }));
    expect(read.args.at(-1)).toMatchObject({
      page: 1,
      filters: { status: "finished", trains: "" },
    });
    expect(screen.getByRole("status")).toHaveTextContent("?status=finished");
    unmount();

    read.current = { ...ok([], 0, ENVIRONMENTS), isPlaceholderData: true };
    renderPage("/dashboard/simulate/rl-training?status=cancelled");
    expect(screen.getByText("No runs match these filters")).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: "Clear filters" }),
    );
    expect(read.args.at(-1).filters.status).toBe("");
    expect(screen.queryByText("No runs match these filters")).toBeNull();
    expect(screen.getByTestId("rl-training-skeleton")).toBeInTheDocument();
    expect(
      screen.getByPlaceholderText("Search by run or environment"),
    ).toBeInTheDocument();
  });

  it("shows no filters, Compare with or Delete until the API sends its environments", async () => {
    read.current = ok([run("a", 11)]);
    renderPage();
    expect(
      screen.queryByRole("combobox", { name: "Status" }),
    ).not.toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: "Actions for a" }),
    );
    expect(screen.getAllByRole("menuitem")).toHaveLength(1);
  });

  it.each([
    ["a finished run", {}, true, null],
    ["a running run", { state: "running" }, true, /still sending this run/],
    ["a hosted run", { kind: "hosted" }, true, /hosted with us/],
    ["a viewer", {}, false, /permission to delete runs/],
  ])(
    "lets Delete through, or says why, for %s",
    async (_, over, canEdit, why) => {
      access.canEdit = canEdit;
      read.current = ok(
        [run("a", 11, { run: { state: "finished", ...over } })],
        1,
        ENVIRONMENTS,
      );
      renderPage();
      await userEvent.click(
        screen.getByRole("button", { name: "Actions for a" }),
      );
      const item = screen.getByRole("menuitem", { name: "Delete" });
      if (why) {
        expect(item).toHaveAttribute("aria-disabled", "true");
        await userEvent.hover(item.parentElement);
        expect(await screen.findByText(why)).toBeInTheDocument();
      } else {
        await userEvent.click(item);
        expect(
          screen.getByRole("dialog", { name: "Delete a?" }),
        ).toBeInTheDocument();
      }
    },
  );

  it("pages 25 rows at a time, in the URL, and a new page or size starts at the top", async () => {
    read.current = ok(ROWS, 30);
    renderPage();
    expect(read.args.at(-1)).toMatchObject({ page: 1, pageSize: 25 });
    const frame = screen.getByTestId("rl-training-rows");
    frame.scrollTop = 200;
    const pager = screen.getByRole("button", { name: /next page/i });
    await userEvent.click(pager);
    expect(screen.getByRole("status")).toHaveTextContent("?page=2");
    expect(frame.scrollTop).toBe(0);
    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "Rows per page" }),
      "50",
    );
    expect(read.args.at(-1)).toMatchObject({ page: 1, pageSize: 50 });
    expect(screen.getByRole("status")).toHaveTextContent("?pageSize=50");
  });

  it("reserves right clearance on pagination so the floating chat button does not cover Next page", () => {
    read.current = ok(ROWS, 30);
    renderPage();
    const pagination = screen.getByRole("button", {
      name: /next page/i,
    }).parentElement;
    expect(
      parseInt(window.getComputedStyle(pagination).paddingRight, 10),
    ).toBeGreaterThanOrEqual(56);
  });

  it("renders ready runs, routes clicks to ?ready=, and reads title on cold load", async () => {
    const sid = "11111111-2222-3333-4444-5555555555aa";
    read.current = ok([
      {
        environment_id: null,
        suite_release_id: sid,
        environment_name: "Retail",
        active_lock: null,
        run: {
          ...runsFixture.full.results[0],
          run_ref: "tr_ready-1",
          name: "retail-ppo-1",
          lock: null,
        },
      },
    ]);
    const first = renderPage();
    expect(screen.getByRole("link", { name: "Retail" })).toHaveAttribute(
      "href",
      `/dashboard/simulate/rl-training?ready=${sid}`,
    );
    expect(screen.getByText("Ready")).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: "Set up training on Retail" }),
    );
    const guide = screen.getByRole("dialog", { name: "RL training" });
    await userEvent.click(within(guide).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await userEvent.click(
      screen.getByRole("row", { name: "Open retail-ppo-1" }),
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      `/dashboard/simulate/rl-training?ready=${sid}&rlRun=tr_ready-1`,
    );
    expect(screen.getByTestId("rl-training-view-stub")).toHaveTextContent(
      `ready:${sid}|Retail`,
    );
    first.unmount();

    read.readyRuns = { data: { environmentName: "Retail", results: [] } };
    renderPage(`/dashboard/simulate/rl-training?ready=${sid}`);
    expect(screen.getByTestId("rl-training-view-stub")).toHaveTextContent(
      `ready:${sid}|Retail`,
    );
    expect(read.args.at(-1)).toMatchObject({ enabled: false });
  });

  it("ignores malformed non-UUID ?ready=1 params instead of hitting the ready 404 route", () => {
    renderPage("/dashboard/simulate/rl-training?ready=1");
    expect(screen.queryByTestId("rl-training-ready-page")).toBeNull();
    expect(screen.getByTestId("rl-training-page")).toBeInTheDocument();
    expect(read.args.at(-1)).toMatchObject({ enabled: true });
  });

  it("locks Set up training and Build environment with ViewerLock for Viewers and guards RlReadySetupDrawer", async () => {
    access.canEdit = false;
    const sid = "11111111-2222-3333-4444-5555555555aa";
    read.current = ok([
      ...ROWS,
      {
        environment_id: null,
        suite_release_id: sid,
        environment_name: "Retail",
        active_lock: null,
        run: {
          ...runsFixture.full.results[0],
          run_ref: "tr_ready-1",
          name: "retail-ppo-1",
          lock: null,
        },
      },
    ]);
    const { unmount } = renderPage();

    const envSetupBtn = screen.getByRole("button", {
      name: "Set up training on Airline Rebooking Assistant",
    });
    const readySetupBtn = screen.getByRole("button", {
      name: "Set up training on Retail",
    });
    expect(envSetupBtn).toBeDisabled();
    expect(readySetupBtn).toBeDisabled();

    await userEvent.hover(envSetupBtn.parentElement);
    expect(
      await screen.findByText(
        "You don't have permission to set up RL training.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "RL training" })).toBeNull();
    unmount();

    // Empty state Build environment is also locked for Viewers.
    read.current = ok([]);
    const empty = renderPage();
    expect(
      screen.getByRole("button", { name: "Build environment" }),
    ).toBeDisabled();
    empty.unmount();

    // Direct RlReadySetupDrawer mount stays closed and skips the API read for Viewers.
    readyAccessCalls.length = 0;
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ThemeProvider theme={createTheme({ palette: palette("light") })}>
          <MemoryRouter>
            <RlReadySetupDrawer
              open
              group={{ suiteReleaseId: sid, environmentName: "Retail" }}
              onClose={vi.fn()}
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    expect(screen.queryByRole("dialog", { name: "RL training" })).toBeNull();
    expect(readyAccessCalls.at(-1)).toMatchObject({
      id: sid,
      options: { enabled: false },
    });
  });
});
