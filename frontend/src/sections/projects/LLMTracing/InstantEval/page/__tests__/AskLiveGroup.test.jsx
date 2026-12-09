import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
const history = vi.hoisted(() => ({ runs: [] }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: toast,
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: http.get, post: http.post },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../../useInstantEval", async (importOriginal) => ({
  ...(await importOriginal()),
  useInstantEvalHistory: () => ({
    runs: history.runs,
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

import AskRail from "../AskRail";

const theme = createTheme({ palette: palette("light") });
const QUESTION = "Did the user get help?";
// Rows of list_eval_tasks as the backend serializes them.
const task = (extra = {}) => ({
  id: "live-1",
  name: `Instant eval (live) · ${QUESTION}`,
  status: "running",
  run_type: "continuous",
  row_type: "sessions",
  filters_applied: {},
  created_at: "2026-12-01T10:00:00Z",
  evals_applied: [QUESTION],
  ...extra,
});
const PAST_RUN = {
  taskId: "past-1",
  name: "Instant eval · Was it resolved?",
  status: "completed",
  unit: "sessions",
  rows: 20,
  createdAt: new Date().toISOString(),
  answered: 20,
  pending: 0,
  items: [
    {
      configId: "q1",
      question: "Was it resolved?",
      labels: ["Yes", "No"],
      answerType: "yes_no",
    },
  ],
  counts: { q1: { Yes: 12, No: 8 } },
};
const ok = (result) => ({ data: { status: true, result } });
const isList = (url) => url.includes("list_eval_tasks");
const isLogs = (url) => url.includes("get_eval_task_logs");

function Where() {
  const location = useLocation();
  return <output data-testid="where">{location.pathname}</output>;
}

function renderRail({ hub = true } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <InsightsHubContext.Provider
          value={{ inHub: hub, projectId: "p1", setProject: () => {} }}
        >
          <MemoryRouter>
            <AskRail
              projectId="p1"
              configsById={{}}
              onToggle={vi.fn()}
              onNew={vi.fn()}
              onOpen={vi.fn()}
            />
            <Where />
          </MemoryRouter>
        </InsightsHubContext.Provider>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

// Each list read pages the current snapshot; each log read returns its count.
function serve(tables, answered = 42) {
  let call = 0;
  http.get.mockImplementation((url, { params } = {}) => {
    if (isList(url)) {
      const rows = tables[Math.min(call, tables.length - 1)];
      call += 1;
      const start = params.page_number * params.page_size;
      const table = rows.slice(start, start + params.page_size);
      return Promise.resolve(ok({ table, metadata: { total_rows: rows.length }, config: [] }));
    }
    if (isLogs(url))
      return Promise.resolve(
        ok({ success_count: typeof answered === "function" ? answered() : answered, eval_task_id: params.eval_task_id }),
      );
    return Promise.reject(new Error(`unexpected ${url}`));
  });
}

const listCalls = () => http.get.mock.calls.filter(([url]) => isList(url));
const STOP = `Stop answering: ${QUESTION}`;

beforeEach(() => {
  http.get.mockReset();
  http.post.mockReset();
  toast.mockReset();
  history.runs = [PAST_RUN];
});

describe("the rail's Always on group", () => {
  it("lists live questions above the day groups, with a live count", async () => {
    serve([
      [
        task(),
        // Not live: a finished run, a stopped task, and another task whose
        // name only contains the prefix.
        task({ id: "run-1", run_type: "historical" }),
        task({ id: "paused-1", status: "paused" }),
        task({ id: "other-1", name: "Copy of Instant eval (live) · x" }),
      ],
    ]);
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    const cards = within(group).getAllByRole("link");
    expect(cards).toHaveLength(1);
    expect(cards[0]).toHaveAccessibleName(
      `Open the live question: ${QUESTION}`,
    );
    expect(
      await within(group).findByText("Live · 42 answered"),
    ).toBeInTheDocument();
    // Above the day groups.
    const today = screen.getByText("Today");
    expect(
      group.compareDocumentPosition(today) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(listCalls()[0][1].params).toMatchObject({
      project_id: "p1",
      name: "Instant eval (live)",
    });
  });

  it.each([[50, "paused"], [10, "running"]])("pages past %i %s tasks and counts the older card", async (length, status) => {
    const first = Array.from({ length }, (_, i) => task({ id: `recent-${i}`, status }));
    serve([[...first, task({ id: "older", name: "Instant eval (live) · Older question?" })]]);
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    if (status === "paused") expect(within(group).queryByRole("link")).toBeNull();
    expect(http.get.mock.calls.some(([, opts]) => opts.params.eval_task_id === "older")).toBe(false);
    for (let page = 0; page < length / 10; page += 1) {
      await waitFor(() => expect(within(group).getByRole("button", { name: "Next" })).toBeEnabled());
      fireEvent.click(within(group).getByRole("button", { name: "Next" }));
    }
    const card = await within(group).findByRole("link", { name: /Older question/ });
    expect(await within(card).findByText("Live · 42 answered")).toBeInTheDocument();
    expect(listCalls().at(-1)[1].params.page_number).toBe(length / 10);
  });

  it("offers a retry when the list could not be read", async () => {
    serve([[task()]]);
    http.get.mockRejectedValueOnce({ statusCode: 503 });
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    fireEvent.click(within(group).getByRole("button", { name: "Retry" }));
    expect(await within(group).findByText(QUESTION)).toBeInTheDocument();
  });

  it("refreshes a running card's count and removes it when answering stops", async () => {
    vi.useFakeTimers();
    try {
      let count = 1;
      serve([[task()], [task()], [task({ status: "paused" })]], () => count);
      renderRail();
      const tick = (ms) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
      await tick(1);
      await tick(1);
      expect(screen.getByText("Live · 1 answered")).toBeInTheDocument();
      count = 2;
      await tick(60_000);
      await tick(1);
      expect(screen.getByText("Live · 2 answered")).toBeInTheDocument();
      await tick(60_000);
      await tick(1);
      expect(screen.queryByRole("region", { name: "Always on" })).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("says Live without a count until the count is read", async () => {
    // The count never arrives.
    http.get.mockImplementation((url) =>
      isList(url)
        ? Promise.resolve(ok({ table: [task()] }))
        : new Promise(() => {}),
    );
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    expect(within(group).getByText("Live")).toBeInTheDocument();
    expect(within(group).queryByText(/0 answered/)).toBeNull();
  });

  it("hides when no question is live", async () => {
    serve([[task({ status: "paused" })]]);
    renderRail();
    await waitFor(() => expect(listCalls()).toHaveLength(1));
    expect(screen.getByText("Was it resolved?")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Always on" })).toBeNull();
    expect(screen.queryByText("Always on")).toBeNull();
  });

  it("stops a live question and reads the list again", async () => {
    const active = task();
    serve([[active]]);
    http.post.mockImplementation(async (url) => {
      const target = new URL(url, "http://app.test");
      if (target.pathname === "/tracer/eval-task/pause_eval_task/" &&
          target.searchParams.get("eval_task_id") === active.id) active.status = "paused";
      return ok({ message: "Eval task paused" });
    });
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    await act(async () => {
      fireEvent.click(within(group).getByRole("button", { name: STOP }));
    });
    expect(http.post).toHaveBeenCalledTimes(1);
    const [url, body] = http.post.mock.calls[0];
    const target = new URL(url, "http://app.test");
    expect(target.pathname).toBe("/tracer/eval-task/pause_eval_task/");
    expect(target.searchParams.get("eval_task_id")).toBe("live-1");
    expect(body).toEqual({});
    expect(toast).toHaveBeenCalledWith("Stopped. The answers so far are kept.");
    await waitFor(() =>
      expect(screen.queryByRole("region", { name: "Always on" })).toBeNull(),
    );
    expect(listCalls()).toHaveLength(2);
    // Stop doesn't open the task.
    expect(screen.getByTestId("where")).not.toHaveTextContent("tasks");
  });

  it("says why a stop failed and keeps the card", async () => {
    serve([[task()]]);
    http.post.mockRejectedValue({ statusCode: 500 });
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    await act(async () => {
      fireEvent.click(within(group).getByRole("button", { name: STOP }));
    });
    expect(await within(group).findByRole("alert")).toHaveTextContent(
      "Couldn't stop it. Try again.",
    );
    expect(toast).not.toHaveBeenCalled();
    expect(listCalls()).toHaveLength(2);
    expect(within(group).getAllByRole("link")).toHaveLength(1);
  });

  it("offers Stop only once a task is running", async () => {
    serve([[task({ status: "pending" })]]);
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    expect(within(group).getByText("Starting")).toBeInTheDocument();
    expect(within(group).getByRole("button", { name: STOP })).toBeDisabled();
  });

  it("opens a live question's task", async () => {
    serve([[task()]]);
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    fireEvent.click(within(group).getByRole("link"));
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/tasks/live-1",
    );
  });
});

describe("outside the Insights hub", () => {
  it("shows no live group and reads no task list", async () => {
    serve([[task()]]);
    renderRail({ hub: false });
    expect(screen.getByText("Was it resolved?")).toBeInTheDocument();
    // Let any query that would start, start.
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.queryByText("Always on")).toBeNull();
    expect(http.get).not.toHaveBeenCalled();
  });
});
