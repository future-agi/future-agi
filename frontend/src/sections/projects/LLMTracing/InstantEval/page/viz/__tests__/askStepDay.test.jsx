import React from "react";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

// The link itself (flags, request, navigation) is tested with the
// explainer; here it only shows what the timeline hands it.
vi.mock("src/sections/insights-hub/why/AskWhyLink", () => ({
  default: ({ label, answer, at, from, to, tooltip }) => (
    <span
      data-testid="ask-why"
      data-answer={answer}
      data-at={at}
      data-from={from}
      data-to={to}
      title={tooltip}
    >
      {label}
    </span>
  ),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

import { AskTimeline } from "../index";
import { STEP_MIN_GAP, STEP_MIN_SE, STEP_MIN_SIDE, stepDay } from "../askStats";

const CFG = "cfg-refund";
const QUESTION = {
  configId: CFG,
  question: "Was the refund done?",
  answerType: "yes_no",
  labels: ["Yes", "No"],
};
const DAYS = [
  "2026-10-08",
  "2026-10-09",
  "2026-10-10",
  "2026-10-11",
  "2026-10-12",
  "2026-10-13",
  "2026-10-14",
];

// A summary whose days have `n` answered rows, `no(i)` of them "No".
const summaryOf = (no, n = 20, days = DAYS) => ({
  groups: {
    day: days.map((key, i) => ({
      key,
      n,
      counts: { [CFG]: { No: no(i), Yes: n - no(i) } },
    })),
  },
});

describe("stepDay", () => {
  it("names the day the share stepped by 8 points and 3 standard errors", () => {
    expect([STEP_MIN_GAP, STEP_MIN_SE, STEP_MIN_SIDE]).toEqual([0.08, 3, 30]);
    // 10% "No" for four days, then 60%.
    const step = stepDay(summaryOf((i) => (i < 4 ? 2 : 12)), QUESTION, "No");
    expect(step).toMatchObject({ day: "2026-10-12", up: true });
    expect(step.before).toBeCloseTo(0.1);
    expect(step.after).toBeCloseTo(0.6);
    expect(step.z).toBeGreaterThanOrEqual(3);
    expect(step.at).toBe(new Date(2026, 9, 12).getTime());
    // The other answer fell on the same day.
    const fell = stepDay(summaryOf((i) => (i < 4 ? 2 : 12)), QUESTION, "Yes");
    expect(fell).toMatchObject({ day: "2026-10-12", up: false });
  });

  it("finds none when the gap is under 8 points, however sure", () => {
    // 10% then 16% over 1,000 rows a day: far past 3 standard errors.
    const summary = summaryOf((i) => (i < 4 ? 100 : 160), 1000);
    expect(stepDay(summary, QUESTION, "No")).toBeNull();
  });

  it("counts a gap of exactly 8 points, either way", () => {
    // 10% then 18% over 1,000 rows a day. In floating point 0.18 - 0.1 is
    // just under 0.08, so the gap is checked on the counts.
    const rose = stepDay(
      summaryOf((i) => (i < 4 ? 100 : 180), 1000),
      QUESTION,
      "No",
    );
    expect(rose).toMatchObject({ day: "2026-10-12", up: true });
    const fell = stepDay(
      summaryOf((i) => (i < 4 ? 180 : 100), 1000),
      QUESTION,
      "No",
    );
    expect(fell).toMatchObject({ day: "2026-10-12", up: false });
    // 10% then 17.9%: just under 8 points.
    const under = summaryOf((i) => (i < 4 ? 100 : 179), 1000);
    expect(stepDay(under, QUESTION, "No")).toBeNull();
  });

  it("finds the backend's uneven-hours step, a day at a time", () => {
    // The rows of test_why_ask_answer.py's uneven hours, summed by day: 10%
    // "No" over 480 rows a day, then 720 of 2,448 rows (about 29%). That
    // test checks the explainer reads the same rise across the same time.
    const rows = [
      [480, 48],
      [480, 48],
      [1224, 360],
      [1224, 360],
    ];
    const summary = {
      groups: {
        day: rows.map(([n, no], i) => ({
          key: DAYS[i],
          n,
          counts: { [CFG]: { No: no, Yes: n - no } },
        })),
      },
    };
    const step = stepDay(summary, QUESTION, "No");
    expect(step).toMatchObject({ day: "2026-10-10", up: true });
    expect(step.before).toBeCloseTo(0.1);
    expect(step.after).toBeCloseTo(720 / 2448);
  });

  it("finds none when the gap is under 3 standard errors", () => {
    // 10% then 20% over 30 rows a side: a 10-point gap, about 1 SE.
    const days = DAYS.slice(0, 6);
    const summary = summaryOf((i) => (i < 3 ? 1 : 2), 10, days);
    expect(stepDay(summary, QUESTION, "No")).toBeNull();
  });

  it("needs enough answered rows on each side, and a known answer", () => {
    // A big step, but 3 rows a day.
    const few = summaryOf((i) => (i < 4 ? 0 : 3), 3);
    expect(stepDay(few, QUESTION, "No")).toBeNull();
    const summary = summaryOf((i) => (i < 4 ? 2 : 12));
    expect(stepDay(summary, QUESTION, "Maybe")).toBeNull();
    expect(stepDay(summary, null, "No")).toBeNull();
    expect(stepDay(null, QUESTION, "No")).toBeNull();
  });
});

// The timeline's charts stop a window at "now"; pin it after the run.
beforeAll(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 9, 15, 18, 30));
});
afterAll(() => vi.useRealTimers());

const theme = createTheme({ palette: palette("light"), typography });

// 20 sessions a day for a week; `no(day)` of each day's say "No".
function records(no) {
  const out = [];
  DAYS.forEach((_, day) => {
    for (let i = 0; i < 20; i += 1) {
      out.push({
        id: `s-${day}-${i}`,
        unit: "sessions",
        time: new Date(2026, 9, 8 + day, 12, i).toISOString(),
        user_id: `u${i}`,
        end_user_id: `u${i}`,
        facets: { model: "gpt-4o-mini", turns: 1, duration_ms: 1000 },
        answers: {
          [CFG]: { answer: i < no(day) ? "No" : "Yes", confidence: 0.9 },
        },
      });
    }
  });
  return out;
}

function renderTimeline(props = {}) {
  return render(
    <ThemeProvider theme={theme}>
      <AskTimeline
        records={records((day) => (day < 4 ? 2 : 12))}
        questions={[QUESTION]}
        focus={{ configId: CFG, answer: null }}
        window={[
          new Date(2026, 9, 8).toISOString(),
          new Date(2026, 9, 15).toISOString(),
        ]}
        running={false}
        onFocus={vi.fn()}
        onSelect={vi.fn()}
        onOpen={vi.fn()}
        projectId="p1"
        taskId="t1"
        {...props}
      />
    </ThemeProvider>,
  );
}

describe("AskTimeline's Why link", () => {
  it("asks why the problem answer rose when its share stepped", () => {
    renderTimeline();
    const link = screen.getByTestId("ask-why");
    expect(link).toHaveTextContent("Why did “No” rise?");
    expect(link).toHaveAttribute("data-answer", "No");
    expect(link).toHaveAttribute(
      "data-at",
      String(new Date(2026, 9, 12).getTime()),
    );
    // The tooltip names the day.
    expect(link.getAttribute("title")).toMatch(/Oct 12/);
    // The run's window, which the link needs to ask about it.
    expect(link).toHaveAttribute("data-from");
    expect(link).toHaveAttribute("data-to");
    const from = Number(link.getAttribute("data-from"));
    const to = Number(link.getAttribute("data-to"));
    expect(Number.isFinite(from) && Number.isFinite(to)).toBe(true);
    expect(from).toBeLessThanOrEqual(new Date(2026, 9, 8, 12).getTime());
    expect(to).toBeGreaterThan(new Date(2026, 9, 14, 12).getTime());
  });

  it("asks about the answer the user focused", () => {
    // A question whose bad answer is "Yes": focusing it asks about "Yes",
    // whose share fell on the day "No" rose.
    const view = renderTimeline({ focus: { configId: CFG, answer: "Yes" } });
    const link = screen.getByTestId("ask-why");
    expect(link).toHaveTextContent("Why did “Yes” fall?");
    expect(link).toHaveAttribute("data-answer", "Yes");
    expect(link).toHaveAttribute(
      "data-at",
      String(new Date(2026, 9, 12).getTime()),
    );
    view.unmount();
    // Focus beats the question's own problem answer too.
    renderTimeline({
      questions: [{ ...QUESTION, problemAnswer: "Yes" }],
      focus: { configId: CFG, answer: "No" },
    });
    expect(screen.getByTestId("ask-why")).toHaveTextContent(
      "Why did “No” rise?",
    );
  });

  it("says fell when the problem answer's share dropped", () => {
    renderTimeline({ records: records((day) => (day < 4 ? 12 : 2)) });
    expect(screen.getByTestId("ask-why")).toHaveTextContent(
      "Why did “No” fall?",
    );
  });

  it("asks about the question's own problem answer when it names one", () => {
    // "Yes" is the problem answer here: its share fell as "No" rose.
    renderTimeline({ questions: [{ ...QUESTION, problemAnswer: "Yes" }] });
    const link = screen.getByTestId("ask-why");
    expect(link).toHaveTextContent("Why did “Yes” fall?");
    expect(link).toHaveAttribute("data-answer", "Yes");
  });

  it("is hidden for a question that is not yes/no", () => {
    const labels = ["Yes", "No", "Partly"];
    renderTimeline({
      questions: [{ ...QUESTION, answerType: "category", labels }],
    });
    expect(screen.queryByTestId("ask-why")).toBeNull();
  });

  it("is hidden without a step", () => {
    renderTimeline({ records: records(() => 2) });
    expect(screen.queryByTestId("ask-why")).toBeNull();
  });

  it("is hidden while the run is still answering, or without its run", () => {
    const view = renderTimeline({ running: true });
    expect(screen.queryByTestId("ask-why")).toBeNull();
    view.unmount();
    renderTimeline({ taskId: undefined });
    expect(screen.queryByTestId("ask-why")).toBeNull();
  });
});
