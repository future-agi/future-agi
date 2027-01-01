import React from "react";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({ query: null }));
const topicUnits = vi.hoisted(() => vi.fn());

vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false }),
}));
vi.mock("../whyApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useWhyExplanation: () => state.query,
}));
vi.mock("src/sections/topics/explore/api/topicApi", async (importOriginal) => ({
  ...(await importOriginal()),
  fetchTopicUnits: topicUnits,
}));

import { readHandoff } from "src/sections/projects/observeHandoff";
import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import { countWords, waterfallModel } from "../whyApi";
import AskAboutChange from "../AskAboutChange";
import Waterfall, { leadTip, waterfallCaption } from "../Waterfall";
import WhyPage from "../WhyPage";
import { behaviour } from "./whyBehaviourFixtures";
import {
  AGENT_AFTER,
  AGENT_AFTER_EVENT,
  AGENT_AFTER_SOURCE,
  ALL_STATES_SOURCES,
  ALSO_MOVED,
  EVEN_SPLIT,
  MODEL_EVENT,
  PROMPT_CAUSE_SOURCES,
  PROMPT_DIFF,
  PROMPT_EVENT,
  breakdownExplanation,
  explanation,
  serviceSplit,
} from "./whyFixtures";

const theme = createTheme({ palette: palette("light") });
const URL = "/dashboard/insights/p1/reports/why/e1";

const loaded = (data) => ({
  data,
  error: null,
  isError: false,
  isPending: false,
  refetch: vi.fn(),
});

// Where a hand-off lands: its path and its query string.
function Landed() {
  const { pathname, search } = useLocation();
  return <div data-testid="landed">{`${pathname}${search}`}</div>;
}

// Where it dropped reads a split picked on the page through react-query.
const renderPage = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[URL]}>
          <Routes>
            <Route
              path="/dashboard/insights/:observeId/reports/why/:explanationId"
              element={<WhyPage />}
            />
            <Route path="*" element={<Landed />} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );

// Words in an element as the budget counts them, text node by text node.
function wordsIn(element) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  let words = 0;
  while (walker.nextNode()) words += countWords(walker.currentNode.textContent);
  return words;
}

// The page a hand-off opened, and the seed it kept.
function landing() {
  const url = new window.URL(
    screen.getByTestId("landed").textContent,
    "http://localhost",
  );
  return {
    path: url.pathname,
    params: url.searchParams,
    seed: readHandoff(url.searchParams.get("seed")),
  };
}

// The hand-offs kept in session storage.
const handoffs = () =>
  Array.from({ length: sessionStorage.length }, (_, i) =>
    sessionStorage.key(i),
  ).filter((key) => key.startsWith("observe-handoff:"));

const caused = () =>
  screen.getByRole("region", { name: "What caused how much" });
const waterfall = () => screen.getByTestId("why-waterfall");
const barValues = () =>
  within(waterfall())
    .getAllByTestId("why-waterfall-value")
    .map((value) => value.textContent);

const step = (label, d, eventId, source) => ({
  kind: "step",
  label,
  d,
  event_id: eventId,
  source,
});

const waterfallOf = (before, after, steps, rest) => [
  { kind: "anchor", label: "Before", value: before },
  ...steps,
  { kind: "rest", label: "Not explained", d: rest, leads: null },
  { kind: "anchor", label: "After", value: after },
];

// The cause's points as each place prints them, compared as strings so a
// trailing zero counts: "30.2" in the headline's "30.2 of 31 points", and
// the cause row and the cause's bar without their sign. The headline names
// the cause and its share; its points sit in the headline's ⓘ.
async function headlinePointsLine() {
  fireEvent.mouseOver(screen.getByRole("button", { name: "How we know" }));
  // The first hover in this file can land while the page is still mounting,
  // so the tooltip may take longer than the default one second to open.
  const tip = await screen.findByRole("tooltip", {}, { timeout: 5000 });
  return within(tip).getByTestId("why-points").textContent;
}
const unsigned = (text) => text.replace(/^[−+]/, "");
const causePoints = () =>
  unsigned(within(caused()).getByTestId("why-cause-points").textContent);
const causeBarPoints = () => {
  const bar = waterfall().querySelector("[data-head='true']");
  return unsigned(within(bar).getByTestId("why-waterfall-value").textContent);
};
// The headline's points line, the cause's bar and the cause row print one
// string for the cause.
const expectOneCauseString = async (line, points) => {
  const shown = await headlinePointsLine();
  expect(shown).toBe(line);
  expect(shown.match(/([\d.,]+) of/)[1]).toBe(points);
  expect(causeBarPoints()).toBe(points);
  expect(causePoints()).toBe(points);
};

beforeEach(() => {
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
  sessionStorage.clear();
  state.query = loaded(breakdownExplanation());
});

afterEach(() => {
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

// The same explanation on a score, which keeps the headline's rounding at
// any size; a rate that moved 10 points or more reads in whole points.
const scoreOf = (result) =>
  breakdownExplanation({
    result: {
      ...result,
      series: { ...explanation().result.series, unit: "" },
    },
  });

describe("What caused how much", () => {
  // The design's one rounding rule per story: a 31-point drop reads in
  // whole points on the title, the bars and "overall", "92% → −30 → −1 →
  // 61%". The bars used to keep the headline's tenths ("−30.2").
  it("shows Before, the cause, the rest and After, in whole points", () => {
    renderPage();
    expect(barValues()).toEqual(["92%", "−30", "−1", "61%"]);
    expect(screen.getByTestId("why-delta")).toHaveTextContent(/61%\s*↓31/);
    const labels = within(waterfall()).getAllByText(
      /^(Before|Prompt v2.4|Not explained|After)$/,
    );
    expect(labels.map((label) => label.textContent)).toEqual([
      "Before",
      "Prompt v2.4",
      "Not explained",
      "After",
    ]);
  });

  it("puts the days each side is read from under Before and After", () => {
    renderPage();
    const days = within(waterfall()).getAllByTestId("why-waterfall-window");
    expect(days.map((day) => day.textContent)).toEqual([
      "Nov 18–24",
      "Nov 25–Dec 1",
    ]);
    // Each under its own end's label, the labels still exactly the words.
    expect(days[0].parentElement).toHaveTextContent(/^BeforeNov 18–24$/);
    expect(days[1].parentElement).toHaveTextContent(/^AfterNov 25–Dec 1$/);
  });

  it("gives the end columns no days without an explanation to read them from", () => {
    render(
      <ThemeProvider theme={theme}>
        <Waterfall model={waterfallModel(breakdownExplanation().result)} />
      </ThemeProvider>,
    );
    expect(screen.getByText("Before")).toBeInTheDocument();
    expect(screen.getByText("After")).toBeInTheDocument();
    expect(screen.queryAllByTestId("why-waterfall-window")).toEqual([]);
  });

  it("says what the waterfall shows in its title's tooltip", async () => {
    renderPage();
    const title = within(caused()).getByTestId("why-caused-title");
    expect(title).toHaveTextContent(/^What caused how much$/);
    // Focusable, so the keyboard reaches the same text.
    expect(title).toHaveAttribute("tabindex", "0");
    fireEvent.mouseOver(title);
    expect(
      await screen.findByRole("tooltip", {}, { timeout: 5000 }),
    ).toHaveTextContent(
      "The 31-point drop, split by cause. Click a bar to go to its row.",
    );
  });

  it("goes to the cause's row from its bar, and opens it", () => {
    renderPage();
    const row = within(caused()).getByTestId("why-cause-row");
    row.scrollIntoView = vi.fn();
    expect(row).not.toHaveAttribute("data-open");
    fireEvent.click(waterfall().querySelector("[data-head='true']"));
    expect(row.scrollIntoView).toHaveBeenCalledTimes(1);
    expect(row).toHaveAttribute("data-open", "true");
    expect(within(row).getByTestId("why-cause-name")).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    // An end column goes nowhere.
    fireEvent.click(waterfall().querySelector("[data-kind='anchor']"));
    expect(row.scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it("prints the cause's points as the bar does", async () => {
    renderPage();
    // The saved "30.2 of 31 points" reads in the story's whole points.
    await expectOneCauseString("30 of 31 points", "30");
    expect(barValues()[1]).toBe("−30");
  });

  it("writes a half cause, its title and its ends in one rounding", async () => {
    // 92.1% to 60.6% with a cause of −31.5: "61% ↓31" in the title, and
    // 92% −31 61% in the bars, nothing left not explained.
    const base = explanation().result;
    state.query = loaded(
      breakdownExplanation({
        result: {
          verdict: {
            ...base.verdict,
            headline: "Prompt v2.4 · 31.5 of 31.5 points",
          },
          change: {
            ...base.change,
            onset: { ...base.change.onset, delta: -31.5 },
            segments: [
              { ...base.change.segments[0], mean: 92.1 },
              ...base.change.segments.slice(1),
            ],
          },
          waterfall: waterfallOf(
            92.1,
            60.6,
            [step("Prompt v2.4", -31.5, PROMPT_EVENT, "prompt")],
            0,
          ),
        },
      }),
    );
    renderPage();
    expect(barValues()).toEqual(["92%", "−31", "61%"]);
    expect(screen.getByTestId("why-delta")).toHaveTextContent(/61%\s*↓31/);
    await expectOneCauseString("31 of 31 points", "31");
  });

  it("writes a small move, its title, its headline and its ends in one rounding", async () => {
    // 75.158% to 70.03%: "70.0% ↓5.2" in the title, so 5.2 points in all,
    // not the 5.13 between the two levels as measured.
    const base = explanation().result;
    state.query = loaded(
      breakdownExplanation({
        result: {
          verdict: {
            ...base.verdict,
            headline: "Prompt v2.4 · 4 of 5.13 points",
          },
          change: {
            ...base.change,
            onset: { ...base.change.onset, delta: -5.128 },
            segments: [
              { ...base.change.segments[0], mean: 75.158 },
              ...base.change.segments.slice(1),
            ],
          },
          waterfall: waterfallOf(
            75.158,
            70.03,
            [step("Prompt v2.4", -4, PROMPT_EVENT, "prompt")],
            -1.128,
          ),
        },
      }),
    );
    renderPage();
    expect(barValues()).toEqual(["75.2%", "−4.0", "−1.2", "70.0%"]);
    expect(screen.getByTestId("why-delta")).toHaveTextContent(/70\.0%\s*↓5\.2/);
    await expectOneCauseString("4.0 of 5.2 points", "4.0");
  });

  it("keeps the cause at the headline's points where a shared rounding would not", async () => {
    const base = explanation().result;
    // On a score, which keeps the headline's rounding at any size.
    state.query = loaded(
      scoreOf({
        // What the engine writes for this waterfall.
        verdict: {
          ...base.verdict,
          headline: "Prompt v2.4 · 30.2 of 30.9 points",
        },
        waterfall: waterfallOf(
          92,
          61.13,
          [step("Prompt v2.4", -30.24, PROMPT_EVENT, "prompt")],
          -0.63,
        ),
      }),
    );
    renderPage();
    await expectOneCauseString("30.2 of 30.9 points", "30.2");
    expect(barValues()).toEqual(["92", "−30.2", "−0.7", "61.1"]);
  });

  it("keeps the parts adding up to the change where rounding each would not", () => {
    state.query = loaded(
      scoreOf({
        cause_event_id: null,
        waterfall: waterfallOf(
          92,
          61,
          [
            step("Prompt v2.4", -10.25, PROMPT_EVENT, "prompt"),
            step("claude-haiku-5-5", -10.25, MODEL_EVENT, "model"),
          ],
          -10.5,
        ),
      }),
    );
    renderPage();
    // Largest remainder: the first of two equal halves takes the missing
    // tenth, so the parts add up to −31 (rounding each gives −31.1).
    expect(barValues()).toEqual(["92", "−10.2", "−10.3", "−10.5", "61"]);
  });

  it("prints end bars that agree with the parts", () => {
    state.query = loaded(
      scoreOf({
        waterfall: waterfallOf(
          92.25,
          61.5,
          [step("Prompt v2.4", -29.5, PROMPT_EVENT, "prompt")],
          -1.25,
        ),
      }),
    );
    renderPage();
    // 92.3 − 29.5 − 1.3 = 61.5, where whole numbers would read 92 − 31 = 62.
    expect(barValues()).toEqual(["92.3", "−29.5", "−1.3", "61.5"]);
  });

  it("writes a rate's ends as the title's whole percents, the parts adding up", () => {
    state.query = loaded(
      breakdownExplanation({
        result: {
          waterfall: waterfallOf(
            92.25,
            61.5,
            [step("Prompt v2.4", -29.5, PROMPT_EVENT, "prompt")],
            -1.25,
          ),
        },
      }),
    );
    renderPage();
    // 92% − 29 − 1 = 62%: 92.25% and 61.5% as the title writes them.
    expect(barValues()).toEqual(["92%", "−29", "−1", "62%"]);
  });

  it("writes every part at the same decimals when the cause is 10 or more and the change under 10", async () => {
    const base = explanation().result;
    // What the engine saves: each number with three significant digits,
    // so the cause reads "10.4" where the waterfall needs two decimals.
    const verdictOf = (saved) => ({ ...base.verdict, headline: saved });
    const waterfallFor = (after, rest) =>
      waterfallOf(
        92,
        after,
        [step("Prompt v2.4", -10.45, PROMPT_EVENT, "prompt")],
        rest,
      );
    // A change of −9.8 beside a cause of −10.45: two decimals for both. On a
    // score, as a rate is written as its title is.
    state.query = loaded(
      scoreOf({
        verdict: verdictOf("Prompt v2.4 · 10.4 of 9.8 points"),
        waterfall: waterfallFor(82.2, 0.65),
      }),
    );
    const { unmount } = renderPage();
    expect(barValues()).toEqual(["92", "−10.45", "+0.65", "82.2"]);
    expect(within(caused()).getByTestId("why-cause-points")).toHaveTextContent(
      /^−10\.45$/,
    );
    // The headline writes the cause as the bar and the row do.
    await expectOneCauseString("10.45 of 9.8 points", "10.45");
    unmount();
    // A part with a trailing zero keeps it: "+0.60", not "+0.6".
    state.query = loaded(
      scoreOf({
        verdict: verdictOf("Prompt v2.4 · 10.4 of 9.85 points"),
        waterfall: waterfallFor(82.15, 0.6),
      }),
    );
    const { unmount: unmountRest } = renderPage();
    expect(barValues()).toEqual(["92", "−10.45", "+0.60", "82.15"]);
    await expectOneCauseString("10.45 of 9.85 points", "10.45");
    unmountRest();
    // The cause row and the headline pad too: "10.40" beside "+0.65", not
    // "10.4".
    state.query = loaded(
      scoreOf({
        verdict: verdictOf("Prompt v2.4 · 10.4 of 9.75 points"),
        waterfall: waterfallOf(
          92,
          82.25,
          [step("Prompt v2.4", -10.4, PROMPT_EVENT, "prompt")],
          0.65,
        ),
      }),
    );
    renderPage();
    expect(barValues()).toEqual(["92", "−10.40", "+0.65", "82.25"]);
    expect(within(caused()).getByTestId("why-cause-points")).toHaveTextContent(
      /^−10\.40$/,
    );
    await expectOneCauseString("10.40 of 9.75 points", "10.40");
  });

  it("keeps whole parts whole when the change is written with a tenth", () => {
    state.query = loaded(
      breakdownExplanation({
        result: {
          waterfall: waterfallOf(
            92,
            61,
            [step("Prompt v2.4", -20, PROMPT_EVENT, "prompt")],
            -11,
          ),
        },
      }),
    );
    renderPage();
    expect(barValues()).toEqual(["92%", "−20", "−11", "61%"]);
    expect(within(caused()).getByTestId("why-cause-points")).toHaveTextContent(
      /^−20$/,
    );
  });

  it("colours the cause's bar only", () => {
    renderPage();
    const columns = [...waterfall().querySelectorAll("[data-kind]")];
    const bars = columns.map((c) => within(c).getByTestId("why-waterfall-bar"));
    const joins = within(waterfall()).getAllByTestId("why-waterfall-connector");
    expect(joins).toHaveLength(columns.length - 1);
    // In this decreasing example the connector exits the coloured
    // bar at the bottom and enters the next bar at its top.
    expect(getComputedStyle(joins[1]).bottom).toBe(
      getComputedStyle(bars[1]).bottom,
    );
    const colours = bars.map((bar) => getComputedStyle(bar).backgroundColor);
    const head = columns.findIndex((c) => c.dataset.head === "true");
    expect(columns[head].dataset.kind).toBe("step");
    expect(bars[head]).toHaveStyle({
      backgroundColor: theme.palette.status.danger.solid,
    });
    expect(new Set(colours.filter((_, i) => i !== head)).size).toBe(1);
    expect(colours[head]).not.toBe(colours[0]);
  });

  it("names the open leads of a large rest, and opens that chip", () => {
    const sources = PROMPT_CAUSE_SOURCES.map((s) =>
      s.source === "kb"
        ? { ...s, state: "not_tested", word: "Docs index, Nov 22" }
        : s,
    );
    state.query = loaded(
      breakdownExplanation({
        result: {
          sources,
          waterfall: [
            { kind: "anchor", label: "Before", value: 92 },
            step("Prompt v2.4", -20, PROMPT_EVENT, "prompt"),
            {
              kind: "rest",
              label: "Not explained",
              d: -11,
              leads: { state: "not_tested", sources: ["kb"] },
            },
            { kind: "anchor", label: "After", value: 61 },
          ],
        },
      }),
    );
    renderPage();
    const lead = within(waterfall()).getByRole("button", {
      name: "Not checked: KB",
    });
    fireEvent.click(lead);
    expect(
      screen.getByRole("dialog", { name: "Knowledge base · Not checked" }),
    ).toBeInTheDocument();
  });

  it("draws no waterfall for a verdict on timing alone", () => {
    state.query = loaded(
      breakdownExplanation({
        result: {
          cause_event_id: null,
          waterfall: [
            { kind: "anchor", label: "Before", value: 92 },
            { kind: "rest", label: "Not explained", d: -31, leads: null },
            { kind: "anchor", label: "After", value: 61 },
          ],
        },
      }),
    );
    renderPage();
    expect(screen.queryByTestId("why-waterfall")).toBeNull();
    expect(screen.queryByTestId("why-cause-rows")).toBeNull();
    // The model was still checked and ruled out.
    expect(within(caused()).getByTestId("why-ruled-out")).toBeInTheDocument();
  });

  it("labels the cause's bar with how far it had rolled out, keeping the rounding", () => {
    renderPage();
    const rollout = within(waterfall()).getByTestId("why-waterfall-rollout");
    expect(rollout).toHaveTextContent(/^84% rolled out$/);
    // Focusable, and its tooltip says what the share is, and what it is not.
    expect(rollout).toHaveAttribute("tabindex", "0");
    expect(
      within(waterfall()).getAllByTestId("why-waterfall-rollout"),
    ).toHaveLength(1);
    // Under the cause's own label.
    expect(rollout.parentElement).toHaveTextContent(/^Prompt v2\.4/);
    expect(barValues()).toEqual(["92%", "−30", "−1", "61%"]);
  });

  it("says in the rolled-out note's tooltip that reach is not cause", async () => {
    renderPage();
    fireEvent.mouseOver(
      within(waterfall()).getByTestId("why-waterfall-rollout"),
    );
    expect(
      await screen.findByRole("tooltip", {}, { timeout: 5000 }),
    ).toHaveTextContent(
      "84% this week. How far the change reached, not how much it explains.",
    );
  });

  it("labels only the cause's bar when another measured change has its own ramp", () => {
    const { events } = breakdownExplanation().result;
    state.query = loaded(
      breakdownExplanation({
        result: {
          events: events.map((event) =>
            event.id === MODEL_EVENT
              ? {
                  ...event,
                  ramp: [
                    { t: "2026-11-26T09:00:00+00:00", share: 0.3 },
                    { t: "2026-11-26T10:00:00+00:00", share: 0.6 },
                  ],
                }
              : event,
          ),
          waterfall: waterfallOf(
            92,
            61,
            [
              step("Prompt v2.4", -20, PROMPT_EVENT, "prompt"),
              step("claude-haiku-5-5", -10, MODEL_EVENT, "model"),
            ],
            -1,
          ),
        },
      }),
    );
    renderPage();
    const rollouts = within(waterfall()).getAllByTestId(
      "why-waterfall-rollout",
    );
    expect(rollouts).toHaveLength(1);
    expect(rollouts[0]).toHaveTextContent(/^84% rolled out$/);
    expect(rollouts[0].parentElement).toHaveTextContent(/^Prompt v2\.4/);
    const other = within(waterfall()).getByText("claude-haiku-5-5");
    expect(
      within(other.parentElement).queryByTestId("why-waterfall-rollout"),
    ).toBeNull();
    expect(other.parentElement).not.toHaveTextContent("rolled out");
  });

  it("labels a cause that saved no ramp from the sessions compared", () => {
    // A prompt version read from live spans keeps no ramp: the share of the
    // compared sessions that had it says how far it had rolled out. With
    // neither, there is no label (waterfallModel's tests).
    const { events } = breakdownExplanation().result;
    state.query = loaded(
      breakdownExplanation({
        result: { events: events.map((e) => ({ ...e, ramp: null })) },
      }),
    );
    renderPage();
    expect(
      within(waterfall()).getByTestId("why-waterfall-rollout"),
    ).toHaveTextContent(/^84% rolled out$/);
    expect(barValues()).toEqual(["92%", "−30", "−1", "61%"]);
  });

  it("shows nothing when nothing was measured or ruled out", () => {
    const base = explanation().result;
    state.query = loaded(
      explanation({
        result: {
          sources: base.sources.map((s) =>
            s.state === "not_it" ? { ...s, state: "no_change" } : s,
          ),
        },
      }),
    );
    renderPage();
    expect(
      screen.queryByRole("region", { name: "What caused how much" }),
    ).toBeNull();
  });
});

describe("leadTip", () => {
  it("names the open sources and asks to check those not checked", () => {
    const result = {
      sources: [
        {
          source: "model",
          state: "not_tested",
          word: "Default model: claude-sonnet-5-5, Dec 12, not checked",
        },
        { source: "tool", state: "after", word: "" },
      ],
    };
    expect(leadTip({ state: "not_tested", lanes: ["model"] }, result)).toBe(
      "Default model: claude-sonnet-5-5, Dec 12, not checked. Click to check it.",
    );
    // A source with no words reads by its lane; one that came after is not
    // offered a check.
    expect(leadTip({ state: "after", lanes: ["tool"] }, result)).not.toMatch(
      /Click to check it/,
    );
  });
});

describe("The cause rows", () => {
  const toggle = () =>
    screen.getByRole("button", {
      name: "Prompt v2.4, Nov 24, 22:10 UTC",
    });

  it("shows the cause's points as the waterfall rounds them, and both groups", () => {
    renderPage();
    const row = within(caused()).getByTestId("why-cause-row");
    expect(row).toHaveAttribute("data-event", PROMPT_EVENT);
    // The waterfall's whole points for a 31-point drop.
    expect(within(row).getByTestId("why-cause-points")).toHaveTextContent(
      /^−30$/,
    );
    // One-word bar labels, the version's own and the other versions': the
    // row already names the change.
    expect(within(row).getByText("v2.4")).toBeInTheDocument();
    expect(within(row).getByText("Earlier")).toBeInTheDocument();
    expect(within(row).queryByText("Earlier versions")).toBeNull();
    expect(within(row).getByText("55%")).toBeInTheDocument();
    expect(within(row).getByText("91%")).toBeInTheDocument();
    // Both likely ranges are drawn on the bars.
    expect(within(row).getAllByTestId("why-bar-range")).toHaveLength(2);
    expect(within(row).queryByText("Part cause")).toBeNull();
  });

  it("names both groups, their ranges and counts in the bars' tooltip", async () => {
    renderPage();
    const bars = within(caused()).getByTestId("why-paired-bars");
    expect(bars).toHaveAttribute("tabindex", "0");
    fireEvent.mouseOver(bars);
    const tip = await screen.findByRole("tooltip", {}, { timeout: 3000 });
    expect(tip).toHaveTextContent(
      "Prompt v2.4: 55% · ±1.9 points · 1,200 traces",
    );
    expect(tip).toHaveTextContent(
      "Earlier versions: 91% · ±1.4 points · 310 traces",
    );
    expect(tip).toHaveTextContent("Both on the same days");
  });

  it("colours the bar with the change as the change, the other grey", () => {
    renderPage();
    const fills = within(caused()).getAllByTestId("why-bar-fill");
    // The drop is for the worse, and the cause pulls the same way.
    expect(fills.map((fill) => fill.dataset.tone)).toEqual([
      "status.danger.solid",
      undefined,
    ]);
  });

  it("keeps the points and the bars outside the control that opens the diff", () => {
    renderPage();
    const row = within(caused()).getByTestId("why-cause-row");
    const points = within(row).getByText("−30");
    expect(toggle()).not.toContainElement(points);
    expect(points.closest("button, [role='button']")).toBeNull();
    expect(toggle()).not.toContainElement(within(row).getByText("55%"));
  });

  it("opens the prompt's old → new lines", () => {
    renderPage();
    expect(screen.queryByTestId("why-prompt-diff")).toBeNull();
    const button = toggle();
    expect(button.tagName).toBe("BUTTON");
    expect(button).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    const diff = screen.getByRole("group", {
      name: "What changed in the prompt",
    });
    expect(diff).toHaveAttribute("data-testid", "why-prompt-diff");
    expect(diff.parentElement).toHaveAttribute(
      "id",
      button.getAttribute("aria-controls"),
    );
    // The design's heading sits above the diff, which names the group.
    expect(screen.getByTestId("why-prompt-diff-heading")).toHaveTextContent(
      "What changed in the prompt",
    );
    const lines = [...diff.querySelectorAll("[data-op]")];
    expect(lines.map((line) => line.dataset.op)).toEqual([
      "same",
      "del",
      "add",
    ]);
    expect(lines[1]).toHaveTextContent(
      "−Check the refund status before replying.",
    );
    expect(lines[2]).toHaveTextContent("+Confirm the refund to the customer.");
  });

  it("opens and closes the diff from the keyboard", async () => {
    const user = userEvent.setup();
    renderPage();
    const button = toggle();
    act(() => button.focus());
    await user.keyboard("{Enter}");
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("why-prompt-diff")).toBeInTheDocument();
    await user.keyboard(" ");
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("why-prompt-diff")).toBeNull();
  });

  it("does not open a prompt change that saved no diff, and keeps its time reachable", async () => {
    state.query = loaded(
      breakdownExplanation({
        result: { events: explanation().result.events },
      }),
    );
    renderPage();
    const row = screen.getByTestId("why-cause-row");
    expect(within(row).queryByRole("button")).toBeNull();
    // The name takes the focus, so the keyboard reaches its tooltip, and
    // the tooltip describes the name rather than replacing it.
    const name = within(row).getByTestId("why-cause-name");
    expect(name).toHaveAttribute("tabindex", "0");
    expect(name).not.toHaveAttribute("aria-label");
    fireEvent.mouseOver(name);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Prompts · Nov 24, 22:10 UTC",
    );
    expect(name).toHaveTextContent("Prompt v2.4");
  });

  it("marks a part that is not the cause", async () => {
    state.query = loaded(
      breakdownExplanation({
        result: {
          cause_event_id: null,
          waterfall: [
            { kind: "anchor", label: "Before", value: 92 },
            {
              kind: "joint",
              label: "Prompt v2.4 + claude-haiku-5-5",
              d: -31,
              event_ids: [PROMPT_EVENT, MODEL_EVENT],
              sources: ["prompt", "model"],
            },
            { kind: "rest", label: "Not explained", d: 0, leads: null },
            { kind: "anchor", label: "After", value: 61 },
          ],
        },
      }),
    );
    renderPage();
    const row = screen.getByTestId("why-cause-row");
    expect(within(row).getByText("Part cause")).toBeInTheDocument();
    expect(within(row).getByTestId("why-cause-points")).toHaveTextContent(
      /^−31$/,
    );
    // They show when the first and the last of them landed, and so does
    // the tooltip.
    expect(within(row).getByTestId("why-cause-when")).toHaveTextContent(
      /^Nov 24, 22:10 – Nov 26, 09:00 UTC$/,
    );
    fireEvent.mouseOver(within(row).getByTestId("why-cause-name"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Prompts + Model & provider · Nov 24, 22:10 – Nov 26, 09:00 UTC",
    );
    // The row opens to each change that landed together (its bar and name
    // opened nothing before), and is found by its first change.
    expect(row).toHaveAttribute("data-event", PROMPT_EVENT);
    fireEvent.click(within(row).getByTestId("why-cause-name"));
    const members = within(row).getAllByTestId("why-joint-member");
    expect(members.map((member) => member.textContent)).toEqual([
      "Prompt v2.4Nov 24, 22:10 UTC",
      "claude-haiku-5-5Nov 26, 09:00 UTC",
    ]);
  });

  it("shows when the change landed beside its name, inside the control", () => {
    renderPage();
    const row = within(caused()).getByTestId("why-cause-row");
    const when = within(row).getByTestId("why-cause-when");
    expect(when).toHaveTextContent(/^Nov 24, 22:10 UTC$/);
    expect(toggle()).toContainElement(when);
  });

  it("heads the diff with the template, its label and both versions", () => {
    const { events } = breakdownExplanation().result;
    state.query = loaded(
      breakdownExplanation({
        result: {
          events: events.map((event) =>
            event.id === PROMPT_EVENT
              ? {
                  ...event,
                  label: "support-main v2.4",
                  diff: {
                    lines: PROMPT_DIFF,
                    label: "refund flow",
                    from: "v2.3",
                  },
                }
              : event,
          ),
        },
      }),
    );
    renderPage();
    fireEvent.click(toggle());
    const diff = screen.getByTestId("why-prompt-diff");
    expect(within(diff).getByTestId("why-prompt-diff-title")).toHaveTextContent(
      /^support-main · refund flow \(v2\.3 → v2\.4\)$/,
    );
    // The header is not a line of the diff.
    expect(diff.querySelectorAll("[data-op]")).toHaveLength(3);
  });

  it("heads the diff with only the names the change knows", () => {
    renderPage();
    fireEvent.click(toggle());
    expect(screen.getByTestId("why-prompt-diff-title")).toHaveTextContent(
      /^Prompt \(v2\.4\)$/,
    );
  });

  // The cause's comparison with the other measures it kept.
  const withMeasures = (alsoMoved, result = {}) => {
    const { comparisons } = explanation().result;
    return breakdownExplanation({
      result: {
        comparisons: {
          ...comparisons,
          [PROMPT_EVENT]: {
            ...comparisons[PROMPT_EVENT],
            also_moved: alsoMoved,
          },
        },
        ...result,
      },
    });
  };

  it("shows the other numbers the change moved once opened", async () => {
    state.query = loaded(withMeasures(ALSO_MOVED));
    renderPage();
    expect(screen.queryByTestId("why-also-moved")).toBeNull();
    fireEvent.click(toggle());
    const moved = screen.getByTestId("why-also-moved");
    const chips = within(moved).getAllByTestId("why-also-moved-chip");
    // The chip says how far the measure moved; its tooltip, from what to
    // what.
    expect(chips.map((chip) => chip.textContent)).toEqual([
      "Error rate +3.1 points",
      "Cost per trace · no change",
    ]);
    fireEvent.mouseOver(chips[0]);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Without this change 1.2% → with it 4.3%",
    );
  });

  it.each([
    [0.0001, 0.0004, "+300%", "$0.0001 → with it $0.0004"],
    // Both read "$0" at three decimals, and at four, where they first read
    // apart, one of them is still "$0".
    [0.000049, 0.000051, "+4.1%", "$0.000049 → with it $0.000051"],
    [1e-7, 4e-7, "+300%", "$0.0000001 → with it $0.0000004"],
    // Never "no change": the chip and its tooltip read the costs apart.
  ])("writes costs %s and %s apart", async (was, is, moved, levels) => {
    state.query = loaded(
      withMeasures([
        {
          metric: "cost_per_trace",
          label: "Cost per trace",
          with: is,
          without: was,
          unit: "USD",
        },
      ]),
    );
    renderPage();
    fireEvent.click(toggle());
    const chips = within(screen.getByTestId("why-also-moved")).getAllByTestId(
      "why-also-moved-chip",
    );
    expect(chips.map((chip) => chip.textContent)).toEqual([
      `Cost per trace ${moved}`,
    ]);
    expect(wordsIn(chips[0])).toBeLessThanOrEqual(6);
    fireEvent.mouseOver(chips[0]);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      `Without this change ${levels}`,
    );
  });

  it("says what the chips compare in the heading's tooltip", async () => {
    state.query = loaded(withMeasures(ALSO_MOVED));
    renderPage();
    fireEvent.click(toggle());
    const heading = within(screen.getByTestId("why-also-moved")).getByText(
      "Also moved",
    );
    expect(heading).toHaveAttribute("tabindex", "0");
    fireEvent.mouseOver(heading);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Without this change → with it, same days",
    );
  });

  it("shows no also-moved chips when the run compared no other measure", () => {
    state.query = loaded(withMeasures([]));
    renderPage();
    fireEvent.click(toggle());
    expect(screen.getByTestId("why-prompt-diff")).toBeInTheDocument();
    expect(screen.queryByTestId("why-also-moved")).toBeNull();
  });

  it("opens a change with no diff when it moved other numbers", async () => {
    const user = userEvent.setup();
    state.query = loaded(
      withMeasures(ALSO_MOVED, { events: explanation().result.events }),
    );
    renderPage();
    const button = toggle();
    act(() => button.focus());
    await user.keyboard("{Enter}");
    expect(button).toHaveAttribute("aria-expanded", "true");
    const body = screen.getByTestId("why-cause-body");
    expect(body).toHaveAttribute("id", button.getAttribute("aria-controls"));
    expect(within(body).queryByTestId("why-prompt-diff")).toBeNull();
    expect(within(body).getByTestId("why-also-moved")).toBeInTheDocument();
    await user.keyboard(" ");
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("why-cause-body")).toBeNull();
  });

  // A release recorded as a marker, measured as the cause, with its notes.
  const releaseCause = (metadata) => {
    const base = breakdownExplanation().result;
    return breakdownExplanation({
      result: {
        events: [...base.events, { ...AGENT_AFTER_EVENT, metadata }],
        cause_event_id: AGENT_AFTER,
        waterfall: waterfallOf(
          92,
          61,
          [step("release-42", -30, AGENT_AFTER, "agent")],
          -1,
        ),
      },
    });
  };
  const openRelease = () =>
    fireEvent.click(
      screen.getByRole("button", { name: "release-42, Nov 27, 10:00 UTC" }),
    );

  it("shows the tools a release removed and added as chips, apart from its notes", () => {
    state.query = loaded(
      releaseCause({
        commit: "abc123",
        tools_removed: "docs_lookup",
        tools_added: "code_search, web_fetch",
      }),
    );
    renderPage();
    openRelease();
    const tools = screen.getByTestId("why-release-tools");
    const chips = [...tools.querySelectorAll("[data-side]")];
    expect(chips.map((chip) => [chip.dataset.side, chip.textContent])).toEqual([
      ["removed", "− docs_lookup"],
      ["added", "+ code_search"],
      ["added", "+ web_fetch"],
    ]);
    expect(chips[0]).toHaveAccessibleName("Removed docs_lookup");
    // The tool lists are not notes too.
    const notes = screen.getByTestId("why-release-notes");
    expect(
      within(notes)
        .getAllByTestId("why-release-note")
        .map((item) => item.textContent),
    ).toEqual(["commitabc123"]);
  });

  it("lists a release's notes as text, linking only its http(s) url", () => {
    state.query = loaded(
      releaseCause({ commit: "abc123", url: "https://ci.example.com/run/42" }),
    );
    renderPage();
    expect(screen.queryByTestId("why-release-notes")).toBeNull();
    openRelease();
    const notes = screen.getByTestId("why-release-notes");
    const items = within(notes).getAllByTestId("why-release-note");
    expect(items.map((item) => item.textContent)).toEqual([
      "commitabc123",
      "urlhttps://ci.example.com/run/42",
    ]);
    const links = within(notes).getAllByRole("link");
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveAttribute("href", "https://ci.example.com/run/42");
    expect(links[0]).toHaveAttribute("target", "_blank");
    expect(links[0]).toHaveAttribute("rel", "noopener noreferrer");
  });

  it.each([
    // eslint-disable-next-line no-script-url -- A script address must stay plain text.
    ["a script", "javascript:alert(1)"],
    ["a data", "data:text/html,<b>x</b>"],
  ])("keeps %s url as plain text", (_label, url) => {
    state.query = loaded(releaseCause({ url }));
    renderPage();
    openRelease();
    const notes = screen.getByTestId("why-release-notes");
    expect(within(notes).queryByRole("link")).toBeNull();
    expect(notes).toHaveTextContent(url);
    expect(notes.querySelector("b")).toBeNull();
  });
});

describe("Checked, not the cause", () => {
  const modelButton = () =>
    screen.getByRole("button", { name: "claude-haiku-5-5, Not it" });

  it("shows the model as one quiet line, and its proof from its name", () => {
    renderPage();
    const list = within(caused()).getByTestId("why-ruled-out");
    expect(list).toHaveTextContent("Checked, not the cause · 1");
    const row = within(list).getByTestId("why-ruled-out-row");
    expect(row).toHaveAttribute("data-lane", "model");
    expect(wordsIn(row)).toBeLessThanOrEqual(4);
    expect(within(row).queryByTestId("why-proof")).toBeNull();
    const button = modelButton();
    expect(button.tagName).toBe("BUTTON");
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    const proof = within(row).getByTestId("why-proof");
    expect(proof).toHaveAttribute("id", button.getAttribute("aria-controls"));
    // The bars are named by model, as the design names them.
    expect(within(proof).getByText("Other models")).toBeInTheDocument();
    expect(within(proof).getByText("60%")).toBeInTheDocument();
    expect(within(proof).getByText("61%")).toBeInTheDocument();
    // The counts are in the bars' tooltip, not a grey sentence.
    expect(proof).not.toHaveTextContent("traces");
  });

  it("keeps the counts and both names in the proof's tooltip", async () => {
    renderPage();
    fireEvent.click(modelButton());
    const proof = screen.getByTestId("why-proof");
    fireEvent.mouseOver(within(proof).getByTestId("why-paired-bars"));
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "claude-haiku-5-5: 60% · ±3.1 points · 240 traces",
    );
    expect(tip).toHaveTextContent(
      "Other models: 61% · ±1.5 points · 980 traces",
    );
  });

  it("opens and closes the proof from the keyboard", async () => {
    const user = userEvent.setup();
    renderPage();
    const button = modelButton();
    act(() => button.focus());
    await user.keyboard("{Enter}");
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("why-proof")).toBeInTheDocument();
    await user.keyboard(" ");
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("why-proof")).toBeNull();
  });

  it("says where the change came from and when it landed in its tooltip", async () => {
    renderPage();
    fireEvent.mouseOver(modelButton());
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Model & provider · Nov 26, 09:00 UTC",
    );
  });

  it("draws no range ticks where the run kept no likely range", () => {
    const { comparisons } = explanation().result;
    state.query = loaded(
      breakdownExplanation({
        result: {
          comparisons: {
            ...comparisons,
            [MODEL_EVENT]: {
              with: { value: 60, n: 240 },
              without: { value: 61, n: 980 },
            },
          },
        },
      }),
    );
    renderPage();
    fireEvent.click(modelButton());
    const proof = screen.getByTestId("why-proof");
    expect(within(proof).getByText("60%")).toBeInTheDocument();
    expect(within(proof).queryAllByTestId("why-bar-range")).toHaveLength(0);
  });

  it("has nothing to open for a change ruled out with no comparison kept", () => {
    const { comparisons } = explanation().result;
    state.query = loaded(
      breakdownExplanation({
        result: { comparisons: { [PROMPT_EVENT]: comparisons[PROMPT_EVENT] } },
      }),
    );
    renderPage();
    const row = within(caused()).getByTestId("why-ruled-out-row");
    expect(row).toHaveTextContent("claude-haiku-5-5Not it");
    expect(within(row).queryByRole("button")).toBeNull();
    expect(within(row).getByTestId("why-ruled-out-name")).toHaveAttribute(
      "tabindex",
      "0",
    );
    expect(within(row).queryByTestId("why-proof")).toBeNull();
  });

  // The Agent lane's release landed after the number started to move.
  const withAfter = () => {
    const base = breakdownExplanation().result;
    return breakdownExplanation({
      result: {
        events: [...base.events, AGENT_AFTER_EVENT],
        sources: base.sources.map((s) =>
          s.source === "agent" ? AGENT_AFTER_SOURCE : s,
        ),
      },
    });
  };
  const afterButton = () =>
    screen.getByRole("button", { name: "release-42, Came after" });

  it("lists a change that came after below the ones ruled out", () => {
    state.query = loaded(withAfter());
    renderPage();
    const list = within(caused()).getByTestId("why-ruled-out");
    expect(list).toHaveTextContent("Checked, not the cause · 2");
    const rows = within(list).getAllByTestId("why-ruled-out-row");
    expect(rows.map((row) => [row.dataset.lane, row.dataset.state])).toEqual([
      ["model", "not_it"],
      ["agent", "after"],
    ]);
    expect(rows[1]).toHaveTextContent("release-42Came after");
    // One quiet line: the reason waits behind the name.
    expect(wordsIn(rows[1])).toBeLessThanOrEqual(4);
    expect(within(rows[1]).queryByTestId("why-ruled-out-reason")).toBeNull();
  });

  it("opens a change that came after to its reason, from the keyboard too", async () => {
    const user = userEvent.setup();
    state.query = loaded(withAfter());
    renderPage();
    const button = afterButton();
    act(() => button.focus());
    await user.keyboard("{Enter}");
    expect(button).toHaveAttribute("aria-expanded", "true");
    const proof = screen.getByTestId("why-proof");
    expect(proof).toHaveAttribute("id", button.getAttribute("aria-controls"));
    const reason = within(proof).getByTestId("why-ruled-out-reason");
    expect(reason).toHaveTextContent(
      /^Landed Nov 27, after it started Nov 24$/,
    );
    expect(wordsIn(reason)).toBeLessThanOrEqual(10);
    // The run compared nothing for it, so there are no bars.
    expect(within(proof).queryByTestId("why-paired-bars")).toBeNull();
    await user.keyboard(" ");
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("why-ruled-out-reason")).toBeNull();
  });

  it("writes a same-day reason with its day once, within 10 words", () => {
    const base = breakdownExplanation().result;
    state.query = loaded(
      breakdownExplanation({
        result: {
          events: [
            ...base.events,
            { ...AGENT_AFTER_EVENT, at: "2026-11-24T23:30:00+00:00" },
          ],
          sources: base.sources.map((s) =>
            s.source === "agent" ? AGENT_AFTER_SOURCE : s,
          ),
        },
      }),
    );
    renderPage();
    fireEvent.click(afterButton());
    const reason = screen.getByTestId("why-ruled-out-reason");
    expect(reason).toHaveTextContent(
      /^Nov 24 UTC: started 22:00, landed 23:30$/,
    );
    expect(wordsIn(reason)).toBeLessThanOrEqual(10);
  });

  it("lists a lane that came after with no change saved, by its name", () => {
    // The fixture's Evals lane came after, with no event id.
    const evalAfter = ALL_STATES_SOURCES.find((s) => s.source === "eval");
    const base = breakdownExplanation().result;
    state.query = loaded(
      breakdownExplanation({
        result: {
          sources: base.sources.map((s) =>
            s.source === "eval" ? evalAfter : s,
          ),
        },
      }),
    );
    renderPage();
    const list = within(caused()).getByTestId("why-ruled-out");
    expect(list).toHaveTextContent("Checked, not the cause · 2");
    const rows = within(list).getAllByTestId("why-ruled-out-row");
    expect(rows.map((row) => [row.dataset.lane, row.dataset.state])).toEqual([
      ["model", "not_it"],
      ["eval", "after"],
    ]);
    expect(rows[1]).toHaveTextContent("EvalsCame after");
    fireEvent.click(within(rows[1]).getByRole("button"));
    const reason = within(rows[1]).getByTestId("why-ruled-out-reason");
    expect(reason).toHaveTextContent(/^Tone v4, Nov 27, after it started$/);
    expect(wordsIn(reason)).toBeLessThanOrEqual(10);
  });

  it("lists a release's notes under a change that came after", () => {
    const base = breakdownExplanation().result;
    state.query = loaded(
      breakdownExplanation({
        result: {
          events: [
            ...base.events,
            { ...AGENT_AFTER_EVENT, metadata: { commit: "abc123" } },
          ],
          sources: base.sources.map((s) =>
            s.source === "agent" ? AGENT_AFTER_SOURCE : s,
          ),
        },
      }),
    );
    renderPage();
    expect(screen.queryByTestId("why-release-notes")).toBeNull();
    fireEvent.click(afterButton());
    const proof = screen.getByTestId("why-proof");
    const notes = within(proof).getByTestId("why-release-notes");
    expect(
      within(notes)
        .getAllByTestId("why-release-note")
        .map((item) => item.textContent),
    ).toEqual(["commitabc123"]);
  });

  it("shows the section for a change that came after alone", () => {
    const base = explanation().result;
    state.query = loaded(
      explanation({
        result: {
          events: [...base.events, AGENT_AFTER_EVENT],
          sources: base.sources.map((s) => {
            if (s.source === "agent") return AGENT_AFTER_SOURCE;
            return s.state === "not_it" ? { ...s, state: "no_change" } : s;
          }),
        },
      }),
    );
    renderPage();
    const rows = within(caused()).getAllByTestId("why-ruled-out-row");
    expect(rows.map((row) => row.dataset.state)).toEqual(["after"]);
  });
});

describe("Where it dropped", () => {
  const where = () => screen.getByRole("region", { name: "Where it dropped" });
  const noWhere = () =>
    screen.queryByRole("region", { name: "Where it dropped" });

  it("answers in numbers and shows four rows and the rest, the worst one marked", () => {
    renderPage();
    expect(within(where()).getByTestId("why-where-answer")).toHaveTextContent(
      /^checkout −37 · overall −31$/,
    );
    expect(
      within(where()).getByRole("button", { name: "Split by: Auto" }),
    ).toBeInTheDocument();
    const rows = within(where()).getAllByTestId("why-where-row");
    expect(rows.map((row) => row.textContent)).toEqual([
      "checkout−37",
      "refunds−28",
      "orders−27",
      "Not set−20",
      "Other−22",
    ]);
    expect(rows.map((row) => row.dataset.worst ?? null)).toEqual([
      "true",
      null,
      null,
      null,
      null,
    ]);
  });

  it("names each row by its value and its change, and describes it in the tooltip", async () => {
    renderPage();
    const rows = within(where()).getAllByRole("listitem");
    expect(rows.map((row) => row.getAttribute("aria-label"))).toEqual([
      "checkout, −37",
      "refunds, −28",
      "orders, −27",
      "Not set, −20",
      "Other, −22",
    ]);
    expect(rows[0]).toHaveAccessibleName("checkout, −37");
    fireEvent.mouseOver(rows[0]);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "checkout · 92% → 55% · 420 counted after · likely range ±4.1 points",
    );
    // The tooltip does not replace the row's name.
    expect(rows[0]).toHaveAccessibleName("checkout, −37");
  });

  it("names its dots and stays within 24 words with the most rows", () => {
    renderPage();
    expect(within(where()).getByTestId("why-where-legend")).toHaveTextContent(
      /^BeforeAfter$/,
    );
    expect(wordsIn(where())).toBeLessThanOrEqual(24);
  });

  it("leaves out a split by the cause's own attribute", () => {
    state.query = loaded(
      breakdownExplanation({
        result: {
          decompose: serviceSplit(
            {},
            { segment_key: "attr:gen_ai.prompt.template.version" },
          ),
        },
      }),
    );
    renderPage();
    expect(noWhere()).toBeNull();
  });

  it("keeps a split by that attribute when another change leads", async () => {
    state.query = loaded(
      breakdownExplanation({
        result: {
          cause_event_id: MODEL_EVENT,
          decompose: serviceSplit(
            {},
            { segment_key: "attr:gen_ai.prompt.template.version" },
          ),
        },
      }),
    );
    renderPage();
    expect(within(where()).getAllByTestId("why-where-row")).toHaveLength(5);
    // Auto names the saved key in its tooltip.
    fireEvent.mouseOver(
      within(where()).getByRole("button", { name: "Split by: Auto" }),
    );
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Auto: by gen_ai.prompt.template.version",
    );
  });

  it("says why when the split could not be read, with no rows", () => {
    state.query = loaded(
      breakdownExplanation({
        result: {
          decompose: {
            segment_key: "service_name",
            split: null,
            reason: "unavailable",
          },
        },
      }),
    );
    renderPage();
    expect(where()).toHaveTextContent("Could not be read for this window");
    expect(within(where()).queryAllByTestId("why-where-row")).toHaveLength(0);
  });

  it("shows nothing when the split does not apply", () => {
    state.query = loaded(
      breakdownExplanation({
        result: {
          decompose: {
            segment_key: "service_name",
            split: null,
            reason: "metric_not_supported",
          },
        },
      }),
    );
    renderPage();
    expect(noWhere()).toBeNull();
  });
});

describe("Ask about this change", () => {
  const WINDOW = ["2026-11-18T00:00:00.000Z", "2026-12-02T00:00:00.000Z"];
  const input = () =>
    screen.getByRole("textbox", { name: "Ask about this change" });

  it("keeps no hand-off in session storage until a question is asked", () => {
    renderPage();
    expect(input()).toBeInTheDocument();
    expect(handoffs()).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Report" }));
    expect(handoffs()).toHaveLength(1);
  });

  it("opens Observe Ask with the scope, the windows and the split by version", () => {
    renderPage();
    fireEvent.change(input(), {
      target: { value: "Which replies escalated?" },
    });
    fireEvent.keyDown(input(), { key: "Enter" });
    const { path, params, seed } = landing();
    expect(path).toBe("/dashboard/insights/p1/ask");
    expect(params.get("new")).toBe("1");
    expect(params.get("unit")).toBe("traces");
    expect(seed).toMatchObject({
      unit: "traces",
      filters: [],
      dateOption: "Custom",
      window: WINDOW,
      label: "Whole project · Nov 18 – Dec 1",
      questions: [{ question: "Which replies escalated?" }],
      windows: {
        before: ["2026-11-18T00:00:00.000Z", "2026-11-24T22:00:00.000Z"],
        after: ["2026-11-24T22:00:00.000Z", "2026-12-02T00:00:00.000Z"],
      },
      split: {
        lane: "prompt",
        value: "3f1c9a52-0000-4000-8000-000000000024",
        label: "Prompt v2.4",
      },
    });
    // The answer type is left to Ask's editor.
    expect(seed.questions[0]).not.toHaveProperty("answerType");
  });

  it("offers three story suggestions while the input has focus, and asks one", () => {
    renderPage();
    expect(screen.queryByTestId("why-ask-suggestions")).toBeNull();
    fireEvent.focus(input());
    const suggestions = screen.getByTestId("why-ask-suggestions");
    const chips = within(suggestions).getAllByRole("button");
    expect(chips.map((chip) => chip.textContent)).toEqual([
      "Did replies change after Prompt v2.4?",
      "Which Prompt v2.4 traces went wrong?",
      "What went wrong in checkout?",
    ]);
    // A chip cut short by its width still names its whole question.
    expect(chips[0]).toHaveAttribute(
      "title",
      "Did replies change after Prompt v2.4?",
    );
    fireEvent.click(chips[2]);
    expect(landing().seed.questions).toEqual([
      { question: "What went wrong in checkout?" },
    ]);
  });

  it("puts the story's own question first, from what the runs did differently", () => {
    // The runs with Prompt v2.4 called reminder.create far less: the
    // coloured behaviour row is the story's question, as the design's
    // first chip asks the story's own check.
    state.query = loaded(
      breakdownExplanation({ result: { behaviour: behaviour() } }),
    );
    renderPage();
    fireEvent.focus(input());
    const suggestions = screen.getByTestId("why-ask-suggestions");
    const chips = within(suggestions).getAllByRole("button");
    expect(chips.map((chip) => chip.textContent)).toEqual([
      "Fewer reminder.create calls with Prompt v2.4?",
      "Which Prompt v2.4 traces went wrong?",
      "What went wrong in checkout?",
    ]);
    expect(countWords(chips[0].textContent)).toBeLessThanOrEqual(6);
    const question =
      "Why do runs with Prompt v2.4 have fewer reminder.create calls than runs without it?";
    expect(chips[0]).toHaveAttribute("title", question);
    fireEvent.click(chips[0]);
    expect(landing().seed.questions).toEqual([{ question }]);
  });

  it("keeps the general first question when no behaviour row stands out", () => {
    const flat = behaviour({
      summary: { rows: [{ label: "Spans", a: 2, b: 2.1, change: 0.05 }] },
    });
    state.query = loaded(breakdownExplanation({ result: { behaviour: flat } }));
    renderPage();
    fireEvent.focus(input());
    const suggestions = screen.getByTestId("why-ask-suggestions");
    const chips = within(suggestions).getAllByRole("button");
    expect(chips[0]).toHaveTextContent("Did replies change after Prompt v2.4?");
  });

  it("writes the first suggestion from the family", () => {
    state.query = loaded(breakdownExplanation({ result: { family: "users" } }));
    renderPage();
    fireEvent.focus(input());
    const suggestions = screen.getByTestId("why-ask-suggestions");
    const chips = within(suggestions).getAllByRole("button");
    expect(chips[0]).toHaveTextContent("Is this a new kind of request?");
    fireEvent.click(chips[0]);
    expect(landing().seed).toMatchObject({
      questions: [{ question: "Is this a new kind of request?" }],
      title: "Why did Task completion drop?",
      explanationId: "e1",
    });
  });

  it("keeps the suggestions while the keyboard moves to them", () => {
    renderPage();
    fireEvent.focus(input());
    const suggestions = screen.getByTestId("why-ask-suggestions");
    const chip = within(suggestions).getByRole("button", {
      name: "What went wrong in checkout?",
    });
    fireEvent.blur(input(), { relatedTarget: chip });
    fireEvent.focus(chip);
    expect(screen.getByTestId("why-ask-suggestions")).toContainElement(chip);
    fireEvent.keyDown(chip, { key: "Enter" });
    expect(landing().seed.questions[0].question).toBe(
      "What went wrong in checkout?",
    );
  });

  it("hides the suggestions when the focus leaves the row", () => {
    renderPage();
    fireEvent.focus(input());
    expect(screen.getByTestId("why-ask-suggestions")).toBeInTheDocument();
    fireEvent.blur(input(), { relatedTarget: null });
    expect(screen.queryByTestId("why-ask-suggestions")).toBeNull();
  });

  it("asks the first suggestion on Enter with nothing typed", () => {
    renderPage();
    fireEvent.change(input(), { target: { value: "   " } });
    fireEvent.keyDown(input(), { key: "Enter" });
    expect(landing().seed.questions).toEqual([
      { question: "Did replies change after Prompt v2.4?" },
    ]);
  });

  it("does nothing on Enter with nothing typed and nothing to suggest", () => {
    // Nothing moved and nothing leads: no suggestion to ask.
    const quiet = explanation({
      result: { change: null, cause_event_id: null },
    });
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/"]}>
          <Routes>
            <Route
              path="/"
              element={<AskAboutChange explanation={quiet} projectId="p1" />}
            />
            <Route path="*" element={<Landed />} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>,
    );
    fireEvent.keyDown(input(), { key: "Enter" });
    expect(screen.queryByTestId("landed")).toBeNull();
    expect(input()).toBeInTheDocument();
    expect(handoffs()).toEqual([]);
  });

  it("hands a live topic over to Ask whole, in Topics' units, with the way back", () => {
    const base = explanation();
    const topic = {
      type: "topic_measure",
      id: "resolution_rate",
      topic_id: "refund-status",
      lens: "want",
      name: "Refund status",
    };
    const topicExplanation = explanation({
      metric: topic,
      request: { ...base.request, metric: topic },
    });
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={["/"]}>
            <Routes>
              <Route
                path="/"
                element={
                  <AskAboutChange
                    explanation={topicExplanation}
                    projectId="p1"
                  />
                }
              />
              <Route path="*" element={<Landed />} />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    fireEvent.change(input(), { target: { value: "Was it resolved?" } });
    fireEvent.keyDown(input(), { key: "Enter" });
    const { path, seed } = landing();
    expect(path).toBe("/dashboard/insights/p1/ask");
    expect(seed).toMatchObject({
      unit: "sessions",
      topic: {
        lens: "want",
        topicId: "refund-status",
        name: "Refund status",
      },
      label: "Refund status · Nov 18 – Dec 1",
      questions: [{ question: "Was it resolved?" }],
      back: {
        label: "Back",
        href: "/dashboard/insights/p1/reports/why/e1",
        from: "From the explanation: Why did Refund status drop? · split by prompt version",
      },
    });
  });

  it("reports on a topic's sessions from both sides of the change when the groups are a version split", async () => {
    const base = explanation();
    const topic = {
      type: "topic_measure",
      id: "resolution_rate",
      topic_id: "refund-status",
      lens: "want",
      name: "Refund status",
    };
    const topicExplanation = explanation({
      metric: topic,
      request: { ...base.request, metric: topic },
    });
    topicUnits.mockReset();
    topicUnits.mockResolvedValue({ unit: "sessions", unit_ids: ["s1", "s2"] });
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={["/"]}>
            <Routes>
              <Route
                path="/"
                element={
                  <AskAboutChange
                    explanation={topicExplanation}
                    projectId="p1"
                  />
                }
              />
              <Route path="*" element={<Landed />} />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Report" }));
    await screen.findByTestId("landed");
    const { path, seed } = landing();
    expect(path).toBe("/dashboard/insights/p1/reports");
    // As many of the topic's sessions from the days after the change as
    // from the days before, so the earlier versions are not crowded out by
    // the newest sessions, and the report spans the days Ask reads. The
    // server puts each in its group by the prompt version it ran.
    expect(topicUnits).toHaveBeenCalledTimes(2);
    const [first, second] = topicUnits.mock.calls;
    expect(first.slice(0, 2)).toEqual(["p1", "refund-status"]);
    expect(second.slice(0, 2)).toEqual(["p1", "refund-status"]);
    expect([first[2].start, first[2].end]).toEqual(seed.windows.after);
    expect([second[2].start, second[2].end]).toEqual(seed.windows.before);
    expect([first[2].limit, second[2].limit]).toEqual([500, 500]);
    expect([seed.windows.before[0], seed.windows.after[1]]).toEqual(
      seed.compare.split.window,
    );
    expect(seed.compare).toMatchObject({
      a: { label: "Prompt v2.4" },
      b: { label: "earlier versions" },
      split: { lane: "prompt" },
    });
    expect(seed.population.map((row) => row.id)).toEqual(["s1", "s2"]);
  });

  it("asks nothing and opens no report without a project", () => {
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/"]}>
          <Routes>
            <Route
              path="/"
              element={
                <AskAboutChange
                  explanation={breakdownExplanation()}
                  projectId={null}
                />
              }
            />
            <Route path="*" element={<Landed />} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>,
    );
    fireEvent.change(input(), {
      target: { value: "Which replies escalated?" },
    });
    fireEvent.keyDown(input(), { key: "Enter" });
    fireEvent.click(screen.getByRole("button", { name: "Report" }));
    expect(screen.queryByTestId("landed")).toBeNull();
    expect(handoffs()).toEqual([]);
  });

  it("opens a new report in Observe Insights from the outlined Report button", () => {
    renderPage();
    const button = screen.getByRole("button", { name: "Report" });
    expect(button).toHaveClass("MuiButton-outlined");
    fireEvent.click(button);
    const { path, params, seed } = landing();
    expect(path).toBe("/dashboard/insights/p1/reports");
    expect(params.get("new")).toBe("1");
    // A before/after report over both groups' days, its groups split by the
    // prompt version each trace ran.
    expect(seed).toMatchObject({
      unit: "traces",
      dateOption: "Custom",
      window: WINDOW,
      label: "Whole project · Nov 18 – Dec 1",
      source: "Change explanation",
      title: "Why did Task completion drop?",
      explanationId: "e1",
      question:
        "What do Prompt v2.4 traces do differently from earlier versions?",
      split: { lane: "prompt", label: "Prompt v2.4" },
      compare: {
        a: { label: "Prompt v2.4" },
        b: { label: "earlier versions" },
        split: { lane: "prompt" },
      },
    });
    expect(seed.compare.a.window).toBeUndefined();
  });

  it("names the report's scope in the button's tooltip", async () => {
    renderPage();
    fireEvent.mouseOver(screen.getByRole("button", { name: "Report" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "New report on Whole project · Nov 18 – Dec 1",
    );
  });

  it("adds at most 4 words at rest", () => {
    renderPage();
    const row = screen.getByRole("region", { name: "Ask about this change" });
    expect(wordsIn(row)).toBeLessThanOrEqual(4);
  });
});

describe("waterfallCaption", () => {
  const column = (eventIds) => ({ kind: "step", eventIds });

  it("writes a rate's change in points, and how to reach a row", () => {
    expect(
      waterfallCaption({
        columns: [column(["e1"])],
        total: -31,
        unit: "%",
        digits: 0,
      }),
    ).toBe("The 31-point drop, split by cause. Click a bar to go to its row.");
  });

  it("writes any other unit's change in that unit, and a rise as a rise", () => {
    expect(
      waterfallCaption({
        columns: [column([])],
        total: 120,
        unit: "ms",
        digits: 0,
      }),
    ).toBe("The 120 ms rise, split by cause.");
  });

  it("says nothing without a waterfall", () => {
    expect(waterfallCaption(null)).toBe("");
  });
});

describe("The page's order", () => {
  it("reads the answer, what caused how much, where it dropped, the behaviour, then Ask", () => {
    state.query = loaded(
      breakdownExplanation({ result: { behaviour: behaviour() } }),
    );
    renderPage();
    const order = [
      screen.getByRole("region", { name: "The answer" }),
      caused(),
      screen.getByRole("region", { name: "Where it dropped" }),
      screen.getByTestId("why-behaviour"),
      screen.getByRole("region", { name: "Ask about this change" }),
    ];
    for (let i = 1; i < order.length; i += 1) {
      expect(
        order[i - 1].compareDocumentPosition(order[i]) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
    }
  });
});

describe("Word caps", () => {
  it("keeps every section title within 6 words, counted on the page", () => {
    renderPage();
    for (const name of ["What caused how much", "Where it dropped"]) {
      const region = screen.getByRole("region", { name });
      const title = within(region).getByText(name);
      expect(wordsIn(title)).toBeGreaterThan(0);
      expect(wordsIn(title)).toBeLessThanOrEqual(6);
    }
  });

  it("keeps the answer line of Where it dropped within 10 words, counted on the page", () => {
    renderPage();
    const answer = within(
      screen.getByRole("region", { name: "Where it dropped" }),
    ).getByTestId("why-where-answer");
    expect(wordsIn(answer)).toBeGreaterThan(0);
    expect(wordsIn(answer)).toBeLessThanOrEqual(10);
  });

  it("keeps a cause row a name and numbers, and each also-moved chip short", () => {
    const { comparisons } = explanation().result;
    state.query = loaded(
      breakdownExplanation({
        result: {
          comparisons: {
            ...comparisons,
            [PROMPT_EVENT]: {
              ...comparisons[PROMPT_EVENT],
              also_moved: ALSO_MOVED,
            },
          },
        },
      }),
    );
    renderPage();
    const row = within(caused()).getByTestId("why-cause-row");
    // "Prompt v2.4 Nov 24, 22:10 UTC −30 With 55% Without 91%".
    expect(wordsIn(row)).toBeLessThanOrEqual(12);
    fireEvent.click(
      screen.getByRole("button", { name: "Prompt v2.4, Nov 24, 22:10 UTC" }),
    );
    for (const chip of screen.getAllByTestId("why-also-moved-chip")) {
      expect(wordsIn(chip)).toBeLessThanOrEqual(6);
    }
    expect(
      wordsIn(screen.getByTestId("why-prompt-diff-title")),
    ).toBeLessThanOrEqual(8);
  });

  it("keeps the rollout label within 3 words", () => {
    renderPage();
    expect(
      wordsIn(screen.getByTestId("why-waterfall-rollout")),
    ).toBeLessThanOrEqual(3);
  });

  it.each([
    ["even", EVEN_SPLIT, "Even across services · −31 overall"],
    [
      "unclear",
      { even: true, worst: null },
      "No clear gap between services · −31 overall",
    ],
  ])(
    "keeps an %s split's answer line within 10 words",
    (_label, split, said) => {
      state.query = loaded(
        breakdownExplanation({ result: { decompose: serviceSplit(split) } }),
      );
      renderPage();
      const answer = screen.getByTestId("why-where-answer");
      expect(answer).toHaveTextContent(said);
      expect(wordsIn(answer)).toBeLessThanOrEqual(10);
    },
  );
});
