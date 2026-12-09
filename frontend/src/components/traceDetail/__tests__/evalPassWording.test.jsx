import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import EvalsTabView from "../EvalsTabView";
import SpanTreeTimeline from "../SpanTreeTimeline";
import { passedOfTotal } from "../evalPassWording";
import { summaryText } from "../EvalRollupSection/utils";

const START = "2026-03-29T10:00:00.000Z";

const trace = [
  {
    observation_span: {
      id: "root",
      name: "root-agent",
      observation_type: "chain",
      start_time: START,
      latency_ms: 340,
      status: "OK",
    },
    children: [
      {
        observation_span: {
          id: "llm",
          name: "llm-call",
          observation_type: "llm",
          start_time: START,
          latency_ms: 100,
          status: "OK",
        },
        eval_scores: [
          { eval_name: "On topic", score: 100 },
          { eval_name: "Tone", score: 90 },
        ],
        children: [],
      },
    ],
  },
];

// The Tree reads "2 of 2 passed"; every other trace drawer surface says
// the same result the same way.
describe("eval pass count wording in the trace drawer", () => {
  it("words a pass count as N of M passed", () => {
    expect(passedOfTotal(2, 2)).toBe("2 of 2 passed");
    expect(passedOfTotal(0, 1)).toBe("0 of 1 passed");
  });

  it("the Evals tab rollup chip reads N of M passed", () => {
    expect(summaryText({ pass: 2, fail: 0 })).toBe("2 of 2 passed");
    expect(summaryText({ pass: 1, fail: 1 })).toBe("1 of 2 passed");
  });

  it("the Evals tab summary reads N of M passed", () => {
    render(
      <EvalsTabView
        evals={[
          { id: "a", eval_name: "On topic", score: 100, spanId: "s" },
          { id: "b", eval_name: "Tone", score: 90, spanId: "s" },
        ]}
        showSpanColumn={false}
      />,
    );
    expect(screen.getByText("2 of 2 passed")).toBeInTheDocument();
    expect(screen.queryByText("2/2 passed")).toBeNull();
  });

  it("the Timeline root badge names the full count", () => {
    render(
      <SpanTreeTimeline
        spans={trace}
        selectedSpanId="root"
        onSelectSpan={vi.fn()}
      />,
    );
    const badge = screen.getByRole("img", { name: "2 of 2 passed" });
    expect(badge).toHaveAttribute("title", "2 of 2 passed");
  });
});
