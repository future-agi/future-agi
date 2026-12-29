import React from "react";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { seriesColor } from "src/theme/data-colors";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { answerColor } from "../../../results/answerColors";
import { draftsFromQuestions } from "../../../instantEvalUnits";
import { itemFromConfig, startAskRun } from "../../../useInstantEval";
import { EXAMPLES } from "../../askExamples";
import { summaryQuestions } from "../../useAskRun";
import { AskHeatmap, AskPatterns, AskTimeline } from "../index";
import { countLevel, countStats } from "../AskHeatmap";
import { deltaTone } from "../AskPatterns";
import { problemAnswer } from "../askAnswers";
import { findPatterns, marginOfError } from "../askStats";
import { normalizeQuestion } from "../askSummary";
import { answerRamp } from "../vizParts";
import {
  OUTAGE_COUNT,
  QUESTIONS,
  RESOLVED,
  SURE_OUTAGE_COUNT,
  syntheticRun,
} from "./fixtures/syntheticRun";

vi.mock("src/components/iconify", () => ({ default: () => null }));
const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: http.get, post: http.post },
}));

// The charts stop a window at "now"; pin it to the synthetic run's evening.
beforeAll(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 9, 15, 18, 30));
});
afterAll(() => vi.useRealTimers());

const theme = createTheme({ palette: palette("light"), typography });
const run = syntheticRun();
// The hub's What stands out lists only groups of 30 rows or more (the
// design's floor): its tests read a run whose outage is that large.
const sure = syntheticRun({ outage: SURE_OUTAGE_COUNT });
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

// One row answering the Yes/No question, with no facets or users.
const rowAt = (time, id, answer = "Yes") => ({
  id,
  unit: "sessions",
  time: time.toISOString(),
  user_id: "",
  end_user_id: "",
  label: "",
  excerpt: "",
  facets: {},
  answers: { [RESOLVED]: { answer, status: "completed" } },
});
// Rows of one Yes/No question at 10 AM on a day of the run's week, with no
// facets or users, so the only groups are the days.
const rowsOn = (day, answers) =>
  answers.map((answer, i) =>
    rowAt(new Date(2026, 9, day, 10, i), `day-${day}-${i}`, answer),
  );
const times = (n, answer) => Array.from({ length: n }, () => answer);
// The run's questions, the Yes/No one naming the answer you want less of.
const withProblem = (answer) => [
  { ...QUESTIONS[0], problemAnswer: answer },
  QUESTIONS[1],
];
const DANGER = theme.palette.status.danger.solid;
// The run's questions as its summary lists them.
const SUMMARY = {
  questions: QUESTIONS.map((q) => ({
    config_id: q.configId,
    question: q.question,
    answer_type: q.answerType,
    labels: q.labels,
  })),
};
// The Yes/No question as saved, naming the answer you want less of.
const savedWith = (answer) => ({
  [RESOLVED]: itemFromConfig({
    id: RESOLVED,
    config: {
      instant_eval: {
        question: QUESTIONS[0].question,
        answer_type: "yes_no",
        labels: ["Yes", "No"],
        problem_answer: answer,
      },
    },
  }),
});
// Asks one question the way the composer does (its draft saved as a new
// evaluator, then started), and reads it back as reopening the finished run
// does: the run's summary and the project's saved questions. Returns the
// run's questions, the asked one in place of the Yes/No question.
async function askAndReopen(text) {
  const example = EXAMPLES.sessions.find((item) => item.question === text);
  const [draft] = draftsFromQuestions([
    example || { question: text, answerType: "yes_no" },
  ]);
  http.get.mockReset().mockResolvedValue({ data: { result: [] } });
  http.post.mockReset().mockImplementation((url, body) =>
    Promise.resolve({
      data: {
        result: body.config_ids
          ? { task_id: "task-1", rows_requested: run.records.length }
          : { id: body.eval_template ? RESOLVED : "template-1" },
      },
    }),
  );
  await startAskRun({
    projectId: "project-1",
    unit: "sessions",
    questions: [draft],
  });
  const [, saved] = http.post.mock.calls.find(([, body]) => body.eval_template);
  const meta = saved.config.instant_eval;
  const [reopened] = summaryQuestions(
    {
      questions: [
        {
          config_id: RESOLVED,
          question: meta.question,
          answer_type: meta.answer_type,
          labels: meta.labels,
        },
      ],
    },
    {
      [RESOLVED]: itemFromConfig({
        id: RESOLVED,
        name: saved.name,
        eval_template: saved.eval_template,
        config: saved.config,
      }),
    },
  );
  return [reopened, QUESTIONS[1]];
}

describe("the problem answer", () => {
  it("comes from the run's summary or the saved question", () => {
    const [fromSaved] = summaryQuestions(SUMMARY, savedWith("No"));
    expect(problemAnswer(fromSaved)).toBe("No");
    const named = { ...SUMMARY.questions[0], problem_answer: "Yes" };
    const [fromRun] = summaryQuestions({ questions: [named] });
    expect(problemAnswer(fromRun)).toBe("Yes");
    expect(problemAnswer(normalizeQuestion(named))).toBe("Yes");
    const [plain] = summaryQuestions(SUMMARY);
    expect(plain).not.toHaveProperty("problemAnswer");
    expect(problemAnswer(plain)).toBeNull();
  });

  it("is the answer the question names, never a guess", () => {
    // "Did the agent fail?": Yes is the one you want less of.
    expect(problemAnswer({ ...QUESTIONS[0], problemAnswer: "Yes" })).toBe(
      "Yes",
    );
    expect(problemAnswer({ ...QUESTIONS[0], problemAnswer: "No" })).toBe("No");
    // "Is this a repeat customer?" names none: neither answer is marked.
    expect(problemAnswer(QUESTIONS[0])).toBeNull();
    expect(
      problemAnswer({ ...QUESTIONS[0], problemAnswer: "Maybe" }),
    ).toBeNull();
    expect(problemAnswer(QUESTIONS[1])).toBeNull();
    expect(problemAnswer(null)).toBeNull();
  });

  it("is the one an example question names, when asked as offered", () => {
    const [got, repeat, ending] = EXAMPLES.sessions;
    const asked = (example, extra = {}) =>
      normalizeQuestion({
        config_id: "config-1",
        question: example.question,
        answer_type: example.answerType || "yes_no",
        labels: example.categories || ["Yes", "No"],
        ...extra,
      });
    expect(problemAnswer(asked(got))).toBe("No");
    expect(problemAnswer(asked(repeat))).toBe("Yes");
    expect(problemAnswer(asked(ending))).toBe("Abandoned");
    // Whatever its case or spacing.
    const shouted = ` ${got.question.toUpperCase()}  `;
    expect(problemAnswer(asked(got, { question: shouted }))).toBe("No");
    // The same words with other answers are another question.
    const partly = { answer_type: "category", labels: ["Yes", "No", "Partly"] };
    expect(problemAnswer(asked(got, partly))).toBeNull();
    // A question the examples don't offer names none.
    expect(
      problemAnswer(asked({ question: "Is this a repeat customer?" })),
    ).toBeNull();
  });
});

describe("an example question asked from the composer, reopened", () => {
  const outageChip = () =>
    screen
      .getByText(/2–5 PM/)
      .closest("li")
      .querySelector("[data-delta]");

  it.each([
    ["Did the customer get what they came for?", "No", "Yes", "worse"],
    ["Did the customer have to repeat themselves?", "Yes", "No", "better"],
  ])(
    "“%s” rings %s, not %s, and a rise in No reads %s",
    async (text, problem, other, tone) => {
      const questions = await askAndReopen(text);
      const { unmount } = renderViz(AskTimeline, { questions });
      const ringed = screen.getByRole("button", {
        name: new RegExp(`^${problem} \\d+% · \\d+$`),
      });
      expect(ringed).toHaveAttribute("data-problem", "true");
      expect(ringed.firstElementChild).toHaveStyle({
        outline: `1.5px solid ${DANGER}`,
      });
      expect(
        screen.getByRole("button", {
          name: new RegExp(`^${other} \\d+% · \\d+$`),
        }),
      ).not.toHaveAttribute("data-problem");
      unmount();
      renderViz(AskPatterns, { questions, records: sure.records });
      expect(outageChip().dataset.delta).toBe(tone);
    },
  );

  it("marks nothing for a question asked in its own words", async () => {
    const questions = await askAndReopen(QUESTIONS[0].question);
    const { container, unmount } = renderViz(AskTimeline, { questions });
    expect(container.querySelector("[data-problem]")).toBeNull();
    unmount();
    renderViz(AskPatterns, { questions, records: sure.records });
    expect(outageChip().dataset.delta).toBe("flat");
  });

  it("marks nothing on Observe", async () => {
    const questions = await askAndReopen(EXAMPLES.sessions[0].question);
    const { container } = renderViz(AskTimeline, { hub: false, questions });
    expect(container.querySelector("[data-problem]")).toBeNull();
  });
});

describe("AskTimeline in the hub", () => {
  it.each([
    ["Yes", "No"],
    ["No", "Yes"],
  ])(
    "rings %s when the question names it, keeping each button's name",
    (problem, other) => {
      renderViz(AskTimeline, { questions: withProblem(problem) });
      const ringed = screen.getByRole("button", {
        name: new RegExp(`^${problem} \\d+% · \\d+$`),
      });
      const plain = screen.getByRole("button", {
        name: new RegExp(`^${other} \\d+% · \\d+$`),
      });
      expect(ringed).toHaveAttribute("data-problem", "true");
      expect(ringed.getAttribute("title")).toMatch(
        /^Problem answer: the one you want less of\./,
      );
      const ring = { outline: `1.5px solid ${DANGER}` };
      expect(ringed.firstElementChild).toHaveStyle(ring);
      expect(plain).not.toHaveAttribute("data-problem");
      expect(plain.firstElementChild).not.toHaveStyle(ring);
    },
  );

  it("rings the answer the saved question names", () => {
    renderViz(AskTimeline, {
      questions: summaryQuestions(SUMMARY, savedWith("Yes")),
    });
    expect(
      screen.getByRole("button", { name: /^Yes \d+% · \d+$/ }),
    ).toHaveAttribute("data-problem", "true");
    expect(
      screen.getByRole("button", { name: /^No \d+% · \d+$/ }),
    ).not.toHaveAttribute("data-problem");
  });

  it("rings nothing when the question names no problem answer", () => {
    const { container } = renderViz(AskTimeline);
    expect(container.querySelector("[data-problem]")).toBeNull();
    // Its tooltip only says what a click does.
    expect(
      screen.getByRole("button", { name: /^No \d+% · \d+$/ }),
    ).toHaveAttribute("title", "Click to focus “No”");
  });

  it("rings nothing for a category question", () => {
    const { container } = renderViz(AskTimeline, {
      focus: { configId: QUESTIONS[1].configId, answer: null },
    });
    expect(container.querySelector("[data-problem]")).toBeNull();
  });

  it("rings nothing on Observe", () => {
    const { container } = renderViz(AskTimeline, {
      hub: false,
      questions: withProblem("No"),
    });
    expect(container.querySelector("[data-problem]")).toBeNull();
    expect(
      screen.getByRole("button", { name: /^No \d+% · \d+$/ }),
    ).not.toHaveAttribute("title");
  });
});

describe("AskPatterns in the hub", () => {
  const outageRow = () => screen.getByText(/2–5 PM/).closest("li");
  // The hub reads the run with a 36-session outage: its floor lists 30 rows
  // or more.
  const renderHub = (props = {}) =>
    renderViz(AskPatterns, { records: sure.records, ...props });

  // The run's share of "No"; the outage group is 36 "No" of 36.
  const noShare = () => {
    const answers = sure.records.map((r) => r.answers[RESOLVED].answer);
    return answers.filter((a) => a === "No").length / answers.length;
  };

  // The design's floor: the 9-session outage is too few to tell there.
  it("folds a group under 30 rows into too few to tell", () => {
    const { container } = renderViz(AskPatterns);
    expect(screen.queryByText(/2–5 PM/)).toBeNull();
    const quiet = [...container.querySelectorAll("[data-quiet]")];
    expect(quiet.some((line) => /too few to tell/.test(line.textContent))).toBe(
      true,
    );
  });

  it("gives each group a delta chip against the whole run", () => {
    renderHub();
    const chip = outageRow().querySelector("[data-delta]");
    const points = Math.round((1 - noShare()) * 100);
    expect(chip).toHaveTextContent(new RegExp(`^\\+${points}$`));
    expect(chip).toHaveAttribute(
      "title",
      `+${points} points vs all (${Math.round(noShare() * 100)}%)`,
    );
    // No problem answer named: neither good nor bad.
    expect(chip.dataset.delta).toBe("flat");
  });

  it.each([
    ["No", "worse"],
    ["Yes", "better"],
  ])(
    "with %s as the problem answer, a rise in No reads %s",
    (problem, tone) => {
      renderHub({ questions: withProblem(problem) });
      const chip = outageRow().querySelector("[data-delta]");
      expect(chip.dataset.delta).toBe(tone);
      // Good or bad is said in words too, not by colour alone.
      const title = chip.getAttribute("title");
      expect(title).toMatch(new RegExp(` · ${tone}$`));
    },
  );

  it("opens the margin of error from the keyboard", async () => {
    const user = userEvent.setup();
    renderHub();
    const text = outageRow().querySelector("[title*='Margin of error']");
    for (let i = 0; i < 40 && document.activeElement !== text; i += 1)
      // eslint-disable-next-line no-await-in-loop
      await user.tab();
    expect(text).toHaveFocus();
    // The row's whole answer text first (its column is cut to its width),
    // then the margin of error.
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^\d+% .+ · \d+ of \d+ · Margin of error ±\d+ points/,
    );
  });

  it("colours the chip by the problem answer and the sign", () => {
    const yesNo = ["Yes", "No"];
    expect(deltaTone("No", 0.2, "No", yesNo)).toBe("worse");
    expect(deltaTone("No", -0.2, "No", yesNo)).toBe("better");
    expect(deltaTone("Yes", 0.2, "No", yesNo)).toBe("better");
    expect(deltaTone("Yes", -0.1, "No", yesNo)).toBe("worse");
    expect(deltaTone("Refund", 0.3, null, ["Refund", "Other"])).toBe("flat");
  });

  it("reads another answer's gap against the problem only with two answers", () => {
    const ends = EXAMPLES.sessions[2].categories;
    expect(EXAMPLES.sessions[2].problemAnswer).toBe("Abandoned");
    // More handovers can come with more abandonment: neither good nor bad.
    expect(deltaTone("Handed to a human", 0.2, "Abandoned", ends)).toBe("flat");
    expect(deltaTone("Resolved", -0.2, "Abandoned", ends)).toBe("flat");
    // The problem answer's own gap still reads.
    expect(deltaTone("Abandoned", 0.2, "Abandoned", ends)).toBe("worse");
    expect(deltaTone("Abandoned", -0.2, "Abandoned", ends)).toBe("better");
  });

  it("gives the margin of error for the group's size at the run's share", () => {
    renderHub();
    const text = outageRow().querySelector("[title*='Margin of error']");
    const share = noShare();
    const points = Math.round(
      1.96 * Math.sqrt((share * (1 - share)) / SURE_OUTAGE_COUNT) * 100,
    );
    // 36 of 36 is no surer than 36 rows can be.
    expect(points).toBeGreaterThan(10);
    expect(text.getAttribute("title")).toMatch(
      new RegExp(
        ` of ${SURE_OUTAGE_COUNT} · Margin of error ±${points} points · show these ${SURE_OUTAGE_COUNT} sessions in the table below$`,
      ),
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
    const { onSelect, onShowRows } = renderHub();
    // In the hub the whole row is the button.
    fireEvent.click(within(outageRow()).getByRole("button"));
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(onShowRows).toHaveBeenCalledTimes(1);
  });

  it("collapses no difference to one line", () => {
    const records = [
      ...rowsOn(
        12,
        times(12, null).map((_, i) => (i % 2 ? "Yes" : "No")),
      ),
      ...rowsOn(
        13,
        times(12, null).map((_, i) => (i % 2 ? "Yes" : "No")),
      ),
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

  it.each(["Yes", "No"])(
    "counts the groups when every row answered %s",
    (answer) => {
      // Two days of 12 rows at 10 AM: one group a day (the day, its 10 AM
      // stretch and its weekday are the same rows), and nothing to test.
      const records = [
        ...rowsOn(12, times(12, answer)),
        ...rowsOn(13, times(12, answer)),
      ];
      const result = findPatterns({
        records,
        questions: [QUESTIONS[0]],
        focus: { configId: RESOLVED, answer: null },
        unit: "sessions",
        window: run.window,
      });
      expect(result.tested).toBe(0);
      expect(result.groupsChecked).toBe(2);
      const { container } = renderViz(AskPatterns, {
        records,
        questions: [QUESTIONS[0]],
      });
      const lines = container.querySelectorAll("[data-quiet]");
      expect(lines).toHaveLength(1);
      expect(lines[0]).toHaveTextContent(/^2 groups: no big difference$/);
      expect(screen.queryByText("No groups to compare")).toBeNull();
    },
  );

  it("collapses groups too small to tell to one line", () => {
    // 1 "No" of 6 on one day against 9 of 18 on the next: a gap a callout
    // would have, on too few rows to rule out chance.
    const records = [
      ...rowsOn(12, [...times(5, "Yes"), "No"]),
      ...rowsOn(13, [...times(9, "Yes"), ...times(9, "No")]),
    ];
    // Counted as the hub counts it, with its floor.
    const result = findPatterns({
      records,
      questions: [QUESTIONS[0]],
      focus: { configId: RESOLVED, answer: null },
      unit: "sessions",
      window: run.window,
      topics: true,
      floor: true,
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
  // CellGrid's keyboard help, the end of every grid's name.
  const KEYS =
    "Use the arrow keys to move between cells and Enter to select one.";
  // In the hub the heatmap starts closed to its title; its grid and its
  // Colour menu are drawn once it is opened.
  const renderOpen = (...args) => {
    const view = renderViz(...args);
    fireEvent.click(screen.getByRole("button", { name: /^Heatmap: / }));
    return view;
  };
  // In the hub how to read the grid is the ⓘ beside its title, not a line
  // under it: its description.
  const about = () => screen.getByLabelText("About Heatmap");
  const pickCount = () => {
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Colour/ }));
    fireEvent.click(screen.getByRole("option", { name: "Count" }));
  };
  const neutral = answerRamp(seriesColor(theme, 7), "light");
  const fillsOf = (svg) =>
    [...svg.querySelectorAll("path[fill]")].map((path) =>
      path.getAttribute("fill"),
    );
  // How many cells one fill paints, and the left edge of the first.
  const painted = (svg, fill) => {
    const path = [...svg.querySelectorAll("path[fill]")].find(
      (p) => p.getAttribute("fill") === fill,
    );
    const d = path?.getAttribute("d") || "";
    const cells = (d.match(/M/g) || []).length;
    return { cells, x: Number(d.match(/^M([\d.]+)/)?.[1]) };
  };

  it("steps a Count cell from none to the busiest", () => {
    expect(countLevel(0, 10)).toBe(0);
    expect(countLevel(1, 10)).toBe(1);
    expect(countLevel(5, 10)).toBe(2);
    expect(countLevel(10, 10)).toBe(4);
    expect(countLevel(3, 0)).toBe(4);
  });

  it("colours by count beside % No, without focusing an answer", () => {
    const { onFocus, onSelect } = renderOpen(AskHeatmap);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Colour/ }));
    expect(screen.getByRole("option", { name: "% “No”" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("option", { name: "Count" }));
    expect(onFocus).not.toHaveBeenCalled();
    const svg = screen.getByRole("img", {
      name: `Sessions by day and hour, ${run.records.length} in all. ${KEYS}`,
    });
    expect(about()).toHaveAccessibleDescription(/^Sessions per cell/);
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
    renderOpen(AskHeatmap);
    pickCount();
    const svg = screen.getByRole("img", { name: /^Sessions by day and hour/ });
    const fills = fillsOf(svg);
    const no = answerRamp(answerColor(QUESTIONS[0], "No", theme), "light");
    // The busiest cell takes the neutral ramp's deepest step, quieter cells
    // a paler one: the count drives the shade.
    expect(fills).toContain(neutral[neutral.length - 1]);
    const paler = neutral.slice(1, -1);
    expect(paler.some((step) => fills.includes(step))).toBe(true);
    fills.forEach((fill) => expect(no).not.toContain(fill));
  });

  it("shades each Count cell by its own count", () => {
    // 10 rows at 10 AM and 1 at 2 PM on one day.
    const records = [
      ...Array.from({ length: 10 }, (_, i) =>
        rowAt(new Date(2026, 9, 13, 10, i), `busy-${i}`),
      ),
      rowAt(new Date(2026, 9, 13, 14), "quiet"),
    ];
    renderOpen(AskHeatmap, { records, questions: [QUESTIONS[0]] });
    pickCount();
    const svg = screen.getByRole("img", { name: /^Sessions by day and hour/ });
    const busy = painted(svg, neutral[countLevel(10, 10)]);
    const quiet = painted(svg, neutral[countLevel(1, 10)]);
    // One cell each: the busy hour the deepest step, the quiet one the
    // palest, and no cell a step between.
    expect(busy.cells).toBe(1);
    expect(quiet.cells).toBe(1);
    expect(busy.x).toBeLessThan(quiet.x);
    const fills = fillsOf(svg);
    neutral
      .slice(countLevel(1, 10) + 1, countLevel(10, 10))
      .forEach((step) => expect(fills).not.toContain(step));
  });

  it("offers Count on a run too sparse for shares", () => {
    // Four rows, one an hour: no cell has the 3 answers a share needs.
    const records = [10, 12, 14, 16].map((hour, i) =>
      rowAt(new Date(2026, 9, 13, hour), `sparse-${i}`),
    );
    renderOpen(AskHeatmap, { records, questions: [QUESTIONS[0]] });
    const message = "Not enough answers for time patterns";
    expect(screen.getByText(message)).toBeInTheDocument();
    pickCount();
    expect(
      screen.getByRole("img", {
        name: `Sessions by day and hour, 4 in all. ${KEYS}`,
      }),
    ).toBeInTheDocument();
    expect(screen.queryByText(message)).toBeNull();
  });

  it("keeps the sparse-run message without Count on Observe", () => {
    const records = [10, 12].map((hour, i) =>
      rowAt(new Date(2026, 9, 13, hour), `sparse-${i}`),
    );
    renderViz(AskHeatmap, { hub: false, records, questions: [QUESTIONS[0]] });
    expect(
      screen.getByText("Not enough answers for time patterns"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: /Colour/ })).toBeNull();
  });

  it("scales and totals Count over all populated days in 3-hour blocks and handles partial grids", () => {
    // 31 single-row days plus an earlier 10-row busy day across a 45-day
    // window: empty days are not padded past 31, while every populated day
    // stays in the grid so the busy day scales the ramp.
    const records = [
      ...Array.from({ length: 31 }, (_, k) =>
        rowAt(new Date(2026, 9, 14 - k, 10), `day-${k}`),
      ),
      ...Array.from({ length: 10 }, (_, i) =>
        rowAt(new Date(2026, 8, 10, 10, i), `busy-${i}`),
      ),
    ];
    renderOpen(AskHeatmap, {
      records,
      questions: [QUESTIONS[0]],
      window: [
        new Date(2026, 8, 1).toISOString(),
        new Date(2026, 9, 15, 18, 0).toISOString(),
      ],
    });
    pickCount();
    // 32 populated days of so few rows are drawn in 3-hour blocks.
    const svg = screen.getByRole("img", {
      name: `Sessions by day and 3-hour block, 41 in all. ${KEYS}`,
    });
    // The busy day's 10-row cell takes the deepest step and the 1-row days
    // take the palest non-zero step.
    const fills = fillsOf(svg);
    expect(fills).toContain(neutral[neutral.length - 1]);
    expect(fills).toContain(neutral[1]);

    // When a grid displays a subset of cells, countStats scales peak and
    // marks partial over the shown rows × columns only.
    const shownRows = Array.from({ length: 31 }, (_, k) => ({ key: `d-${k}` }));
    const columns = [{ key: "9" }];
    const cells = new Map(shownRows.map((row) => [`${row.key}|9`, { n: 1 }]));
    cells.set("hidden|9", { n: 10 });
    const partial = countStats({
      rows: shownRows,
      columns,
      cells,
      overall: { n: 41 },
    });
    expect(partial.all).toBe(31);
    expect(partial.partial).toBe(true);
    expect(partial.peak).toBe(1);
  });

  it("scales Count over a wide Model × Day grid without a value per cell", () => {
    // 10,000 models over 31 days, each seen on one day: 310,000 cells, all
    // but 10,000 of them empty. One model has 7 rows, the rest 1.
    const columns = Array.from({ length: 31 }, (_, c) => ({ key: `day-${c}` }));
    const rows = Array.from({ length: 10000 }, (_, r) => ({ key: `m-${r}` }));
    const cells = new Map();
    rows.forEach((row, r) =>
      cells.set(`${row.key}|day-${r % 31}`, { n: r === 4321 ? 7 : 1 }),
    );
    const max = vi.spyOn(Math, "max");
    let stats;
    let widest = 0;
    try {
      stats = countStats({ rows, columns, cells, overall: { n: 10006 } });
      max.mock.calls.forEach((args) => {
        if (args.length > widest) widest = args.length;
      });
    } finally {
      max.mockRestore();
    }
    // No call is handed the grid's cells one argument each.
    expect(widest).toBeLessThanOrEqual(2);
    expect(stats.peak).toBe(7);
    expect(stats.all).toBe(10006);
    expect(stats.partial).toBe(false);
    expect(stats.rowTotals[4321]).toBe(7);
    // Day 12 holds 323 models, the busy one among them; day 30 holds 322.
    expect(stats.colTotals[12]).toBe(329);
    expect(stats.colTotals[30]).toBe(322);
  });

  it("leaves Count when an answer is focused elsewhere", () => {
    const { rerender } = renderOpen(AskHeatmap);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Colour/ }));
    fireEvent.click(screen.getByRole("option", { name: "Count" }));
    expect(about()).toHaveAccessibleDescription(/^Sessions per cell/);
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
    expect(about()).not.toHaveAccessibleDescription(/^Sessions per cell/);
    expect(about()).toHaveAccessibleDescription(/^Share of “Yes” per cell/);
  });

  it("offers no Count on Observe", () => {
    renderViz(AskHeatmap, { hub: false });
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Colour/ }));
    expect(screen.queryByRole("option", { name: "Count" })).toBeNull();
  });
});
