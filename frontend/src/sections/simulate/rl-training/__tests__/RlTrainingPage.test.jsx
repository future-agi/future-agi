import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { runsFixture } from "src/sections/simulate/environments/workspace/rl/__tests__/fixtures/runs";
import {
  LOCAL_ENV,
  workspaceRunsFixture,
} from "src/sections/simulate/environments/workspace/rl/__tests__/fixtures/workspaceRuns";
import { workspaceRunsFromApi } from "src/api/rl-training/trainingRuns";

const read = vi.hoisted(() => ({ current: null, args: [], readyRuns: null }));
vi.mock("src/api/rl-training/trainingRuns", async (importOriginal) => ({
  ...(await importOriginal()),
  useWorkspaceRuns: (args) => {
    read.args.push(args);
    return read.current;
  },
  useTrainingRuns: () => read.readyRuns ?? { data: undefined },
}));

vi.mock(
  "src/sections/simulate/environments/workspace/rl/RlTrainingView",
  () => ({
    default: ({ env }) => (
      <div data-testid="rl-training-view-stub">{`${env.id}|${env.name}`}</div>
    ),
  }),
);

const { default: RlTrainingPage } = await import("../RlTrainingPage");

const pollMs = (results) =>
  read.args.at(-1).refetchInterval({
    state: { data: { count: results.length, results } },
  });

const ok = (rows, count = rows.length) => ({
  data: workspaceRunsFromApi({ count, page: 1, page_size: 10, results: rows }),
  isError: false,
});
const Where = () => {
  const { pathname, search } = useLocation();
  return <output>{`${pathname}${search}`}</output>;
};
const renderPage = (initialEntry = "/dashboard/simulate/rl-training") =>
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <RlTrainingPage />
        <Where />
      </MemoryRouter>
    </ThemeProvider>,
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
  ])("sets how often it re-reads when %s", (_, rows, ms) => {
    renderPage();
    expect(pollMs(rows)).toBe(ms);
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
  });

  it("pages rows ten at a time, in the URL, and a new size starts at page 1", async () => {
    read.current = ok(ROWS, 12);
    renderPage();
    const pager = screen.getByRole("button", { name: /next page/i });
    await userEvent.click(pager);
    expect(screen.getByRole("status")).toHaveTextContent("?page=2");
    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "Rows per page" }),
      "25",
    );
    expect(read.args.at(-1)).toMatchObject({ page: 1, pageSize: 25 });
    expect(screen.getByRole("status")).toHaveTextContent("?pageSize=25");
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
});
