/* eslint-disable react/prop-types */
import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { palette } from "src/theme/palette";

// The hub run's ⋯ Stop goes through the real stopAnswering and
// stopLiveTask down to the HTTP calls; only the live-task lookup is faked.
const fakes = vi.hoisted(() => ({
  findTask: vi.fn(),
  snackbar: vi.fn(),
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: fakes.snackbar,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureDenied: () => false,
}));
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  default: () => null,
}));
vi.mock("../../useJevAvailability", () => ({
  useJevAvailability: () => ({ available: true, isLoading: false }),
}));
vi.mock("../../useInstantEval", async (importOriginal) => ({
  ...(await importOriginal()),
  findContinuousTask: fakes.findTask,
  useInstantEvals: () => ({ all: [], items: [], isLoading: false }),
}));
vi.mock("../useAskRows", () => ({
  useAskRows: () => ({
    rows: [],
    total: 0,
    isLoading: false,
    hasMore: false,
    isFetchingMore: false,
    loadMore: () => {},
  }),
  fetchRowIds: vi.fn(async () => []),
  downloadRowsCsv: vi.fn(),
}));
vi.mock("../viz", async (importOriginal) => ({
  ...(await importOriginal()),
  AskTimeline: () => null,
  AskPatterns: () => null,
  AskHeatmap: () => null,
}));

import axios from "src/utils/axios";
import AskRunView from "../AskRunView";

const theme = createTheme({ palette: palette("light") });
const CONFIG = "config-1";
const TASK = "11111111-1111-4111-8111-111111111111";
const PAUSE = `/tracer/eval-task/pause_eval_task/?eval_task_id=${TASK}`;
const STOP = "Stop answering new traces";
const PENDING =
  "Cannot pause eval task with status 'pending'. Only running tasks can be paused.";

const run = {
  taskId: "task-1",
  status: "done",
  questions: [
    {
      configId: CONFIG,
      question: "Was the issue resolved?",
      answerType: "yes_no",
      labels: ["Yes", "No"],
    },
  ],
  records: null,
  summary: {
    total: 10,
    counts: { [CONFIG]: { Yes: 2, No: 1 } },
    unsure: {},
    groups: {},
    scope: { label: "Past 7D", filters: [] },
  },
  unit: "traces",
  window: ["2026-10-01T00:00:00Z", "2026-11-01T00:00:00Z"],
  total: 10,
  answered: 10,
  failed: 0,
  pending: 0,
  notRead: 0,
  sample: null,
  control: vi.fn(),
  refetch: vi.fn(),
};

const renderRun = () =>
  render(
    <InsightsHubContext.Provider
      value={{ inHub: true, projectId: "project-1", setProject: () => {} }}
    >
      <AuthContext.Provider
        value={{
          authenticated: true,
          user: { id: "user-1" },
          role: "workspace_member",
        }}
      >
        <QueryClientProvider
          client={
            new QueryClient({ defaultOptions: { queries: { retry: false } } })
          }
        >
          <ThemeProvider theme={theme}>
            <MemoryRouter>
              <AskRunView
                projectId="project-1"
                run={run}
                unit="traces"
                scope={{ label: "Past 7D", filters: [] }}
              />
            </MemoryRouter>
          </ThemeProvider>
        </QueryClientProvider>
      </AuthContext.Provider>
    </InsightsHubContext.Provider>,
  );

const stopItem = () => screen.getByRole("menuitem", { name: new RegExp(STOP) });

let post;
beforeEach(() => {
  fakes.findTask.mockReset();
  fakes.snackbar.mockReset();
  post = vi.spyOn(axios, "post");
});
afterEach(() => {
  post.mockRestore();
});

describe("a hub Ask run's Stop answering", () => {
  it("is not offered while the live task is pending", async () => {
    fakes.findTask.mockResolvedValue({ id: TASK, status: "pending" });
    renderRun();
    expect(await screen.findByText("Live")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(stopItem()).toHaveAttribute("aria-disabled", "true");
    expect(stopItem()).toHaveTextContent("It can be stopped once it starts");
    expect(
      screen.queryByRole("menuitem", { name: "Keep answering" }),
    ).toBeNull();
    expect(post).not.toHaveBeenCalled();
  });

  it("keeps a task the server refuses to pause, and reads it again", async () => {
    // Listed as running, then pending again when read after the refusal.
    fakes.findTask
      .mockResolvedValueOnce({ id: TASK, status: "running" })
      .mockResolvedValue({ id: TASK, status: "pending" });
    post.mockImplementation(async (url) => {
      if (url === PAUSE)
        throw Object.assign(new Error("Request failed with status code 400"), {
          response: { status: 400, data: { status: false, message: PENDING } },
        });
      return { data: { status: true } };
    });
    renderRun();
    await screen.findByText("Live");
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(stopItem()).not.toHaveAttribute("aria-disabled");
    fireEvent.click(stopItem());

    await waitFor(() =>
      expect(fakes.snackbar).toHaveBeenCalledWith(
        "Couldn't stop the live eval. Try again.",
        { variant: "error" },
      ),
    );
    // Only the pause was sent: nothing was deleted.
    expect(post.mock.calls.map(([url]) => url)).toEqual([PAUSE]);
    await waitFor(() => expect(fakes.findTask).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    await waitFor(() =>
      expect(stopItem()).toHaveAttribute("aria-disabled", "true"),
    );
  });
});
