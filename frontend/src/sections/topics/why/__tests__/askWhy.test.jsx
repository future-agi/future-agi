import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({ flag: true, canRun: true }));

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
}));

import AskWhyLink from "../AskWhyLink";
import {
  askAnswered,
  askStep,
  askStepWords,
  askWhyAnswer,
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
  });
});

describe("the timeline's Why link", () => {
  function Landed() {
    const { pathname, state: opened } = useLocation();
    return (
      <div data-testid="landed">{`${pathname} ${JSON.stringify(opened)}`}</div>
    );
  }
  const renderLink = (summary = { timeline: timeline() }) =>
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
                  question={{ configId: CONFIG, labels: ["Yes", "No"] }}
                  summary={summary}
                  runWindow={["2026-11-24T00:00:00Z", "2026-11-30T00:00:00Z"]}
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
});
