import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import { render, screen, userEvent } from "src/utils/test-utils";
import SpanDetailPane from "../SpanDetailPane";
import TraceDetailPanel from "../TraceDetailPanel";

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: vi.fn(),
}));

const INCLUDED = "Usage incl. children";
const TOOLTIP = "Includes this span's child spans";

const child = (id, prompt, completion, cost) => ({
  observation_span: {
    id,
    trace: "trace-1",
    name: "chat",
    observation_type: "llm",
    prompt_tokens: prompt,
    completion_tokens: completion,
    total_tokens: prompt + completion,
    cost,
  },
});

const tree = (costs = [0.1, 0.2, 0.3]) => ({
  observation_span: {
    id: "root",
    trace: "trace-1",
    name: "agent run",
    observation_type: "agent",
    total_tokens: 0,
    prompt_tokens: 0,
    completion_tokens: 0,
    cost: 0,
  },
  children: [
    child("c1", 14095, 61, costs[0]),
    child("c2", 14370, 52, costs[1]),
    child("c3", 14460, 33, costs[2]),
  ],
});

const renderPane = (entry, props = {}) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane entry={entry} onClose={() => {}} readOnly {...props} />
    </QueryClientProvider>,
  );

const expectUsage = (labels) => {
  for (const label of labels) {
    const chip = screen.getByText(label).closest(".MuiChip-root");
    expect(chip).toBeVisible();
    expect(chip).toHaveAttribute("title", TOOLTIP);
  }
};

describe("span header rolled-up usage", () => {
  it("says once beside the short labels that usage includes child spans", () => {
    renderPane(tree(), { usageObserved: false });

    expectUsage([
      "Total tokens: 43.1K",
      "Prompt tokens: 42.9K",
      "Completion tokens: 146",
      "Cost: $0.60",
    ]);
    expect(screen.queryByText(/\(incl\. children\)/)).not.toBeInTheDocument();
    expect(screen.getAllByText(INCLUDED)).toHaveLength(1);
  });

  it("names rolled-up figures as observed in a trace with partial capture", async () => {
    useGetTraceDetail.mockReturnValue({
      data: {
        observation_spans: [tree()],
        capture_coverage: {
          scope: "observed_requests",
          source_summary_present: false,
          request_count: 3,
          coverage_unknown: true,
        },
      },
    });
    render(
      <QueryClientProvider client={new QueryClient()}>
        <TraceDetailPanel traceId="trace-1" open onClose={() => {}} />
      </QueryClientProvider>,
    );

    expect(
      screen.getByRole("note", { name: "Capture coverage" }),
    ).toBeVisible();
    await userEvent
      .setup()
      .click(screen.getByRole("treeitem", { name: /agent run/ }));

    expectUsage([
      "Observed tokens: 43.1K",
      "Observed prompt tokens: 42.9K",
      "Observed completion tokens: 146",
      "Observed cost: $0.60",
    ]);
    expect(screen.queryByText(/^Total tokens/)).not.toBeInTheDocument();
    expect(screen.getAllByText(INCLUDED)).toHaveLength(1);
  });

  it.each([false, true])(
    "reads missing prices as unknown (partial capture: %s)",
    (usageObserved) => {
      renderPane(tree([0.1, null, 0.3]), { usageObserved });
      expectUsage([usageObserved ? "Observed cost: Unknown" : "Cost: Unknown"]);
    },
  );

  it("keeps a single call's own figures as they are", () => {
    renderPane(tree().children[0], { usageObserved: true });

    expect(screen.getByText("Total tokens : 14.2K")).toBeVisible();
    expect(screen.getByText("Cost : $0.10")).toBeVisible();
    expect(screen.queryByText(INCLUDED)).not.toBeInTheDocument();
  });

  it("adds no inherited note to a subtree with no usage", () => {
    const root = tree();
    renderPane({ ...root, children: [] });

    expect(screen.getByText("Total tokens : 0")).toBeVisible();
    expect(screen.queryByText(INCLUDED)).not.toBeInTheDocument();
  });

  it("does not present a filtered subset as the full subtree", () => {
    const root = tree();
    renderPane({
      ...root,
      children: root.children.slice(0, 1),
      _filterMatch: true,
    });

    expect(screen.queryByText(INCLUDED)).not.toBeInTheDocument();
    expect(
      screen.queryByText("Observed tokens: 14.2K"),
    ).not.toBeInTheDocument();
  });

  it("keeps usage from the full subtree when the visible spans are filtered", () => {
    const root = tree();
    renderPane(
      { ...root, children: root.children.slice(0, 1), _filterMatch: true },
      { usageEntry: root },
    );

    expectUsage(["Observed tokens: 43.1K", "Observed cost: $0.60"]);
    expect(screen.getAllByText(INCLUDED)).toHaveLength(1);
  });
});
