import React from "react";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { seriesColor } from "src/theme/data-colors";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { answerColor } from "../../../results/answerColors";
import { AskHeatmap, AskPatterns, AskTimeline } from "../index";
import { countLevel } from "../AskHeatmap";
import { deltaTone } from "../AskPatterns";
import { problemAnswer } from "../askAnswers";
import { findPatterns, marginOfError } from "../askStats";
import { answerRamp } from "../vizParts";
import {
  OUTAGE_COUNT,
  QUESTIONS,
  RESOLVED,
  syntheticRun,
} from "./fixtures/syntheticRun";

vi.mock("src/components/iconify", () => ({ default: () => null }));

// The charts stop a window at "now"; pin it to the synthetic run's evening.
beforeAll(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 9, 15, 18, 30));
});
afterAll(() => vi.useRealTimers());

const theme = createTheme({ palette: palette("light"), typography });
const run = syntheticRun();
const HUB = { inHub: true, projectId: "project-1", setProject: () => {} };

// A chart as the Ask page mounts it, inside the Insights hub (`hub`) or on
// Observe.
function renderViz(Component, { hub = true, ...props } = {}) {
  const handlers = {
    onFocus: vi.fn(),
    onSelect: vi.fn(),
    onOpen: vi.fn(),
    onShowRows: vi.fn(),
  };
  const chart = (
    <ThemeProvider theme={theme}>
      <Component
        records={run.records}
        questions={QUESTIONS}
        focus={{ configId: RESOLVED, answer: null }}
        window={run.window}
        running={false}
        {...handlers}
        {...props}
      />
    </ThemeProvider>
  );
  const view = render(
    hub ? (
      <InsightsHubContext.Provider value={HUB}>
        {chart}
      </InsightsHubContext.Provider>
    ) : (
      chart
    ),
  );
  return { ...view, ...handlers };
}

// Reads a grid's cells one by one with the keyboard, as a screen reader
// would (see AskViz.test.jsx).
function cellReader(svg) {
  const status = svg.parentElement.querySelector("[role='status']");
  const at = { r: 0, c: 0 };
  fireEvent.keyDown(svg, { key: "ArrowRight" });
  return (r, c) => {
    const step = (key, axis, by) => {
      fireEvent.keyDown(svg, { key });
      at[axis] += by;
    };
    while (at.r < r) step("ArrowDown", "r", 1);
    while (at.r > r) step("ArrowUp", "r", -1);
    while (at.c < c) step("ArrowRight", "c", 1);
    while (at.c > c) step("ArrowLeft", "c", -1);
    return status.textContent;
  };
}

// Rows of one Yes/No question at 10 AM on a day of the run's week, with no
// facets or users, so the only groups are the days.
const rowsOn = (day, answers) =>
  answers.map((answer, i) => ({
    id: `day-${day}-${i}`,
    unit: "sessions",
    time: new Date(2026, 9, day, 10, i).toISOString(),
    user_id: "",
    end_user_id: "",
    label: "",
    excerpt: "",
    facets: {},
    answers: { [RESOLVED]: { answer, status: "completed" } },
  }));
const times = (n, answer) => Array.from({ length: n }, () => answer);

describe("the problem answer", () => {
  it("is No for a Yes/No question and none for categories", () => {
    expect(problemAnswer(QUESTIONS[0])).toBe("No");
    expect(problemAnswer(QUESTIONS[1])).toBeNull();
    expect(problemAnswer(null)).toBeNull();
  });
});

describe("AskTimeline in the hub", () => {
  it("rings the problem answer, keeping each button's name", () => {
    renderViz(AskTimeline);
    const no = screen.getByRole("button", { name: /^No \d+% · \d+$/ });
    const yes = screen.getByRole("button", { name: /^Yes \d+% · \d+$/ });
    expect(no).toHaveAttribute("data-problem", "true");
    expect(no.getAttribute("title")).toMatch(
      /^Problem answer: the one you want less of\./,
    );
    expect(yes).not.toHaveAttribute("data-problem");
  });

  it("rings nothing for a category question", () => {
    const { container } = renderViz(AskTimeline, {
      focus: { configId: QUESTIONS[1].configId, answer: null },
    });
    expect(container.querySelector("[data-problem]")).toBeNull();
  });

  it("rings nothing on Observe", () => {
    const { container } = renderViz(AskTimeline, { hub: false });
    expect(container.querySelector("[data-problem]")).toBeNull();
    expect(
      screen.getByRole("button", { name: /^No \d+% · \d+$/ }),
    ).not.toHaveAttribute("title");
  });
});

describe("AskPatterns in the hub", () => {
  const outageRow = () => screen.getByText(/2–5 PM/).closest("li");

  it("gives each group a delta chip, red where the problem answer rises", () => {
    renderViz(AskPatterns);
    const chip = outageRow().querySelector("[data-delta]");
    expect(chip).toHaveTextContent(/^\+\d+$/);
    expect(chip.dataset.delta).toBe("worse");
    expect(chip.getAttribute("title")).toMatch(/^\+\d+ points vs \d+% /);
    // Good or bad is said in words too, not by colour alone.
    expect(chip.getAttribute("title")).toMatch(/ \(worse\)$/);
  });

  it("colours the chip by the problem answer and the sign", () => {
    expect(deltaTone("No", 0.2, "No")).toBe("worse");
    expect(deltaTone("No", -0.2, "No")).toBe("better");
    expect(deltaTone("Yes", 0.2, "No")).toBe("better");
    expect(deltaTone("Yes", -0.1, "No")).toBe("worse");
    expect(deltaTone("Refund", 0.3, null)).toBe("flat");
  });

  it("gives the margin of error for the group's size at the run's share", () => {
    renderViz(AskPatterns);
    const text = outageRow().querySelector("[title^='Margin of error']");
    const answers = run.records.map((r) => r.answers[RESOLVED].answer);
    const share = answers.filter((a) => a === "No").length / answers.length;
    const points = Math.round(
      1.96 * Math.sqrt((share * (1 - share)) / OUTAGE_COUNT) * 100,
    );
    // 9 of 9 is no surer than 9 rows can be.
    expect(points).toBeGreaterThan(20);
    expect(text).toHaveAttribute(
      "title",
      `Margin of error ±${points} points (${OUTAGE_COUNT} of ${OUTAGE_COUNT})`,
    );
  });

  it("works the margin of error out as 1.96·√(p(1−p)/n), p the run's share within 1–99%", () => {
    expect(marginOfError(40, 0.3)).toBeCloseTo(
      1.96 * Math.sqrt((0.3 * 0.7) / 40),
      10,
    );
    // A group at 9 of 9, in a run at 30%: ±30 points, not the ±7 its own
    // share would give.
    expect(Math.round(marginOfError(9, 0.3) * 100)).toBe(30);
    // A run at 0% or 100% still carries its uncertainty.
    const edge = 1.96 * Math.sqrt((0.01 * 0.99) / 100);
    expect(marginOfError(100, 0)).toBeCloseTo(edge, 10);
    expect(marginOfError(100, 1)).toBeCloseTo(edge, 10);
    expect(marginOfError(0, 0.3)).toBeNull();
  });

  it("selects the group and then brings the table into view", () => {
    const { onSelect, onShowRows } = renderViz(AskPatterns);
    fireEvent.click(
      within(outageRow()).getByRole("button", {
        name: `Show ${OUTAGE_COUNT}`,
      }),
    );
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(onShowRows).toHaveBeenCalledTimes(1);
  });

  it("collapses no difference to one line", () => {
    const records = [
      ...rowsOn(12, times(12, null).map((_, i) => (i % 2 ? "Yes" : "No"))),
      ...rowsOn(13, times(12, null).map((_, i) => (i % 2 ? "Yes" : "No"))),
    ];
    const focus = { configId: RESOLVED, answer: null };
    const result = findPatterns({
      records,
      questions: [QUESTIONS[0]],
      focus,
      unit: "sessions",
      window: run.window,
    });
    expect(result.patterns).toHaveLength(0);
    expect(result.unclear).toBe(0);
    expect(result.groupsChecked).toBeGreaterThan(0);
    const { container } = renderViz(AskPatterns, {
      records,
      questions: [QUESTIONS[0]],
    });
    const lines = container.querySelectorAll("[data-quiet]");
    expect(lines).toHaveLength(1);
    expect(lines[0]).toHaveTextContent(
      new RegExp(`^${result.groupsChecked} groups?: no big difference$`),
    );
    expect(screen.queryByText(/Nothing stands out/)).toBeNull();
  });

  it("collapses groups too small to tell to one line", () => {
    // 1 "No" of 6 on one day against 9 of 18 on the next: a gap a callout
    // would have, on too few rows to rule out chance.
    const records = [
      ...rowsOn(12, [...times(5, "Yes"), "No"]),
      ...rowsOn(13, [...times(9, "Yes"), ...times(9, "No")]),
    ];
    const result = findPatterns({
      records,
      questions: [QUESTIONS[0]],
      focus: { configId: RESOLVED, answer: null },
      unit: "sessions",
      window: run.window,
    });
    expect(result.patterns).toHaveLength(0);
    expect(result.unclear).toBeGreaterThan(0);
    const { container } = renderViz(AskPatterns, {
      records,
      questions: [QUESTIONS[0]],
    });
    const lines = container.querySelectorAll("[data-quiet]");
    expect(lines).toHaveLength(1);
    expect(lines[0]).toHaveTextContent(
      new RegExp(`^\\+${result.unclear} groups?: too few to tell$`),
    );
    expect(lines[0].getAttribute("title")).toMatch(/A larger run would tell/);
  });

  it("keeps the Observe callouts and sentences as they are", () => {
    const { onShowRows } = renderViz(AskPatterns, { hub: false });
    const item = outageRow();
    expect(item.querySelector("[data-delta]")).toBeNull();
    expect(
      item.querySelector("[title^='Holds after correcting']"),
    ).not.toBeNull();
    fireEvent.click(
      within(item).getByRole("button", { name: `Show ${OUTAGE_COUNT}` }),
    );
    expect(onShowRows).not.toHaveBeenCalled();
    expect(document.querySelector("[data-quiet]")).toBeNull();
  });
});

describe("AskHeatmap in the hub", () => {
  it("steps a Count cell from none to the busiest", () => {
    expect(countLevel(0, 10)).toBe(0);
    expect(countLevel(1, 10)).toBe(1);
    expect(countLevel(5, 10)).toBe(2);
    expect(countLevel(10, 10)).toBe(4);
    expect(countLevel(3, 0)).toBe(4);
  });

  it("colours by count beside % No, without focusing an answer", () => {
    const { onFocus, onSelect } = renderViz(AskHeatmap);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Colour/ }));
    expect(screen.getByRole("option", { name: "% “No”" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("option", { name: "Count" }));
    expect(onFocus).not.toHaveBeenCalled();
    const svg = screen.getByRole("img", {
      name: `Sessions by day and hour, ${run.records.length} in all`,
    });
    expect(screen.getByText(/^Sessions per cell/)).toBeInTheDocument();
    const go = cellReader(svg);
    const first = new Date(run.window[0]);
    const row = Math.round(
      (new Date(run.outage.day).setHours(12) -
        new Date(first.getFullYear(), first.getMonth(), first.getDate(), 12)) /
        (24 * 60 * 60 * 1000),
    );
    expect(go(row, 14)).toMatch(/2 PM–3 PM: \d+ sessions$/);
    fireEvent.keyDown(svg, { key: "Enter" });
    expect(onSelect).toHaveBeenCalledTimes(1);

    // Picking an answer again leaves Count.
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Colour/ }));
    fireEvent.click(screen.getByRole("option", { name: "% “Yes”" }));
    expect(onFocus).toHaveBeenCalledWith({ configId: RESOLVED, answer: "Yes" });
    expect(
      screen.queryByRole("img", { name: /^Sessions by day and hour/ }),
    ).toBeNull();
  });

  it("shades Count cells in the neutral series, not an answer's hue", () => {
    renderViz(AskHeatmap);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Colour/ }));
    fireEvent.click(screen.getByRole("option", { name: "Count" }));
    const svg = screen.getByRole("img", { name: /^Sessions by day and hour/ });
    const fills = [...svg.querySelectorAll("path[fill]")].map((path) =>
      path.getAttribute("fill"),
    );
    const neutral = answerRamp(seriesColor(theme, 7), "light");
    const no = answerRamp(answerColor(QUESTIONS[0], "No", theme), "light");
    // The busiest cell takes the neutral ramp's deepest step.
    expect(fills).toContain(neutral[neutral.length - 1]);
    fills.forEach((fill) => expect(no).not.toContain(fill));
  });

  it("leaves Count when an answer is focused elsewhere", () => {
    const { rerender } = renderViz(AskHeatmap);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Colour/ }));
    fireEvent.click(screen.getByRole("option", { name: "Count" }));
    expect(screen.getByText(/^Sessions per cell/)).toBeInTheDocument();
    // The timeline legend focuses "Yes".
    rerender(
      <InsightsHubContext.Provider value={HUB}>
        <ThemeProvider theme={theme}>
          <AskHeatmap
            records={run.records}
            questions={QUESTIONS}
            focus={{ configId: RESOLVED, answer: "Yes" }}
            window={run.window}
            running={false}
          />
        </ThemeProvider>
      </InsightsHubContext.Provider>,
    );
    expect(screen.queryByText(/^Sessions per cell/)).toBeNull();
    expect(screen.getByText(/^Share of “Yes” per cell/)).toBeInTheDocument();
  });

  it("offers no Count on Observe", () => {
    renderViz(AskHeatmap, { hub: false });
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Colour/ }));
    expect(screen.queryByRole("option", { name: "Count" })).toBeNull();
  });
});
