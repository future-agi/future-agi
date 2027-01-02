import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import AnalyzeTab from "../AnalyzeTab";
import { MESSAGE_TYPE, STREAM_STATUS } from "../../constants";
import { useErrorFeedStore } from "../../store";
import {
  hydrateFromCache,
  hydrateTrailFromCache,
} from "../../clusterAnalyzeSocket";

vi.mock("../../useAnalyzeRunner", () => ({
  useFollowUpRunner: () => ({ runFollowUp: vi.fn() }),
}));

const grouped = {
  cluster_id: "S-1A2B3C4D",
  source: "scanner",
  error: { name: "Agent refunds the wrong amount for two-item orders" },
  trace_count: 92,
  description: "The agent refunds the first item only.",
  fix_hypothesis: "Sum every line item before calling refund_order.",
  falsifier: "Two-item refunds stay wrong after the agent reads both items.",
};

const pendingRuns = () =>
  useErrorFeedStore.getState().analyzePendingStartByCluster;

describe("Root cause tab", () => {
  beforeEach(() => {
    useErrorFeedStore.setState({
      analyzeThreadsByCluster: {},
      analyzePendingStartByCluster: {},
    });
  });

  it("opens with the stored analysis and starts no in-depth run", () => {
    render(<AnalyzeTab error={grouped} />);

    expect(screen.getByText("Likely cause")).toBeInTheDocument();
    expect(screen.getByText(grouped.description)).toBeInTheDocument();
    expect(screen.getByText("Suggested change")).toBeInTheDocument();
    expect(screen.getByText(grouped.fix_hypothesis)).toBeInTheDocument();
    expect(screen.getByText("Wrong if")).toBeInTheDocument();
    expect(screen.getByText(grouped.falsifier)).toBeInTheDocument();
    expect(pendingRuns()).toEqual({});
  });

  it("labels the stored change and the in-depth suggestion apart", async () => {
    hydrateFromCache({
      clusterId: grouped.cluster_id,
      rca: {
        synthesis: "The agent reads only the first line item.",
        fix: "Loop over every line item in refund_order.",
        confidence: "H",
      },
    });

    render(<AnalyzeTab error={grouped} />);

    const stored = screen.getByText("Suggested change");
    const inDepth = await screen.findByText("In-depth suggestion");
    expect(screen.getAllByText("Suggested change")).toHaveLength(1);
    expect(screen.getAllByText("In-depth suggestion")).toHaveLength(1);
    expect(stored.parentElement).toHaveTextContent(grouped.fix_hypothesis);
    expect(inDepth.parentElement).toHaveTextContent(
      "Loop over every line item in refund_order.",
    );
  });

  it("starts the in-depth analysis only from its button", async () => {
    render(<AnalyzeTab error={grouped} />);

    await userEvent.click(
      screen.getByRole("button", { name: "Explain in depth" }),
    );

    expect(pendingRuns()).toEqual({
      [grouped.cluster_id]: expect.any(Function),
    });
  });

  it("shows an eval issue's explanation and says why nothing else is stored", () => {
    render(
      <AnalyzeTab
        error={{
          ...grouped,
          cluster_id: "E-9C01E76F",
          source: "eval",
          description: "The reply promised a refund outside the policy.",
          fix_hypothesis: null,
          falsifier: null,
        }}
      />,
    );

    expect(screen.getByText("Eval explanation")).toBeInTheDocument();
    expect(
      screen.getByText("The reply promised a refund outside the policy."),
    ).toBeInTheDocument();
    expect(screen.getByText(/grouped from eval results/)).toBeInTheDocument();
    expect(screen.queryByText("Suggested change")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Explain in depth" }),
    ).toBeInTheDocument();
  });

  it("says a scan issue without a stored analysis has none", () => {
    render(
      <AnalyzeTab
        error={{
          ...grouped,
          cluster_id: "FT-0001",
          description: null,
          fix_hypothesis: null,
          falsifier: null,
        }}
      />,
    );

    expect(
      screen.getByText(
        "The Error Feed stored no likely cause or suggested change for this issue.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("Likely cause")).not.toBeInTheDocument();
  });

  it("shows the follow-up compose input on an already-analyzed cached cluster", async () => {
    hydrateFromCache({
      clusterId: grouped.cluster_id,
      rca: {
        synthesis: "The agent reads only the first line item.",
        fix: "Loop over every line item in refund_order.",
        confidence: "H",
      },
    });

    render(<AnalyzeTab error={grouped} />);

    expect(
      await screen.findByPlaceholderText("Ask a follow-up…"),
    ).toBeInTheDocument();
  });

  it("shows a cut follow-up answer with the reason beside it", async () => {
    useErrorFeedStore.setState({
      analyzeThreadsByCluster: {
        [grouped.cluster_id]: {
          runState: "done",
          followUpRunState: "done",
          messages: [
            {
              id: "f1",
              type: MESSAGE_TYPE.SUBAGENT,
              title: "AI",
              status: STREAM_STATUS.DONE,
              steps: [],
              answer: "The charge will be",
              error: "The connection failed.",
            },
          ],
        },
      },
    });
    render(<AnalyzeTab error={grouped} />);
    expect(await screen.findByText(/The charge will be/)).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The connection failed.",
    );
  });

  it("renders the replayed suggested_questions chips instead of starter chips", async () => {
    const rca = {
      synthesis: "The agent reads only the first line item.",
      fix: "Loop over every line item in refund_order.",
      confidence: "H",
    };
    hydrateFromCache({ clusterId: grouped.cluster_id, rca });
    hydrateTrailFromCache({
      clusterId: grouped.cluster_id,
      rca,
      trace: [
        {
          type: "synthesis",
          synthesis: rca.synthesis,
          fix: rca.fix,
          confidence: "H",
          suggested_questions: ["Q1", "Q2"],
        },
      ],
    });

    render(<AnalyzeTab error={grouped} />);

    expect(await screen.findByText("Try asking")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Q1" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Q2" })).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Show me a failing trace" }),
    ).not.toBeInTheDocument();
  });
});
