import React from "react";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({ query: null }));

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

import { readHandoff } from "src/sections/projects/observeHandoff";
import { setInsightsHubOverride } from "../../insightsHubFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import { countWords } from "../whyApi";
import AskAboutChange from "../AskAboutChange";
import WhyPage from "../WhyPage";
import {
  MODEL_EVENT,
  PROMPT_CAUSE_SOURCES,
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

const renderPage = () =>
  render(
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
    </ThemeProvider>,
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
// trailing zero counts: "30.2" in the headline's "30.2 of 31", and the
// cause row and the cause's bar without their sign.
const headline = () => screen.getByRole("heading", { level: 3 }).textContent;
const headlinePoints = () => headline().match(/([\d.,]+) of/)[1];
const unsigned = (text) => text.replace(/^[−+]/, "");
const causePoints = () =>
  unsigned(within(caused()).getByTestId("why-cause-points").textContent);
const causeBarPoints = () => {
  const bar = waterfall().querySelector("[data-head='true']");
  return unsigned(within(bar).getByTestId("why-waterfall-value").textContent);
};
// The headline, the cause's bar and the cause row print one string.
const expectOneCauseString = (points) => {
  expect(headlinePoints()).toBe(points);
  expect(causeBarPoints()).toBe(points);
  expect(causePoints()).toBe(points);
};

beforeEach(() => {
  setInsightsHubOverride(true);
  setWhyExplainerOverride(true);
  sessionStorage.clear();
  state.query = loaded(breakdownExplanation());
});

afterEach(() => {
  setInsightsHubOverride(null);
  setWhyExplainerOverride(null);
});

describe("What caused how much", () => {
  it("shows Before, the cause, the rest and After, rounded like the headline", () => {
    renderPage();
    expect(barValues()).toEqual(["92%", "−30.2", "−0.8", "61%"]);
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

  it("prints the cause's points as the headline does", () => {
    renderPage();
    expect(headline()).toBe("Prompt v2.4 · 30.2 of 31 points");
    expectOneCauseString("30.2");
    expect(barValues()[1]).toBe("−30.2");
  });

  it("keeps the cause at the headline's points where a shared rounding would not", () => {
    const base = explanation().result;
    state.query = loaded(
      breakdownExplanation({
        result: {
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
        },
      }),
    );
    renderPage();
    expect(headline()).toBe("Prompt v2.4 · 30.2 of 30.9 points");
    expectOneCauseString("30.2");
    expect(barValues()).toEqual(["92%", "−30.2", "−0.7", "61.1%"]);
  });

  it("keeps the parts adding up to the change where rounding each would not", () => {
    state.query = loaded(
      breakdownExplanation({
        result: {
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
        },
      }),
    );
    renderPage();
    // Largest remainder: the first of two equal halves takes the missing
    // tenth, so the parts add up to −31 (rounding each gives −31.1).
    expect(barValues()).toEqual(["92%", "−10.2", "−10.3", "−10.5", "61%"]);
  });

  it("prints end bars that agree with the parts", () => {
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
    // 92.3 − 29.5 − 1.3 = 61.5, where whole numbers would read 92 − 31 = 62.
    expect(barValues()).toEqual(["92.3%", "−29.5", "−1.3", "61.5%"]);
  });

  it("writes every part at the same decimals when the cause is 10 or more and the change under 10", () => {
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
    // A change of −9.8 beside a cause of −10.45: two decimals for both.
    state.query = loaded(
      breakdownExplanation({
        result: {
          verdict: verdictOf("Prompt v2.4 · 10.4 of 9.8 points"),
          waterfall: waterfallFor(82.2, 0.65),
        },
      }),
    );
    const { unmount } = renderPage();
    expect(barValues()).toEqual(["92%", "−10.45", "+0.65", "82.2%"]);
    expect(within(caused()).getByTestId("why-cause-points")).toHaveTextContent(
      /^−10\.45$/,
    );
    // The headline writes the cause as the bar and the row do.
    expect(headline()).toBe("Prompt v2.4 · 10.45 of 9.8 points");
    expectOneCauseString("10.45");
    unmount();
    // A part with a trailing zero keeps it: "+0.60", not "+0.6".
    state.query = loaded(
      breakdownExplanation({
        result: {
          verdict: verdictOf("Prompt v2.4 · 10.4 of 9.85 points"),
          waterfall: waterfallFor(82.15, 0.6),
        },
      }),
    );
    const { unmount: unmountRest } = renderPage();
    expect(barValues()).toEqual(["92%", "−10.45", "+0.60", "82.15%"]);
    expect(headline()).toBe("Prompt v2.4 · 10.45 of 9.85 points");
    expectOneCauseString("10.45");
    unmountRest();
    // The cause row and the headline pad too: "10.40" beside "+0.65", not
    // "10.4".
    state.query = loaded(
      breakdownExplanation({
        result: {
          verdict: verdictOf("Prompt v2.4 · 10.4 of 9.75 points"),
          waterfall: waterfallOf(
            92,
            82.25,
            [step("Prompt v2.4", -10.4, PROMPT_EVENT, "prompt")],
            0.65,
          ),
        },
      }),
    );
    renderPage();
    expect(barValues()).toEqual(["92%", "−10.40", "+0.65", "82.25%"]);
    expect(within(caused()).getByTestId("why-cause-points")).toHaveTextContent(
      /^−10\.40$/,
    );
    expect(headline()).toBe("Prompt v2.4 · 10.40 of 9.75 points");
    expectOneCauseString("10.40");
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

  it("shows nothing when nothing was measured or ruled out", () => {
    const base = explanation().result;
    state.query = loaded(
      explanation({
        result: {
          sources: base.sources.map((s) =>
            s.state === "not_it" ? { ...s, state: "after" } : s,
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

describe("The cause rows", () => {
  const toggle = () =>
    screen.getByRole("button", {
      name: "Prompt v2.4, what changed in the prompt",
    });

  it("shows the cause's points as the waterfall rounds them, and both groups", () => {
    renderPage();
    const row = within(caused()).getByTestId("why-cause-row");
    expect(row).toHaveAttribute("data-event", PROMPT_EVENT);
    expect(within(row).getByTestId("why-cause-points")).toHaveTextContent(
      /^−30\.2$/,
    );
    // One-word bar labels: the row already names the change.
    expect(within(row).getByText("With")).toBeInTheDocument();
    expect(within(row).getByText("Without")).toBeInTheDocument();
    expect(within(row).queryByText("Other versions")).toBeNull();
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
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "Prompt v2.4: 55% · ±1.9 points · 1,200 traces",
    );
    expect(tip).toHaveTextContent(
      "Other versions: 91% · ±1.4 points · 310 traces",
    );
    expect(tip).toHaveTextContent("Both on the same days");
  });

  it("keeps the points and the bars outside the control that opens the diff", () => {
    renderPage();
    const row = within(caused()).getByTestId("why-cause-row");
    const points = within(row).getByText("−30.2");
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
    // No caption row: the +/− tints say old → new.
    expect(diff).not.toHaveTextContent("What changed in the prompt");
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

  it("marks a part that is not the cause", () => {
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
    expect(within(proof).getByText("Without")).toBeInTheDocument();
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
});

describe("Where it dropped", () => {
  const where = () => screen.getByRole("region", { name: "Where it dropped" });
  const noWhere = () =>
    screen.queryByRole("region", { name: "Where it dropped" });

  it("answers in numbers and shows four rows, the worst one marked", () => {
    renderPage();
    expect(within(where()).getByTestId("why-where-answer")).toHaveTextContent(
      /^checkout −37 · overall −31$/,
    );
    expect(where()).toHaveTextContent("By service");
    const rows = within(where()).getAllByTestId("why-where-row");
    expect(rows.map((row) => row.textContent)).toEqual([
      "checkout−37",
      "refunds−28",
      "orders−27",
      "Not set−20",
    ]);
    expect(rows.map((row) => row.dataset.worst ?? null)).toEqual([
      "true",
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
    ]);
    expect(rows[0]).toHaveAccessibleName("checkout, −37");
    fireEvent.mouseOver(rows[0]);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "checkout · 92% → 55% · 420 counted after · likely range ±4.1 points",
    );
    // The tooltip does not replace the row's name.
    expect(rows[0]).toHaveAccessibleName("checkout, −37");
  });

  it("stays within 24 words with the most rows the API returns", () => {
    renderPage();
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

  it("keeps a split by that attribute when another change leads", () => {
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
    expect(where()).toHaveTextContent("By gen_ai.prompt.template.version");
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

  it("opens the hub's Ask with the scope, the windows and the split by version", () => {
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

  it("offers the day's suggestion while the input has focus, and asks it", () => {
    renderPage();
    expect(screen.queryByTestId("why-ask-suggestions")).toBeNull();
    fireEvent.focus(input());
    const suggestions = screen.getByTestId("why-ask-suggestions");
    const chips = within(suggestions).getAllByRole("button");
    expect(chips.map((chip) => chip.textContent)).toEqual([
      "What changed around Nov 24?",
    ]);
    // The chip shows the whole question, so it has no tooltip repeating it.
    expect(chips[0]).not.toHaveAttribute("title");
    expect(chips[0]).not.toHaveAttribute("aria-describedby");
    fireEvent.click(chips[0]);
    expect(landing().seed.questions).toEqual([
      { question: "What changed around Nov 24?" },
    ]);
  });

  it("keeps the suggestions while the keyboard moves to them", () => {
    renderPage();
    fireEvent.focus(input());
    const suggestions = screen.getByTestId("why-ask-suggestions");
    const chip = within(suggestions).getByRole("button", {
      name: "What changed around Nov 24?",
    });
    fireEvent.blur(input(), { relatedTarget: chip });
    fireEvent.focus(chip);
    expect(screen.getByTestId("why-ask-suggestions")).toContainElement(chip);
    fireEvent.keyDown(chip, { key: "Enter" });
    expect(landing().seed.questions[0].question).toBe(
      "What changed around Nov 24?",
    );
  });

  it("hides the suggestions when the focus leaves the row", () => {
    renderPage();
    fireEvent.focus(input());
    expect(screen.getByTestId("why-ask-suggestions")).toBeInTheDocument();
    fireEvent.blur(input(), { relatedTarget: null });
    expect(screen.queryByTestId("why-ask-suggestions")).toBeNull();
  });

  it("does nothing on Enter with nothing typed", () => {
    renderPage();
    fireEvent.keyDown(input(), { key: "Enter" });
    fireEvent.change(input(), { target: { value: "   " } });
    fireEvent.keyDown(input(), { key: "Enter" });
    expect(screen.queryByTestId("landed")).toBeNull();
    expect(input()).toBeInTheDocument();
    expect(handoffs()).toEqual([]);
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

  it("opens a new report in the hub's Reports from the outlined Report button", () => {
    renderPage();
    const button = screen.getByRole("button", { name: "Report" });
    expect(button).toHaveClass("MuiButton-outlined");
    fireEvent.click(button);
    const { path, params, seed } = landing();
    expect(path).toBe("/dashboard/insights/p1/reports");
    expect(params.get("new")).toBe("1");
    expect(seed).toMatchObject({
      unit: "traces",
      dateOption: "Custom",
      window: WINDOW,
      label: "Whole project · Nov 18 – Dec 1",
      question:
        "What do traces with Prompt v2.4 do differently from other versions?",
      split: { lane: "prompt", label: "Prompt v2.4" },
    });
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

  it("keeps an even split's answer line within 10 words", () => {
    state.query = loaded(
      breakdownExplanation({
        result: { decompose: serviceSplit({ even: true, worst: null }) },
      }),
    );
    renderPage();
    const answer = screen.getByTestId("why-where-answer");
    expect(answer).toHaveTextContent("Even across services · −31 overall");
    expect(wordsIn(answer)).toBeLessThanOrEqual(10);
  });
});
