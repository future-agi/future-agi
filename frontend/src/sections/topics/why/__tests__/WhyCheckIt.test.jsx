import React from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import axios from "src/utils/axios";

const state = vi.hoisted(() => ({ query: null, checkListed: true }));
const CHECK_PATH = "/tracer/why/check/";

// The topic check's route as the regenerated API contract lists it, or,
// with `checkListed` false, as a contract from before it.
vi.mock("src/api/contracts/api-surface", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    isContractedApiPath: (template) =>
      template === "/tracer/why/check/"
        ? state.checkListed
        : actual.isContractedApiPath(template),
    apiPath: (template, params) =>
      template === "/tracer/why/check/" && state.checkListed
        ? template
        : actual.apiPath(template, params),
  };
});

vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false }),
}));
vi.mock("src/components/snackbar", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("../whyApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useWhyExplanation: () => state.query,
}));

import { enqueueSnackbar } from "src/components/snackbar";
import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import {
  checkItRequest,
  checkItText,
  eventById,
  isMarkedChange,
} from "../whyApi";
import ChipPopover from "../ChipPopover";
import WhyPage from "../WhyPage";
import {
  MODEL_EVENT,
  PROMPT_CAUSE_SOURCES,
  breakdownExplanation,
  explanation,
} from "./whyFixtures";

// "Check it" on a change nobody settled: the same-days check for that one
// change, run from its chip's popover.

const theme = createTheme({ palette: palette("light") });
const URL = "/dashboard/insights/p1/reports/why/e1";

const loaded = (data) => ({
  data,
  error: null,
  isError: false,
  isPending: false,
  refetch: vi.fn(),
});

const newClient = () =>
  new QueryClient({ defaultOptions: { queries: { retry: false } } });

const renderPage = () =>
  render(
    <QueryClientProvider client={newClient()}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[URL]}>
          <Routes>
            <Route
              path="/dashboard/insights/:observeId/reports/why/:explanationId"
              element={<WhyPage />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );

// The model change nobody checked.
const unchecked = () =>
  breakdownExplanation({
    result: {
      sources: PROMPT_CAUSE_SOURCES.map((s) =>
        s.source === "model"
          ? {
              ...s,
              state: "not_tested",
              word: "claude-haiku-5-5, Nov 26, not checked",
            }
          : s,
      ),
    },
  });

let post;

beforeEach(() => {
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
  vi.mocked(enqueueSnackbar).mockClear();
  state.checkListed = true;
  post = vi.spyOn(axios, "post");
});

afterEach(() => {
  post.mockRestore();
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

describe("Check it", () => {
  it("runs the change's same-days check and shows its answer", async () => {
    post.mockResolvedValue({
      data: {
        status: true,
        result: {
          with: { value: 60, n: 240 },
          without: { value: 61, n: 980 },
          days: 4,
        },
      },
    });
    state.query = loaded(unchecked());
    renderPage();
    fireEvent.click(
      screen.getByRole("button", { name: "Model & provider, Possible" }),
    );
    const popover = screen.getByTestId("why-chip-popover");
    const button = within(popover).getByRole("button", { name: "Check it" });
    expect(button).toBeEnabled();
    fireEvent.click(button);
    const body = checkItRequest(
      unchecked(),
      eventById(unchecked().result, MODEL_EVENT),
    );
    expect(post).toHaveBeenCalledWith(
      expect.stringContaining("/tracer/why/compare/"),
      body,
    );
    const answer = "With it 60% vs without 61%, same days, 240 vs 980 traces.";
    expect(
      await within(popover).findByTestId("why-check-it-result"),
    ).toHaveTextContent(answer);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      `Same-day check done. ${answer}`,
      { variant: "success" },
    );
  });

  it("says when the check could not run", async () => {
    post.mockRejectedValue(new Error("down"));
    state.query = loaded(unchecked());
    renderPage();
    fireEvent.click(
      screen.getByRole("button", { name: "Model & provider, Possible" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Check it" }));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(expect.any(String), {
        variant: "error",
      }),
    );
    expect(screen.queryByTestId("why-check-it-result")).toBeNull();
  });

  it("stays disabled for a change the run does not split traces by", () => {
    const data = unchecked();
    const result = {
      ...data.result,
      events: data.result.events.map((e) =>
        e.id === MODEL_EVENT ? { ...e, splits_traces: false } : e,
      ),
    };
    state.query = loaded({ ...data, result });
    renderPage();
    fireEvent.click(
      screen.getByRole("button", { name: "Model & provider, Possible" }),
    );
    const popover = screen.getByTestId("why-chip-popover");
    const button = within(popover).getByRole("button", { name: "Check it" });
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(post).not.toHaveBeenCalled();
  });
});

describe("checkItRequest", () => {
  const event = () => eventById(explanation().result, MODEL_EVENT);

  it("compares the change over the days the run compares a change on", () => {
    const body = checkItRequest(explanation(), event());
    expect(body).toMatchObject({
      project_id: "p1",
      metric: { type: "eval_metric" },
      candidate: { kind: "model", value: String(event().ref) },
    });
    // From 3 days before it landed, within the window, to a week after the
    // start, within the window.
    const at = Date.parse(event().at);
    const start = Date.parse(explanation().request.window.start);
    expect(Date.parse(body.start)).toBe(
      Math.max(start, at - 3 * 24 * 3600 * 1000),
    );
    expect(Date.parse(body.end)).toBeLessThanOrEqual(
      Date.parse(explanation().request.window.end),
    );
  });

  it("asks the server to read a topic's sessions for the change", () => {
    const base = explanation();
    const topic = {
      ...base,
      request: {
        ...base.request,
        metric: { type: "topic_measure", id: "resolution_rate" },
      },
    };
    // The explanation and the change: the server reads the topic's
    // sessions over the days the run compares a change on.
    expect(checkItRequest(topic, event())).toEqual({
      explanation_id: "e1",
      event_id: MODEL_EVENT,
    });
    const release = { ...event(), kind: "agent", id: "agent:1" };
    expect(checkItRequest(topic, release)).toEqual({
      explanation_id: "e1",
      event_id: "agent:1",
    });
    // A saved report's sample is not the topic's sessions; a lane the
    // sessions do not record is not split by.
    const sample = {
      ...topic,
      request: {
        ...topic.request,
        metric: { ...topic.request.metric, run_id: "r1" },
      },
    };
    expect(checkItRequest(sample, event())).toBeNull();
    expect(checkItRequest(topic, { ...event(), kind: "kb" })).toBeNull();
    expect(checkItRequest({ ...topic, id: null }, event())).toBeNull();
  });

  it("runs nothing for a prompt or model someone marked by hand on a topic", () => {
    const base = explanation();
    const topic = {
      ...base,
      request: {
        ...base.request,
        metric: { type: "topic_measure", id: "resolution_rate" },
      },
    };
    // The server answers 400 "cannot be compared on the same days" for one:
    // no session records a marked change.
    const marked = {
      ...event(),
      id: "model:marked-22f0bd59:20261215T1000",
      origin: "from marked changes",
    };
    expect(isMarkedChange(marked)).toBe(true);
    expect(checkItRequest(topic, marked)).toBeNull();
    // A release marker is the agent lane's own, and is checked.
    const release = { ...marked, kind: "agent", id: "agent:marked-1:x" };
    expect(isMarkedChange(release)).toBe(false);
    expect(checkItRequest(topic, release)).not.toBeNull();
  });

  // The explanation on another metric, with the compare stage's reason.
  const onMetric = (metric, compareReason) => {
    const base = explanation();
    return {
      ...base,
      request: { ...base.request, metric },
      result: { ...base.result, compare_reason: compareReason },
    };
  };

  it("runs nothing when the run found the metric not comparable", () => {
    const latency = onMetric(
      { type: "system_metric", id: "latency_p95" },
      "metric_not_supported",
    );
    expect(checkItRequest(latency, event())).toBeNull();
    const errors = onMetric({ type: "system_metric", id: "error_rate" }, null);
    expect(checkItRequest(errors, event())).toMatchObject({
      project_id: "p1",
      metric: { type: "system_metric", id: "error_rate" },
      candidate: { kind: "model", value: String(event().ref) },
    });
    const topic = onMetric(
      { type: "topic_measure", id: "resolution_rate" },
      "metric_not_supported",
    );
    expect(checkItRequest(topic, event())).toBeNull();
    const thumbs = onMetric(
      { type: "topic_measure", id: "thumbs_down_rate" },
      "metric_not_supported",
    );
    expect(checkItRequest(thumbs, event())).toBeNull();
  });

  it("runs nothing for a filtered scope or another lane", () => {
    const base = explanation();
    const filtered = {
      ...base,
      request: { ...base.request, scope: { filters: [{ key: "x" }] } },
    };
    expect(checkItRequest(filtered, event())).toBeNull();
    expect(checkItRequest(base, { ...event(), kind: "kb" })).toBeNull();
    expect(checkItRequest(base, null)).toBeNull();
  });

  it("runs nothing for a change the run does not split traces by", () => {
    const base = explanation();
    // A label removed from a version (no ramp) and a speech model: the
    // server marks neither as one the run splits traces by.
    const removal = {
      ...event(),
      kind: "prompt",
      id: "prompt:label-7",
      ref: "3f1c9a52-0000-4000-8000-000000000024",
      ramp: null,
      splits_traces: false,
    };
    const speech = {
      ...event(),
      diff: { part: "stt" },
      splits_traces: false,
    };
    expect(checkItRequest(base, removal)).toBeNull();
    expect(checkItRequest(base, speech)).toBeNull();
    // Without the server's mark nothing is assumed either.
    const unmarked = { ...event(), splits_traces: undefined };
    expect(checkItRequest(base, unmarked)).toBeNull();
  });

  it("words the answer, or says no day had both", () => {
    const found = {
      with: { value: 55, n: 1200 },
      without: { value: 91, n: 310 },
      days: 7,
    };
    expect(checkItText(found, "%")).toBe(
      "With it 55% vs without 91%, same days, 1,200 vs 310 traces.",
    );
    expect(checkItText({ with: { value: null }, without: {} })).toBe(
      "No day had traces with and without it.",
    );
    expect(
      checkItText(
        { with: { value: 60, n: 30 }, without: { value: 10, n: 30 }, days: 0 },
        "%",
      ),
    ).toBe("No day had traces with and without it.");
    expect(
      checkItText(
        { with: { value: 60, n: 30 }, without: { value: 10, n: 30 }, days: 0 },
        "%",
        "sessions",
      ),
    ).toBe("No day had sessions with and without it.");
    // A topic counts its sessions.
    expect(checkItText(found, "%", "sessions")).toBe(
      "With it 55% vs without 91%, same days, 1,200 vs 310 sessions.",
    );
  });
});

describe("Check it on a topic's measure", () => {
  // The topic's model change nobody checked.
  const topicUnchecked = () => {
    const base = unchecked();
    return {
      ...base,
      request: {
        ...base.request,
        metric: { type: "topic_measure", id: "resolution_rate" },
      },
    };
  };

  const renderChip = (data) =>
    render(
      <QueryClientProvider client={newClient()}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <ChipPopover
              anchorEl={document.body}
              source={{
                lane: "model",
                state: "not_tested",
                eventId: MODEL_EVENT,
                word: "claude-haiku-5-5, Nov 26, not checked",
              }}
              explanation={data}
              onClose={() => {}}
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );

  it("reads the topic's sessions with and without the change", async () => {
    post.mockResolvedValue({
      data: {
        status: true,
        result: {
          with: { value: 56, n: 10608 },
          without: { value: 92, n: 1872 },
          days: 7,
        },
      },
    });
    renderChip(topicUnchecked());
    const button = screen.getByRole("button", { name: "Check it" });
    expect(button).toBeEnabled();
    fireEvent.click(button);
    expect(post).toHaveBeenCalledWith(expect.stringContaining(CHECK_PATH), {
      explanation_id: "e1",
      event_id: MODEL_EVENT,
    });
    const answer =
      "With it 56% vs without 92%, same days, 10,608 vs 1,872 sessions.";
    const shown = await screen.findByTestId("why-check-it-result");
    expect(shown).toHaveTextContent(answer);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      `Same-day check done. ${answer}`,
      { variant: "success" },
    );
  });

  it("stays disabled on a saved report's sample, and says why", () => {
    const base = topicUnchecked();
    renderChip({
      ...base,
      request: {
        ...base.request,
        metric: { ...base.request.metric, run_id: "r1" },
      },
    });
    expect(screen.getByRole("button", { name: "Check it" })).toBeDisabled();
    expect(post).not.toHaveBeenCalled();
  });

  it("stays disabled until the API contract lists the check", () => {
    state.checkListed = false;
    renderChip(topicUnchecked());
    expect(screen.getByRole("button", { name: "Check it" })).toBeDisabled();
    const data = topicUnchecked();
    const model = eventById(data.result, MODEL_EVENT);
    expect(checkItRequest(data, model)).toBeNull();
    expect(post).not.toHaveBeenCalled();
  });

  it("stays disabled on a metric the run found not comparable, and says why", () => {
    const base = unchecked();
    renderChip({
      ...base,
      request: {
        ...base.request,
        metric: { type: "system_metric", id: "latency_p95" },
      },
      result: { ...base.result, compare_reason: "metric_not_supported" },
    });
    const button = screen.getByRole("button", { name: "Check it" });
    expect(button).toBeDisabled();
    expect(screen.getByTestId("why-check-it")).toHaveAttribute(
      "aria-label",
      "This number is not an average of its traces or sessions, so a change can't be compared on the same days.",
    );
    fireEvent.click(button);
    expect(post).not.toHaveBeenCalled();
  });
});
