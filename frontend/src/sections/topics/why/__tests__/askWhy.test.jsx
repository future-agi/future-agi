import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({
  flag: true,
  canRun: true,
  // The project's saved explanations, and each one's detail by id.
  saved: [],
  details: {},
}));

vi.mock("../whyExplainerFlag", async (importOriginal) => ({
  ...(await importOriginal()),
  useWhyExplainerFlag: () => ({ ready: true, enabled: state.flag }),
}));
vi.mock("src/sections/projects/runPermission", async (importOriginal) => ({
  ...(await importOriginal()),
  useCanStartRuns: () => state.canRun,
}));
vi.mock("../whyApi", async (importOriginal) => ({
  ...(await importOriginal()),
  startExplanation: vi.fn(),
  useWhyExplanation: (id) => ({ data: state.details[id] }),
}));
vi.mock("../whyList", async (importOriginal) => ({
  ...(await importOriginal()),
  useWhyExplanations: (projectId, { enabled = true } = {}) => ({
    data: enabled ? state.saved : undefined,
  }),
}));

import AskWhyLink from "../AskWhyLink";
import {
  askAnswered,
  askSinceWords,
  askStep,
  askStepWords,
  askWhyAnswer,
  isResolutionQuestion,
  resolutionAnswer,
  resolutionExplanationOf,
  sinceLevels,
} from "../askWhy";
import { startExplanation } from "../whyApi";

const theme = createTheme({ palette: palette("light") });
const CONFIG = "c1";

// Six days of three bins each; "No" is 10% of answers for three days, then
// `after` from the fourth day (Nov 27) on. Every bin has 20 answers.
function timeline(after = 0.4, perBin = 20) {
  const bins = [];
  for (let day = 0; day < 6; day += 1) {
    for (let hour = 0; hour < 3; hour += 1) {
      const share = day < 3 ? 0.1 : after;
      const no = Math.round(perBin * share);
      bins.push({
        t: new Date(Date.UTC(2026, 10, 24 + day, hour * 6)).toISOString(),
        n: perBin,
        counts: { [CONFIG]: { No: no, Yes: perBin - no, __error__: 3 } },
      });
    }
  }
  return { bin_ms: 6 * 3600 * 1000, bins };
}

describe("a step in an Ask answer's share", () => {
  it("finds the day the share stepped, past failures and skips", () => {
    const step = askStep(timeline(), CONFIG, "No");
    expect(step).toEqual({
      at: Date.UTC(2026, 10, 27),
      up: true,
      before: 0.1,
      after: 0.4,
    });
    expect(askStepWords("No", step)).toEqual({
      label: "Why “No” rose",
      tip: "Why did “No” go up on Nov 27?",
    });
  });

  it("reads bins timed in ms, as the run's summary sends them", () => {
    // GET /tracer/instant-eval/summary/ times each bin in ms, not ISO text.
    const sent = timeline();
    const inMs = {
      ...sent,
      bins: sent.bins.map((bin) => ({ ...bin, t: Date.parse(bin.t) })),
    };
    expect(askStep(inMs, CONFIG, "No")).toEqual(askStep(sent, CONFIG, "No"));
    expect(askStep(inMs, CONFIG, "No").at).toBe(Date.UTC(2026, 10, 27));
  });

  it("names a fall as one", () => {
    const step = askStep(timeline(0.0), CONFIG, "No");
    expect(step.up).toBe(false);
    expect(askStepWords("No", step).label).toBe("Why “No” fell");
  });

  it("finds none for a small move, or too few answers a side", () => {
    // Five points apart: under the 8 the link needs.
    expect(askStep(timeline(0.15), CONFIG, "No")).toBeNull();
    // Two answers a bin: 6 a day, never 30 on both sides of a day.
    expect(askStep(timeline(0.4, 2), CONFIG, "No")).toBeNull();
    expect(askStep(timeline(), "other", "No")).toBeNull();
    expect(askStep(null, CONFIG, "No")).toBeNull();
  });

  it("counts the rows that answered, leaving errors out", () => {
    // Six days of three bins of 20 answers (and 3 errors each).
    expect(askAnswered(timeline(), CONFIG)).toBe(360);
    expect(askAnswered(timeline(), "other")).toBe(0);
    expect(askAnswered(null, CONFIG)).toBe(0);
  });

  it("asks about the answer in focus, else the question's No", () => {
    expect(askWhyAnswer(["Yes", "No"], null)).toBe("No");
    expect(askWhyAnswer(["Yes", "No"], "Yes")).toBe("Yes");
    expect(askWhyAnswer(["Refund", "Billing"], null)).toBe("");
    // Where the page knows which answer is bad, that one.
    expect(askWhyAnswer(["Yes", "No"], null, "Yes")).toBe("Yes");
    expect(askWhyAnswer(["Yes", "No"], "No", "Yes")).toBe("No");
  });
});

describe("the timeline's Why link", () => {
  function Landed() {
    const { pathname, state: opened } = useLocation();
    return (
      <div data-testid="landed">{`${pathname} ${JSON.stringify(opened)}`}</div>
    );
  }
  const RUN_WINDOW = ["2026-11-24T00:00:00Z", "2026-11-30T00:00:00Z"];
  const renderLink = (
    summary = { timeline: timeline() },
    question = { configId: CONFIG, labels: ["Yes", "No"] },
    { focusAnswer = null, runWindow = RUN_WINDOW } = {},
  ) =>
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/dashboard/insights/p1/ask/r1"]}>
          <Routes>
            <Route
              path="/dashboard/insights/p1/ask/r1"
              element={
                <AskWhyLink
                  projectId="p1"
                  taskId="t1"
                  question={question}
                  focusAnswer={focusAnswer}
                  summary={summary}
                  runWindow={runWindow}
                />
              }
            />
            <Route path="*" element={<Landed />} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>,
    );

  it("explains the share across the step, leading back to the run", async () => {
    state.flag = true;
    state.canRun = true;
    vi.mocked(startExplanation).mockResolvedValue({ id: "e7" });
    renderLink();
    const link = screen.getByTestId("ask-why-link");
    expect(link).toHaveTextContent("Why “No” rose");
    fireEvent.click(link);
    await waitFor(() => expect(startExplanation).toHaveBeenCalledTimes(1));
    expect(vi.mocked(startExplanation).mock.calls[0][0]).toEqual({
      project_id: "p1",
      metric: {
        type: "ask_answer",
        task_id: "t1",
        config_id: CONFIG,
        label: "No",
      },
      start: "2026-11-24T00:00:00.000Z",
      end: "2026-11-30T00:00:00.000Z",
      // 360 answers over six days are 2.5 an hour: read by day, so a
      // thin hour cannot make a step of its own.
      bucket: "day",
      split_at: "2026-11-27T00:00:00.000Z",
    });
    expect(await screen.findByTestId("landed")).toHaveTextContent(
      '/dashboard/insights/p1/reports/why/e7 {"from":"ask","back":"/dashboard/insights/p1/ask/r1"}',
    );
  });

  it("shows nothing without a step, the explainer, or the role to start one", () => {
    state.flag = true;
    state.canRun = true;
    renderLink({ timeline: timeline(0.12) });
    expect(screen.queryByTestId("ask-why-link")).toBeNull();
    state.flag = false;
    renderLink();
    expect(screen.queryByTestId("ask-why-link")).toBeNull();
    state.flag = true;
    state.canRun = false;
    renderLink();
    expect(screen.queryByTestId("ask-why-link")).toBeNull();
    state.canRun = true;
  });

  // The project's whole resolution rate fell 75.2% → 70.1% from Dec 14,
  // mostly a new kind of request, as its saved explanation says.
  const RESOLUTION_ROW = {
    id: "mix1",
    status: "completed",
    family: "users",
    confidence: "likely",
    headline: "Cancel subscription · 2.98 of 5.11 points",
    metric: {
      type: "topic_measure",
      id: "resolution_rate",
      lens: "want",
      name: "All topics",
    },
    // Its days reach into the run's last week (the run ends Nov 30).
    window: { start: "2026-11-16T00:00:00Z", end: "2026-11-30T00:00:00Z" },
    truth_status: "still_true",
    snapshot_at: "2026-11-30T01:00:00Z",
  };
  const RESOLUTION_DETAIL = {
    id: "mix1",
    result: {
      series: { unit: "%", points: [] },
      change: {
        is_noise: false,
        segments: [{ mean: 75.17 }],
        onset: { delta: -5.11 },
      },
    },
  };
  const RESOLVE = {
    configId: CONFIG,
    labels: ["Yes", "No"],
    question: "Did the assistant resolve the customer's issue?",
    fullQuestion: "Did the assistant resolve the customer's issue?",
  };

  it("links a resolution question with no step in the run to the project's own explanation, since last week", async () => {
    state.flag = true;
    state.canRun = true;
    state.saved = [RESOLUTION_ROW];
    state.details = { mix1: RESOLUTION_DETAIL };
    const started = vi.mocked(startExplanation).mock.calls.length;
    try {
      // No day inside the run stands out (a 2-point drift).
      renderLink({ timeline: timeline(0.12) }, RESOLVE);
      expect(screen.queryByTestId("ask-why-link")).toBeNull();
      const link = screen.getByTestId("ask-why-since");
      // The rate fell, so "No" rose.
      expect(link).toHaveTextContent("Why “No” rose");
      // Its tooltip writes the rate at one decimal, as the design does.
      expect(link).toHaveAttribute(
        "title",
        "Why did “No” go up since last week? Resolution rate went from 75.2% last week to 70.1% this week. Cancel subscription · Likely",
      );
      fireEvent.click(link);
      // It opens the saved explanation; it starts none.
      expect(await screen.findByTestId("landed")).toHaveTextContent(
        '/dashboard/insights/p1/reports/why/mix1 {"from":"ask","back":"/dashboard/insights/p1/ask/r1"}',
      );
      expect(vi.mocked(startExplanation).mock.calls).toHaveLength(started);
    } finally {
      state.saved = [];
      state.details = {};
    }
  });

  it("gives other questions, or a project with no such explanation, no fallback link", () => {
    state.flag = true;
    state.saved = [RESOLUTION_ROW];
    state.details = { mix1: RESOLUTION_DETAIL };
    try {
      // Not a resolution question.
      renderLink({ timeline: timeline(0.12) });
      expect(screen.queryByTestId("ask-why-since")).toBeNull();
      // Normal ups and downs, or a topic's own rate, are not the project's
      // move.
      state.saved = [
        { ...RESOLUTION_ROW, family: "noise" },
        {
          ...RESOLUTION_ROW,
          id: "t1",
          metric: { ...RESOLUTION_ROW.metric, topic_id: "topic-1" },
        },
      ];
      renderLink({ timeline: timeline(0.12) }, RESOLVE);
      expect(screen.queryByTestId("ask-why-since")).toBeNull();
      // Nor with the explainer off.
      state.saved = [RESOLUTION_ROW];
      state.flag = false;
      renderLink({ timeline: timeline(0.12) }, RESOLVE);
      expect(screen.queryByTestId("ask-why-since")).toBeNull();
    } finally {
      state.flag = true;
      state.saved = [];
      state.details = {};
    }
  });

  it("asks the fallback only of a yes/no run with 60 answers, and about its No", () => {
    state.flag = true;
    state.saved = [RESOLUTION_ROW];
    state.details = { mix1: RESOLUTION_DETAIL };
    try {
      // 54 answers (18 bins of 3) are too few to say why anything moved.
      let shown = renderLink({ timeline: timeline(0.12, 3) }, RESOLVE);
      expect(screen.queryByTestId("ask-why-since")).toBeNull();
      shown.unmount();
      // A question with categories has no "No" that moves with the rate.
      shown = renderLink(
        { timeline: timeline(0.12) },
        {
          ...RESOLVE,
          answerType: "category",
          labels: ["Resolved", "Escalated", "No"],
        },
      );
      expect(screen.queryByTestId("ask-why-since")).toBeNull();
      shown.unmount();
      // Asked the other way round, its "No" would not rise as the rate
      // falls, so no direction is guessed.
      shown = renderLink(
        { timeline: timeline(0.12) },
        {
          ...RESOLVE,
          question: "Did the assistant fail to resolve the issue?",
          fullQuestion: "Did the assistant fail to resolve the issue?",
        },
      );
      expect(screen.queryByTestId("ask-why-since")).toBeNull();
      shown.unmount();
      // With "Yes" in focus it still asks about the question's "No".
      shown = renderLink({ timeline: timeline(0.12) }, RESOLVE, {
        focusAnswer: "Yes",
      });
      expect(screen.getByTestId("ask-why-since")).toHaveTextContent(
        "Why “No” rose",
      );
      shown.unmount();
    } finally {
      state.saved = [];
      state.details = {};
    }
  });

  it("links no move from weeks after the run, nor one for a run with no end", () => {
    state.flag = true;
    state.details = { mix1: RESOLUTION_DETAIL };
    try {
      // The run ends Nov 30; this explanation's days end Dec 19.
      state.saved = [
        {
          ...RESOLUTION_ROW,
          window: {
            start: "2026-12-05T00:00:00Z",
            end: "2026-12-19T00:00:00Z",
          },
          snapshot_at: "2026-12-19T01:00:00Z",
        },
      ];
      let shown = renderLink({ timeline: timeline(0.12) }, RESOLVE);
      expect(screen.queryByTestId("ask-why-since")).toBeNull();
      shown.unmount();
      state.saved = [RESOLUTION_ROW];
      shown = renderLink({ timeline: timeline(0.12) }, RESOLVE, {
        runWindow: ["2026-11-24T00:00:00Z", null],
      });
      expect(screen.queryByTestId("ask-why-since")).toBeNull();
      shown.unmount();
    } finally {
      state.saved = [];
      state.details = {};
    }
  });
});

describe("the resolution question's fallback words", () => {
  it("reads which questions ask about resolving the issue", () => {
    expect(
      isResolutionQuestion({
        fullQuestion: "Did the assistant resolve the customer's issue?",
      }),
    ).toBe(true);
    expect(isResolutionQuestion({ question: "Was it resolved?" })).toBe(true);
    expect(isResolutionQuestion({ question: "Was the tone polite?" })).toBe(
      false,
    );
    expect(isResolutionQuestion(null)).toBe(false);
    // Asked the other way round, it is not the design's resolution
    // question.
    [
      "Was the issue not resolved?",
      "Didn't the assistant resolve it?",
      "Did the agent fail to fully resolve the issue?",
      "Was the issue unresolved?",
    ].forEach((question) =>
      expect(isResolutionQuestion({ question })).toBe(false),
    );
  });

  it("asks about the question's No, only for a yes/no question", () => {
    const resolve = {
      question: "Did the assistant resolve the customer's issue?",
      labels: ["Yes", "No"],
      answerType: "yes_no",
    };
    expect(resolutionAnswer(resolve)).toBe("No");
    // Saved before questions had a type: yes/no.
    expect(resolutionAnswer({ ...resolve, answerType: undefined })).toBe("No");
    expect(resolutionAnswer({ ...resolve, answerType: "category" })).toBe("");
    // A question that names "Yes" as its problem moves the other way.
    expect(resolutionAnswer({ ...resolve, problemAnswer: "Yes" })).toBe("");
    expect(resolutionAnswer({ question: "Was the tone polite?" })).toBe("");
  });

  it("writes the rate at one decimal, as the design does", () => {
    expect(sinceLevels({ before: 75.17, after: 70.06 }, "%")).toEqual([
      "75.2%",
      "70.1%",
    ]);
    expect(sinceLevels({ before: 70, after: 65 }, "%")).toEqual([
      "70.0%",
      "65.0%",
    ]);
    // Levels that meet at a tenth take the decimals that part them.
    expect(sinceLevels({ before: 70.04, after: 70.01 }, "%")).toEqual([
      "70.04%",
      "70.01%",
    ]);
  });

  it("takes the newest finished move of the project's resolution rate in the run's last week", () => {
    // The run's last week: after Nov 23, up to a day past its end, Nov 30.
    const since = Date.parse("2026-11-23T00:00:00Z");
    const until = Date.parse("2026-12-01T00:00:00Z");
    const ended = (end) => ({ start: "2026-11-01T00:00:00Z", end });
    const row = (id, end, extra = {}) => ({
      id,
      status: "completed",
      family: "users",
      metric: { type: "topic_measure", id: "resolution_rate", lens: "want" },
      window: ended(end),
      snapshot_at: end,
      ...extra,
    });
    expect(
      resolutionExplanationOf(
        [
          row("old", "2026-11-26T00:00:00Z"),
          row("new", "2026-11-30T00:00:00Z"),
          row("running", "2026-11-30T06:00:00Z", { status: "running" }),
        ],
        { since, until },
      )?.id,
    ).toBe("new");
    expect(resolutionExplanationOf(undefined, { since, until })).toBeNull();
    // A move that has since gone back says nothing about "this week".
    expect(
      resolutionExplanationOf(
        [row("back", "2026-11-30T00:00:00Z", { truth_status: "recovered" })],
        { since, until },
      ),
    ).toBeNull();
    // Nor one whose days end before the run's last week, or weeks after
    // the run.
    expect(
      resolutionExplanationOf(
        [
          row("before", "2026-11-15T00:00:00Z"),
          row("after", "2026-12-19T00:00:00Z"),
        ],
        { since, until },
      ),
    ).toBeNull();
    // Without the run's days, none.
    expect(
      resolutionExplanationOf([row("new", "2026-11-30T00:00:00Z")]),
    ).toBeNull();
  });

  it("words the move as the design does, No rising as the rate falls", () => {
    const fell = { before: 75.17, after: 70.06, delta: -5.11 };
    expect(
      askSinceWords(
        "No",
        fell,
        ["75.2%", "70.1%"],
        "Cancel subscription · Likely",
      ),
    ).toEqual({
      label: "Why “No” rose",
      tip: "Why did “No” go up since last week? Resolution rate went from 75.2% last week to 70.1% this week. Cancel subscription · Likely",
    });
    expect(askSinceWords("Yes", fell, ["75.2%", "70.1%"]).label).toBe(
      "Why “Yes” fell",
    );
    expect(askSinceWords("No", { ...fell, delta: 0 }, ["", ""])).toBeNull();
  });
});
