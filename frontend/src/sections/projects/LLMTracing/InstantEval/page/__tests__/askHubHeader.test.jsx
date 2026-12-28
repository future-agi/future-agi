/* eslint-disable react/prop-types */
import React from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { palette } from "src/theme/palette";

const fakes = vi.hoisted(() => ({
  estimate: vi.fn(),
  findTask: vi.fn(),
  createTask: vi.fn(),
  stop: vi.fn(),
  snackbar: vi.fn(),
  // The project's saved questions, which Observe offers as chips.
  saved: [],
  // Whether Jev can run here (the organization's own AI key).
  jev: { available: true, isLoading: false },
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
  useJevAvailability: () => fakes.jev,
}));
vi.mock("../../useInstantEval", async (importOriginal) => ({
  ...(await importOriginal()),
  estimateAsk: fakes.estimate,
  findContinuousTask: fakes.findTask,
  createContinuousTask: fakes.createTask,
  useInstantEvals: () => ({
    all: fakes.saved,
    items: fakes.saved,
    isLoading: false,
  }),
}));
vi.mock("../../results/liveAnswering", async (importOriginal) => ({
  ...(await importOriginal()),
  stopAnswering: fakes.stop,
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

import { VIEWER_CANT_RUN } from "src/sections/projects/runPermission";
import { OTHERS_ANNOTATIONS } from "../../useInstantEval";
import AskComposer from "../AskComposer";
import AskRunView from "../AskRunView";

const theme = createTheme({ palette: palette("light") });
const CONFIG = "config-1";
const QUESTION = {
  configId: CONFIG,
  question: "Was the issue resolved?",
  answerType: "yes_no",
  labels: ["Yes", "No"],
};
const ESTIMATE = {
  population: 4,
  population_is_lower_bound: false,
  rows_to_read: 4,
  questions: 1,
  credits_estimate: null,
  seconds_estimate: 10,
  needs_confirm: false,
  max_rows: 100000,
  confirm_rows: 5000,
  default_sample_size: null,
  sessions_per_user: null,
  credits_per_answer: null,
  choices: [
    {
      sample_size: null,
      rows_to_read: 4,
      seconds_estimate: 10,
      needs_confirm: false,
      allowed: true,
    },
  ],
};
const HUB = { inHub: true, projectId: "project-1", setProject: () => {} };

const runOf = (extra = {}) => ({
  taskId: "task-1",
  status: "running",
  questions: [QUESTION],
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
  answered: 3,
  failed: 0,
  pending: 7,
  notRead: 0,
  sample: null,
  control: vi.fn(),
  refetch: vi.fn(),
  ...extra,
});

const doneRun = (extra = {}) =>
  runOf({ status: "done", answered: 10, pending: 0, ...extra });

const SAMPLE = {
  is_sample: true,
  can_extend: false,
  population: 184000,
  population_is_lower_bound: false,
  requested: 1000,
  read: 1000,
  next_size: 0,
};

const newClient = () =>
  new QueryClient({ defaultOptions: { queries: { retry: false } } });

// One client across rerenders, so a run can move from state to state.
function wrapper({
  hub = true,
  client = newClient(),
  role = "workspace_member",
} = {}) {
  return function wrap(ui) {
    const page = (
      <AuthContext.Provider
        value={{
          authenticated: true,
          user: { id: "user-1" },
          role,
        }}
      >
        <QueryClientProvider client={client}>
          <ThemeProvider theme={theme}>
            <MemoryRouter>{ui}</MemoryRouter>
          </ThemeProvider>
        </QueryClientProvider>
      </AuthContext.Provider>
    );
    return hub ? (
      <InsightsHubContext.Provider value={HUB}>
        {page}
      </InsightsHubContext.Provider>
    ) : (
      page
    );
  };
}

const runView = (run, props = {}) => (
  <AskRunView
    projectId="project-1"
    run={run}
    unit={run.unit}
    scope={{ label: "Past 7D", filters: [] }}
    {...props}
  />
);

// The live-task lookup's query, as the header keys it.
const liveQuery = (client) =>
  client.getQueryCache().findAll({ queryKey: ["instant-eval-live-task"] })[0];
const lookAgain = (client) =>
  client.invalidateQueries({ queryKey: ["instant-eval-live-task"] });

beforeEach(() => {
  fakes.estimate.mockReset();
  fakes.estimate.mockResolvedValue(ESTIMATE);
  fakes.findTask.mockReset();
  fakes.findTask.mockResolvedValue(undefined);
  fakes.createTask.mockReset();
  fakes.snackbar.mockReset();
  fakes.saved = [];
  fakes.jev = { available: true, isLoading: false };
});

describe("a hub Ask run's header", () => {
  it("shows the answer type as a chip and a sample as Random N of M", () => {
    render(
      wrapper()(
        runView(doneRun({ total: 1000, answered: 1000, sample: SAMPLE })),
      ),
    );
    const chip = screen.getByText("Yes / No");
    expect(chip.closest(".MuiChip-root")).not.toBeNull();
    // Beside the question, as the design's title row has it.
    const title = screen.getByRole("heading", { level: 1 });
    expect(title.parentElement).toContainElement(chip);
    const metaText = screen.getByText(/Random 1,000 of 184,000/);
    expect(metaText).not.toHaveTextContent("Yes / No");
    expect(metaText).not.toHaveTextContent("1,000 traces");
  });

  it("says how long a run took, what it cost and who started it in the numbers' ⓘ", async () => {
    render(
      wrapper()(
        runView(
          doneRun({
            createdBy: { name: "Maya Chen", email: "maya@example.com" },
            startedAt: "2026-10-13T14:00:00Z",
            elapsedMs: 41000,
          }),
        ),
      ),
    );
    fireEvent.mouseOver(screen.getByLabelText("About these numbers"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /Took 41 s\. Started by Maya Chen, /,
    );
  });

  it("counts a finished sample by the rows it picked, as its banner does", async () => {
    render(
      wrapper()(
        runView(
          doneRun({
            total: 940,
            answered: 940,
            sample: { ...SAMPLE, requested: 1000, read: 940 },
          }),
        ),
      ),
    );
    expect(screen.getByText(/Random 940 of 184,000/)).toBeInTheDocument();
    expect(screen.queryByText(/Random 1,000/)).toBeNull();
    // Inside the hub how the sample reads is the estimate's ⓘ, not a
    // paragraph under it.
    expect(screen.queryByText(/traces read, picked at random/)).toBeNull();
    fireEvent.mouseOver(screen.getByLabelText("How the sample reads"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /940 of 184,000 traces read, picked at random/,
    );
  });

  it("puts who started a run in the ⓘ beside its status", async () => {
    render(
      wrapper()(
        runView(
          doneRun({
            createdBy: { name: "Maya Chen", email: "maya@example.com" },
            startedAt: "2026-10-13T14:00:00Z",
          }),
        ),
      ),
    );
    expect(screen.queryByText(/^Started by Maya Chen/)).toBeNull();
    fireEvent.mouseOver(screen.getByLabelText("Who started this run"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^Started by Maya Chen · /,
    );
  });

  it("names a sample still being picked as the size it is picking", () => {
    const run = runOf({ status: "preparing", total: 1000, sample: SAMPLE });
    render(
      wrapper()(
        runView({ ...run, summary: { ...run.summary, preparing: true } }),
      ),
    );
    expect(screen.getByText(/Picking 1,000 of 184,000/)).toBeInTheDocument();
    expect(screen.queryByText(/Random 1,000/)).toBeNull();
  });

  it("counts a Categories question's labels on its chip", () => {
    const question = {
      ...QUESTION,
      answerType: "category",
      labels: ["Billing", "Refund", "Other"],
    };
    render(wrapper()(runView(doneRun({ questions: [question] }))));
    const chip = screen.getByText("Categories · 3");
    expect(chip.closest(".MuiChip-root")).not.toBeNull();
    expect(screen.queryByText(/3 categories/)).toBeNull();
  });

  it("leaves the Observe header as it was", () => {
    render(
      wrapper({ hub: false })(
        runView(doneRun({ total: 1000, answered: 1000, sample: SAMPLE })),
      ),
    );
    expect(screen.getByText(/^Yes \/ No · Traces · /)).toHaveTextContent(
      "1,000 traces",
    );
    // No answer-type chip: the type stays the meta line's first words.
    expect(screen.queryByText("Yes / No")).toBeNull();
    expect(screen.queryByText(/Random 1,000/)).toBeNull();
    expect(fakes.findTask).not.toHaveBeenCalled();
    expect(screen.queryByText("Live")).toBeNull();
  });
});

describe("a hub Ask run's Live dot", () => {
  it("shows Live when a running live task answers these questions", async () => {
    fakes.findTask.mockResolvedValue({ id: "live-1", status: "running" });
    render(wrapper()(runView(doneRun())));
    const live = await screen.findByText("Live");
    // The design's tooltip, not a native title.
    fireEvent.mouseOver(live);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Keeps answering every new trace",
    );
    expect(fakes.findTask).toHaveBeenCalledWith({
      projectId: "project-1",
      items: [QUESTION],
      scopeFilters: [],
      unit: "traces",
      userId: "user-1",
      bound: false,
      accept: expect.any(Function),
    });
    // The lookup reads past a paused match to a live one.
    const { accept } = fakes.findTask.mock.calls[0][0];
    expect(accept({ status: "running" })).toBe(true);
    expect(accept({ status: "pending" })).toBe(true);
    expect(accept({ status: "paused" })).toBe(false);
  });

  it("looks up a saved run's live task with the filters as the server kept them", async () => {
    const theirs = {
      column_id: "my_annotations",
      filter_config: {
        filter_type: "boolean",
        filter_op: "equals",
        user_id: "user-0",
      },
    };
    fakes.findTask.mockResolvedValue({ id: "live-1", status: "running" });
    // Opened from History by another member: no filters from this page.
    const run = doneRun();
    render(
      wrapper()(
        runView(
          {
            ...run,
            summary: {
              ...run.summary,
              scope: { label: "Past 7D", filters: [theirs] },
            },
          },
          { scope: null },
        ),
      ),
    );
    expect(await screen.findByText("Live")).toBeInTheDocument();
    expect(fakes.findTask).toHaveBeenCalledWith(
      expect.objectContaining({
        scopeFilters: [theirs],
        userId: "user-1",
        bound: true,
      }),
    );
  });

  it("binds My annotations to the run's starter in the Live dot and in Keep answering", async () => {
    // user-0 started the run; user-1, signed in here, opens it from History.
    const theirs = {
      column_id: "my_annotations",
      filter_config: {
        filter_type: "boolean",
        filter_op: "equals",
        user_id: "user-0",
      },
    };
    fakes.findTask.mockResolvedValue({ id: "live-1", status: "running" });
    const run = doneRun({
      createdBy: { id: "user-0", name: "Ana", email: "ana@example.com" },
    });
    render(
      wrapper()(
        runView(
          {
            ...run,
            summary: {
              ...run.summary,
              scope: { label: "Past 7D", filters: [theirs] },
            },
          },
          { scope: null },
        ),
      ),
    );
    expect(await screen.findByText("Live")).toBeInTheDocument();
    // The Live dot's lookup.
    expect(fakes.findTask).toHaveBeenCalledWith(
      expect.objectContaining({
        scopeFilters: [theirs],
        userId: "user-0",
        bound: true,
      }),
    );

    // The starter's task answers, so the ⋯ offers to stop it, and nothing
    // can save a second one.
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(
      screen.getByRole("menuitem", { name: "Stop answering new traces" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("menuitem", { name: "Keep answering" }),
    ).toBeNull();
    expect(fakes.findTask).not.toHaveBeenCalledWith(
      expect.objectContaining({ userId: "user-1" }),
    );
    expect(fakes.createTask).not.toHaveBeenCalled();
  });

  it("says Keep answering needs an AI key, and starts nothing without one", async () => {
    fakes.jev = {
      available: false,
      isLoading: false,
      reason:
        "Jev runs on your own TypeSafe key. Add it in Settings → AI Providers to start.",
    };
    render(wrapper()(runView(doneRun())));
    await waitFor(() => expect(fakes.findTask).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Keep answering" }));
    const dialog = await screen.findByRole("dialog", {
      name: /^Keep answering new/,
    });
    expect(dialog).toHaveTextContent(
      "Jev runs on your own TypeSafe key. Add it in Settings → AI Providers to start.",
    );
    expect(
      within(dialog).getByRole("button", { name: "Keep answering" }),
    ).toBeDisabled();
    expect(fakes.createTask).not.toHaveBeenCalled();
  });

  it("keeps answering as the run's starter, and saves none for their annotations", async () => {
    // user-0 started the run over their own annotations; user-1 opens it.
    const theirs = {
      column_id: "my_annotations",
      filter_config: {
        filter_type: "boolean",
        filter_op: "equals",
        user_id: "user-0",
      },
    };
    fakes.findTask.mockResolvedValue(undefined);
    const run = doneRun({
      createdBy: { id: "user-0", name: "Ana", email: "ana@example.com" },
    });
    render(
      wrapper()(
        runView(
          {
            ...run,
            summary: {
              ...run.summary,
              scope: { label: "Past 7D", filters: [theirs] },
            },
          },
          { scope: null },
        ),
      ),
    );
    await waitFor(() => expect(fakes.findTask).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Keep answering" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Keep answering new traces?",
    });
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Keep answering" }),
    );
    // Keep answering's lookup: the starter's task, one answering first.
    await waitFor(() =>
      expect(fakes.findTask).toHaveBeenCalledWith(
        expect.objectContaining({
          scopeFilters: [theirs],
          userId: "user-0",
          preferActive: true,
        }),
      ),
    );
    // None found: the server would bind a new one to user-1, so none is saved.
    await waitFor(() =>
      expect(fakes.snackbar).toHaveBeenCalledWith(
        OTHERS_ANNOTATIONS,
        expect.objectContaining({ variant: "error" }),
      ),
    );
    expect(fakes.createTask).not.toHaveBeenCalled();
  });

  it("shows Live for a pending live task too", async () => {
    fakes.findTask.mockResolvedValue({ id: "live-1", status: "pending" });
    render(wrapper()(runView(doneRun())));
    expect(await screen.findByText("Live")).toBeInTheDocument();
  });

  it("drops the Live dot once the live task is paused, or gone", async () => {
    const client = newClient();
    fakes.findTask.mockResolvedValue({ id: "live-1", status: "running" });
    render(wrapper({ client })(runView(doneRun())));
    await screen.findByText("Live");

    fakes.findTask.mockResolvedValue({ id: "live-1", status: "paused" });
    await lookAgain(client);
    await waitFor(() => expect(screen.queryByText("Live")).toBeNull());

    fakes.findTask.mockResolvedValue({ id: "live-1", status: "running" });
    await lookAgain(client);
    await screen.findByText("Live");

    fakes.findTask.mockResolvedValue(undefined);
    await lookAgain(client);
    await waitFor(() => expect(screen.queryByText("Live")).toBeNull());
  });

  it("shows no Live dot when the lookup fails", async () => {
    const client = newClient();
    fakes.findTask.mockRejectedValue(new Error("lookup failed"));
    render(wrapper({ client })(runView(doneRun())));
    await waitFor(() => expect(liveQuery(client)?.state.status).toBe("error"));
    expect(screen.queryByText("Live")).toBeNull();
  });

  // The design keeps Keep answering in the run's ⋯ (ask.js:712), with a
  // toast saying where the eval is saved, and Stop on the same item.
  it("keeps answering from the run's ⋯, then shows Live and says where the eval is", async () => {
    const TASK = "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b";
    fakes.findTask
      // The header's first lookup, then Keep answering's duplicate check.
      .mockResolvedValueOnce(undefined)
      .mockResolvedValueOnce(undefined)
      .mockResolvedValue({ id: TASK, status: "pending" });
    fakes.createTask.mockResolvedValue({ id: TASK });
    render(wrapper()(runView(doneRun())));
    await waitFor(() => expect(fakes.findTask).toHaveBeenCalledTimes(1));
    expect(screen.queryByText("Live")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Keep answering new traces" }),
    ).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Keep answering" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Keep answering new traces?",
    });
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Keep answering" }),
    );
    await waitFor(() => expect(fakes.createTask).toHaveBeenCalledTimes(1));
    expect(await screen.findByText("Live")).toBeInTheDocument();
    expect(fakes.snackbar).toHaveBeenCalledWith(
      "Keeps answering every new trace. Saved as the eval “Was the issue resolved?” in Evals › Instant eval; this run shows a live dot.",
      expect.objectContaining({ variant: "success" }),
    );
  });

  it("looks for a session run's live task among the live tasks", async () => {
    fakes.findTask.mockResolvedValue({
      id: "live-s",
      status: "running",
    });
    render(wrapper()(runView(doneRun({ unit: "sessions" }))));
    expect(await screen.findByText("Live")).toBeInTheDocument();
    expect(fakes.findTask.mock.calls[0][0]).toMatchObject({
      projectId: "project-1",
      unit: "sessions",
      items: [expect.objectContaining({ configId: CONFIG })],
    });
  });

  it("stops answering new sessions from the same item", async () => {
    fakes.findTask
      .mockResolvedValueOnce({ id: "live-s", status: "running" })
      .mockResolvedValue({ id: "live-s", status: "paused" });
    fakes.stop.mockResolvedValue({});
    render(wrapper()(runView(doneRun({ unit: "sessions" }))));
    await screen.findByText("Live");
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Stop answering new sessions" }),
    );
    await waitFor(() => expect(fakes.stop).toHaveBeenCalledWith("live-s"));
    await waitFor(() => expect(screen.queryByText("Live")).toBeNull());
    expect(fakes.snackbar).toHaveBeenCalledWith(
      "Stopped. New sessions are no longer answered. The answers so far stay here.",
      { variant: "success" },
    );
  });
});

describe("a hub Ask run finishing", () => {
  it("toasts once when a run seen answering is done", () => {
    const wrap = wrapper();
    const view = render(wrap(runView(runOf())));
    expect(fakes.snackbar).not.toHaveBeenCalled();
    view.rerender(wrap(runView(doneRun())));
    expect(fakes.snackbar).toHaveBeenCalledTimes(1);
    expect(fakes.snackbar).toHaveBeenCalledWith(
      "“Was the issue resolved?” · 10 traces answered",
      { variant: "success" },
    );
    view.rerender(wrap(runView(doneRun())));
    expect(fakes.snackbar).toHaveBeenCalledTimes(1);
  });

  it("doesn't toast for a run that finished with nothing answered", () => {
    const wrap = wrapper();
    const view = render(wrap(runView(runOf())));
    view.rerender(wrap(runView(doneRun({ answered: 0 }))));
    expect(fakes.snackbar).not.toHaveBeenCalled();
  });

  it("doesn't toast for a run opened already done", () => {
    const wrap = wrapper();
    const view = render(wrap(runView(runOf({ status: "loading" }))));
    view.rerender(wrap(runView(doneRun())));
    expect(fakes.snackbar).not.toHaveBeenCalled();
  });

  it("toasts once for a run started here that is done when first read", () => {
    const wrap = wrapper();
    const started = doneRun({ taskId: "task-started-here" });
    const view = render(wrap(runView(started, { launched: true })));
    expect(fakes.snackbar).toHaveBeenCalledTimes(1);
    expect(fakes.snackbar).toHaveBeenCalledWith(
      "“Was the issue resolved?” · 10 traces answered",
      { variant: "success" },
    );
    view.rerender(wrap(runView(started, { launched: true })));
    view.unmount();
    // Opened again in the same visit: said once already.
    render(wrap(runView(started, { launched: true })));
    expect(fakes.snackbar).toHaveBeenCalledTimes(1);
  });

  it("stays silent for a History entry done when first read", () => {
    render(wrapper()(runView(doneRun({ taskId: "task-from-history" }))));
    expect(fakes.snackbar).not.toHaveBeenCalled();
  });

  it("doesn't toast on Observe", () => {
    const wrap = wrapper({ hub: false });
    const view = render(wrap(runView(runOf())));
    view.rerender(wrap(runView(doneRun())));
    expect(fakes.snackbar).not.toHaveBeenCalled();
  });
});

const composer = (props = {}) => (
  <AskComposer
    projectId="project-1"
    unit="sessions"
    scope={{ filters: [], dateOption: "7D" }}
    onScopeChange={() => {}}
    onAsk={() => {}}
    {...props}
  />
);

// The hub's button reads "Ask" once counted; Observe's names what it reads.
const OBSERVE_ASK = "Ask Jev about 4 sessions";
const askButton = async (name = "Ask") => {
  const ask = await screen.findByRole("button", { name });
  await waitFor(() => expect(ask).toBeEnabled());
  return ask;
};

describe("the hub Ask button", () => {
  it("looks disabled until a question exists, and says so when pressed", async () => {
    const onAsk = vi.fn();
    render(wrapper()(composer({ onAsk })));
    const ask = await askButton();
    expect(ask).toHaveAttribute("aria-disabled", "true");
    ask.focus();
    fireEvent.click(ask);
    expect(fakes.snackbar).toHaveBeenCalledWith("Write a question first", {
      variant: "info",
    });
    expect(screen.getByRole("textbox", { name: "Question 1" })).toHaveFocus();
    expect(onAsk).not.toHaveBeenCalled();
  });

  it("puts what Ask reads and saves in a tooltip, not a line under it", async () => {
    render(wrapper()(composer()));
    const ask = await askButton();
    expect(screen.queryByText(/Each question is saved/)).toBeNull();
    fireEvent.mouseOver(ask);
    const tip = await screen.findByRole("tooltip");
    expect(
      within(tip).getByText("Saved as a reusable Jev evaluator"),
    ).toBeInTheDocument();
    expect(
      within(tip).getByText("Reads 4 sessions · about 10 s"),
    ).toBeInTheDocument();
  });

  it("says a user question's sessions are a bound in its tooltip", async () => {
    fakes.estimate.mockResolvedValue({
      ...ESTIMATE,
      sessions_per_user: 5,
      choices: [{ ...ESTIMATE.choices[0], rows_to_read: 20 }],
    });
    render(wrapper()(composer({ unit: "users" })));
    const ask = await askButton();
    fireEvent.mouseOver(ask);
    const tip = await screen.findByRole("tooltip");
    expect(
      within(tip).getByText(
        "Reads up to 20 sessions (5 per user) · about 10 s",
      ),
    ).toBeInTheDocument();
    expect(within(tip).queryByText(/^20 sessions/)).toBeNull();
  });

  it("lets a Viewer reach Ask by keyboard and hear why it can't run", async () => {
    const user = userEvent.setup();
    const onAsk = vi.fn();
    render(
      wrapper({ role: "workspace_viewer" })(
        composer({
          onAsk,
          initialQuestions: [
            {
              question: "Was the issue resolved?",
              answerType: "yes_no",
              categories: [],
              definitions: {},
            },
          ],
        }),
      ),
    );
    const ask = await askButton();
    expect(ask).toHaveAttribute("aria-disabled", "true");
    expect(ask).toHaveAccessibleDescription(VIEWER_CANT_RUN);
    // In the tab order, not only focusable by script.
    expect(ask).not.toHaveAttribute("tabindex", "-1");
    ask.focus();
    expect(ask).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(fakes.snackbar).toHaveBeenCalledWith(VIEWER_CANT_RUN, {
      variant: "info",
    });
    expect(onAsk).not.toHaveBeenCalled();
  });

  it("asks for a second label on a Categories question", async () => {
    const onAsk = vi.fn();
    render(
      wrapper()(
        composer({
          onAsk,
          initialQuestions: [
            {
              question: "Which plan is this about?",
              answerType: "category",
              categories: ["Pro"],
              definitions: {},
            },
          ],
        }),
      ),
    );
    const ask = await askButton();
    expect(ask).not.toHaveAttribute("aria-disabled");
    fireEvent.click(ask);
    expect(fakes.snackbar).toHaveBeenCalledTimes(1);
    expect(fakes.snackbar).toHaveBeenCalledWith(
      "A Categories question needs at least 2 labels",
      { variant: "info" },
    );
    expect(onAsk).not.toHaveBeenCalled();
  });

  it("asks a written question with no toast", async () => {
    const onAsk = vi.fn();
    render(
      wrapper()(
        composer({
          onAsk,
          initialQuestions: [
            {
              question: "Was the issue resolved?",
              answerType: "yes_no",
              categories: [],
              definitions: {},
            },
          ],
        }),
      ),
    );
    const ask = await askButton();
    expect(ask).toHaveClass("MuiButton-containedPrimary");
    fireEvent.click(ask);
    expect(onAsk).toHaveBeenCalledTimes(1);
    expect(fakes.snackbar).not.toHaveBeenCalled();
  });

  it("leaves the Observe Ask button as it was", async () => {
    const onAsk = vi.fn();
    render(wrapper({ hub: false })(composer({ onAsk })));
    const ask = await askButton(OBSERVE_ASK);
    expect(ask).not.toHaveAttribute("aria-disabled");
    expect(screen.getByText(/Each question is saved/)).toBeInTheDocument();
    fireEvent.click(ask);
    expect(fakes.snackbar).not.toHaveBeenCalled();
    expect(onAsk).not.toHaveBeenCalled();
  });
});

describe("a hub Ask with nothing to read", () => {
  const NONE = {
    ...ESTIMATE,
    population: 0,
    rows_to_read: 0,
    choices: [{ ...ESTIMATE.choices[0], rows_to_read: 0 }],
  };
  const settled = () => screen.findByText(/No sessions match this date range/);
  // The size choices' place under the count, as laid out.
  const choicesPlace = () =>
    getComputedStyle(screen.getByTestId("scope-choices")).display;

  it("names no count or time on Ask, and says why in its tooltip", async () => {
    fakes.estimate.mockResolvedValue(NONE);
    render(wrapper()(composer()));
    await settled();
    const ask = screen.getByRole("button", { name: "Ask" });
    expect(ask).toBeDisabled();
    expect(screen.queryByRole("button", { name: /about 0/ })).toBeNull();
    // The disabled button's wrapper takes the hover.
    fireEvent.mouseOver(ask.parentElement);
    const tip = await screen.findByRole("tooltip");
    expect(within(tip).getByText("No sessions to read")).toBeInTheDocument();
    expect(within(tip).queryByText(/Reads|about \d+ s/)).toBeNull();
  });

  it("keeps no empty place for size choices that won't come", async () => {
    fakes.estimate.mockResolvedValue(NONE);
    render(wrapper()(composer()));
    await settled();
    expect(
      screen.queryByRole("radiogroup", { name: "How many to read" }),
    ).toBeNull();
    expect(choicesPlace()).toBe("none");
  });

  it("doesn't open the place again while another date is counted", async () => {
    fakes.estimate.mockResolvedValue(NONE);
    const wrap = wrapper();
    const view = render(wrap(composer()));
    await settled();
    // The next count never lands: the 0 stays on screen while it is read.
    fakes.estimate.mockImplementation(() => new Promise(() => {}));
    view.rerender(
      wrap(composer({ scope: { filters: [], dateOption: "30D" } })),
    );
    await waitFor(() =>
      expect(fakes.estimate).toHaveBeenLastCalledWith(
        expect.objectContaining({ datePreset: "30D" }),
      ),
    );
    expect(choicesPlace()).toBe("none");
    expect(
      screen.queryByRole("button", { name: /about 0 sessions/ }),
    ).toBeNull();
  });

  it("keeps the size choices' place while the view is counted", async () => {
    fakes.estimate.mockImplementation(() => new Promise(() => {}));
    render(wrapper()(composer()));
    expect(
      await screen.findByTestId("scope-choices-loading"),
    ).toBeInTheDocument();
    expect(choicesPlace()).toBe("grid");
  });

  it("leaves the Observe composer as it was", async () => {
    fakes.estimate.mockResolvedValue(NONE);
    render(wrapper({ hub: false })(composer()));
    await settled();
    expect(
      screen.getByRole("button", { name: "Ask Jev about 0 sessions" }),
    ).toBeDisabled();
    expect(choicesPlace()).toBe("grid");
  });
});

describe("a hub Ask handed over from a topic", () => {
  const TOPIC_PAGE = "/dashboard/insights/project-1/topics/lens-1/topic-1";
  const seed = {
    unit: "sessions",
    label: "Refund status",
    source: "Topics",
    back: {
      label: "Back to topic",
      href: TOPIC_PAGE,
      from: "From topic: Refund status",
    },
  };

  it("says where it came from, with a link back to the topic", async () => {
    render(wrapper()(composer({ seed })));
    await askButton();
    expect(screen.getByText("From topic: Refund status")).toBeInTheDocument();
    const link = screen.getByRole("link", { name: "Back to topic" });
    expect(link).toHaveAttribute("href", TOPIC_PAGE);
    expect(screen.queryByLabelText("How the question was written")).toBeNull();
  });

  it("says in its ⓘ that the question was written from the root cause", async () => {
    render(
      wrapper()(composer({ seed: { ...seed, writtenFrom: "root_cause" } })),
    );
    await askButton();
    fireEvent.mouseOver(screen.getByLabelText("How the question was written"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "The question was written from this topic’s root cause. Edit it freely.",
    );
  });

  it("offers no way back that leaves the app", async () => {
    const away = { ...seed.back, href: "https://example.com/topic" };
    render(wrapper()(composer({ seed: { ...seed, back: away } })));
    await askButton();
    expect(screen.queryByText("From topic: Refund status")).toBeNull();
    expect(screen.queryByRole("link", { name: "Back to topic" })).toBeNull();
  });

  it("leaves the Observe composer without it", async () => {
    render(wrapper({ hub: false })(composer({ seed })));
    await askButton(OBSERVE_ASK);
    expect(screen.queryByText("From topic: Refund status")).toBeNull();
    expect(screen.queryByRole("link", { name: "Back to topic" })).toBeNull();
  });
});

// Every CSS rule emotion wrote for the element's own classes (jsdom does no
// layout, so the rules are what can be checked).
function rulesFor(element) {
  const names = Array.from(element.classList).map((name) => `.${name}`);
  return Array.from(document.styleSheets)
    .flatMap((sheet) => Array.from(sheet.cssRules, (rule) => rule.cssText))
    .filter((text) => names.some((name) => text.includes(name)));
}

const WRITTEN = [
  {
    question: "Was the issue resolved?",
    answerType: "yes_no",
    categories: [],
    definitions: {},
  },
];

describe("the hub composer", () => {
  it("labels the answer type 'Answer as', and a lone question 'Question'", async () => {
    render(wrapper()(composer()));
    await askButton();
    const panel = screen.getByTestId("ask-composer-panel");
    expect(
      within(panel).getByRole("group", { name: "Answer as" }),
    ).toBeInTheDocument();
    expect(within(panel).getByText("Question")).toBeInTheDocument();
    expect(within(panel).queryByText("Question 1")).toBeNull();
    // The box is still named for its place, as Observe's is.
    expect(
      within(panel).getByRole("textbox", { name: "Question 1" }),
    ).toBeInTheDocument();
  });

  it("numbers the questions once there are two", async () => {
    render(wrapper()(composer()));
    await askButton();
    fireEvent.click(
      screen.getByRole("button", { name: "Add another question" }),
    );
    // Both headed by their number now; the new one is named "Question 2".
    expect(
      screen.getByRole("textbox", { name: "Question 2" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Question 1")).toBeInTheDocument();
    expect(screen.getByText("Question 2")).toBeInTheDocument();
    expect(screen.getAllByRole("group", { name: "Answer as" })).toHaveLength(2);
  });

  it("holds the scope, the question and Reads in one panel, Ask under it", async () => {
    render(wrapper()(composer()));
    await askButton();
    const panel = screen.getByTestId("ask-composer-panel");
    expect(
      within(panel).getByText("4 sessions in the Sessions view"),
    ).toBeInTheDocument();
    expect(
      within(panel).getByRole("textbox", { name: "Question 1" }),
    ).toBeInTheDocument();
    expect(
      within(panel).getByRole("combobox", { name: /^Reads/ }),
    ).toBeInTheDocument();
    const actions = screen.getByTestId("ask-actions");
    expect(panel.contains(actions)).toBe(false);
    expect(
      panel.compareDocumentPosition(actions) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    // Inline under the panel, not pinned to the pane's bottom.
    const rules = rulesFor(actions).join("\n");
    expect(rules).not.toMatch(/position:\s*sticky/);
    expect(rules).not.toMatch(/margin-top:\s*auto/);
  });

  it("names what Jev reads 'Reads', its hint a hover away", async () => {
    render(wrapper()(composer()));
    await askButton();
    expect(screen.queryByText("Jev reads")).toBeNull();
    expect(screen.queryByRole("combobox", { name: /Jev reads/ })).toBeNull();
    const reads = screen.getByRole("combobox", { name: /^Reads/ });
    // No helper line under it.
    expect(
      reads
        .closest(".MuiFormControl-root")
        .querySelector(".MuiFormHelperText-root"),
    ).toBeNull();
  });

  it("offers no example or recent question chips", async () => {
    fakes.saved = [
      {
        configId: "saved-1",
        question: "Did the agent apologise?",
        answerType: "yes_no",
        labels: ["Yes", "No"],
        reads: "transcript",
      },
    ];
    render(wrapper()(composer()));
    await askButton();
    expect(screen.queryByText("Try one")).toBeNull();
    expect(screen.queryByText("Recent questions")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Did the agent apologise?" }),
    ).toBeNull();
  });

  it("says how many questions one pass takes in a tooltip, not a caption", async () => {
    render(wrapper()(composer()));
    await askButton();
    expect(screen.queryByText(/Up to 5 in one pass/)).toBeNull();
    fireEvent.mouseOver(
      screen.getByRole("button", { name: "Add another question" }),
    );
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Up to 5 in one pass",
    );
  });

  it("names Jev only in the title's ⓘ", async () => {
    render(wrapper()(composer()));
    await askButton();
    expect(
      screen.getByRole("heading", { name: "Ask about these sessions" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Jev answers your question/)).toBeNull();
    fireEvent.mouseOver(screen.getByLabelText("About Ask"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Scores each session with your question. Jev, Future AGI's AI reviewer, answers it for a sample or every one; first answers land in seconds. To find the reasons behind a number, use the Insights tab.",
    );
  });

  it("leaves the Observe composer as it was", async () => {
    fakes.saved = [
      {
        configId: "saved-1",
        question: "Did the agent apologise?",
        answerType: "yes_no",
        labels: ["Yes", "No"],
        reads: "transcript",
      },
    ];
    render(wrapper({ hub: false })(composer()));
    await askButton(OBSERVE_ASK);
    expect(screen.queryByTestId("ask-composer-panel")).toBeNull();
    expect(screen.getByText("Try one")).toBeInTheDocument();
    expect(screen.getByText("Recent questions")).toBeInTheDocument();
    expect(screen.getByText("Up to 5 in one pass")).toBeInTheDocument();
    expect(
      screen.getByRole("combobox", { name: /Jev reads/ }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("group", { name: "Answer type for question 1" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Answer as")).toBeNull();
    const rules = rulesFor(screen.getByTestId("ask-actions")).join("\n");
    expect(rules).toMatch(/position:\s*sticky/);
  });
});

// A view of 20,000 sessions, billed: a sample of 1,000 by default.
const BIG = {
  ...ESTIMATE,
  population: 20000,
  rows_to_read: 1000,
  default_sample_size: 1000,
  credits_per_answer: 0.06,
  seconds_estimate: 210,
  choices: [
    ...[500, 1000, 2000, 5000].map((size) => ({
      sample_size: size,
      rows_to_read: size,
      seconds_estimate: size === 1000 ? 210 : 10 + size / 5,
      needs_confirm: false,
      allowed: true,
    })),
    {
      sample_size: null,
      rows_to_read: 20000,
      seconds_estimate: 4010,
      needs_confirm: true,
      allowed: true,
    },
  ],
};

describe("the hub composer's size choices", () => {
  const radios = async () => {
    const group = await screen.findByRole("radiogroup", {
      name: "How many to read",
    });
    return within(group).getAllByRole("radio");
  };

  it("offers every one first, then a random sample, each with its short cost", async () => {
    fakes.estimate.mockResolvedValue(BIG);
    render(wrapper()(composer({ initialQuestions: WRITTEN })));
    const [every, sample] = await radios();
    expect(every).toHaveAccessibleName("Every one of the 20,000");
    expect(sample).toHaveAccessibleName("A random sample of 1,000");
    expect(sample).toHaveAttribute("aria-checked", "true");
    expect(within(sample).getByTestId("choice-cost")).toHaveTextContent(
      "~60 credits · ~4 min",
    );
    expect(within(every).getByTestId("choice-cost")).toHaveTextContent(
      "~1,200 credits · ~1 h 7 min",
    );
    // The long line is the ⓘ's; the confirm note stays in sight.
    expect(screen.queryByText(/^Reads 1,000 sessions/)).toBeNull();
    expect(
      screen.getByText("You confirm the credits before it starts."),
    ).toBeInTheDocument();
    fireEvent.mouseOver(
      within(sample).getByLabelText("What this choice reads"),
    );
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Reads 1,000 sessions · about 60 credits · about 4 min. Picked at random; the same rows each time.",
    );
  });

  it("keeps Observe's cards, a sample first", async () => {
    fakes.estimate.mockResolvedValue(BIG);
    render(wrapper({ hub: false })(composer({ initialQuestions: WRITTEN })));
    const [sample, every] = await radios();
    expect(sample).toHaveAccessibleName(/^A sample of 1,000/);
    expect(every).toHaveAccessibleName(/^All 20,000/);
    expect(screen.queryByTestId("choice-cost")).toBeNull();
  });

  it("asks to read every row past the cap in a drawer, offering 1,000", async () => {
    fakes.estimate.mockResolvedValue(BIG);
    const onAsk = vi.fn();
    render(wrapper()(composer({ initialQuestions: WRITTEN, onAsk })));
    const [every] = await radios();
    fireEvent.click(every);
    fireEvent.click(await askButton());
    const drawer = await screen.findByRole("dialog", {
      name: "Read all 20,000 sessions?",
    });
    expect(
      within(drawer).getByText("Above the 5,000-row cap for one question"),
    ).toBeInTheDocument();
    expect(
      within(drawer).getByText(/^Reads every one of the 20,000/),
    ).toHaveTextContent("That is about 1,200 credits");
    expect(
      within(drawer).getByText(/keep coming in the background if you leave/),
    ).toHaveTextContent("A random sample of 1,000 gives the same shares");
    expect(onAsk).not.toHaveBeenCalled();
    fireEvent.click(
      within(drawer).getByRole("button", { name: "Read a sample of 1,000" }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog", { name: /Read all/ })).toBeNull(),
    );
    const [, sample] = await radios();
    expect(sample).toHaveAttribute("aria-checked", "true");
    expect(fakes.snackbar).toHaveBeenCalledWith(
      "Switched to a random sample of 1,000.",
      expect.anything(),
    );

    fireEvent.click((await radios())[0]);
    fireEvent.click(await askButton());
    const again = await screen.findByRole("dialog", {
      name: "Read all 20,000 sessions?",
    });
    fireEvent.click(
      within(again).getByRole("button", { name: "Read all 20,000" }),
    );
    expect(onAsk).toHaveBeenCalledWith(
      expect.objectContaining({ confirm: true, sampleSize: null }),
    );
  });
});

describe("a hub Ask on a topic", () => {
  const TOPIC = {
    lens: "want",
    topic_id: "topic-1",
    name: "Refund status",
    total: 12480,
  };
  const WINDOW = ["2026-11-13T00:00:00.000Z", "2026-11-20T00:00:00.000Z"];
  const topicScope = {
    filters: [],
    dateOption: "7D",
    window: WINDOW,
    label: "Refund status",
    topic: TOPIC,
  };
  const TOPIC_ESTIMATE = {
    ...BIG,
    population: 12480,
    choices: [
      ...BIG.choices.slice(0, 4),
      { ...BIG.choices[4], rows_to_read: 12480, seconds_estimate: 2506 },
    ],
  };

  it("counts every session of the topic in the date range, a sample of 1,000 by default", async () => {
    fakes.estimate.mockResolvedValue(TOPIC_ESTIMATE);
    const onAsk = vi.fn();
    render(
      wrapper()(
        composer({ scope: topicScope, onAsk, initialQuestions: WRITTEN }),
      ),
    );
    expect(
      await screen.findByText("12,480 sessions in Refund status"),
    ).toBeInTheDocument();
    expect(fakes.estimate).toHaveBeenCalledWith(
      expect.objectContaining({
        topic: { lens: "want", topic_id: "topic-1" },
        ids: undefined,
        datePreset: "7D",
      }),
    );
    const group = screen.getByRole("radiogroup", { name: "How many to read" });
    const [every, sample] = within(group).getAllByRole("radio");
    expect(every).toHaveAccessibleName("Every one of the 12,480");
    expect(sample).toHaveAccessibleName("A random sample of 1,000");
    expect(sample).toHaveAttribute("aria-checked", "true");
    // The date and the filters stay editable: the scope's own Filter
    // narrows the topic's sessions too.
    expect(screen.getByRole("button", { name: "Past 7D" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Filter" })).toBeInTheDocument();
    fireEvent.mouseOver(screen.getByLabelText("What this counts"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Every session Topics put in this topic, in this date range.",
    );

    fireEvent.click(await askButton());
    expect(onAsk).toHaveBeenCalledWith(
      expect.objectContaining({
        topic: TOPIC,
        ids: null,
        sampleSize: 1000,
        label: "Refund status",
      }),
    );
  });

  it("keeps the topic when the date changes", async () => {
    fakes.estimate.mockResolvedValue(TOPIC_ESTIMATE);
    const onScopeChange = vi.fn();
    render(wrapper()(composer({ scope: topicScope, onScopeChange })));
    await screen.findByText("12,480 sessions in Refund status");
    fireEvent.click(screen.getByRole("button", { name: "Past 7D" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Past 30D" }));
    expect(onScopeChange).toHaveBeenCalledWith(
      expect.objectContaining({
        dateOption: "30D",
        topic: TOPIC,
        label: "Refund status",
      }),
    );
  });

  it("counts each date range in the date menu while it is open", async () => {
    const counts = { Today: 120, Yesterday: 340, "7D": 1820, "30D": 7400 };
    fakes.estimate.mockImplementation(async ({ datePreset }) => ({
      ...ESTIMATE,
      population: counts[datePreset],
    }));
    render(wrapper()(composer()));
    await screen.findByText(/1,820 sessions in the Sessions view/);
    const before = fakes.estimate.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: "Past 7D" }));
    expect(
      await screen.findByRole("menuitem", { name: "Past 30D, 7,400" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Today, 120" }),
    ).toBeInTheDocument();
    const asked = fakes.estimate.mock.calls.slice(before);
    expect(asked.map(([args]) => args.datePreset)).toEqual(
      expect.arrayContaining(["Today", "7D", "30D"]),
    );
  });

  // A topic is read by its date range alone, so nothing it says points to a
  // filter the bar doesn't offer.
  it("says a topic's date range holds none, without naming filters", async () => {
    fakes.estimate.mockResolvedValue({
      ...ESTIMATE,
      population: 0,
      rows_to_read: 0,
      choices: [{ ...ESTIMATE.choices[0], rows_to_read: 0 }],
    });
    render(wrapper()(composer({ scope: topicScope })));
    expect(
      await screen.findByText(
        "Topics put no sessions in Refund status in this date range. Widen the date range.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/remove a filter/)).toBeNull();
  });

  // A topic's scope has its own Filter too, so either narrows it.
  it("asks for a narrower date range or filters when every one is past a run's limit", async () => {
    fakes.estimate.mockResolvedValue({ ...TOPIC_ESTIMATE, max_rows: 10000 });
    render(
      wrapper()(composer({ scope: topicScope, initialQuestions: WRITTEN })),
    );
    expect(
      await screen.findByText(
        "Over the 10,000-row limit for one run. Read a sample, or narrow the date range or filters.",
      ),
    ).toBeInTheDocument();
  });

  it("says why the server won't count the topic, in its words", async () => {
    fakes.estimate.mockRejectedValue({
      status: false,
      code: "topic_unit_mismatch",
      message: "This topic counts calls; ask about calls.",
      result: "This topic counts calls; ask about calls.",
      statusCode: 400,
    });
    render(wrapper()(composer({ scope: topicScope })));
    expect(
      await screen.findByText("This topic counts calls; ask about calls."),
    ).toBeInTheDocument();
    // Asked once: the refusal stands, so there is nothing to retry.
    expect(fakes.estimate).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByText(/in that view/)).toBeNull();
  });

  it("says Topics is off when the server says so", async () => {
    fakes.estimate.mockRejectedValue({
      status: false,
      code: "topics_off",
      message: "Topics isn't on.",
      statusCode: 404,
    });
    render(wrapper()(composer({ scope: topicScope })));
    expect(await screen.findByText("Topics isn't on.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("names the topic, with a retry, when its count fails otherwise", async () => {
    fakes.estimate.mockRejectedValue(new Error("count failed"));
    render(wrapper()(composer({ scope: topicScope })));
    // The count is retried once before it fails.
    expect(
      await screen.findByText(
        "The sessions in Refund status couldn't be counted.",
        { exact: false },
        { timeout: 4000 },
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.queryByText(/in that view/)).toBeNull();
  });
});
