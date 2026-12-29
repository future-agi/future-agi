import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "src/utils/test-utils";
import TaskLogsView from "../TaskLogsView";

const mocks = vi.hoisted(() => ({
  readEvalTaskLogs: vi.fn(),
}));

vi.mock("../task_log_read", async (importOriginal) => ({
  ...(await importOriginal()),
  readEvalTaskLogs: mocks.readEvalTaskLogs,
}));

vi.mock("src/components/iconify", () => ({
  default: () => <span data-testid="iconify" />,
}));

const summary = (overrides = {}) => ({
  success_count: 2,
  errors_count: 0,
  skipped_count: 0,
  warnings_count: 0,
  total_count: 2,
  target_count: 1,
  error_groups: [],
  warning_groups: [],
  error_groups_truncated: false,
  warning_groups_truncated: false,
  status: "completed",
  failure_reason: null,
  run_type: "historical",
  row_type: "spans",
  start_time: null,
  end_time: null,
  ...overrides,
});

function renderView(taskStatus = "completed") {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={queryClient}>
      <TaskLogsView evalTaskId="task-1" taskStatus={taskStatus} />
    </QueryClientProvider>,
  );
  return { ...view, queryClient };
}

// Completed runs include valid false evaluator outcomes, so the empty state
// only claims that runs finished without errors, never that they passed.
const ALL_RUNS_COMPLETED = "All evaluation runs completed without errors";

// StatCard renders the value and its label as siblings in one box.
const statCardText = async (label) =>
  (await screen.findByText(label)).parentElement.textContent;

describe("TaskLogsView totals", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  const selectionReason =
    "Evaluation task row selection exceeded its read budget. Narrow the time range and retry.";

  it("shows the selection failure reason for an empty failed run", async () => {
    mocks.readEvalTaskLogs.mockResolvedValue(
      summary({
        status: "failed",
        failure_reason: selectionReason,
        total_count: 0,
        target_count: 0,
        success_count: 0,
      }),
    );
    renderView();
    expect(await screen.findByRole("alert")).toHaveTextContent(selectionReason);
    expect(screen.getByText("Failed")).toBeVisible();
    expect(screen.queryByText("No data")).not.toBeInTheDocument();
    expect(screen.queryByText(/reason is unavailable/)).not.toBeInTheDocument();
  });

  it("distinguishes a completed empty run from selection failure", async () => {
    mocks.readEvalTaskLogs.mockResolvedValue(
      summary({
        status: "completed",
        failure_reason: selectionReason,
        total_count: 0,
        target_count: 0,
        success_count: 0,
      }),
    );
    renderView("failed");
    expect(
      await screen.findByText("Completed — no evaluation runs in this log"),
    ).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText(selectionReason)).not.toBeInTheDocument();
  });

  it("keeps existing run diagnostics alongside a task failure reason", async () => {
    const runError = "Unknown entry failure";
    mocks.readEvalTaskLogs.mockResolvedValue(
      summary({
        status: "failed",
        failure_reason: selectionReason,
        success_count: 1,
        errors_count: 1,
        error_groups: [{ sample: runError, normalized: runError, count: 1 }],
      }),
    );
    renderView();
    expect(await screen.findByText("Error Log")).toBeVisible();
    expect(await statCardText("Completed runs")).toBe("1Completed runs");
    expect(screen.getByRole("alert")).toHaveTextContent(selectionReason);
    expect(screen.getByText("Failed")).toBeVisible();
  });

  it.each(["failed", undefined])(
    "honestly explains an empty failed task using response or parent status (%s)",
    async (status) => {
      mocks.readEvalTaskLogs.mockResolvedValue(
        summary({ status, total_count: 0, target_count: 0, success_count: 0 }),
      );
      renderView("Failed");
      expect(
        await screen.findByText(
          "This task failed. No evaluation runs are available in this log, and the failure reason is unavailable.",
        ),
      ).toBeVisible();
      expect(screen.queryByText(ALL_RUNS_COMPLETED)).not.toBeInTheDocument();
    },
  );

  it.each(["pending", "running", "completed", undefined])(
    "does not infer failure from an empty log with status %s",
    async (status) => {
      mocks.readEvalTaskLogs.mockResolvedValue(
        summary({ status, total_count: 0, target_count: 0, success_count: 0 }),
      );
      renderView(status);
      await screen.findByText("Completed runs");
      expect(
        screen.queryByText(/No evaluation runs are available in this log/),
      ).not.toBeInTheDocument();
    },
  );

  it("explains a missing failure reason without discounting existing runs", async () => {
    mocks.readEvalTaskLogs.mockResolvedValue(summary({ status: "failed" }));
    renderView("failed");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The reason for this failed run was not recorded.",
    );
    expect(await statCardText("Completed runs")).toBe("2Completed runs");
    expect(
      screen.queryByText(/No evaluation runs are available in this log/),
    ).not.toBeInTheDocument();
  });

  it.each([false, true])(
    "round8 bounds failed-empty copy to visible logs (archived prior runs=%s)",
    async (archived) => {
      // fresh_run soft-deletes completed entries. The logs API aggregates only
      // deleted=false; empty counters alone don't establish history or cause.
      const history = archived ? [{ status: "completed", deleted: true }] : [];
      const visible = history.filter((entry) => !entry.deleted);
      mocks.readEvalTaskLogs.mockResolvedValue(
        summary({
          status: "failed",
          total_count: visible.length,
          target_count: 0,
          success_count: visible.filter((entry) => entry.status === "completed")
            .length,
        }),
      );
      renderView("failed");
      expect(
        await screen.findByText(
          "This task failed. No evaluation runs are available in this log, and the failure reason is unavailable.",
        ),
      ).toBeVisible();
      expect(
        screen.queryByText(/before any evaluation ran|reason was not recorded/),
      ).not.toBeInTheDocument();
    },
  );

  it.each([
    "total_count",
    "success_count",
    "errors_count",
    "skipped_count",
    "warnings_count",
  ])("round8 does not infer zero executions from missing %s", async (key) => {
    const data = summary({
      status: "failed",
      total_count: 0,
      target_count: 0,
      success_count: 0,
    });
    delete data[key];
    mocks.readEvalTaskLogs.mockResolvedValue(data);
    renderView("failed");
    await screen.findByText("Completed runs");
    expect(screen.queryByText(/This task failed/)).not.toBeInTheDocument();
  });

  it("round8 does not infer empty execution history while logs are loading", () => {
    mocks.readEvalTaskLogs.mockReturnValue(new Promise(() => {}));
    renderView("failed");
    expect(screen.getByRole("progressbar")).toBeVisible();
    expect(screen.queryByText(/This task failed/)).not.toBeInTheDocument();
  });

  it("round8 hides stale failed-empty evidence during a refresh and after refresh failure", async () => {
    mocks.readEvalTaskLogs.mockResolvedValueOnce(
      summary({
        status: "failed",
        total_count: 0,
        target_count: 0,
        success_count: 0,
      }),
    );
    const { queryClient } = renderView("failed");
    await screen.findByText(/This task failed/);
    let rejectRefresh;
    mocks.readEvalTaskLogs.mockImplementationOnce(
      () =>
        new Promise((_, reject) => {
          rejectRefresh = reject;
        }),
    );
    let refreshing;
    act(() => {
      refreshing = queryClient.refetchQueries({
        queryKey: ["eval-task-logs", "task-1"],
      });
    });
    await waitFor(() =>
      expect(screen.queryByText(/This task failed/)).not.toBeInTheDocument(),
    );
    await act(async () => {
      rejectRefresh(new Error("offline"));
      await refreshing;
    });
    await waitFor(() =>
      expect(
        queryClient.getQueryState(["eval-task-logs", "task-1"]).status,
      ).toBe("error"),
    );
    expect(screen.queryByText(/This task failed/)).not.toBeInTheDocument();
  });

  it.each([
    { errors_count: 1 },
    { warnings_count: 1 },
    { skipped_count: 1 },
    { total_count: null },
    {
      error_groups: [
        { sample: "Unknown failure", normalized: "Unknown failure", count: 1 },
      ],
    },
    { warning_groups: [{ warning_type: "partial_input", count: 1 }] },
  ])("round8 retains count and diagnostic guards (%j)", async (override) => {
    mocks.readEvalTaskLogs.mockResolvedValue(
      summary({
        status: "failed",
        total_count: 0,
        target_count: 0,
        success_count: 0,
        ...override,
      }),
    );
    renderView("failed");
    await screen.findByText("Completed runs");
    expect(screen.queryByText(/This task failed/)).not.toBeInTheDocument();
  });

  it("counts a completed false result as an execution, never as an outcome pass", async () => {
    // The logs endpoint counts COMPLETED statuses, not output_bool values.
    const executions = [{ status: "completed", output_bool: false }];
    mocks.readEvalTaskLogs.mockResolvedValue(
      summary({
        success_count: executions.filter(
          (entry) => entry.status === "completed",
        ).length,
        total_count: executions.length,
      }),
    );
    const { container } = renderView();
    expect(
      await screen.findByText("1 / 1 evaluation runs completed without errors"),
    ).toBeVisible();
    expect(await statCardText("Completed runs")).toBe("1Completed runs");
    expect(screen.getByText(ALL_RUNS_COMPLETED)).toBeVisible();
    expect(screen.queryByText(/pass|succe/i)).not.toBeInTheDocument();
    expect(container.textContent).not.toMatch(/pass|succe/i);
  });

  it("explains provider setup and fresh-run recovery for the missing-key constructor error", async () => {
    const raw =
      "Error during evaluation: The api_key client option must be set either by passing api_key to the client or by setting the OPENAI_API_KEY environment variable";
    mocks.readEvalTaskLogs.mockResolvedValue(
      summary({
        success_count: 0,
        errors_count: 4,
        total_count: 4,
        status: "running",
        error_groups: [
          {
            normalized: raw.replace("Error during evaluation: ", ""),
            sample: raw,
            count: 4,
          },
        ],
      }),
    );
    renderView();
    expect(
      await screen.findByText("Missing model provider credential"),
    ).toBeVisible();
    expect(
      screen.getByText(/Ask a workspace admin or owner to configure/),
    ).toBeVisible();
    expect(
      screen.getByText(
        /After configuration is fixed, Pause the running task, then start a fresh Re-run/,
      ),
    ).toBeVisible();
    expect(screen.getByText(/Settings → AI providers/)).toBeVisible();
    expect(
      screen.getByText(
        /Delete Past Data & Start Fresh.*removes previous evaluations/,
      ),
    ).toBeVisible();
    expect(
      screen.getByText(/Refreshing logs does not retry evaluations/),
    ).toBeVisible();
    expect(screen.getByText(raw)).toBeVisible();
    expect(screen.queryByText("Unknown error")).not.toBeInTheDocument();
    expect(screen.queryByText(/custom template/)).not.toBeInTheDocument();
  });

  it.each([
    [
      "Required key api_key not found for span abc123",
      "Missing attribute on spans",
    ],
    ["Unexpected api_key diagnostic marker", "Unknown error"],
    ["Invalid API key", "Model provider authentication failed"],
  ])("does not guess missing credentials for %s", async (raw, title) => {
    mocks.readEvalTaskLogs.mockResolvedValue(
      summary({ error_groups: [{ sample: raw, normalized: raw, count: 1 }] }),
    );
    renderView();
    expect(await screen.findByText(title)).toBeVisible();
    expect(
      screen.queryByText("Missing model provider credential"),
    ).not.toBeInTheDocument();
  });

  it("counts spans, not eval runs, when one span ran two evals", async () => {
    mocks.readEvalTaskLogs.mockResolvedValue(summary());

    renderView();

    expect(await statCardText("Total Spans")).toBe("1Total Spans");
    expect(await statCardText("Eval Runs")).toBe("2Eval Runs");
    expect(
      screen.getByText("2 / 2 evaluation runs completed without errors"),
    ).toBeInTheDocument();
    expect(screen.getByText(ALL_RUNS_COMPLETED)).toBeInTheDocument();
    expect(screen.queryByText("Skipped")).not.toBeInTheDocument();
  });

  it("counts calls for a voice-call task", async () => {
    mocks.readEvalTaskLogs.mockResolvedValue(
      summary({
        row_type: "voiceCalls",
        success_count: 1,
        errors_count: 2,
        total_count: 3,
        target_count: 1,
      }),
    );

    renderView();

    expect(await statCardText("Total Calls")).toBe("1Total Calls");
    expect(await statCardText("Eval Runs")).toBe("3Eval Runs");
  });

  it("shows no separate eval-run card when each target ran one eval", async () => {
    mocks.readEvalTaskLogs.mockResolvedValue(
      summary({ success_count: 3, total_count: 3, target_count: 3 }),
    );

    renderView();

    expect(await statCardText("Total Spans")).toBe("3Total Spans");
    expect(screen.queryByText("Eval Runs")).not.toBeInTheDocument();
  });

  it.each([
    { success_count: 0, skipped_count: 373, total_count: 373 },
    { success_count: 0, skipped_count: 33, total_count: 33 },
    { success_count: 2, skipped_count: 1, total_count: 3 },
  ])(
    "shows skipped runs without claiming all $total_count succeeded",
    async (counts) => {
      mocks.readEvalTaskLogs.mockResolvedValue(summary(counts));

      renderView();

      expect(await statCardText("Skipped")).toBe(
        `${counts.skipped_count}Skipped`,
      );
      expect(await statCardText("Completed runs")).toBe(
        `${counts.success_count}Completed runs`,
      );
      // A 0% bar must name the skipped runs rather than read as errors.
      expect(
        screen.getByText(
          `${counts.success_count} / ${counts.total_count} evaluation runs completed without errors · ${counts.skipped_count} skipped`,
        ),
      ).toBeInTheDocument();
      expect(screen.getByText("Completed")).toBeInTheDocument();
      expect(
        screen.getByText("Evaluation processing completed"),
      ).toBeInTheDocument();
      expect(screen.queryByText(ALL_RUNS_COMPLETED)).not.toBeInTheDocument();
    },
  );

  it("does not claim success for errors without a returned error group", async () => {
    mocks.readEvalTaskLogs.mockResolvedValue(
      summary({ success_count: 0, errors_count: 2 }),
    );

    renderView();

    expect(await statCardText("Errors")).toBe("2Errors");
    expect(
      screen.getByText("Evaluation processing completed"),
    ).toBeInTheDocument();
    expect(screen.queryByText(ALL_RUNS_COMPLETED)).not.toBeInTheDocument();
  });

  it("keeps an empty task distinct from a completed evaluation run", async () => {
    mocks.readEvalTaskLogs.mockResolvedValue(
      summary({ success_count: 0, total_count: 0, target_count: 0 }),
    );

    renderView();

    expect(
      await screen.findByText("Completed — no evaluation runs in this log"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Completed")).not.toBeInTheDocument();
    expect(screen.queryByText("Skipped")).not.toBeInTheDocument();
    expect(
      screen.queryByText("Evaluation processing completed"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(ALL_RUNS_COMPLETED)).not.toBeInTheDocument();
  });
});

describe("TaskLogsView continuous logs", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  // The interval the logs query would poll at now, as React Query asks it.
  const pollInterval = (queryClient) => {
    const query = queryClient
      .getQueryCache()
      .find({ queryKey: ["eval-task-logs", "task-1"] });
    return query.observers[0].options.refetchInterval(query);
  };

  it.each([
    ["continuous", 30000],
    ["historical", 3000],
  ])("polls a running %s task every %i ms", async (runType, interval) => {
    mocks.readEvalTaskLogs.mockResolvedValue(
      summary({ status: "running", run_type: runType }),
    );
    const { queryClient } = renderView("running");
    await screen.findByText("Completed runs");
    expect(pollInterval(queryClient)).toBe(interval);
  });

  it("stops polling a running continuous task after a read error", async () => {
    mocks.readEvalTaskLogs.mockRejectedValue(new Error("offline"));
    const { queryClient } = renderView("running");
    await screen.findByText("We couldn't load evaluation task logs.");
    expect(pollInterval(queryClient)).toBe(false);
  });

  it("names the newest-runs window when the counts are sampled", async () => {
    mocks.readEvalTaskLogs.mockResolvedValue(
      summary({
        status: "running",
        run_type: "continuous",
        counts_sampled: true,
        counts_row_limit: 100000,
      }),
    );
    renderView("running");
    expect(
      await screen.findByText(
        "Newest 100,000 runs: 2 / 2 evaluation runs completed without errors",
      ),
    ).toBeInTheDocument();
    expect(await statCardText("Completed runs")).toBe("2+Completed runs");
    expect(await statCardText("Errors")).toBe("0+Errors");
    expect(await statCardText("Total Spans")).toBe("1+Total Spans");
    expect(await statCardText("Eval Runs")).toBe("2+Eval Runs");
  });

  it.each([
    { counts_sampled: false, counts_row_limit: 100000 },
    {},
  ])("shows no window when the counts are not sampled (%j)", async (extra) => {
    mocks.readEvalTaskLogs.mockResolvedValue(
      summary({ status: "running", run_type: "continuous", ...extra }),
    );
    renderView("running");
    expect(
      await screen.findByText("2 / 2 evaluation runs completed without errors"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Newest/)).not.toBeInTheDocument();
    expect(await statCardText("Completed runs")).toBe("2Completed runs");
    expect(await statCardText("Total Spans")).toBe("1Total Spans");
    expect(await statCardText("Eval Runs")).toBe("2Eval Runs");
  });
});
