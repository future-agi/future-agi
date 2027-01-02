import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import TaskLogs from "../TaskLogs";

const mocks = vi.hoisted(() => ({
  readEvalTaskLogs: vi.fn(),
}));

vi.mock("../../task_log_read", async (importOriginal) => ({
  ...(await importOriginal()),
  readEvalTaskLogs: mocks.readEvalTaskLogs,
}));

vi.mock("src/components/iconify", () => ({
  default: () => <span data-testid="iconify" />,
}));

const summary = (overrides = {}) => ({
  success_count: 2,
  errors_count: 1,
  skipped_count: 0,
  warnings_count: 0,
  total_count: 3,
  target_count: 3,
  error_groups: [],
  warning_groups: [],
  error_groups_truncated: false,
  warning_groups_truncated: false,
  status: "running",
  failure_reason: null,
  run_type: "continuous",
  row_type: "spans",
  start_time: null,
  end_time: null,
  ...overrides,
});

function renderLogs() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <TaskLogs evalTaskId="task-1" />
    </QueryClientProvider>,
  );
}

describe("TaskLogs counts window", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("names the newest-runs window and marks the counts when sampled", async () => {
    mocks.readEvalTaskLogs.mockResolvedValue(
      summary({ counts_sampled: true, counts_row_limit: 100000 }),
    );
    renderLogs();
    expect(await screen.findByText("Newest 100,000 runs")).toBeInTheDocument();
    expect(screen.getByText("Success: 2+")).toBeInTheDocument();
    expect(screen.getByText("Errors: 1+")).toBeInTheDocument();
  });

  it.each([{ counts_sampled: false, counts_row_limit: 100000 }, {}])(
    "shows plain counts when not sampled (%j)",
    async (extra) => {
      mocks.readEvalTaskLogs.mockResolvedValue(summary(extra));
      renderLogs();
      expect(await screen.findByText("Success: 2")).toBeInTheDocument();
      expect(screen.getByText("Errors: 1")).toBeInTheDocument();
      expect(screen.queryByText(/Newest/)).not.toBeInTheDocument();
    },
  );
});
