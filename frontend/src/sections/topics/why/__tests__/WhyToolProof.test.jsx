import React from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import axios from "src/utils/axios";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({ apex: [] }));

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    state.apex.push(props);
    return <div data-testid="apex" />;
  },
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false }),
}));

import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import { countWords, toolProofOf } from "../whyApi";
import ForkChart, { forkChartModel } from "../ForkChart";
import ToolSpeedProof from "../ToolSpeedProof";
import WhyPage from "../WhyPage";
import {
  PROMPT_EVENT,
  TOOL_EVENT,
  TOOL_EVENT_ROW,
  TOOL_HELD_SOURCE,
  explanation,
  noiseExplanation,
  toolExplanation,
} from "./whyFixtures";

const themeOf = (mode = "light") => createTheme({ palette: palette(mode) });
const URL = "/dashboard/insights/p1/reports/why/e1";
const OTHER_URL = "/dashboard/insights/p1/reports/why/e2";
// The tool speed picture's caption, as the design words it.
const SPEED_CAPTION = "Tool speed, slowest 1 in 20 replies";

// A button that moves the page to another explanation of the project.
function GoToOther() {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate(OTHER_URL)}>
      Open the other explanation
    </button>
  );
}

// The page as the app renders it: the explanation is read through the real
// hook and the real apiPath, and only its answer is made up here, `answers`
// by explanation id. Resolves once the answer shows.
async function renderPage(answers = { e1: toolExplanation() }) {
  vi.spyOn(axios, "get").mockImplementation(async (url) => {
    const id = Object.keys(answers).find(
      (key) => url === `/tracer/why/explanations/${key}/`,
    );
    return { data: { status: true, result: id ? answers[id] : null } };
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, retryDelay: 0 } },
  });
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={themeOf()}>
        <MemoryRouter initialEntries={[URL]}>
          <GoToOther />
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
  await screen.findByRole("list", { name: "Sources checked" });
}

const renderIn = (node, mode = "light") =>
  render(<ThemeProvider theme={themeOf(mode)}>{node}</ThemeProvider>);

// Words in an element as the budget counts them, text node by text node.
function wordsIn(element) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  let words = 0;
  while (walker.nextNode()) words += countWords(walker.currentNode.textContent);
  return words;
}

const toolRow = () =>
  screen
    .getAllByTestId("why-ruled-out-row")
    .find((row) => row.getAttribute("data-lane") === "tool");

const toolChip = () =>
  within(screen.getByRole("list", { name: "Sources checked" }))
    .getAllByRole("button")
    .find((chip) => chip.getAttribute("data-lane") === "tool");

// The tool event with its diff replaced.
const withDiff = (diff) => ({ ...TOOL_EVENT_ROW, diff });

// A tool change that came after the number started to move.
const cameAfter = () =>
  toolExplanation({
    source: {
      ...TOOL_HELD_SOURCE,
      state: "after",
      reason: undefined,
      held_value: undefined,
      word: "refund_lookup slower, Nov 24, after it started",
    },
  });

// The tool's one hour with enough calls, which draws no line.
const oneHour = () =>
  withDiff({
    ...TOOL_EVENT_ROW.diff,
    series: TOOL_EVENT_ROW.diff.series.slice(3, 4),
  });

// The `{ op, x, y }` points of a sparkline's path, in order: "M" starts a
// stretch, "L" joins the point before.
function corners(svg) {
  const d = svg.querySelector("path").getAttribute("d");
  return [...d.matchAll(/([ML])([\d.-]+),([\d.-]+)/g)].map(([, op, x, y]) => ({
    op,
    x: Number(x),
    y: Number(y),
  }));
}

const at = (iso) => Date.parse(iso);

const lastApex = () => state.apex[state.apex.length - 1];

beforeEach(() => {
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
  state.apex = [];
});

afterEach(() => {
  if (vi.isMockFunction(axios.get)) axios.get.mockRestore();
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

describe("toolProofOf", () => {
  it("reads the hours with enough calls, the step and what held", () => {
    const proof = toolProofOf(toolExplanation().result, TOOL_EVENT);
    expect(proof.title).toBe(SPEED_CAPTION);
    expect(proof.points.map((p) => p.y)).toEqual([
      1180, 1220, 1200, 2980, 3050, 3150,
    ]);
    expect(proof.at).toBe(at("2026-11-24T22:00:00+00:00"));
    expect(proof.change).toBe("3.1 s, was 1.2 s");
    // The level the run saved for them after the step (91%), not their
    // average over the whole window (93%), and the hours they were seen in.
    // A prompt's group without it is named as the design and the run's
    // own reason name it: "Earlier versions".
    expect(proof.held).toEqual({
      label: "Earlier versions",
      caption: "Earlier versions",
      reason: null,
      text: "Held at 91% while the tool was slower",
      points: [
        { x: at("2026-11-24T21:00:00+00:00"), y: 95 },
        { x: at("2026-11-24T23:00:00+00:00"), y: 91 },
      ],
      range: 31,
    });
  });

  it("names the measure that held and says why the tool is not it, as the design does", () => {
    const proof = toolProofOf(
      toolExplanation().result,
      TOOL_EVENT,
      "Resolution rate",
    );
    expect(proof.held.caption).toBe("Earlier versions, resolution rate");
    expect(proof.held.reason).toBe(
      "Earlier versions held at 91% while the tool was slower, so the slower " +
        "tool is not what dropped resolution rate.",
    );
  });

  it("writes a tool just under a second in seconds once it rounds up", () => {
    const result = toolExplanation({
      event: withDiff({
        ...TOOL_EVENT_ROW.diff,
        before: { n: 120, error_rate: 0, p95_ms: 640 },
        after: { n: 120, error_rate: 0, p95_ms: 999.7 },
      }),
    }).result;
    expect(toolProofOf(result, TOOL_EVENT).change).toBe("1 s, was 640 ms");
  });

  it("claims nothing held unless the run ruled the tool out on it", () => {
    const unchecked = toolExplanation({
      source: {
        ...TOOL_HELD_SOURCE,
        state: "not_tested",
        reason: undefined,
        word: "refund_lookup slower, Nov 24, not checked",
      },
    }).result;
    expect(toolProofOf(unchecked, TOOL_EVENT).held).toBeNull();
    const noReason = toolExplanation({
      source: { ...TOOL_HELD_SOURCE, reason: "" },
    }).result;
    expect(toolProofOf(noReason, TOOL_EVENT).held).toBeNull();
  });

  it("draws no held line the run did not observe, and says the reason when it saved no level", () => {
    const base = toolExplanation({
      source: { ...TOOL_HELD_SOURCE, held_value: undefined },
    }).result;
    // Only the whole window's average, as an older comparison kept it.
    const aggregate = {
      ...base,
      comparisons: {
        ...base.comparisons,
        [PROMPT_EVENT]: {
          ...base.comparisons[PROMPT_EVENT],
          without: { value: 93, n: 200, items: 200 },
        },
      },
    };
    expect(toolProofOf(aggregate, TOOL_EVENT).held).toEqual({
      label: "Earlier versions",
      caption: "Earlier versions",
      reason: null,
      text: "Earlier versions held at 91 while the tool was slower",
      points: [],
      range: 31,
    });
  });

  it("words a tool that failed more in its own terms", () => {
    const hour = (t, errors) => ({ t, n: 50, errors, p95_ms: 900 });
    const result = toolExplanation({
      event: withDiff({
        tool: "refund_lookup",
        metric: "errors",
        before: { n: 100, error_rate: 0.02, p95_ms: 900 },
        after: { n: 100, error_rate: 0.12, p95_ms: 900 },
        series: [
          hour("2026-11-24T21:00:00+00:00", 1),
          hour("2026-11-24T22:00:00+00:00", 1),
          hour("2026-11-24T23:00:00+00:00", 6),
        ],
      }),
    }).result;
    const proof = toolProofOf(result, TOOL_EVENT);
    expect(proof.title).toBe("Tool calls that failed");
    expect(proof.points.map((p) => p.y)).toEqual([0.02, 0.02, 0.12]);
    expect(proof.change).toBe("12%, was 2%");
    expect(proof.held.text).toBe("Held at 91% while tool errors rose");
    // The line is a share of the hour's calls, not a count of failures.
    renderIn(<ToolSpeedProof proof={proof} />);
    expect(
      within(screen.getByTestId("why-tool-speed")).getByRole("img", {
        name: "Percentage of tool calls that failed each hour",
      }),
    ).toBeInTheDocument();
  });

  it("keeps a measured before and after with too few hours to draw", () => {
    const proof = toolProofOf(
      toolExplanation({ event: oneHour() }).result,
      TOOL_EVENT,
    );
    expect(proof.points).toEqual([]);
    expect(proof.change).toBe("3.1 s, was 1.2 s");
    expect(proof.held.text).toBe("Held at 91% while the tool was slower");
  });

  it("leaves the before and after line out when a side is missing", () => {
    const result = toolExplanation({
      event: withDiff({
        ...TOOL_EVENT_ROW.diff,
        before: { n: 0, error_rate: null, p95_ms: null },
      }),
    }).result;
    expect(toolProofOf(result, TOOL_EVENT).change).toBe("");
  });

  it("is null without a tool change to draw", () => {
    const result = toolExplanation().result;
    expect(toolProofOf(result, PROMPT_EVENT)).toBeNull();
    expect(toolProofOf(result, "tool:missing")).toBeNull();
    expect(toolProofOf(explanation().result, TOOL_EVENT)).toBeNull();
    const shaped = (diff) =>
      toolProofOf(
        toolExplanation({ event: withDiff(diff) }).result,
        TOOL_EVENT,
      );
    expect(shaped(null)).toBeNull();
    expect(shaped({ ...TOOL_EVENT_ROW.diff, metric: "cost" })).toBeNull();
    // Neither a line to draw nor a before and after to state.
    expect(
      shaped({
        ...TOOL_EVENT_ROW.diff,
        series: TOOL_EVENT_ROW.diff.series.slice(0, 1),
        before: { n: 0, error_rate: null, p95_ms: null },
      }),
    ).toBeNull();
    expect(
      shaped({
        ...TOOL_EVENT_ROW.diff,
        after: { n: 0, error_rate: null, p95_ms: null },
        series: TOOL_EVENT_ROW.diff.series.map((h) => ({ ...h, n: 2 })),
      }),
    ).toBeNull();
  });
});

describe("ToolSpeedProof", () => {
  const proof = () => toolProofOf(toolExplanation().result, TOOL_EVENT);

  it("shows the tool's speed beside the sessions that held", () => {
    renderIn(<ToolSpeedProof proof={proof()} />);
    const speed = screen.getByTestId("why-tool-speed");
    expect(within(speed).getByText(SPEED_CAPTION)).toBeVisible();
    expect(within(speed).getByText("3.1 s, was 1.2 s")).toBeVisible();
    expect(
      within(speed).getByRole("img", { name: "The tool's speed per hour" }),
    ).toBeInTheDocument();
    // The line steps up at the dashed hour: 21:00 and 22:00 sit apart, and
    // 22:00 is where the step is marked.
    const line = within(speed).getByRole("img", {
      name: "The tool's speed per hour",
    });
    const [, , beforeStep, afterStep] = corners(line);
    expect(afterStep.op).toBe("L");
    expect(beforeStep.y - afterStep.y).toBeGreaterThan(20);
    const step = within(speed).getByTestId("why-tool-step");
    expect(Number(step.getAttribute("x1"))).toBeCloseTo(afterStep.x, 0);
    const held = screen.getByTestId("why-tool-held");
    expect(within(held).getByText("Earlier versions")).toBeVisible();
    // Their line joins the two hours they were seen in, an hour unseen
    // between, into the one line the design draws (not two lone dots);
    // drawn against the 31-point change, the 4-point shift stays small.
    const heldLine = within(held).getByRole("img", {
      name: "Earlier versions, holding",
    });
    expect(corners(heldLine).map((point) => point.op)).toEqual(["M", "L"]);
    expect(heldLine.querySelectorAll("circle")).toHaveLength(0);
    const [seen, later] = corners(heldLine);
    expect(later.y - seen.y).toBeGreaterThan(0);
    expect(later.y - seen.y).toBeLessThan(36 / 4);
    expect(
      within(held).getByText("Held at 91% while the tool was slower"),
    ).toBeVisible();
  });

  it("leaves hours with too few calls as a gap, and a lone hour as a dot", () => {
    renderIn(<ToolSpeedProof proof={proof()} />);
    const line = within(screen.getByTestId("why-tool-speed")).getByRole("img", {
      name: "The tool's speed per hour",
    });
    // 19:00 to 23:00 joined, midnight left out, 01:00 alone.
    const ops = corners(line).map((point) => point.op);
    expect(ops).toEqual(["M", "L", "L", "L", "L", "M"]);
    const lone = corners(line)[5];
    const dots = [...line.querySelectorAll("circle")];
    expect(dots).toHaveLength(1);
    expect(Number(dots[0].getAttribute("cx"))).toBeCloseTo(lone.x, 0);
  });

  it("shows a measured change with too few hours as words, with no line", () => {
    const sparse = toolProofOf(
      toolExplanation({ event: oneHour() }).result,
      TOOL_EVENT,
    );
    renderIn(<ToolSpeedProof proof={sparse} />);
    const speed = screen.getByTestId("why-tool-speed");
    expect(within(speed).getByText("3.1 s, was 1.2 s")).toBeVisible();
    expect(within(speed).queryByRole("img")).toBeNull();
    expect(
      within(screen.getByTestId("why-tool-held")).getByText(
        "Held at 91% while the tool was slower",
      ),
    ).toBeVisible();
  });

  it("shows the speed alone when nothing held", () => {
    renderIn(<ToolSpeedProof proof={{ ...proof(), held: null }} />);
    expect(screen.getByTestId("why-tool-speed")).toBeInTheDocument();
    expect(screen.queryByTestId("why-tool-held")).toBeNull();
  });

  it("renders nothing without a proof", () => {
    const { container } = renderIn(<ToolSpeedProof proof={null} />);
    expect(container).toBeEmptyDOMElement();
  });

  // The owner chose the design's caption, "Tool speed, slowest 1 in 20
  // replies" (7 words), over the earlier 6-word title budget: the speed
  // picture holds it and its values within 12.
  it("keeps each picture's words within 12, and the title within 7", () => {
    renderIn(<ToolSpeedProof proof={proof()} />);
    expect(wordsIn(screen.getByTestId("why-tool-speed"))).toBeLessThanOrEqual(
      12,
    );
    expect(wordsIn(screen.getByTestId("why-tool-held"))).toBeLessThanOrEqual(
      10,
    );
    const title = screen.getByText(SPEED_CAPTION);
    expect(countWords(title.textContent)).toBeLessThanOrEqual(7);
  });

  // The owner chose the design's words for the held line too, "Held at 91%
  // while the tool was slower": with an ms number and the group's name the
  // picture comes to 11 words, as the design's own does.
  it.each([
    ["latency", "Held at 1,240 ms while the tool was slower"],
    ["errors", "Held at 1,240 ms while tool errors rose"],
  ])(
    "keeps the held picture within 11 words for an ms number (%s)",
    (metric, text) => {
      const base = toolExplanation({
        event: withDiff({ ...TOOL_EVENT_ROW.diff, metric }),
        source: { ...TOOL_HELD_SOURCE, held_value: 1240 },
      }).result;
      const result = {
        ...base,
        series: { ...base.series, unit: "ms" },
        comparisons: {
          ...base.comparisons,
          [PROMPT_EVENT]: {
            ...base.comparisons[PROMPT_EVENT],
            without: { value: 1240, n: 310, items: 310, ci: 40 },
          },
        },
      };
      renderIn(<ToolSpeedProof proof={toolProofOf(result, TOOL_EVENT)} />);
      const held = screen.getByTestId("why-tool-held");
      expect(within(held).getByText(text)).toBeVisible();
      expect(wordsIn(held)).toBeLessThanOrEqual(11);
    },
  );

  it.each(["light", "dark"])(
    "draws in the theme's greys in %s mode",
    (mode) => {
      const theme = themeOf(mode);
      const { container } = renderIn(<ToolSpeedProof proof={proof()} />, mode);
      const lines = [...container.querySelectorAll("path")];
      expect(lines).toHaveLength(2);
      lines.forEach((line) => {
        expect(line.getAttribute("stroke")).toBe(theme.palette.text.secondary);
      });
      const steps = screen.getAllByTestId("why-tool-step");
      expect(steps).toHaveLength(2);
      steps.forEach((step) => {
        expect(step.getAttribute("stroke")).toBe(theme.palette.text.disabled);
      });
    },
  );
});

describe("A tool change ruled out on the page", () => {
  it("keeps the row to its name and word at rest", async () => {
    await renderPage();
    const row = toolRow();
    expect(wordsIn(row)).toBeLessThanOrEqual(4);
    expect(within(row).queryByTestId("why-tool-proof")).toBeNull();
  });

  it("opens to the tool's speed and the sessions that held", async () => {
    await renderPage();
    const row = toolRow();
    fireEvent.click(within(row).getByTestId("why-ruled-out-name"));
    const proof = within(row).getByTestId("why-tool-proof");
    expect(within(proof).getByText("3.1 s, was 1.2 s")).toBeInTheDocument();
    expect(
      within(proof).getByText("Held at 91% while the tool was slower"),
    ).toBeInTheDocument();
    // The design's reason above the proof says what it rules out, and the
    // held caption names the measure.
    expect(within(row).getByTestId("why-ruled-out-reason")).toHaveTextContent(
      /^Earlier versions held at 91% while the tool was slower, so the slower tool is not what dropped .+\.$/,
    );
  });

  it("shows the saved reason when the tool change kept nothing to draw", async () => {
    await renderPage({ e1: toolExplanation({ event: withDiff(null) }) });
    const row = toolRow();
    fireEvent.click(within(row).getByTestId("why-ruled-out-name"));
    expect(within(row).getByTestId("why-ruled-out-reason")).toBeVisible();
    expect(within(row).queryByTestId("why-tool-proof")).toBeNull();
  });

  it("shows the measured change and what held with too few hours to draw", async () => {
    await renderPage({ e1: toolExplanation({ event: oneHour() }) });
    const row = toolRow();
    fireEvent.click(within(row).getByTestId("why-ruled-out-name"));
    const proof = within(row).getByTestId("why-tool-proof");
    expect(within(proof).getByText("3.1 s, was 1.2 s")).toBeVisible();
    expect(
      within(proof).getByText("Held at 91% while the tool was slower"),
    ).toBeVisible();
    expect(
      within(within(proof).getByTestId("why-tool-speed")).queryByRole("img"),
    ).toBeNull();
  });

  it("keeps a tool change that came after to its reason", async () => {
    await renderPage({ e1: cameAfter() });
    const row = toolRow();
    fireEvent.click(within(row).getByTestId("why-ruled-out-name"));
    expect(within(row).getByTestId("why-ruled-out-reason")).toBeVisible();
    expect(within(row).queryByTestId("why-tool-proof")).toBeNull();
  });

  it("shows no tool proof without a tool change", async () => {
    await renderPage({ e1: explanation() });
    screen.getAllByTestId("why-ruled-out-name").forEach((name) => {
      if (name.tagName === "BUTTON") fireEvent.click(name);
    });
    expect(screen.queryByTestId("why-tool-proof")).toBeNull();
  });
});

describe("The tool chip's popover", () => {
  it("shows the tool's speed instead of the timeline", async () => {
    await renderPage();
    fireEvent.click(toolChip());
    const popover = screen.getByTestId("why-chip-popover");
    const proof = within(popover).getByTestId("why-tool-proof");
    expect(within(proof).getByText(SPEED_CAPTION)).toBeInTheDocument();
    expect(
      within(proof).getByText("Held at 91% while the tool was slower"),
    ).toBeInTheDocument();
    expect(within(popover).queryByTestId("why-mini-timeline")).toBeNull();
    // Each picture is drawn at a width that fits two side by side in the
    // 320px popover. How they sit is checked in ChipPopover.stories.
    const pictures = within(proof).getAllByRole("img");
    expect(pictures).toHaveLength(2);
    for (const picture of pictures) {
      expect(picture).toHaveAttribute("width", "136");
    }
  });

  it("shows the measured change, not the timeline, with too few hours to draw", async () => {
    await renderPage({ e1: toolExplanation({ event: oneHour() }) });
    fireEvent.click(toolChip());
    const popover = screen.getByTestId("why-chip-popover");
    const speed = within(popover).getByTestId("why-tool-speed");
    expect(within(speed).getByText("3.1 s, was 1.2 s")).toBeVisible();
    expect(within(speed).queryByRole("img")).toBeNull();
    expect(within(popover).queryByTestId("why-mini-timeline")).toBeNull();
  });

  it("shows the saved reason when the tool change kept nothing to draw", async () => {
    await renderPage({ e1: toolExplanation({ event: withDiff(null) }) });
    fireEvent.click(toolChip());
    const popover = screen.getByTestId("why-chip-popover");
    expect(within(popover).getByTestId("why-chip-reason")).toHaveTextContent(
      "Earlier versions held at 91 while the tool was slower",
    );
    expect(within(popover).queryByTestId("why-mini-timeline")).toBeNull();
  });

  // A comparison that kept only the window's average cannot show what held
  // across the step: the run leaves the tool change not checked.
  it("claims nothing held for a comparison with only the window's average", async () => {
    const base = toolExplanation({
      source: {
        ...TOOL_HELD_SOURCE,
        state: "not_tested",
        reason: undefined,
        held_value: undefined,
        word: "refund_lookup slower, Nov 24, not checked",
      },
    });
    const { comparisons } = base.result;
    await renderPage({
      e1: {
        ...base,
        result: {
          ...base.result,
          comparisons: {
            ...comparisons,
            [PROMPT_EVENT]: {
              ...comparisons[PROMPT_EVENT],
              without: { value: 93, n: 200, items: 200 },
            },
          },
        },
      },
    });
    fireEvent.click(toolChip());
    const popover = screen.getByTestId("why-chip-popover");
    expect(within(popover).getByTestId("why-tool-speed")).toBeInTheDocument();
    expect(within(popover).queryByTestId("why-tool-held")).toBeNull();
    expect(within(popover).queryByText(/Held at/)).toBeNull();
  });

  it("closes, and shows nothing of the last explanation, once the page moves to another", async () => {
    const other = toolExplanation({
      event: withDiff(null),
      source: {
        ...TOOL_HELD_SOURCE,
        reason: "Earlier versions held at 70 while the tool was slower",
        held_value: 70,
      },
    });
    await renderPage({ e1: toolExplanation(), e2: { ...other, id: "e2" } });
    fireEvent.click(toolChip());
    expect(
      within(screen.getByTestId("why-chip-popover")).getByText(
        "Held at 91% while the tool was slower",
      ),
    ).toBeInTheDocument();

    // The page moves on while the popover is still open, so the page behind
    // it is hidden from the accessibility tree.
    fireEvent.click(
      screen.getByRole("button", {
        name: "Open the other explanation",
        hidden: true,
      }),
    );
    await waitFor(() =>
      expect(screen.queryByTestId("why-chip-popover")).toBeNull(),
    );
    await screen.findByRole("list", { name: "Sources checked" });
    expect(screen.queryByTestId("why-chip-popover")).toBeNull();
    expect(
      screen.queryByText("Held at 91% while the tool was slower"),
    ).toBeNull();

    // Its own chip opens on its own reason.
    fireEvent.click(toolChip());
    expect(
      within(screen.getByTestId("why-chip-popover")).getByTestId(
        "why-chip-reason",
      ),
    ).toHaveTextContent(
      "Earlier versions held at 70 while the tool was slower",
    );
  });

  it("keeps the timeline for a tool change that came after", async () => {
    await renderPage({ e1: cameAfter() });
    fireEvent.click(toolChip());
    const popover = screen.getByTestId("why-chip-popover");
    expect(
      within(popover).getByTestId("why-mini-timeline"),
    ).toBeInTheDocument();
    expect(within(popover).queryByTestId("why-tool-proof")).toBeNull();
  });
});

describe("The normal range on the chart", () => {
  const last = Date.parse("2026-11-26T00:00:00+00:00");

  it("names the band with its days and marks the last day", () => {
    renderIn(<ForkChart result={noiseExplanation().result} />);
    const legend = screen.getByTestId("why-band-legend");
    // The weekday and hour it was read for, and the window it was read over,
    // never a count of days: Nov 26 is a Thursday.
    expect(legend).toHaveTextContent(/^Thursdays at 00:00 UTC · 4-week range$/);
    // The chart's own name says the band and the last day's value.
    expect(
      screen.getByRole("img", {
        name: "Thursdays at 00:00 UTC · 4-week range. Nov 26, 00:00 UTC: 87%",
      }),
    ).toBeInTheDocument();
    expect(wordsIn(legend)).toBeLessThanOrEqual(6);
    const [dot] = lastApex().options.annotations.points;
    expect(dot.x).toBe(last);
    expect(dot.y).toBe(87);
    expect(dot.label.text).toBe("87%");
  });

  it("names the band alone when the run read it some other way", () => {
    renderIn(<ForkChart result={noiseExplanation("before_change").result} />);
    expect(screen.getByTestId("why-band-legend").textContent).toBe(
      "Normal range",
    );
    const model = forkChartModel(noiseExplanation("before_change").result);
    expect(model.bandLabel).toBe("Normal range");
    expect(model.lastPoint).toEqual({ x: last, y: 87 });
  });

  it("draws no band label or dot for a real change", () => {
    // A real change with the same finite range the quiet chart has: the
    // range is not drawn as normal around a change.
    const base = explanation().result;
    const { normal_band: band } = noiseExplanation().result.change;
    const change = { ...base, change: { ...base.change, normal_band: band } };
    renderIn(<ForkChart result={change} />);
    expect(screen.queryByTestId("why-band-legend")).toBeNull();
    expect(lastApex().series.map((s) => s.name)).not.toContain(
      "Final bucket range",
    );
    expect(lastApex().options.annotations.points).toEqual([]);
    const model = forkChartModel(change);
    expect(model.series.some((s) => s.role === "normal")).toBe(false);
    expect(model.bandLabel).toBe("");
    expect(model.lastPoint).toBeNull();
  });

  it.each(["light", "dark"])(
    "draws the dot in the theme's ink in %s mode",
    (mode) => {
      const theme = themeOf(mode);
      renderIn(<ForkChart result={noiseExplanation().result} />, mode);
      const { options } = lastApex();
      expect(options.theme.mode).toBe(mode);
      const [dot] = options.annotations.points;
      expect(dot.marker.fillColor).toBe(theme.palette.text.primary);
      expect(dot.marker.strokeColor).toBe(theme.palette.background.paper);
      expect(dot.label.style.color).toBe(theme.palette.text.primary);
    },
  );
});
