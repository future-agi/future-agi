import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import {
  runDetail,
  runsFixture,
} from "src/sections/simulate/environments/workspace/rl/__tests__/fixtures/runs";
import {
  attemptsFixture,
  passRulesFixture,
  runLogsFixture,
  scenariosFixture,
} from "src/sections/simulate/environments/workspace/rl/__tests__/fixtures/runParts";
import {
  attemptsFromApi,
  passRulesFromApi,
  runLogsFromApi,
  scenariosFromApi,
} from "src/api/rl-training/runDetail";
import { runDetailFromApi } from "src/api/rl-training/trainingRuns";
import { rlTrainingKeys } from "src/api/rl-training/keys";

const reads = vi.hoisted(() => ({
  run: null,
  parts: {},
  attemptsArgs: [],
  logsArgs: [],
  attemptIds: [],
  logIds: [],
}));
vi.mock("react-apexcharts", () => ({
  default: () => <output data-testid="chart" />,
}));
vi.mock("src/api/rl-training/trainingRuns", async (importOriginal) => ({
  ...(await importOriginal()),
  useTrainingRun: () => reads.run,
}));
vi.mock("src/api/rl-training/runDetail", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunScenarios: () => reads.parts.scenarios,
  useRunPassRules: () => reads.parts.rules,
  useRunAttempts: (_, __, args) => {
    reads.attemptsArgs.push(args);
    return reads.parts.attempts;
  },
  useRunLogs: (_, __, args) => {
    reads.logsArgs.push(args);
    return reads.parts.logs;
  },
  useAttempt: (_, ref) => {
    reads.attemptIds.push(ref);
    return { data: undefined, isError: false, refetch: vi.fn() };
  },
  // A kept log's lines; the Logs row reads it, no drawer.
  useAttemptLog: (_, ref, { enabled = true } = {}) => {
    if (enabled) reads.logIds.push(ref);
    return { data: enabled ? null : undefined, isError: false };
  },
}));

const { default: RlRunView } = await import("../RlRunView");
const { labelledPoints } = await import("../rl.constants");

const ok = (data) => ({ data, isError: false, refetch: vi.fn() });
const failed = () => ({ data: undefined, isError: true, refetch: vi.fn() });
const detail = (row) => ok(runDetailFromApi(runDetail(row)));
const parts = (mode) => ({
  scenarios: ok(scenariosFromApi(scenariosFixture[mode])),
  rules: ok(passRulesFromApi(passRulesFixture[mode])),
  attempts: ok(
    attemptsFromApi({
      count: attemptsFixture[mode].length,
      results: attemptsFixture[mode],
    }),
  ),
  logs: ok(runLogsFromApi(runLogsFixture[mode])),
});

const theme = createTheme({ palette: palette("light") });
const onBack = vi.fn();
const renderView = (queryClient = new QueryClient()) =>
  render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={theme}>
        <RlRunView
          env={{ id: "env-1", name: "Airline Rebooking Assistant" }}
          runId="run-1"
          runsCanStart
          onBack={onBack}
        />
      </ThemeProvider>
    </QueryClientProvider>,
  );
const openTab = (name) => userEvent.click(screen.getByRole("tab", { name }));

beforeEach(() => {
  reads.run = detail(runsFixture.full.results[3]);
  reads.parts = parts("full");
  reads.attemptsArgs = [];
  reads.logsArgs = [];
  reads.attemptIds = [];
  reads.logIds = [];
  onBack.mockReset();
});

afterEach(() => vi.useRealTimers());

describe("RlRunView", () => {
  it.each([
    ["running run", { state: "running" }, 30000],
    [
      "finished run whose held-out test is running",
      { state: "finished", held_out: [{ state: "running" }] },
      30000,
    ],
    ["finished run", { state: "finished", held_out: [] }, 60000],
    ["cancelled run", { state: "cancelled", held_out: [] }, Infinity],
  ])("re-reads a %s's header and tabs together", (_, row, ms) => {
    vi.useFakeTimers();
    const client = new QueryClient();
    const header = rlTrainingKeys.run("env-1", "run-1");
    const logs = rlTrainingKeys.runPart("env-1", "run-1", "logs", {});
    [header, logs].forEach((key) => client.setQueryData(key, {}));
    const reread = () =>
      [header, logs].map((key) => client.getQueryState(key).isInvalidated);
    reads.run = ok(
      runDetailFromApi({ ...runDetail(runsFixture.full.results[3]), ...row }),
    );
    renderView(client);
    act(() => vi.advanceTimersByTime(29999));
    expect(reread()).toEqual([false, false]);
    act(() => vi.advanceTimersByTime(1));
    expect(reread()).toEqual([ms === 30000, ms === 30000]);
    act(() => vi.advanceTimersByTime(30000));
    expect(reread()).toEqual([ms <= 60000, ms <= 60000]);
  });

  it("shows the run's numbers and curve, and goes back from the arrow", async () => {
    renderView();
    expect(screen.getAllByText("rebook-ppo-3")).not.toHaveLength(0);
    expect(
      screen.getByText("Airline Rebooking Assistant · train · Your agent ·"),
    ).toBeInTheDocument();
    expect(screen.getByText("Pass rate by round")).toBeInTheDocument();
    expect(screen.queryByText("Previous run")).toBeNull();
    await userEvent.click(
      screen.getByRole("button", { name: "Back to training runs" }),
    );
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  // The server's decimal text of 3,456 tokens at $2 a million.
  it("shows a small charge in the header and on its attempt, never as 0", async () => {
    reads.run = detail({
      ...runsFixture.full.results[3],
      credits: "0.0069120000",
    });
    reads.parts.attempts = ok(
      attemptsFromApi({
        count: 1,
        results: [{ ...attemptsFixture.full[0], credits: "0.0069120000" }],
      }),
    );
    renderView();
    expect(screen.getByText("0.0069")).toBeInTheDocument();
    await userEvent.hover(screen.getByText("Credits"));
    expect(
      await screen.findByText(/Sandbox time isn't included/),
    ).toBeInTheDocument();
    await openTab("Attempts");
    const row = screen.getByRole("row", { name: /^Open attempt on/ });
    expect(row.cells[6]).toHaveTextContent(/^0\.0069$/);
  });

  it("labels every round that fits, thinned evenly and always with the ends", () => {
    const rounds = (count) =>
      Array.from({ length: count }, (_, index) => `Round ${index + 1}`);
    expect(labelledPoints(rounds(1), 0)).toEqual([0]);
    expect(labelledPoints(rounds(3), 98)).toEqual([0, 1, 2]);
    expect(labelledPoints(rounds(8), 40)).toEqual([0, 2, 4, 7]);
  });

  it("counts how often a scenario missed its most common failure", () => {
    renderView();
    const [failed] = scenariosFixture.full.results;
    expect(screen.getByText(failed.title).closest("tr")).toHaveTextContent(
      /Confirms the fare difference before rebooking4×$/,
    );
  });

  it("draws no curve for untagged attempts", () => {
    reads.run = detail(runsFixture.full.results[0]);
    renderView();
    expect(screen.getAllByText("Untagged attempts")).not.toHaveLength(0);
    expect(screen.queryByText("Pass rate by round")).toBeNull();
  });

  it("shows each pass rule's kind and checks, and filters Attempts by result", async () => {
    renderView();
    await openTab("Pass rules");
    const rule = screen.getByText("Keeps the seat class").closest("tr");
    // Pass rule, Passed, Pass rate, as the design orders them.
    expect([...rule.cells].map((cell) => cell.textContent)).toEqual([
      "Keeps the seat classCode",
      "24/40",
      "60%",
    ]);
    // Labelled, and only on a rule the API sends one for.
    await userEvent.hover(screen.getByText("Confirms the fare"));
    expect(
      await screen.findByText(
        "Most common failure: The agent rebooked without saying the fare.",
      ),
    ).toBeInTheDocument();
    await openTab("Attempts");
    // Attempt 1: its number, round, result, status and steps.
    expect(
      screen.getAllByRole("row", { name: /^Open attempt on/ })[0],
    ).toHaveTextContent(/^11.*FailedComplete6/);
    expect(reads.attemptsArgs.at(-1)).toEqual({
      result: null,
      page: 1,
      pageSize: 50,
    });
    await userEvent.click(screen.getByRole("tab", { name: "Failed" }));
    expect(reads.attemptsArgs.at(-1)).toEqual({
      result: "failed",
      page: 1,
      pageSize: 50,
    });
  });

  it("pages attempts, a new size or filter starting at page 1", async () => {
    reads.parts.attempts = ok(
      attemptsFromApi({
        count: attemptsFixture.many.length,
        results: attemptsFixture.many.slice(0, 50),
      }),
    );
    renderView();
    await openTab("Attempts");
    expect(screen.getByText("230 attempts")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(reads.attemptsArgs.at(-1)).toEqual({
      result: null,
      page: 2,
      pageSize: 50,
    });
    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "Rows per page" }),
      "25",
    );
    expect(reads.attemptsArgs.at(-1)).toEqual({
      result: null,
      page: 1,
      pageSize: 25,
    });
    await userEvent.click(screen.getByRole("button", { name: "Next page" }));
    await userEvent.click(screen.getByRole("tab", { name: "Failed" }));
    expect(reads.attemptsArgs.at(-1)).toEqual({
      result: "failed",
      page: 1,
      pageSize: 25,
    });
  });

  it("leaves a running attempt's result blank, as Status says Running", async () => {
    renderView();
    await openTab("Attempts");
    const running = screen.getByText("Running").closest("tr");
    expect(running.cells[3]).toHaveTextContent(/^—$/);
  });

  it("pages logs", async () => {
    reads.parts.logs = ok(
      runLogsFromApi({
        ...runLogsFixture.many,
        results: runLogsFixture.many.results.slice(0, 50),
      }),
    );
    renderView();
    await openTab("Logs");
    expect(screen.getByText("1–50 of 230")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(reads.logsArgs.at(-1)).toEqual({ page: 2, pageSize: 50 });
  });

  it("opens an attempt from its row in a drawer", async () => {
    renderView();
    await openTab("Attempts");
    const first = attemptsFixture.full[0];
    await userEvent.click(
      screen.getAllByRole("row", { name: `Open attempt on ${first.title}` })[0],
    );
    expect(
      screen.getByRole("dialog", { name: first.title }),
    ).toBeInTheDocument();
    expect(reads.attemptIds.at(-1)).toBe(first.attempt_ref);
  });

  it("lists the attempts that kept a log, each opening its log in place", async () => {
    renderView();
    await openTab("Logs");
    const row = runLogsFixture.full.results[0];
    const [first] = screen.getAllByRole("row", {
      name: `Open the log of ${row.scenario}`,
    });
    await userEvent.click(first);
    expect(first).toHaveAttribute("aria-expanded", "true");
    expect(reads.logIds.at(-1)).toBe(row.attempt_ref);
    expect(reads.attemptIds).not.toContain(row.attempt_ref);
    expect(
      await screen.findByText("No log for this attempt."),
    ).toBeInTheDocument();
  });

  it("gives each tab its own empty line", async () => {
    reads.parts = parts("empty");
    renderView();
    expect(
      screen.getByText(/^No attempts in this run yet. Each scenario/),
    ).toBeInTheDocument();
    await openTab("Pass rules");
    expect(screen.getByText(/^No scored attempts yet/)).toBeInTheDocument();
    await openTab("Attempts");
    expect(
      screen.getByText(/^No attempts in this run yet. They show/),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("tab", { name: "Passed" }));
    expect(
      screen.getByText("No attempts match this filter."),
    ).toBeInTheDocument();
    await openTab("Logs");
    expect(screen.getByText(/^No logs yet/)).toBeInTheDocument();
  });

  it("shows a failed run read as one error with Try again, under the way back", async () => {
    reads.run = failed();
    renderView();
    expect(screen.getByText("Couldn't load this run")).toBeInTheDocument();
    expect(screen.queryByRole("tab")).toBeNull();
    const retry = screen.getAllByRole("button", { name: "Try again" });
    expect(retry).toHaveLength(1);
    await userEvent.click(retry[0]);
    expect(reads.run.refetch).toHaveBeenCalledTimes(1);
    expect(
      screen.getByRole("button", { name: "Training runs" }),
    ).toBeInTheDocument();
  });

  it("keeps long names to one line with the full text in the table", async () => {
    reads.parts = parts("long");
    renderView();
    const row = screen
      .getByText(scenariosFixture.long.results[0].title)
      .closest("tr");
    expect(within(row).getByText("10,400")).toBeInTheDocument();
    await openTab("Attempts");
    expect(screen.queryByRole("columnheader", { name: "Round" })).toBeNull();
  });
});
