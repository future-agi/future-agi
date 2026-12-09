import { describe, it, expect } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, fireEvent, within } from "src/utils/test-utils";
import {
  formatCost,
  formatTokenCount,
} from "src/sections/projects/LLMTracing/formatters";
import SpanDetailPane from "../SpanDetailPane";

// Cache-read, cache-write and reasoning tokens and their costs show as chips
// in both chip rows the pane draws: the span's details chips (Preview) and
// an opened Log View row. Each chip shows only when its value is > 0.

const START = "2026-03-29T10:00:00.000Z";

const baseSpan = {
  id: "llm",
  trace: "trace-1",
  name: "chat gpt-4o",
  observation_type: "llm",
  model: "gpt-4o",
  provider: "openai",
  start_time: START,
  latency_ms: 1000,
  prompt_tokens: 17903,
  completion_tokens: 188,
  total_tokens: 18091,
  cost: 0.02436625,
};

const detailedAttrs = {
  "gen_ai.usage.input_tokens": 17903,
  "gen_ai.usage.output_tokens": 188,
  // First present alias wins for each bucket.
  "gen_ai.usage.cache_read_tokens": 17817,
  "llm.token_count.prompt_details.cache_read": 1,
  "gen_ai.usage.cache_creation_input_tokens": 200,
  "llm.token_count.completion_details.reasoning": 300,
  "gen_ai.cost.cache_read": 0.02227125,
  "gen_ai.cost.cache_write": 0.0005,
  "gen_ai.cost.reasoning": 0.003,
};

const EXPECTED = [
  `Cache read tokens : ${formatTokenCount(17817)}`,
  `Cache write tokens : ${formatTokenCount(200)}`,
  `Reasoning tokens : ${formatTokenCount(300)}`,
  `Cache read cost : ${formatCost(0.02227125)}`,
  `Cache write cost : ${formatCost(0.0005)}`,
  `Reasoning cost : ${formatCost(0.003)}`,
];

const LABELS = [
  "Cache read tokens",
  "Cache write tokens",
  "Reasoning tokens",
  "Cache read cost",
  "Cache write cost",
  "Reasoning cost",
];

const renderPane = (span, { child } = {}) => {
  const root = {
    id: "root",
    trace: "trace-1",
    name: "agent",
    start_time: START,
  };
  const allSpans = [
    {
      observation_span: root,
      children: child ? [{ observation_span: child, children: [] }] : [],
    },
  ];
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane
        entry={{ observation_span: span }}
        allSpans={allSpans}
        traceStartTime={START}
        projectId="project-1"
        onClose={() => {}}
      />
    </QueryClientProvider>,
  );
};

const queryChip = (label) =>
  screen.queryByText((text) => text.startsWith(`${label} : `));

describe("SpanDetailPane cache and reasoning chips", () => {
  it("shows cache and reasoning token and cost chips in the details chips", () => {
    renderPane({ ...baseSpan, span_attributes: detailedAttrs });
    for (const text of EXPECTED) {
      expect(screen.getByText(text)).toBeInTheDocument();
    }
    // The first present alias wins, not a later one.
    expect(
      screen.queryByText(`Cache read tokens : ${formatTokenCount(1)}`),
    ).not.toBeInTheDocument();
  });

  it("reads eval_attributes when span_attributes is absent", () => {
    renderPane({ ...baseSpan, eval_attributes: detailedAttrs });
    for (const text of EXPECTED) {
      expect(screen.getByText(text)).toBeInTheDocument();
    }
  });

  it("hides the chips when the values are absent, zero or not numbers", () => {
    renderPane({
      ...baseSpan,
      span_attributes: {
        "gen_ai.usage.cache_read_tokens": 0,
        "gen_ai.usage.cache_write_tokens": -5,
        "gen_ai.usage.reasoning_tokens": "abc",
        "gen_ai.cost.cache_read": 0,
      },
    });
    // The existing chips still render.
    expect(
      screen.getByText(`Prompt tokens : ${formatTokenCount(17903)}`),
    ).toBeInTheDocument();
    for (const label of LABELS) {
      expect(queryChip(label)).not.toBeInTheDocument();
    }
  });

  it("shows only the buckets that are > 0", () => {
    renderPane({
      ...baseSpan,
      span_attributes: {
        "gen_ai.usage.output_tokens.reasoning": 300,
        "gen_ai.cost.reasoning": 0.003,
      },
    });
    expect(screen.getByText("Reasoning tokens : 300")).toBeInTheDocument();
    expect(
      screen.getByText(`Reasoning cost : ${formatCost(0.003)}`),
    ).toBeInTheDocument();
    for (const label of LABELS.filter((l) => !l.startsWith("Reasoning"))) {
      expect(queryChip(label)).not.toBeInTheDocument();
    }
  });

  it("shows the chips in an opened Log View row", () => {
    const child = {
      ...baseSpan,
      id: "child-llm",
      name: "child llm call",
      span_attributes: detailedAttrs,
    };
    // The selected span has no detail attributes, so every chip below
    // comes from the Log View row.
    renderPane({ ...baseSpan }, { child });
    for (const label of LABELS) {
      expect(queryChip(label)).not.toBeInTheDocument();
    }

    fireEvent.click(screen.getByText("Log View"));
    const row = screen.getByText("child llm call").closest('[role="button"]');
    fireEvent.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");

    const expanded = row.nextElementSibling;
    expect(expanded).not.toBeNull();
    for (const text of EXPECTED) {
      expect(within(expanded).getByText(text)).toBeInTheDocument();
    }
  });
});
