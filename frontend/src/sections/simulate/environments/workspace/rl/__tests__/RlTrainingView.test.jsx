import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation, useNavigationType } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { runsFixture } from "src/sections/simulate/environments/workspace/rl/__tests__/fixtures/runs";
import { runsFromApi } from "src/api/rl-training/trainingRuns";

const reads = vi.hoisted(() => ({
  runs: null,
  body: null,
  access: null,
  locks: null,
  accessOptions: null,
  runsOptions: null,
}));
vi.mock("src/api/rl-training/rlAccess", () => ({
  useRlAccess: (_, options) => {
    if (options?.refetchInterval) reads.accessOptions = options;
    return reads.access;
  },
}));
vi.mock("src/api/rl-training/trainingRuns", async (importOriginal) => ({
  ...(await importOriginal()),
  useTrainingRuns: (_, options) => {
    reads.runsOptions = options;
    return reads.runs ?? runsPage(reads.body, options.page, options.pageSize);
  },
}));
vi.mock("src/api/rl-training/support", () => ({
  useEarlierLocks: () => reads.locks,
}));
vi.mock("../RlRunView", () => ({
  default: ({ runId, onBack }) => (
    <button type="button" onClick={onBack}>{`Run view ${runId}`}</button>
  ),
}));

vi.mock("../RlCompareView", () => ({
  default: ({ runIds, onBack }) => (
    <button
      type="button"
      onClick={onBack}
    >{`Compare view ${runIds.length}`}</button>
  ),
}));

const { default: RlTrainingView } = await import("../RlTrainingView");
const { runsPollMs } = await import("../rlPolling");

const ok = (data) => ({
  data,
  isLoading: false,
  isPending: false,
  isError: false,
});
const runsPage = (body, page = 1, size = 10) =>
  ok(
    runsFromApi({
      ...body,
      count: body.results.length,
      named_count: body.results.filter((run) => run.kind !== "untagged").length,
      results: body.results.slice((page - 1) * size, page * size),
    }),
  );

const Search = () => (
  <output data-nav={useNavigationType()}>{useLocation().search}</output>
);
const theme = createTheme({ palette: palette("light") });
const view = ({ search = "", ...props } = {}) => (
  <ThemeProvider theme={theme}>
    <MemoryRouter initialEntries={[`/env?tab=rl-training${search}`]}>
      <RlTrainingView env={{ id: "env-1" }} {...props} />
      <Search />
    </MemoryRouter>
  </ThemeProvider>
);
const renderView = (props = {}) => render(view(props));

const NOW = new Date(2026, 11, 20, 12, 0, 0);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
  reads.access = ok({
    locked: true,
    trainerKey: { maskedApiKey: "a1b2****c3d4" },
    sessions: [],
  });
  reads.runs = null;
  reads.body = runsFixture.full;
  // locks/'s earlier (unlocked) locks.
  reads.locks = ok([
    {
      id: "l2",
      label: "2026.11.2",
      lockedAt: "2026-11-20T10:00:00Z",
      unlockedAt: "2026-12-01T10:00:00Z",
    },
    {
      id: "l1",
      label: "2026.11.1",
      lockedAt: "2026-11-01T10:00:00Z",
      unlockedAt: "2026-11-09T10:00:00Z",
    },
  ]);
});

afterEach(() => vi.useRealTimers());

describe("RlTrainingView", () => {
  it("renders every held-out state and status the runs send, with no button to start one", () => {
    renderView();
    ["Testing", "75%", "Not enough test tasks graded", "Not scored"].forEach(
      (text) => expect(screen.getAllByText(text).length).toBeGreaterThan(0),
    );
    expect(
      screen.getByText("rebook-ppo-7").closest("tr"),
    ).not.toHaveTextContent("Not scored");
    expect(screen.queryByText("+25 pts")).toBeNull();
    expect(screen.queryByText("42s")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Run held-out test" }),
    ).toBeNull();
    // Hosted run 2 has no prices on this stack.
    expect(
      within(screen.getByText("run 2a4c").closest("tr")).getByText(
        "Not priced",
      ),
    ).toBeInTheDocument();
    // Run 1 is still going, and some of its attempts have no price yet.
    const live = screen.getByText("rebook-ppo-1").closest("tr");
    expect(live).toHaveTextContent("partial");
    expect(live).toHaveTextContent("Running");
  });

  it("shows a run's small charge, never as 0, and what the figure counts", async () => {
    const [untagged, first] = runsFixture.full.results;
    reads.body = {
      ...runsFixture.full,
      // The server's decimal text of 3,456 tokens at $2 a million.
      results: [untagged, { ...first, credits: "0.0069120000" }],
    };
    renderView();
    expect(
      screen.getByText("rebook-ppo-1").closest("tr").cells[8],
    ).toHaveTextContent("partial0.0069");
    await userEvent.hover(screen.getByText("Credits"));
    expect(
      await screen.findByText(/Sandbox time isn't included/),
    ).toBeInTheDocument();
  });

  it("names the reward versions a run was scored with, when it has any", () => {
    renderView();
    const line = (name) => screen.getByText(name).nextElementSibling;
    expect(line("run 2a4c")).toHaveTextContent(/^Your model · reward v1, v2$/);
    expect(line("rebook-ppo-3")).toHaveTextContent(/^Your agent$/);
  });

  it("lists runs as the read orders them, ten a page", async () => {
    renderView();
    const rows = screen.getAllByRole("row").slice(1);
    expect(rows).toHaveLength(10);
    expect(rows[0]).toHaveTextContent("Untagged attempts");
    expect(screen.getByText("1–10 of 13")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(
      screen
        .getAllByRole("row")
        .slice(1)
        .map((row) => row.cells[1].textContent),
    ).toEqual([
      expect.stringMatching(/^rebook-ppo-10/),
      expect.stringMatching(/^rebook-ppo-11/),
      expect.stringMatching(/^rebook-ppo-12/),
    ]);
    // A new size reads from page 1, the untagged attempts still first.
    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "Rows per page" }),
      "25",
    );
    expect(screen.getByText("1–13 of 13")).toBeInTheDocument();
    expect(screen.getAllByRole("row")[1]).toHaveTextContent(
      "Untagged attempts",
    );
  });

  it("starts another lock's list on page 1 with nothing picked", async () => {
    reads.access.data.lock = { id: "lock-1", label: "2026.12.1" };
    const { rerender } = renderView({ actionsSlot: document.body });
    await userEvent.click(screen.getByRole("button", { name: "Next page" }));
    await userEvent.click(
      screen.getByRole("checkbox", { name: "Select rebook-ppo-10" }),
    );
    expect(screen.getByText("11–13 of 13")).toBeInTheDocument();
    reads.access = ok({
      ...reads.access.data,
      lock: { id: "lock-2", label: "2026.12.2" },
    });
    rerender(view({ actionsSlot: document.body }));
    expect(screen.getByText("1–10 of 13")).toBeInTheDocument();
    expect(screen.getByText("Select 2 to 5 runs to compare")).toBeVisible();
  });

  it.each([
    ["listening with no runs", [], { listening: true }, 3000],
    ["a run is training", [{ state: "running" }], {}, 30000],
    [
      "a held-out test is running",
      [{ held_out: { state: "running" } }],
      {},
      30000,
    ],
    [
      "nothing is live but a run can start",
      [{ state: "finished" }],
      { runsCanStart: true },
      60000,
    ],
    [
      "nothing is live and none can start",
      [{ state: "finished" }, { state: "cancelled" }],
      {},
      false,
    ],
    ["the unlocked list is empty", [], {}, false],
  ])("polls runs/ while %s", (_, results, flags, ms) => {
    expect(runsPollMs({ count: results.length, results }, flags)).toBe(ms);
  });

  it.each([
    ["the locked list", "", { locked: true }, true, 60000],
    ["the unlocked list", "", { locked: false }, true, false],
    ["an open run", "&rlRun=run-1", { locked: true }, false, false],
  ])("reads for %s", (_, search, access, listRead, accessMs) => {
    renderView({ search });
    expect(reads.runsOptions.enabled).toBe(listRead);
    expect(
      reads.accessOptions.refetchInterval({ state: { data: access } }),
    ).toBe(accessMs);
  });

  it("holds the compare line hidden with one named run, so nothing moves", () => {
    reads.body = runsFixture.one;
    renderView({ actionsSlot: document.body });
    expect(screen.getByText("Select 2 to 5 runs to compare")).not.toBeVisible();
  });

  it("keeps a loaded table when a background poll fails", () => {
    reads.runs = { ...runsPage(runsFixture.full), isError: true };
    renderView();
    expect(screen.getByText("rebook-ppo-4")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });

  it("locks the other kind once a run is picked", async () => {
    renderView();
    const box = (name) =>
      screen.getByRole("checkbox", { name: `Select ${name}` });
    expect(box("rebook-ppo-3").closest("tr")).toHaveTextContent("Your agent");
    expect(box("rebook-ppo-4").closest("tr")).toHaveTextContent("Your model");
    await userEvent.click(box("rebook-ppo-3"));
    expect(box("rebook-ppo-4")).toBeDisabled();
    expect(box("rebook-ppo-6")).toBeEnabled();
    await userEvent.hover(box("rebook-ppo-4").closest("td").firstElementChild);
    expect(
      await screen.findByText("Compare models with models, agents with agents"),
    ).toBeInTheDocument();
  });

  it("stops at five picked runs, as compare/ takes no more", async () => {
    renderView();
    const box = (name) =>
      screen.getByRole("checkbox", { name: `Select ${name}` });
    for (const index of [1, 4, 5, 7, 8]) {
      // eslint-disable-next-line no-await-in-loop
      await userEvent.click(box(`rebook-ppo-${index}`));
    }
    expect(box("run 2a4c")).toBeDisabled();
    await userEvent.hover(box("run 2a4c").closest("td").firstElementChild);
    expect(await screen.findByText("Compare up to 5 runs")).toBeInTheDocument();
  });

  it("offers the setup drawer when there are no runs", async () => {
    reads.body = runsFixture.empty;
    reads.access = ok({ locked: true, trainerKey: null, sessions: [] });
    renderView();
    await userEvent.click(
      screen.getByRole("button", { name: "Set up RL training" }),
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "?tab=rl-training&rlSetup=1",
    );
  });

  it("listens for the first run once locked with a key", () => {
    reads.body = runsFixture.empty;
    renderView();
    expect(screen.getByText(/^Listening for your trainer/)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Set up RL training" }),
    ).toBeNull();
  });

  it("says when the environment has edits since the active lock, only when stale", () => {
    const line =
      "Edited since 2026.12.1 was locked · training stays on 2026.12.1";
    reads.access.data.lock = { label: "2026.12.1", stale: false };
    const { unmount } = renderView();
    expect(screen.queryByText(line)).toBeNull();
    unmount();
    reads.access.data.lock = { label: "2026.12.1", stale: true };
    renderView();
    expect(screen.getByText(line)).toBeInTheDocument();
  });

  it("shows a table-shaped skeleton while loading, and one Try again on error", async () => {
    reads.runs = { data: undefined, isLoading: true, isError: false };
    const { unmount } = renderView();
    expect(screen.getByTestId("rl-runs-skeleton")).toHaveTextContent(
      "Held-out score",
    );
    unmount();
    // With the earlier locks failing too, one Try again refetches both.
    const refetch = vi.fn();
    reads.runs = { data: undefined, isLoading: false, isError: true, refetch };
    reads.locks = {
      data: undefined,
      isPending: false,
      isError: true,
      refetch,
    };
    renderView();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalledTimes(2);
  });

  it("says why the runs didn't load when the server gives a reason", () => {
    const failedRead = (error) => ({
      data: undefined,
      isLoading: false,
      isError: true,
      error,
      refetch: vi.fn(),
    });
    reads.runs = failedRead({
      statusCode: 409,
      error: "not_locked",
      message: "This environment has no active lock.",
    });
    const { unmount } = renderView();
    expect(screen.getByText("Couldn't load training runs")).toBeInTheDocument();
    expect(
      screen.getByText("This environment has no active lock."),
    ).toBeInTheDocument();
    unmount();
    // The runs wait on rl-access, so its own reason stands in for theirs.
    reads.runs = { data: undefined, isLoading: true, isError: false };
    reads.access = failedRead({
      statusCode: 404,
      detail: "Environment not found",
    });
    const access = renderView();
    expect(screen.getByText("Environment not found")).toBeInTheDocument();
    access.unmount();
    reads.access = ok({ locked: true, trainerKey: null, sessions: [] });
    reads.runs = failedRead({ statusCode: 500, message: "KeyError: 'lock'" });
    renderView();
    expect(screen.getByText("Couldn't load training runs")).toBeInTheDocument();
    expect(screen.queryByText(/KeyError/)).toBeNull();
  });

  it("shows the long values without breaking", () => {
    reads.body = runsFixture.long;
    renderView();
    const row = screen.getByText(/final-c$/).closest("tr");
    expect(row).toHaveTextContent("12,480");
    expect(within(row).getByText("0%")).toBeInTheDocument();
  });

  it("opens a run in place by its ref, and Back returns to the same page", async () => {
    renderView();
    await userEvent.click(screen.getByRole("button", { name: "Next page" }));
    await userEvent.click(screen.getByText("rebook-ppo-12"));
    expect(screen.getByRole("status")).toHaveTextContent(
      `rlRun=${runsFixture.full.results[12].run_ref}`,
    );
    expect(screen.queryByText("rebook-ppo-11")).toBeNull();
    expect(screen.queryByText("Something not working?")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: /^Run view/ }));
    expect(screen.getByRole("status")).not.toHaveTextContent("rlRun");
    expect(screen.getByText("rebook-ppo-11")).toBeInTheDocument();
  });

  it("opens the picked runs' comparison in place, oldest first, pushed, and Back returns to the list", async () => {
    renderView({ actionsSlot: document.body });
    await userEvent.click(
      screen.getByRole("checkbox", { name: "Select rebook-ppo-4" }),
    );
    await userEvent.click(
      screen.getByRole("checkbox", { name: "Select rebook-ppo-5" }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Compare" }));
    const status = screen.getByRole("status");
    // Run 5 started first, so it is the baseline.
    expect(status).toHaveTextContent(
      `rlCompare=${runsFixture.full.results[5].run_ref}%2C${runsFixture.full.results[4].run_ref}`,
    );
    expect(status).toHaveAttribute("data-nav", "PUSH");
    expect(screen.queryByText("rebook-ppo-3")).toBeNull();
    expect(screen.queryByRole("button", { name: "Compare" })).toBeNull();
    await userEvent.click(
      screen.getByRole("button", { name: "Compare view 2" }),
    );
    expect(status).not.toHaveTextContent("rlCompare");
    expect(status).toHaveAttribute("data-nav", "REPLACE");
    expect(screen.getByText("rebook-ppo-3")).toBeInTheDocument();
  });

  it("opens earlier locks from the foot of the list", async () => {
    renderView();
    expect(
      screen.getByText(
        "Earlier locks · 2026.11.2 Nov 20 – Dec 1 · 2026.11.1 Nov 1 – Nov 9",
      ),
    ).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: "See earlier locks" }),
    );
    expect(
      within(screen.getByRole("dialog", { name: "Earlier locks" })).getByText(
        "2026.11.2 · Nov 20 – Dec 1",
      ),
    ).toBeInTheDocument();
  });
});
